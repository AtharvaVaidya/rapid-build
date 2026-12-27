//! Cache complete compiler units with scoped dependency keys, headerSearchPath
//! tracking, persistent PCM directory reuse, and zero-clone read-only object
//! resolution for verified local hits.
use super::*;
use compile::Compiler;
use graph::Language;
use rayon::prelude::*;
use reuse::Slot;
use std::sync::Mutex;

struct Unit {
    slot: Slot,
    files: Vec<PathBuf>,
}

#[derive(Default)]
pub struct Dependencies {
    pub hits: Set,
    pub all_hits: Set,
    pub resolved_outputs: Map<Vec<PathBuf>>,
    pub pending_ext_exes: Vec<(PathBuf, PathBuf)>,
    pub context: String,
    pub inputs: Map<String>,
    pub unit_files: Map<Vec<PathBuf>>,
    pub interfaces: Mutex<Map<String>>,
    pub abi_sound: Mutex<Set>,
    missing: Mutex<Vec<Unit>>,
    imports: Option<Slot>,
    pcm_live: bool,
    pcm_live_hit: bool,
    before: Inventory,
}

type Inventory = std::collections::BTreeMap<PathBuf, (u64, u64, i64, i64)>;
fn inventory(path: &Path) -> Result<Inventory> {
    use std::os::unix::fs::MetadataExt;
    fn walk(p: &Path, out: &mut Inventory) -> Result<()> {
        for file in listing(p)? {
            let m = file.symlink_metadata()?;
            if m.is_dir() {
                walk(&file, out)?;
            } else if m.is_file()
                && matches!(
                    file.extension().and_then(|v| v.to_str()),
                    Some("pcm" | "swiftmodule")
                )
            {
                out.insert(file, (m.ino(), m.len(), m.mtime(), m.mtime_nsec()));
            }
        }
        Ok(())
    }
    let mut out = Inventory::new();
    walk(path, &mut out)?;
    Ok(out)
}

fn closure_key(name: &str, inputs: &Map<String>, closure: &[String]) -> Result<String> {
    let edges = closure
        .iter()
        .map(|k| {
            inputs
                .get(k)
                .ok_or_else(|| format!("Missing dependency {k}"))
        })
        .collect::<std::result::Result<Vec<_>, _>>()?;
    hash((name, &inputs[name], closure, edges))
}

pub fn interface_digest(interface: Option<&Path>, header: Option<&Path>) -> Result<String> {
    let iface_hash = interface
        .map(|p| Ok::<_, Error>(digest(&file::contents(p)?)))
        .transpose()?;
    let hdr_hash = header
        .map(|p| Ok::<_, Error>(digest(&file::contents(p)?)))
        .transpose()?;
    hash((iface_hash, hdr_hash))
}

fn fingerprint(c: &Compiler, name: &str, res_keys: &Map<String>) -> Result<String> {
    let b = c.b;
    let use_cache = b.a.reuse && !b.a.cold && !b.a.repair;
    let node = b.g.nodes.get(name);
    let Some(u) = c.units.get(name) else {
        let n = node.ok_or("No compiler unit")?;
        require!(n.language == Language::Binary, "No binary input");
        return hash((name, n, b.gen_cache.outputs(&n.framework(b.a)?, use_cache)?));
    };
    let (local, node_meta, extra_headers, clang_meta) = match node {
        Some(n) => {
            let local = if !b.pack.pins.contains_key(&n.owner) {
                Some(b.gen_cache.sources(&n.path, use_cache)?)
            } else {
                None
            };
            let mut hsp = Vec::new();
            for (k, v) in n.flags("c") {
                if k == "headerSearchPath" {
                    let dir = inside(&n.base, n.path.join(v.string()?))?;
                    let d = if dir.is_dir() {
                        b.gen_cache.sources(&dir, use_cache)?
                    } else {
                        String::new()
                    };
                    hsp.push((dir, d));
                }
            }
            let c_meta = if n.language == Language::Clang {
                let manifest = &b.pack.docs[&n.owner];
                let map_hash = c
                    .maps
                    .get(name)
                    .map(|p| Ok::<_, Error>(digest(&file::contents(p)?)))
                    .transpose()?;
                Some((
                    manifest["cxxLanguageStandard"].as_str(),
                    manifest["cLanguageStandard"].as_str(),
                    map_hash,
                ))
            } else {
                None
            };
            let meta = json!({
                "module": n.module,
                "owner": n.owner,
                "bundle": n.bundle,
                "deps": n.deps,
                "resources": n.resources,
                "headers": n.headers,
                "language": n.language,
                "traits": n.traits,
                "settings": n.settings,
                "minimum": n.minimum,
                "dialect": n.dialect,
                "excludes": n.excludes,
            });
            (local, Some(meta), hsp, c_meta)
        }
        None => {
            let e = b.entry(name)?;
            let fw = if !e.extension {
                Some(&b.p.description()["frameworks"])
            } else {
                None
            };
            let meta = json!({
                "settings": e.settings,
                "products": e.products,
                "path": e.path,
                "extension": e.extension,
                "frameworks": fw,
            });
            (None, Some(meta), Vec::new(), None)
        }
    };
    let generated_sym = b.generated(name).join("GeneratedAssetSymbols.swift");
    let sources = u
        .files
        .iter()
        .filter(|p| !b.a.mirror.as_ref().is_some_and(|root| p.starts_with(root)))
        .map(|p| {
            // When resources overlap with compile, GeneratedAssetSymbols.swift may
            // not exist yet on a cache miss; hash the catalog resource key instead.
            if p == &generated_sym
                && let Some(rk) = res_keys.get(name)
            {
                return Ok((p, format!("res:{rk}")));
            }
            Ok((p, digest(&file::contents(p)?)))
        })
        .collect::<Result<Vec<_>>>()?;
    hash((
        name,
        local,
        node_meta,
        extra_headers,
        clang_meta,
        sources,
        &u.cmd,
        &u.files,
        &u.sources,
        &u.outputs,
        &u.interface,
        &u.groups,
        u.parts,
        u.primary,
        &u.header,
    ))
}

