//! Input and output digests. Filesystem generation numbers only validate an existing local receipt.
use super::*;
use rayon::prelude::*;
use std::{
    ffi::CString,
    os::unix::{ffi::OsStrExt, fs::MetadataExt},
};
unsafe extern "C" {
    fn package_generation(root: *const libc::c_char, digest: *mut u8) -> i32;
    fn source_generation(
        root: *const libc::c_char,
        digest: *mut u8,
        latest: *mut libc::timespec,
    ) -> i32;
    fn output_generation(root: *const libc::c_char, digest: *mut u8) -> i32;
}
fn generation(root: &Path) -> Option<String> {
    let c = CString::new(root.as_os_str().as_bytes()).ok()?;
    let mut output = [0u8; 32];
    // The reader returns zero on an unsupported filesystem or a partial result.
    (unsafe { package_generation(c.as_ptr(), output.as_mut_ptr()) } == 1)
        .then(|| file::hex(&output))
}
pub fn gen_source(root: &Path) -> Option<String> {
    let c = CString::new(root.as_os_str().as_bytes()).ok()?;
    let mut output = [0u8; 32];
    let mut latest = libc::timespec {
        tv_sec: 0,
        tv_nsec: 0,
    };
    (unsafe { source_generation(c.as_ptr(), output.as_mut_ptr(), &mut latest) } == 1)
        .then(|| file::hex(&output))
}
pub fn gen_output(root: &Path) -> Option<String> {
    let c = CString::new(root.as_os_str().as_bytes()).ok()?;
    let mut output = [0u8; 32];
    (unsafe { output_generation(c.as_ptr(), output.as_mut_ptr()) } == 1).then(|| file::hex(&output))
}

#[derive(Default)]
pub struct GenCache {
    entries: std::sync::Mutex<Map<(String, String)>>,
    dirty: std::sync::atomic::AtomicBool,
}
impl GenCache {
    pub fn load(state: &Path, enabled: bool) -> Self {
        if !enabled {
            return Self::default();
        }
        let path = state.join("gen-cache.json");
        let entries = path
            .try_exists()
            .ok()
            .filter(|&x| x)
            .and_then(|_| read::<Map<(String, String)>>(&path).ok())
            .unwrap_or_default();
        Self {
            entries: std::sync::Mutex::new(entries),
            dirty: std::sync::atomic::AtomicBool::new(false),
        }
    }
    pub fn save(&self, state: &Path) {
        if !self.dirty.load(std::sync::atomic::Ordering::Relaxed) {
            return;
        }
        if let Ok(map) = self.entries.lock() {
            let _ = save(&state.join("gen-cache.json"), &*map);
        }
    }
    pub fn sources(&self, path: &Path, use_cache: bool) -> Result<String> {
        if use_cache
            && path.is_dir()
            && let Some(stamp) = gen_source(path)
        {
            let key = text(path).to_owned();
            if let Some((old_gen, old_digest)) = self.entries.lock().unwrap().get(&key)
                && old_gen == &stamp
            {
                return Ok(old_digest.clone());
            }
            let d = sources(path)?;
            if gen_source(path).as_ref() == Some(&stamp) {
                self.entries.lock().unwrap().insert(key, (stamp, d.clone()));
                self.dirty.store(true, std::sync::atomic::Ordering::Relaxed);
            }
            return Ok(d);
        }
        sources(path)
    }
    pub fn outputs(&self, path: &Path, use_cache: bool) -> Result<String> {
        if use_cache
            && path.is_dir()
            && let Some(stamp) = gen_output(path)
        {
            let key = format!("out:{}", text(path));
            if let Some((old_gen, old_digest)) = self.entries.lock().unwrap().get(&key)
                && old_gen == &stamp
            {
                return Ok(old_digest.clone());
            }
            let d = outputs(path)?;
            if gen_output(path).as_ref() == Some(&stamp) {
                self.entries.lock().unwrap().insert(key, (stamp, d.clone()));
                self.dirty.store(true, std::sync::atomic::Ordering::Relaxed);
            }
            return Ok(d);
        }
        outputs(path)
    }
}
#[derive(Clone, Copy)]
enum Kind<'a> {
    Mirror(&'a Path),
    Output,
    Source,
}
fn visit(path: &Path, kind: Kind) -> Result<String> {
    let meta = path
        .symlink_metadata()
        .map_err(|e| format!("Inspect {}: {e}", path.display()))?;
    let mode = meta.mode();
    if meta.is_file() {
        return hash((mode, digest(&file::contents(path)?)));
    }
    if let Kind::Mirror(pkg) = kind
        && meta.is_symlink()
    {
        require!(
            path != pkg && path.canonicalize()?.starts_with(pkg),
            "External package link: {}",
            path.display()
        );
        return hash((mode, fs::read_link(path)?));
    }
    require!(
        meta.is_dir(),
        "Unexpected link or special file: {}",
        path.display()
    );
    let mut paths = listing(path)?;
    match kind {
        Kind::Mirror(pkg) if path == pkg.join(".git") => {
            paths.retain(|p| {
                matches!(
                    p.file_name().and_then(|s| s.to_str()),
                    Some("HEAD" | "refs" | "packed-refs")
                )
            });
        }
        Kind::Source => paths.retain(|p| !ignored(p)),
        _ => (),
    }
    let children = paths
        .par_iter()
        .map(|p| Ok((child(p)?, visit(p, kind)?)))
        .collect::<Result<Vec<_>>>()?;
    hash((mode, children))
}
pub fn ignored(path: &Path) -> bool {
    matches!(
        path.file_name().and_then(|s| s.to_str()),
        Some(".git" | ".build" | ".DS_Store" | "xcuserdata" | ".swiftpm")
    )
}
pub fn outputs(path: &Path) -> Result<String> {
    visit(path, Kind::Output)
}
pub fn sources(path: &Path) -> Result<String> {
    visit(path, Kind::Source)
}
fn mirror_hash(root: &Path) -> Result<String> {
    let mut roots = vec![];
    for part in ["checkouts", "artifacts"] {
        let dir = root.join(part);
        if !dir.try_exists()? && !dir.is_symlink() && part == "artifacts" {
            continue;
        }
        require!(dir.symlink_metadata()?.is_dir(), "Invalid mirror: {part}");
        roots.extend(listing(&dir)?);
    }
    let records = roots
        .par_iter()
        .map(|p| Ok((p.strip_prefix(root)?, visit(p, Kind::Mirror(p))?)))
        .collect::<Result<Vec<_>>>()?;
    hash(records)
}
pub fn mirror(args: &Args) -> Result<String> {
    let Some(root) = &args.mirror else {
        return Ok(String::new());
    };
    let before = generation(root);
    if let Some(ref version) = before {
        for state in std::iter::once(args.state.clone()).chain(args.source()) {
            let path = state.join("verified-mirror.json");
            if !path.try_exists()? {
                continue;
            }
            let record: Value = read(&path)?;
            if record["version"] == version.as_str() && record["root"] == text(root) {
                let id = record.field("digest")?;
                require!(
                    record["seal"] == hash(("mirror-v1", root, version, id))?,
                    "Damaged package receipt"
                );
                return Ok(id.to_owned());
            }
        }
    }
    let id = mirror_hash(root)?;
    if let Some(version) = before {
        require!(
            generation(root).as_ref() == Some(&version),
            "Package contents changed during verification"
        );
        let seal = hash(("mirror-v1", root, &version, &id))?;
        save(
            &args.state.join("verified-mirror.json"),
            json!({"version":version,"root":root,"digest":id,"seal":seal}),
        )?;
    }
    Ok(id)
}

