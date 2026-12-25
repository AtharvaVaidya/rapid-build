//! Cache only complete compiler units. A unit inherits the keys of its entire
//! import closure, so a dependency edit also rebuilds its consumers.
use super::*;
use compile::Compiler;
use graph::Language;
use rayon::prelude::*;
use reuse::Slot;

struct Unit {
    slot: Slot,
    files: Vec<PathBuf>,
}

#[derive(Default)]
pub struct Dependencies {
    pub hits: Set,
    missing: Vec<Unit>,
    imports: Option<Slot>,
    before: Inventory,
}

// Only used to count compiler writes and decide whether to refresh a working
// copy. Cache hits always validate the content digest in the stored receipt.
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
    hash((name, &inputs[name], edges))
}

fn fingerprint(c: &Compiler, name: &str) -> Result<String> {
    let b = c.b;
    let node = b.g.nodes.get(name);
    let Some(u) = c.units.get(name) else {
        let n = node.ok_or("No compiler unit")?;
        require!(n.language == Language::Binary, "No binary input");
        return hash((name, n, tree::outputs(&n.framework(b.a)?)?));
    };
    let local = match node {
        Some(n) if !b.pack.pins.contains_key(&n.owner) => Some(tree::sources(&n.path)?),
        _ => None,
    };
    let sources = u
        .files
        .iter()
        .filter(|p| !b.a.mirror.as_ref().is_some_and(|root| p.starts_with(root)))
        .map(|p| Ok((p, digest(&file::contents(p)?))))
        .collect::<Result<Vec<_>>>()?;
    hash((
        name,
        local,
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
    pub fn open(c: &Compiler, report: &mut Value) -> Result<Self> {
        let b = c.b;
        if !b.a.reuse {
            return Ok(Self::default());
        }
        let start = Instant::now();
        // Cached module files contain absolute paths. A moved workspace must
        // recompile even when byte-for-byte source fingerprints agree.
        let context = hash((
            &b.t.identity,
            &b.work,
            &b.a.root,
            &b.a.mirror,
            (&b.pack.pins, &b.pack.docs, &b.pack.mirror),
            (&b.p.config, &b.p.task, &b.p.entries),
            (&b.g.nodes, &b.g.entries, &b.g.closure),
            tree::outputs(&b.sdk_map)?,
        ))?;
        let names = b.names();
        let inputs: Map<String> = names
            .par_iter()
            .map(|k| Ok((k.to_string(), fingerprint(c, k)?)))
            .collect::<Result<_>>()?;
        let keys: Map<String> = names
            .iter()
            .map(|&k| Ok((k.to_string(), closure_key(k, &inputs, &b.g.closure[k])?)))
            .collect::<Result<_>>()?;
        let mut deps = Self::default();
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
            let slot = Slot::new(format!("unit.{name}"), (&context, &keys[name]))?;
            units.push((name, Unit { slot, files }));
        }
        let imports = Slot::new("imports".into(), (&context, bridges))?;
        let imported = imports.restore(b, std::slice::from_ref(&b.pcm))?;
        if !imported {
            fs::create_dir(&b.pcm)?;
        }
        deps.before = inventory(&b.pcm)?;
        deps.imports = Some(imports);
        let restored = units
            .into_par_iter()
            .map(|(name, unit)| {
                let found = unit.slot.restore(b, &unit.files)?;
                Ok((name, found, unit))
            })
            .collect::<Result<Vec<_>>>()?;
        for (name, found, unit) in restored {
            if found {
                deps.hits.insert(name.clone());
            } else {
                deps.missing.push(unit);
            }
        }
        report["dependencies_cache"] = json!({
            "imports":imported,"restored_imports":deps.before.len(),"reused":deps.hits,
            "seconds":start.elapsed().as_secs_f64()
        });
        Ok(deps)
    }
    pub fn stage(&self, b: &assembly::Build, report: &mut Value) -> Result<()> {
        if let Some(slot) = &self.imports {
            let after = inventory(&b.pcm)?;
            let changed = after
                .iter()
                .filter(|(p, x)| self.before.get(*p) != Some(*x))
                .count();
            report["dependencies_cache"]["generated_imports"] = json!(changed);
            if after != self.before || self.before.is_empty() {
                slot.stage(b, std::slice::from_ref(&b.pcm))?;
            }
        }
        self.missing
            .par_iter()
            .try_for_each(|u| u.slot.stage(b, &u.files))
    }
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn invalidation_is_exact_for_all_five_unit_dags() -> Result<()> {
        // Enumerate every graph in topological order and every edit set.
        // Propagate dirty bits independently of the cache's transitive keys.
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
}
