//! Multi-version content-addressed slot store with fast local APFS generation
//! verification and zero-clone read-only resolution for verified local hits.
//! Untrusted `--prebuilt` directories and `--repair` runs always perform full
//! SHA-256 verification.
use super::*;
use assembly::Build;
use rayon::prelude::*;
use std::sync::Mutex;

const STORE: &str = "reuse-v1";
const MAX_VERSIONS: usize = 4;

#[derive(Default)]
pub struct VerifiedSlots {
    entries: Mutex<Map<(String, String)>>,
    dirty: std::sync::atomic::AtomicBool,
}
impl VerifiedSlots {
    pub fn load(state: &Path, enabled: bool) -> Self {
        if !enabled {
            return Self::default();
        }
        let path = state.join("verified-slots.json");
        let entries = path
            .try_exists()
            .ok()
            .filter(|&x| x)
            .and_then(|_| read::<Map<(String, String)>>(&path).ok())
            .unwrap_or_default();
        Self {
            entries: Mutex::new(entries),
            dirty: std::sync::atomic::AtomicBool::new(false),
        }
    }
    pub fn save(&self, state: &Path) {
        if !self.dirty.load(std::sync::atomic::Ordering::Relaxed) {
            return;
        }
        if let Ok(map) = self.entries.lock() {
            let _ = save(&state.join("verified-slots.json"), &*map);
        }
    }
    fn matches(&self, rel: &str, key: &str, stamp: &str) -> bool {
        self.entries
            .lock()
            .unwrap()
            .get(rel)
            .is_some_and(|(k, g)| k == key && g == stamp)
    }
    fn record(&self, rel: String, key: String, stamp: String) {
        self.entries.lock().unwrap().insert(rel, (key, stamp));
        self.dirty.store(true, std::sync::atomic::Ordering::Relaxed);
    }
}

pub struct Slot {
    pub name: String,
    pub key: String,
}

