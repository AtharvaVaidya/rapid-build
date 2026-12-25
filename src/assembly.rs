use super::*;
use graph::Language;
use rayon::prelude::*;
use std::{
    ffi::CString,
    os::unix::{ffi::OsStrExt, fs::MetadataExt},
};

pub struct Build<'a> {
    pub a: &'a Args,
    pub t: &'a Tools,
    pub p: &'a Project,
    pub pack: &'a Packages,
    pub g: &'a Graph,
    pub work: PathBuf,
    pub out: PathBuf,
    pub imports: PathBuf,
    pub products: PathBuf,
    pub app: PathBuf,
    pub pcm: PathBuf,
    pub sdk_map: PathBuf,
    pub gen_cache: tree::GenCache,
    pub verified_slots: reuse::VerifiedSlots,
}
impl Build<'_> {
    pub fn resource(&self, k: &str) -> PathBuf {
        self.work.join("resources").join(k)
    }
    pub fn generated(&self, k: &str) -> PathBuf {
        self.resource(k).join("generated")
    }
    pub fn entry(&self, name: &str) -> Result<&project::Entry> {
        self.p
            .entries
            .iter()
            .find(|e| e.name == name)
            .ok_or_else(|| format!("Missing target: {name}").into())
    }
    pub fn names(&self) -> Vec<&str> {
        self.g
            .order
            .iter()
            .chain(self.p.entries.iter().map(|e| &e.name))
            .map(String::as_str)
            .collect()
    }
    fn product_dest(&self) -> Result<(String, PathBuf, PathBuf)> {
        let folder = format!("{}-{}", self.a.conf(), self.a.sdk());
        let dest = inside(
            &self.a.data,
            Path::new("Build/Products")
                .join(&folder)
                .join(child(&self.app)?),
        )?;
        let marker = self
            .a
            .data
            .join("Rapid.noindex")
            .join(format!("{folder}-{}.json", child(&self.app)?));
        Ok((folder, dest, marker))
    }
    fn execute(&self, report: &mut Value) -> Result<()> {
        let start = Instant::now();
        let inputs = tree::capture(self.a, self.p, self.pack, Some(&self.gen_cache))?;
        let key = hash((&self.t.identity, &inputs, &self.pack.mirror, &self.p.task))?;

        // A1: Whole-product fast hit (no edit since last published build).
        if self.a.reuse && !self.a.cold && !self.a.repair {
            let (_, dest, marker) = self.product_dest()?;
            if dest.try_exists()?
                && marker.is_file()
                && !marker.is_symlink()
                && let Ok(record) = read::<Value>(&marker)
                && record["key"] == key.as_str()
                && let Some(g) = tree::gen_output(&dest)
                && record["dest_gen"] == g.as_str()
            {
                self.gen_cache.save(&self.t.state);
                report["product"] = json!(dest);
                report["key"] = json!(key);
                report["destination"] = json!(if self.a.device { "device" } else { "simulator" });
                report["configuration"] = json!(self.a.conf());
                report["cold"] = json!(self.a.cold);
                report["cache"] = json!("product");
                report["compiled_units"] = json!([]);
                report["resources_reused"] = json!([]);
                report["dependencies_cache"] = json!({
                    "product_hit": true,
                    "generated_imports": 0,
                    "seconds": start.elapsed().as_secs_f64()
                });
                return Ok(());
            }
        }

        if !self.a.reuse {
            fs::create_dir(&self.pcm)?;
        }
        for dir in [&self.out, &self.imports, &self.products] {
            fs::create_dir(dir)?
        }
        save(&self.sdk_map, self.t.sdk_modules()?)?;

        // B1: Emit pure-Rust SwiftPM resource accessors upfront, then compute resource
        // slots and restore ONLY cached hits. Missed resource tasks (actool / binary)
        // run inside `jobs::schedule` in parallel with compilation!
        let names = self.names();
        let res_prep = names
            .par_iter()
            .map(|&n| {
                assets::emit_accessor_only(self, n)?;
                let slot = assets::resource_slot(self, n)?;
                let rk = slot.as_ref().map(|s| s.key.clone()).unwrap_or_default();
                let restored =
                    assets::try_restore_resource(self, n, &self.resource(n), slot.as_ref())?;
                if restored
                    && self
                        .g
                        .nodes
                        .get(n)
                        .is_some_and(|node| node.language == Language::Binary)
                {
                    file::clone_tree(
                        &self.resource(n).join("input"),
                        &self.products.join(format!("{n}.framework")),
                    )?;
                }
                Ok((n.to_owned(), rk, restored, slot))
            })
            .collect::<Result<Vec<_>>>()?;

        let mut res_keys = Map::new();
        let mut res_reused = Vec::new();
        let mut res_missing = Map::new();
        for (n, rk, restored, slot) in res_prep {
            if !rk.is_empty() {
                res_keys.insert(n.clone(), rk);
            }
            if restored {
                res_reused.push(n);
            } else if assets::has_resource_work(self, &n) {
                res_missing.insert(n, slot);
            }
        }
        report["resources_reused"] = json!(res_reused);

        // A2c: Try restoring cached pre-assembled .app skeleton upfront if all resources hit!
        let skel_key = assets::skeleton_key(self, &res_keys)?;
        let skeleton_hit = res_missing.is_empty() && assets::restore_skeleton(self, &skel_key)?;
        report["resources"] = json!(start.elapsed().as_secs_f64());

        let compiler = compile::Compiler::plan(self)?;
        let mut deps = dependencies::Dependencies::open(&compiler, &res_keys, report)?;
        let t = Instant::now();
        compiler.execute(report, &mut deps, &res_missing)?;
        report["compile"] = json!(t.elapsed().as_secs_f64());

        // Copy binary framework inputs for any binary resource that was built during execute.
        for n in res_missing.keys() {
            if self
                .g
                .nodes
                .get(n.as_str())
                .is_some_and(|node| node.language == Language::Binary)
            {
                let dst = self.products.join(format!("{n}.framework"));
                if !dst.try_exists()? {
                    file::clone_tree(&self.resource(n).join("input"), &dst)?;
                }
            }
        }

        // Assemble .app skeleton if not restored from cache (after all res:* finished).
        let t = Instant::now();
        if !skeleton_hit {
            assets::assemble_and_stage(self, &skel_key)
                .map_err(|e| format!("assemble_and_stage: {e}"))?;
        }
        // Now that `b.app` exists, restore any cached extension executables.
        for (src, dest) in &deps.pending_ext_exes {
            if !dest.try_exists()? {
                fs::create_dir_all(dest.parent().unwrap())?;
                file::clone_tree(src, dest)?;
            }
        }
        report["assemble"] = json!(t.elapsed().as_secs_f64());
        report["skeleton_hit"] = json!(skeleton_hit);

        let t = Instant::now();
        if self.a.device {
            compiler
                .units
                .keys()
                .collect::<Vec<_>>()
                .into_par_iter()
                .try_for_each(|k| compiler.combine(k))?;
        }
        self.p
            .entries
            .par_iter()
            .filter(|e| !deps.all_hits.contains(&e.name))
            .try_for_each(|e| compiler.link(e, &deps))
            .map_err(|e| format!("link: {e}"))?;
        report["link"] = json!(t.elapsed().as_secs_f64());
        let start = Instant::now();
        deps.stage(self, report)
            .map_err(|e| format!("deps.stage: {e}"))?;
        report["cache_write"] = json!(start.elapsed().as_secs_f64());
        require!(
            tree::capture(self.a, self.p, self.pack, Some(&self.gen_cache))? == inputs
                && tree::mirror(self.a)? == self.pack.mirror
                && self.t.fingerprint()? == self.t.identity,
            "Build inputs changed"
        );
        if self.a.reuse {
            reuse::publish(self).map_err(|e| format!("reuse::publish: {e}"))?;
            self.gen_cache.save(&self.t.state);
            self.verified_slots.save(&self.t.state);
        }
        report["product"] = json!(
            self.publish(&key, skeleton_hit.then_some(skel_key.as_str()))
                .map_err(|e| format!("app.publish: {e}"))?
        );
        report["key"] = json!(key);
        report["destination"] = json!(if self.a.device { "device" } else { "simulator" });
        report["configuration"] = json!(self.a.conf());
        report["cold"] = json!(self.a.cold);
        report["cache"] = json!("miss");
        Ok(())
    }
    pub fn publish(&self, key: &str, skel_key: Option<&str>) -> Result<PathBuf> {
        let (_, dest, marker) = self.product_dest()?;
        fs::create_dir_all(dest.parent().unwrap())?;
        let mut dest_gen = None;
        let prior = if dest.try_exists()? {
            require!(
                marker.is_file() && !marker.is_symlink(),
                "Unmanaged product: {}",
                dest.display()
            );
            let record: Value = read(&marker)?;
            let fast_match = self.a.reuse
                && !self.a.cold
                && !self.a.repair
                && tree::gen_output(&dest).is_some_and(|g| {
                    let ok = record["dest_gen"] == g.as_str();
                    dest_gen = Some(g);
                    ok
                });
            if fast_match {
                Some(
                    json!({"digest":record["digest"],"key":record.field("key")?,"dest_gen":record["dest_gen"]}),
                )
            } else {
                let observed = tree::outputs(&dest)?;
                let old = if record["digest"] == observed {
                    record
                } else {
                    record["previous"].clone()
                };
                require!(
                    old["digest"] == observed,
                    "Published product was changed externally"
                );
                Some(json!({"digest":observed,"key":old.field("key")?}))
            }
        } else {
            None
        };
        let app_gen = tree::gen_output(&self.app);
        let app_digest = if let Some(sk) = skel_key
            && self.a.reuse
            && !self.a.cold
            && !self.a.repair
        {
            let exes: Vec<_> = self
                .p
                .entries
                .iter()
                .map(|e| {
                    let p = self.app.join(&e.path).join(&e.name);
                    Ok((&e.name, digest(&file::contents(&p)?)))
                })
                .collect::<Result<_>>()?;
            let dylib = self.app.join("Frameworks/RapidDeps.dylib");
            let dylib_hash = if dylib.is_file() {
                Some(digest(&file::contents(&dylib)?))
            } else {
                None
            };
            hash(("skel-v1", sk, exes, dylib_hash))?
        } else {
            self.gen_cache.outputs(&self.app, false)?
        };
        let _ = dest_gen;
        let mut current = json!({"digest":app_digest,"key":key});
        if let Some(g) = app_gen {
            current["dest_gen"] = json!(g);
        }
        let mut next = current.clone();
        if let Some(old) = prior.as_ref() {
            next["previous"] = old.clone()
        }
        save(&marker, &next)?;
        if prior.is_some() {
            let src = CString::new(self.app.as_os_str().as_bytes())?;
            let dst = CString::new(dest.as_os_str().as_bytes())?;
            // Both directories remain recoverable until the final marker is durable.
            if unsafe { libc::renamex_np(src.as_ptr(), dst.as_ptr(), libc::RENAME_SWAP) } != 0 {
                return Err(io::Error::last_os_error().into());
            }
            save(&marker, &current)?;
        } else {
            fs::rename(&self.app, &dest)?
        }
        Ok(dest)
    }
}
fn identity(work: &Path) -> Result<Value> {
    let m = work.symlink_metadata()?;
    require!(m.is_dir(), "Workspace is not an ordinary directory");
    Ok(json!([
        m.dev(),
        m.ino(),
        m.created()?
            .duration_since(std::time::UNIX_EPOCH)?
            .as_nanos() as u64
    ]))
}
fn discard(work: &Path, owner: &Path) -> Result<()> {
    if work.try_exists()? || work.is_symlink() {
        require!(
            owner.is_file() && !owner.is_symlink() && read::<Value>(owner)? == identity(work)?,
            "Refusing to remove an unmanaged workspace"
        );
        fs::remove_dir_all(work)?;
    }
    if owner.try_exists()? {
        fs::remove_file(owner)?
    }
    Ok(())
}
pub fn build(
    a: &Args,
    t: &Tools,
    p: &Project,
    pack: &Packages,
    g: &Graph,
    report: &mut Value,
) -> Result<()> {
    let work = t.state.join("txn-active");
    let owner = t.state.join("workspace.json");
    discard(&work, &owner)?;
    let next = file::unique(&t.state, "prepare");
    fs::create_dir(&next)?;
    save(&owner, identity(&next)?)?;
    fs::rename(&next, &work)?;
    let fast_local = a.reuse && !a.cold && !a.repair;
    let pcm = if fast_local {
        t.state.join("pcm-live")
    } else {
        work.join("pcm")
    };
    let b = Build {
        a,
        t,
        p,
        pack,
        g,
        app: work.join(format!("{}.app", p.product)),
        out: work.join("out"),
        imports: work.join("imports"),
        products: work.join("products"),
        pcm,
        sdk_map: work.join("sdk.json"),
        gen_cache: tree::GenCache::load(&t.state, fast_local),
        verified_slots: reuse::VerifiedSlots::load(&t.state, fast_local),
        work,
    };
    let result = b.execute(report);
    if result.is_ok() {
        discard(&b.work, &owner)?
    }
    result
}