impl Dependencies {
    pub fn empty_imports(&self) -> bool {
        !self.pcm_live_hit && self.before.is_empty()
    }

    pub fn open(c: &Compiler, res_keys: &Map<String>, report: &mut Value) -> Result<Self> {
        let b = c.b;
        if !b.a.reuse {
            return Ok(Self::default());
        }
        let start = Instant::now();
        let context = hash((
            &b.t.identity,
            &b.work,
            &b.pcm,
            &b.a.root,
            &b.a.mirror,
            (&b.pack.pins, &b.pack.mirror),
            &b.p.config["simulatorLayout"],
            &b.p.config["canonicalSources"],
            &b.p.config["sourceEnvironment"],
            &b.p.config["unifySimDebugTarget"],
            &b.p.config["wmoThreads"],
            tree::outputs(&b.sdk_map)?,
        ))?;
        let names = b.names();
        let inputs: Map<String> = names
            .par_iter()
            .map(|k| Ok((k.to_string(), fingerprint(c, k, res_keys)?)))
            .collect::<Result<_>>()?;
        let keys: Map<String> = names
            .iter()
            .map(|&k| Ok((k.to_string(), closure_key(k, &inputs, &b.g.closure[k])?)))
            .collect::<Result<_>>()?;
        let pcm_live = !b.a.cold && !b.a.repair && b.pcm != b.work.join("pcm");
        let mut deps = Self {
            context: context.clone(),
            inputs: inputs.clone(),
            pcm_live,
            ..Self::default()
        };
        let mut bridges: Map<_> =
            b.g.nodes
                .iter()
                .filter(|(_, n)| n.language == Language::Binary)
                .map(|(k, _)| (k.clone(), &keys[k]))
                .collect();
        let mut units = Vec::new();
        for (name, u) in &c.units {
            let mut files = u.outputs.clone();
            files.extend(u.interface.iter().cloned());
            files.extend(u.header.iter().cloned());
            if u.header.is_some() || u.lang == Language::Clang {
                bridges.insert(name.clone(), &keys[name]);
            }
            if !b.g.nodes.contains_key(name) {
                let e = b.entry(name)?;
                // Always build and link the launch target.
                if !e.extension {
                    continue;
                }
                files.push(b.app.join(&e.path).join(&e.name));
            }
            deps.unit_files.insert(name.clone(), files.clone());
            let slot = Slot::new(format!("unit.{name}"), (&context, &keys[name]))?;
            units.push((name, u, Unit { slot, files }));
        }
        let imports = Slot::new(format!("imports.{}", b.p.task), (&context, bridges))?;
        let mut imported = false;
        let mut pcm_live_hit = false;
        if pcm_live {
            let meta_path = b.t.state.join("pcm-live.json");
            if b.pcm.try_exists()?
                && meta_path.is_file()
                && let Ok(rec) = read::<Value>(&meta_path)
                && rec["key"] == imports.key.as_str()
                && tree::gen_output(&b.pcm).is_some_and(|g| rec["gen"] == g.as_str())
            {
                imported = true;
                pcm_live_hit = true;
            }
            if !pcm_live_hit {
                if b.pcm.try_exists()? {
                    let retired = file::unique(&b.work, "old-pcm-live");
                    fs::rename(&b.pcm, &retired)?;
                }
                if imports.restore_into(b, &b.pcm)? {
                    imported = true;
                } else {
                    fs::create_dir_all(&b.pcm)?;
                }
            }
        } else {
            imported = imports.restore(b, std::slice::from_ref(&b.pcm))?;
            if !imported {
                fs::create_dir(&b.pcm)?;
            }
        }
        deps.pcm_live_hit = pcm_live_hit;
        if !pcm_live_hit {
            deps.before = inventory(&b.pcm)?;
        }
        deps.imports = Some(imports);

        // Zero-clone read-only resolution for verified local hits!
        // Only clone tiny .swiftmodule / -Swift.h / extension binaries.
        let restored = units
            .into_par_iter()
            .map(|(name, u, unit)| {
                if let Some(data_dir) = unit.slot.resolve_local_data(b, unit.files.len())? {
                    let out_n = u.outputs.len();
                    let obj_paths: Vec<PathBuf> =
                        (0..out_n).map(|i| data_dir.join(i.to_string())).collect();
                    let mut idx = out_n;
                    if let Some(iface) = &u.interface {
                        file::clone_tree(&data_dir.join(idx.to_string()), iface)?;
                        idx += 1;
                    }
                    if let Some(hdr) = &u.header {
                        file::clone_tree(&data_dir.join(idx.to_string()), hdr)?;
                        idx += 1;
                    }
                    let mut ext_copy = None;
                    if !b.g.nodes.contains_key(name) {
                        let e = b.entry(name)?;
                        if e.extension {
                            let dest = b.app.join(&e.path).join(&e.name);
                            ext_copy = Some((data_dir.join(idx.to_string()), dest));
                        }
                    }
                    return Ok((name, true, Some(obj_paths), ext_copy, unit));
                }
                let mut restore_files = unit.files.clone();
                let mut ext_copy = None;
                if !b.g.nodes.contains_key(name) {
                    let e = b.entry(name)?;
                    if e.extension {
                        let dest = b.app.join(&e.path).join(&e.name);
                        let tmp_ext = b.work.join(format!("ext-exe-{name}"));
                        if let Some(last) = restore_files.last_mut() {
                            *last = tmp_ext.clone();
                        }
                        ext_copy = Some((tmp_ext, dest));
                    }
                }
                let found = unit.slot.restore(b, &restore_files)?;
                Ok((name, found, None, found.then_some(ext_copy).flatten(), unit))
            })
            .collect::<Result<Vec<_>>>()?;

        let mut missing_vec = Vec::new();
        for (name, found, direct_objs, ext_copy, unit) in restored {
            if found {
                deps.hits.insert(name.clone());
                deps.all_hits.insert(name.clone());
                if let Some(paths) = direct_objs {
                    deps.resolved_outputs.insert(name.clone(), paths);
                }
                if let Some(pair) = ext_copy {
                    deps.pending_ext_exes.push(pair);
                }
                let u = &c.units[name];
                if u.lang == Language::Swift {
                    let iface_d = interface_digest(u.interface.as_deref(), u.header.as_deref())?;
                    deps.interfaces
                        .lock()
                        .unwrap()
                        .insert(name.clone(), iface_d);
                    if u.combined_abi_sound {
                        deps.abi_sound.lock().unwrap().insert(name.clone());
                    }
                }
            } else {
                missing_vec.push(unit);
            }
        }
        *deps.missing.lock().unwrap() = missing_vec;
        report["dependencies_cache"] = json!({
            "imports": imported,
            "pcm_live_hit": pcm_live_hit,
            "restored_imports": if pcm_live_hit { json!("live") } else { json!(deps.before.len()) },
            "reused": deps.hits,
            "zero_clone_units": deps.resolved_outputs.len(),
            "seconds": start.elapsed().as_secs_f64()
        });
        Ok(deps)
    }

