//! A build owns its working files. A verified entry is copied before the compiler
//! sees it. Each slot keeps one version, so changing a package cannot grow a
//! permanent collection of old object files.
use super::*;
use assembly::Build;
use rayon::prelude::*;

const STORE: &str = "reuse-v1";

pub struct Slot {
    name: String,
    key: String,
}

impl Slot {
    pub fn new(name: String, inputs: impl Serialize) -> Result<Self> {
        label(&name)?;
        let key = hash((STORE, &name, inputs))?;
        Ok(Self { name, key })
    }
    pub fn restore(&self, b: &Build, files: &[PathBuf]) -> Result<bool> {
        for state in std::iter::once(b.t.state.clone()).chain(b.a.source()) {
            let store = state.join(STORE);
            let entry = store.join(&self.name);
            if !entry.try_exists()? {
                continue;
            }
            file::private(&store)?;
            file::private(&entry)?;
            let meta: Value = read(&entry.join("record.json"))?;
            if meta.field("key")? != self.key {
                continue;
            }
            let source = entry.join("data");
            file::private(&source)?;
            let prepared = b.work.join("restore").join(&self.name);
            fs::create_dir_all(prepared.parent().unwrap())?;
            file::clone_tree(&source, &prepared)?;
            check(&prepared, &meta, &self.key, files.len())?;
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
        let entry = b.work.join("pending").join(&self.name);
        let data = entry.join("data");
        fs::create_dir_all(&data)?;
        for (i, p) in files.iter().enumerate() {
            require!(
                p.starts_with(&b.work) && !p.is_symlink(),
                "Invalid dependency output"
            );
            file::clone_tree(p, &data.join(i.to_string()))?;
        }
        let seal = hash((&self.key, files.len(), tree::outputs(&data)?))?;
        save(
            &entry.join("record.json"),
            json!({"key":self.key,"seal":seal}),
        )
    }
}

fn check(data: &Path, meta: &Value, key: &str, count: usize) -> Result<()> {
    require!(
        meta.field("seal")? == hash((key, count, tree::outputs(data)?))?,
        "Damaged dependency entry. Rebuild with --repair or regenerate the prebuilt directory"
    );
    Ok(())
}

// The build lock excludes readers for this state. Each installed entry contains
// its own receipt. An interruption between renames yields a miss on the next run.
pub fn publish(b: &Build) -> Result<()> {
    let pending = b.work.join("pending");
    if !pending.try_exists()? {
        return Ok(());
    }
    let root = b.t.state.join(STORE);
    fs::create_dir_all(&root)?;
    file::private(&root)?;
    let old = b.work.join("retired");
    fs::create_dir(&old)?;
    let entries = listing(&pending)?;
    entries.par_iter().try_for_each(|entry| -> Result<()> {
        let name = child(entry)?;
        let dest = root.join(name);
        if dest.try_exists()? {
            file::private(&dest)?;
            fs::rename(&dest, old.join(name))?;
        }
        fs::rename(entry, dest)?;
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
