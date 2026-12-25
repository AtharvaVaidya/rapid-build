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
    fn stage(&self, k: &str) -> Result<bool> {
        let path = self.resource(k);
        let reused = assets::prepare(self, k, &path)?;
        if self
            .g
            .nodes
            .get(k)
            .is_some_and(|n| n.language == Language::Binary)
        {
            file::clone_tree(
                &path.join("input"),
                &self.products.join(format!("{k}.framework")),
            )?;
        }
        Ok(reused)
    }
    fn execute(&self, report: &mut Value) -> Result<()> {
        let start = Instant::now();
        let inputs = tree::capture(self.a, self.p, self.pack)?;
        if !self.a.reuse {
            fs::create_dir(&self.pcm)?;
        }
        for dir in [&self.out, &self.imports, &self.products] {
            fs::create_dir(dir)?
        }
        save(&self.sdk_map, self.t.sdk_modules()?)?;
        let restored = self
            .names()
            .into_par_iter()
            .map(|n| Ok(self.stage(n)?.then_some(n)))
            .collect::<Result<Vec<_>>>()?;
        report["resources_reused"] = json!(restored.into_iter().flatten().collect::<Vec<_>>());
        assets::assemble(self)?;
        report["resources"] = json!(start.elapsed().as_secs_f64());
        let compiler = compile::Compiler::plan(self)?;
        let deps = dependencies::Dependencies::open(&compiler, report)?;
        let t = Instant::now();
        compiler.execute(report, &deps.hits)?;
        report["compile"] = json!(t.elapsed().as_secs_f64());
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
            .filter(|e| !deps.hits.contains(&e.name))
            .try_for_each(|e| compiler.link(e))?;
        report["link"] = json!(t.elapsed().as_secs_f64());
        let start = Instant::now();
        deps.stage(self, report)?;
        report["cache_write"] = json!(start.elapsed().as_secs_f64());
        require!(
            tree::capture(self.a, self.p, self.pack)? == inputs
                && tree::mirror(self.a)? == self.pack.mirror
                && self.t.fingerprint()? == self.t.identity,
            "Build inputs changed"
        );
        if self.a.reuse {
            reuse::publish(self)?;
        }
        let key = hash((&self.t.identity, &inputs, &self.pack.mirror, &self.p.task))?;
        report["product"] = json!(self.publish(&key)?);
        report["key"] = json!(key);
        report["destination"] = json!(if self.a.device { "device" } else { "simulator" });
        report["configuration"] = json!(self.a.conf());
        report["cold"] = json!(self.a.cold);
        report["cache"] = json!("miss");
        Ok(())
    }
    pub fn publish(&self, key: &str) -> Result<PathBuf> {
        let folder = format!("{}-{}", self.a.conf(), self.a.sdk());
        let dest = inside(
            &self.a.data,
            Path::new("Build/Products")
                .join(&folder)
                .join(child(&self.app)?),
        )?;
        fs::create_dir_all(dest.parent().unwrap())?;
        let marker = self
            .a
            .data
            .join("Rapid.noindex")
            .join(format!("{folder}-{}.json", child(&self.app)?));
        let prior = if dest.try_exists()? {
            require!(
                marker.is_file() && !marker.is_symlink(),
                "Unmanaged product: {}",
                dest.display()
            );
            let record: Value = read(&marker)?;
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
        } else {
            None
        };
        let current = json!({"digest":tree::outputs(&self.app)?,"key":key});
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
        pcm: work.join("pcm"),
        sdk_map: work.join("sdk.json"),
        work,
    };
    let result = b.execute(report);
    if result.is_ok() {
        discard(&b.work, &owner)?
    }
    result
}