    pub fn stage(&self, b: &assembly::Build, report: &mut Value) -> Result<()> {
        if let Some(slot) = &self.imports {
            if self.pcm_live && self.pcm_live_hit {
                // Zero-clone fast path: skip scanning pcm-live when no unit wrote new imports.
                let after_gen = tree::gen_output(&b.pcm);
                let meta_path = b.t.state.join("pcm-live.json");
                let unchanged = read::<Value>(&meta_path)
                    .ok()
                    .and_then(|rec| {
                        let g = after_gen.as_deref()?;
                        Some(rec["key"] == slot.key.as_str() && rec["gen"] == g)
                    })
                    .unwrap_or(false);
                if unchanged {
                    report["dependencies_cache"]["generated_imports"] = json!(0);
                } else {
                    if let Some(g) = after_gen {
                        save(&meta_path, json!({"key": slot.key, "gen": g}))?;
                    }
                    slot.stage(b, std::slice::from_ref(&b.pcm))?;
                    report["dependencies_cache"]["generated_imports"] = json!("updated");
                }
            } else {
                let after = inventory(&b.pcm)?;
                let changed = after
                    .iter()
                    .filter(|(p, x)| self.before.get(*p) != Some(*x))
                    .count();
                report["dependencies_cache"]["generated_imports"] = json!(changed);
                if after != self.before || self.before.is_empty() {
                    slot.stage(b, std::slice::from_ref(&b.pcm))?;
                }
                if self.pcm_live
                    && let Some(g) = tree::gen_output(&b.pcm)
                {
                    save(
                        &b.t.state.join("pcm-live.json"),
                        json!({"key": slot.key, "gen": g}),
                    )?;
                }
            }
        }
        let missing = self.missing.lock().unwrap();
        missing
            .par_iter()
            .try_for_each(|u| u.slot.stage(b, &u.files))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalidation_is_exact_for_all_five_unit_dags() -> Result<()> {
        let names: Vec<_> = (0..5).map(|i| format!("unit{i}")).collect();
        let original: Map<_> = names
            .iter()
            .map(|k| (k.clone(), "old".to_string()))
            .collect();
        for graph in 0u16..1024 {
            let mut direct = [0u8; 5];
            let mut reach = [0u8; 5];
            let mut edge = 0;
            for i in 0..5 {
                for j in 0..i {
                    if graph & (1 << edge) != 0 {
                        direct[i] |= 1 << j;
                        reach[i] |= reach[j] | (1 << j);
                    }
                    edge += 1;
                }
            }
            let closure: Vec<Vec<String>> = reach
                .iter()
                .map(|mask| {
                    (0..5)
                        .filter(|j| mask & (1 << j) != 0)
                        .map(|j| names[j].clone())
                        .collect()
                })
                .collect();
            let baseline = (0..5)
                .map(|i| closure_key(&names[i], &original, &closure[i]))
                .collect::<Result<Vec<_>>>()?;
            for edits in 0u8..32 {
                let mut next = original.clone();
                let mut dirty = edits;
                for i in 0..5 {
                    if edits & (1 << i) != 0 {
                        next.insert(names[i].clone(), "new".to_string());
                    }
                    if direct[i] & dirty != 0 {
                        dirty |= 1 << i;
                    }
                }
                for i in 0..5 {
                    let key = closure_key(&names[i], &next, &closure[i])?;
                    assert_eq!(
                        key != baseline[i],
                        dirty & (1 << i) != 0,
                        "graph {graph}, edits {edits}, unit {i}"
                    );
                }
            }
        }
        Ok(())
    }

    #[test]
    fn missing_dependency_cannot_be_a_hit() {
        let inputs = Map::from([("view".into(), "x".into())]);
        assert!(closure_key("view", &inputs, &["unknown".into()]).is_err());
    }

    #[test]
    fn header_search_path_edit_invalidates_fingerprint() -> Result<()> {
        let root = file::unique(&env::temp_dir().canonicalize()?, "hsp-test");
        fs::create_dir_all(root.join("Shared"))?;
        fs::create_dir_all(root.join("Sources/CTarget"))?;
        let hdr = root.join("Shared/Extra.h");
        fs::write(&hdr, b"#define VAL 1\n")?;
        let result = (|| -> Result<()> {
            let h1 = tree::sources(&inside(
                &root,
                root.join("Sources/CTarget").join("../../Shared"),
            )?)?;
            fs::write(&hdr, b"#define VAL 2\n")?;
            let h2 = tree::sources(&inside(
                &root,
                root.join("Sources/CTarget").join("../../Shared"),
            )?)?;
            assert_ne!(h1, h2);
            Ok(())
        })();
        let _ = fs::remove_dir_all(&root);
        result
    }
}
