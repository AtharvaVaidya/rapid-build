//! Resolve the locked dependency graph without network access.
use super::*;
use rayon::prelude::*;
use std::sync::{
    Mutex,
    atomic::{AtomicUsize, Ordering},
};

pub struct Packages {
    pub dirs: Map<PathBuf>,
    pub docs: Map<Value>,
    pub pins: Map<Value>,
    pub mirror: String,
    pub evaluated: usize,
}
fn version(s: &str) -> Result<[u32; 3]> {
    tools::version(s)?
        .try_into()
        .map_err(|_| format!("Expected a complete version: {s}").into())
}
fn pinned(req: &Value, pin: &Value) -> Result<bool> {
    Ok(match req.field("kind")? {
        k @ ("revision" | "branch") => pin[k] == req.field(k)?,
        "exactVersion" => pin["version"] == req.field("version")?,
        "versionRange" | "upToNextMajorVersion" | "upToNextMinorVersion" => {
            let current = version(pin.field("version")?)?;
            let low = version(req.field("minimumVersion")?)?;
            current >= low
                && match req.field("kind")? {
                    "versionRange" => current < version(req.field("maximumVersion")?)?,
                    "upToNextMajorVersion" => current[0] == low[0],
                    _ => current[..2] == low[..2],
                }
        }
        _ => false,
    })
}
pub fn matches(req: &Value, pin: &Value) -> Result<bool> {
    let (kind, values) = req.one()?;
    let [v] = values.list()? else {
        fail!("Invalid package requirement")
    };
    Ok(match kind {
        "revision" | "branch" => pin[kind] == v.string()?,
        "exact" => pin["version"] == v.string()?,
        "range" => {
            let actual = version(pin.field("version")?)?;
            version(v.field("lowerBound")?)? <= actual && actual < version(v.field("upperBound")?)?
        }
        _ => fail!("Unsupported version requirement: {kind}"),
    })
}
fn normalize(doc: &mut Value, path: &Path, root: &Path) -> Result<()> {
    let location = doc
        .as_object_mut()
        .ok_or("Expected package description")?
        .remove("packageKind");
    require!(
        location == Some(json!({"root":[path]})),
        "Unexpected manifest origin"
    );
    let deps = doc["dependencies"]
        .as_array_mut()
        .ok_or("Missing dependencies")?;
    for dep in deps {
        if let Some(rows) = dep.get_mut("fileSystem") {
            for row in rows.as_array_mut().ok_or("Expected local package array")? {
                let resolved = inside(root, path.join(row.field("path")?))?;
                row["path"] = json!(resolved.strip_prefix(root)?);
            }
        }
    }
    require!(
        !doc.to_string().contains(text(path)),
        "Manifest contains absolute checkout paths"
    );
    Ok(())
}
fn git(t: &Tools, path: &Path, flags: &[&str]) -> Result<String> {
    let mut args = args![
        text(&t.dir.join("usr/bin/git")),
        "--no-optional-locks",
        "-C",
        text(path)
    ];
    args.extend(flags.iter().map(|s| s.to_string()));
    let out = t.command(&args).output()?;
    require!(
        out.status.success(),
        "Cannot verify pinned checkout {}",
        path.display()
    );
    Ok(String::from_utf8(out.stdout)?.trim().to_owned())
}
struct Loader<'a> {
    pins: &'a Map<Value>,
    mirror: &'a str,
    args: &'a Args,
    t: &'a Tools,
    dirs: Mutex<Map<PathBuf>>,
    docs: Mutex<Map<Value>>,
    loaded: AtomicUsize,
}
impl Loader<'_> {
    fn evaluate(&self, id: &str, path: &Path) -> Result<Value> {
        let mut manifests = Map::new();
        for p in listing(path)? {
            let file = child(&p)?;
            if file.starts_with("Package") && file.ends_with(".swift") {
                manifests.insert(file.to_owned(), digest(&file::contents(&p)?));
            }
        }
        require!(
            manifests.contains_key("Package.swift") && child(path)?.to_lowercase() == id,
            "Invalid package root: {id}"
        );
        let pin = self.pins.get(id);
        let key = hash((
            &self.t.identity,
            id,
            &manifests,
            pin,
            self.mirror,
            path.strip_prefix(&self.args.root).ok(),
        ))?;
        let folder = Path::new("manifests").join(id);
        let rel = folder.join(format!("{key}.json"));
        for base in std::iter::once(self.args.state.clone()).chain(self.args.source()) {
            let record = base.join(&rel);
            require!(
                !base.join("manifests").is_symlink()
                    && !base.join(&folder).is_symlink()
                    && !record.is_symlink(),
                "Invalid manifest store"
            );
            if record.try_exists()? {
                let mut row: Value = read(&record)?;
                let doc = row["manifest"].take();
                require!(
                    row["seal"] == hash((&key, &doc))?,
                    "Invalid cached manifest for {id}"
                );
                return Ok(doc);
            }
        }
        if let Some(pin) = pin {
            require!(
                git(self.t, path, &["rev-parse", "HEAD"])? == pin.field("revision")?
                    && git(
                        self.t,
                        path,
                        &[
                            "status",
                            "--porcelain",
                            "--untracked-files=all",
                            "--ignored"
                        ]
                    )?
                    .is_empty(),
                "Checkout differs from pinned revision: {id}"
            );
        }
        let dest = self.args.state.join(&folder);
        fs::create_dir_all(&dest)?;
        let mut cmd = args![
            text(&self.t.bin.join("swift-package")),
            "--package-path",
            text(path),
            "--manifest-cache",
            "local"
        ];
        for name in ["scratch", "cache", "security", "config"] {
            cmd.extend(args![format!("--{name}-path"), text(&dest.join(name))]);
        }
        // The child is already inside the build profile. It cannot install a nested one.
        cmd.extend(args!["--disable-sandbox", "dump-package"]);
        let mut doc: Value = serde_json::from_slice(&self.t.run(
            &format!("manifest.{id}"),
            &cmd,
            &self.args.root,
        )?)?;
        normalize(&mut doc, path, &self.args.root)?;
        save(
            &self.args.state.join(rel),
            json!({"seal":hash((&key,&doc))?,"manifest":doc}),
        )?;
        self.loaded.fetch_add(1, Ordering::Relaxed);
        Ok(doc)
    }
    fn visit(&self, id: &str, path: PathBuf) -> Result<()> {
        label(id)?;
        {
            let mut dirs = self.dirs.lock().unwrap();
            if let Some(old) = dirs.get(id) {
                require!(old == &path, "Conflicting package paths for {id}");
                return Ok(());
            }
            dirs.insert(id.into(), path.clone());
        }
        let doc = self.evaluate(id, &path)?;
        let mut children = vec![];
        for dep in doc["dependencies"].list()? {
            if let Some(rows) = dep.get("fileSystem") {
                let [entry] = rows.list()? else {
                    fail!("Invalid file dependency")
                };
                let name = entry.field("identity")?;
                require!(
                    !self.pins.contains_key(name),
                    "Conflicting local and locked package: {name}"
                );
                children.push((
                    name.to_owned(),
                    inside(&self.args.root, entry.field("path")?)?,
                ));
            }
        }
        self.docs.lock().unwrap().insert(id.into(), doc);
        children
            .into_par_iter()
            .try_for_each(|(k, v)| self.visit(&k, v))
    }
}
impl Packages {
    pub fn load(project: &Project, t: &Tools, args: &Args) -> Result<Self> {
        let lock = args
            .project
            .join("project.xcworkspace/xcshareddata/swiftpm/Package.resolved");
        let mut pins = Map::new();
        if lock.try_exists()? {
            let doc: Value = read(&lock)?;
            for pin in doc["pins"].list()? {
                let id = label(pin.field("identity")?)?;
                let rev = pin["state"].field("revision")?;
                require!(
                    rev.len() == 40
                        && rev.bytes().all(|b| b.is_ascii_hexdigit())
                        && pins.insert(id.to_owned(), pin["state"].clone()).is_none(),
                    "Invalid or duplicate pin {id}"
                );
            }
        }
        for (id, req) in project.remote.values() {
            require!(
                pins.contains_key(id) && pinned(req, &pins[id])?,
                "Unmatched locked requirement for {id}"
            );
        }
        let mut wanted = project.packages.clone();
        if !pins.is_empty() {
            let folder = args
                .mirror
                .as_ref()
                .ok_or("Pass --packages for pinned dependencies")?
                .join("checkouts");
            for p in listing(&folder)? {
                let id = child(&p)?.to_lowercase();
                if pins.contains_key(&id) {
                    require!(
                        p.symlink_metadata()?.is_dir() && wanted.insert(id.clone(), p).is_none(),
                        "Conflicting local and locked package: {id}"
                    );
                }
            }
            for id in pins.keys() {
                require!(
                    wanted.contains_key(id) && !project.packages.contains_key(id),
                    "Missing pinned checkout: {id}"
                )
            }
        }
        let mirror = tree::mirror(args)?;
        let loader = Loader {
            pins: &pins,
            mirror: &mirror,
            args,
            t,
            dirs: Mutex::new(Map::new()),
            docs: Mutex::new(Map::new()),
            loaded: AtomicUsize::new(0),
        };
        let pool = rayon::ThreadPoolBuilder::new()
            .num_threads(args.jobs.min(12))
            .build()?;
        pool.install(|| {
            wanted
                .into_par_iter()
                .try_for_each(|(id, p)| loader.visit(&id, p))
        })?;
        let evaluated = loader.loaded.into_inner();
        let dirs = loader.dirs.into_inner().unwrap();
        let docs = loader.docs.into_inner().unwrap();
        Ok(Self {
            dirs,
            docs,
            pins,
            mirror,
            evaluated,
        })
    }
}