impl Slot {
    pub fn new(name: String, inputs: impl Serialize) -> Result<Self> {
        label(&name)?;
        let key = hash((STORE, &name, inputs))?;
        Ok(Self { name, key })
    }
    fn short_key(&self) -> &str {
        &self.key[..16]
    }
    fn rel_id(&self) -> String {
        format!("{}/{}", self.name, self.short_key())
    }
    /// Return the local verified `data/` directory path without cloning files.
    /// Only checks local `b.t.state` (never untrusted `--prebuilt`).
    pub fn resolve_local_data(&self, b: &Build, count: usize) -> Result<Option<PathBuf>> {
        let store = b.t.state.join(STORE);
        let slot_dir = store.join(&self.name);
        let entry = slot_dir.join(self.short_key());
        if !entry.try_exists()? {
            return Ok(None);
        }
        file::private(&store)?;
        file::private(&slot_dir)?;
        file::private(&entry)?;
        let meta: Value = read(&entry.join("record.json"))?;
        if meta.field("key")? != self.key {
            return Ok(None);
        }
        let source = entry.join("data");
        file::private(&source)?;
        let fast_ok = b.a.reuse
            && !b.a.cold
            && !b.a.repair
            && tree::gen_output(&source)
                .is_some_and(|g| b.verified_slots.matches(&self.rel_id(), &self.key, &g));
        if !fast_ok {
            check(&source, &meta, &self.key, count)?;
            if let Some(g) = tree::gen_output(&source) {
                b.verified_slots.record(self.rel_id(), self.key.clone(), g);
            }
        }
        Ok(Some(source))
    }
    pub fn restore_into(&self, b: &Build, dest: &Path) -> Result<bool> {
        let local_state = b.t.state.clone();
        for state in std::iter::once(local_state.clone()).chain(b.a.source()) {
            let is_local = state == local_state;
            let store = state.join(STORE);
            let slot_dir = store.join(&self.name);
            let entry = slot_dir.join(self.short_key());
            if !entry.try_exists()? {
                continue;
            }
            file::private(&store)?;
            file::private(&slot_dir)?;
            file::private(&entry)?;
            let meta: Value = read(&entry.join("record.json"))?;
            if meta.field("key")? != self.key {
                continue;
            }
            let source = entry.join("data");
            file::private(&source)?;
            let prepared = file::unique(
                &b.work.join("restore"),
                &format!("{}-{}", self.name, self.short_key()),
            );
            fs::create_dir_all(prepared.parent().unwrap())?;
            let fast_ok = is_local
                && b.a.reuse
                && !b.a.cold
                && !b.a.repair
                && tree::gen_output(&source)
                    .is_some_and(|g| b.verified_slots.matches(&self.rel_id(), &self.key, &g));
            file::clone_tree(&source, &prepared)?;
            if !fast_ok {
                check(&prepared, &meta, &self.key, 1)?;
                if is_local && let Some(g) = tree::gen_output(&source) {
                    b.verified_slots.record(self.rel_id(), self.key.clone(), g);
                }
            }
            require!(
                !dest.try_exists()? && !dest.is_symlink(),
                "Occupied restore path"
            );
            fs::rename(prepared.join("0"), dest)?;
            fs::remove_dir(prepared)?;
            return Ok(true);
        }
        Ok(false)
    }
    pub fn restore(&self, b: &Build, files: &[PathBuf]) -> Result<bool> {
        let local_state = b.t.state.clone();
        for state in std::iter::once(local_state.clone()).chain(b.a.source()) {
            let is_local = state == local_state;
            let store = state.join(STORE);
            let slot_dir = store.join(&self.name);
            let entry = slot_dir.join(self.short_key());
            if !entry.try_exists()? {
                continue;
            }
            file::private(&store)?;
            file::private(&slot_dir)?;
            file::private(&entry)?;
            let meta: Value = read(&entry.join("record.json"))?;
            if meta.field("key")? != self.key {
                continue;
            }
            let source = entry.join("data");
            file::private(&source)?;
            let prepared = file::unique(
                &b.work.join("restore"),
                &format!("{}-{}", self.name, self.short_key()),
            );
            fs::create_dir_all(prepared.parent().unwrap())?;
            let fast_ok = is_local
                && b.a.reuse
                && !b.a.cold
                && !b.a.repair
                && tree::gen_output(&source)
                    .is_some_and(|g| b.verified_slots.matches(&self.rel_id(), &self.key, &g));
            file::clone_tree(&source, &prepared)?;
            if !fast_ok {
                check(&prepared, &meta, &self.key, files.len())?;
                if is_local && let Some(g) = tree::gen_output(&source) {
                    b.verified_slots.record(self.rel_id(), self.key.clone(), g);
                }
            }
            for (i, dest) in files.iter().enumerate() {
                require!(
                    dest.starts_with(&b.work) && !dest.try_exists()? && !dest.is_symlink(),
                    "Occupied restore path"
                );
                let stage = prepared.join(i.to_string());
                fs::rename(stage, dest)?;
            }
            fs::remove_dir(prepared)?;
            return Ok(true);
        }
        Ok(false)
    }
    pub fn stage(&self, b: &Build, files: &[PathBuf]) -> Result<()> {
        let entry = b
            .work
            .join("pending")
            .join(&self.name)
            .join(self.short_key());
        let data = entry.join("data");
        fs::create_dir_all(&data)?;
        for (i, p) in files.iter().enumerate() {
            require!(
                (p.starts_with(&b.work) || p == &b.pcm) && !p.is_symlink(),
                "Invalid dependency output"
            );
            file::clone_tree(p, &data.join(i.to_string()))?;
        }
        let seal = hash((&self.key, files.len(), tree::outputs(&data)?))?;
        save(
            &entry.join("record.json"),
            json!({"key":self.key,"seal":seal}),
        )?;
        if let Some(g) = tree::gen_output(&data) {
            b.verified_slots.record(self.rel_id(), self.key.clone(), g);
        }
        Ok(())
    }
    /// Publish a single staged file/dir immediately (used for prelink/dylib cache).
    pub fn stage_external(&self, b: &Build, file: &Path) -> Result<PathBuf> {
        let root = b.t.state.join(STORE).join(&self.name);
        fs::create_dir_all(&root)?;
        file::private(&root)?;
        let dest = root.join(self.short_key());
        if dest.try_exists()? {
            return Ok(dest.join("data/0"));
        }
        let tmp = file::unique(&root, "tmp");
        let data = tmp.join("data");
        fs::create_dir_all(&data)?;
        file::clone_tree(file, &data.join("0"))?;
        let seal = hash((&self.key, 1usize, tree::outputs(&data)?))?;
        save(
            &tmp.join("record.json"),
            json!({"key":self.key,"seal":seal}),
        )?;
        if let Some(g) = tree::gen_output(&data) {
            b.verified_slots.record(self.rel_id(), self.key.clone(), g);
        }
        fs::rename(&tmp, &dest)?;
        Ok(dest.join("data/0"))
    }
}