pub fn capture(
    a: &Args,
    p: &Project,
    pack: &Packages,
    gen_cache: Option<&GenCache>,
) -> Result<Map<String>> {
    let mut roots = std::collections::BTreeSet::new();
    if let Some(config) = &a.config {
        require!(
            read::<Value>(config)? == p.config,
            "Project configuration changed"
        );
        for path in p.config["inputs"]
            .list()?
            .iter()
            .chain(p.description()["inputs"].list()?)
        {
            roots.insert(inside(&a.root, path.string()?)?);
        }
    }
    for path in p.inputs.iter().chain(
        pack.dirs
            .iter()
            .filter(|(id, _)| !pack.pins.contains_key(*id))
            .map(|(_, p)| p),
    ) {
        if a.config.is_none() {
            let first = path
                .strip_prefix(&a.root)?
                .components()
                .next()
                .ok_or("Missing input root")?;
            roots.insert(a.root.join(first));
        } else {
            require!(
                roots.iter().any(|root| path.starts_with(root)),
                "Unlisted input: {}",
                path.display()
            );
        }
    }
    roots
        .into_par_iter()
        .map(|root| {
            let rel = root.strip_prefix(&a.root)?;
            require!(
                !rel.as_os_str().is_empty()
                    && !rel.starts_with(".git")
                    && !rel.starts_with(".build"),
                "Invalid input root"
            );
            Ok((
                text(rel).into(),
                if root.try_exists()? {
                    if let Some(gc) = gen_cache {
                        gc.sources(&root, a.reuse && !a.cold && !a.repair)?
                    } else {
                        sources(&root)?
                    }
                } else {
                    String::new()
                },
            ))
        })
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn mirrored_headers_and_binary_artifacts_invalidate_receipts() -> Result<()> {
        let root = file::unique(&env::temp_dir().canonicalize()?, "mirror-test");
        fs::create_dir(&root)?;
        let result = (|| -> Result<()> {
            let project = root.join("source/Test.xcodeproj");
            let packages = root.join("packages");
            let checkout = packages.join("checkouts/library");
            let framework = packages.join("artifacts/library/Library.xcframework");
            for dir in [&project, &checkout, &framework] {
                fs::create_dir_all(dir)?;
            }
            fs::write(project.join("project.pbxproj"), b"{}")?;
            fs::write(checkout.join(".gitignore"), b"Generated.h\n")?;
            let inputs = [checkout.join("Generated.h"), framework.join("Library")];
            for input in &inputs {
                fs::write(input, b"old")?;
            }
            let args = Args::parse(
                args![
                    "build",
                    "-project",
                    text(&project),
                    "--packages",
                    text(&packages),
                    "--reuse-dependencies"
                ]
                .into_iter(),
            )?;
            fs::create_dir_all(&args.state)?;
            let mut prior = mirror(&args)?;
            for input in inputs {
                assert_eq!(mirror(&args)?, prior);
                let modified = input.metadata()?.modified()?;
                fs::write(&input, b"new")?;
                fs::File::options()
                    .write(true)
                    .open(&input)?
                    .set_modified(modified)?;
                let next = mirror(&args)?;
                assert_ne!(next, prior);
                assert_eq!(next, mirror_hash(&packages)?);
                prior = next;
            }
            Ok(())
        })();
        fs::remove_dir_all(&root)?;
        result
    }
}