fn check(data: &Path, meta: &Value, key: &str, count: usize) -> Result<()> {
    require!(
        meta.field("seal")? == hash((key, count, tree::outputs(data)?))?,
        "Damaged dependency entry. Rebuild with --repair or regenerate the prebuilt directory"
    );
    Ok(())
}

// The build lock excludes readers for this state. Each installed version contains
// its own receipt. Older versions beyond MAX_VERSIONS are pruned atomically.
pub fn publish(b: &Build) -> Result<()> {
    let pending = b.work.join("pending");
    if !pending.try_exists()? {
        return Ok(());
    }
    let root = b.t.state.join(STORE);
    fs::create_dir_all(&root)?;
    file::private(&root)?;
    let old = b.work.join("retired");
    fs::create_dir_all(&old)?;
    let slot_dirs = listing(&pending)?;
    slot_dirs
        .par_iter()
        .try_for_each(|pending_slot| -> Result<()> {
            let slot_name = child(pending_slot)?;
            let dest_slot = root.join(slot_name);
            fs::create_dir_all(&dest_slot)?;
            file::private(&dest_slot)?;
            for entry in listing(pending_slot)? {
                let ver = child(&entry)?;
                let dest = dest_slot.join(ver);
                if dest.try_exists()? {
                    file::private(&dest)?;
                    let retired_dir = old.join(slot_name);
                    fs::create_dir_all(&retired_dir)?;
                    fs::rename(&dest, retired_dir.join(ver))?;
                }
                fs::rename(&entry, &dest)?;
            }
            let mut versions: Vec<_> = listing(&dest_slot)?
                .into_iter()
                .filter_map(|p| {
                    let mtime = p.symlink_metadata().ok()?.modified().ok()?;
                    Some((mtime, p))
                })
                .collect();
            if versions.len() > MAX_VERSIONS {
                versions.sort_by_key(|(t, _)| std::cmp::Reverse(*t));
                let retired_dir = old.join(slot_name);
                fs::create_dir_all(&retired_dir)?;
                for (_, victim) in versions.into_iter().skip(MAX_VERSIONS) {
                    let vname = child(&victim)?;
                    let target = retired_dir.join(format!("prune-{vname}"));
                    let _ = fs::rename(&victim, &target);
                }
            }
            Ok(())
        })
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn cached_bytes_count_and_key_are_checked() -> Result<()> {
        let root = file::unique(&env::temp_dir(), "test-entry");
        fs::create_dir(&root)?;
        let result = (|| -> Result<()> {
            let object = root.join("0");
            write(&object, b"aaa")?;
            let seal = hash(("seed", 1, tree::outputs(&root)?))?;
            let record = json!({"seal":seal});
            check(&root, &record, "seed", 1)?;
            assert!(check(&root, &record, "seed", 2).is_err());
            assert!(check(&root, &record, "other", 1).is_err());
            write(&object, b"bbb")?;
            assert!(check(&root, &record, "seed", 1).is_err());
            fs::remove_file(&object)?;
            assert!(check(&root, &record, "seed", 1).is_err());
            Ok(())
        })();
        fs::remove_dir_all(&root)?;
        result
    }
}
