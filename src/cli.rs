use super::*;
use std::{fs::File, path::Component};

#[derive(Debug)]
pub struct Args {
    pub root: PathBuf,
    pub project: PathBuf,
    pub data: PathBuf,
    pub state: PathBuf,
    pub shared: Option<PathBuf>,
    pub mirror: Option<PathBuf>,
    pub config: Option<PathBuf>,
    pub scheme: Option<String>,
    pub jobs: usize,
    pub plan: bool,
    pub release: bool,
    pub device: bool,
    pub cold: bool,
    pub reuse: bool,
    pub json: bool,
    pub repair: bool,
}
fn resolved(path: &Path) -> Result<PathBuf> {
    require!(
        !path.is_symlink() && !path.components().any(|p| p == Component::ParentDir),
        "Choose an output directory without symlinks or traversal"
    );
    if path.try_exists()? {
        return Ok(path.canonicalize()?);
    }
    Ok(resolved(path.parent().ok_or("Invalid directory")?)?.join(child(path)?))
}
fn separate(a: &Path, b: &Path) -> Result<()> {
    require!(
        !a.starts_with(b) && !b.starts_with(a),
        "Keep output, prebuilt and mirror directories separate"
    );
    Ok(())
}
impl Args {
    pub fn parse(argv: impl Iterator<Item = String>) -> Result<Self> {
        let mut options = Map::new();
        let mut switches = Set::new();
        let mut action = None;
        let mut it = argv;
        while let Some(arg) = it.next() {
            if matches!(
                arg.as_str(),
                "ARCHS=arm64"
                    | "ONLY_ACTIVE_ARCH=YES"
                    | "CODE_SIGNING_ALLOWED=NO"
                    | "COMPILER_INDEX_STORE_ENABLE=NO"
                    | "ENABLE_PREVIEWS=NO"
                    | "ENABLE_DEBUG_DYLIB=NO"
            ) {
                continue;
            }
            if matches!(arg.as_str(), "plan" | "build") {
                require!(action.replace(arg).is_none(), "Specify one action");
                continue;
            }
            let (flag, v) = arg
                .split_once('=')
                .map_or((arg.as_str(), None), |(k, v)| (k, Some(v.to_owned())));
            let key = if flag == "-clonedSourcePackagesDirPath" {
                "--packages"
            } else {
                flag
            };
            match key {
                "-project" | "-scheme" | "-configuration" | "-sdk" | "-destination"
                | "-derivedDataPath" | "-jobs" | "--packages" | "--config" | "--prebuilt" => {
                    let value = v
                        .or_else(|| it.next())
                        .ok_or_else(|| format!("Expected a value for {key}"))?;
                    require!(
                        !value.is_empty() && options.insert(key.to_owned(), value).is_none(),
                        "Invalid or repeated option: {key}"
                    );
                }
                "--cold" | "--json" | "--repair" | "--reuse-dependencies" if v.is_none() => {
                    switches.insert(key.to_owned());
                }
                "--help" | "-h" => {
                    println!(
                        "rapid [plan|build] -project PROJECT -scheme NAME [-derivedDataPath DIR]\n  [--config FILE] [--packages MIRROR] [--prebuilt DIR] [--cold] [--reuse-dependencies] [--json]\n  [-sdk iphonesimulator|iphoneos] [-configuration Debug|Release] [-jobs N]"
                    );
                    std::process::exit(0)
                }
                "--version" => {
                    println!("Rapid {}", env!("CARGO_PKG_VERSION"));
                    std::process::exit(0)
                }
                _ => fail!("Unsupported build argument {arg}"),
            }
        }
        let cwd = env::current_dir()?;
        let project = if let Some(p) = options.get("-project") {
            PathBuf::from(p)
        } else {
            let mut choices: Vec<_> = listing(&cwd)?
                .into_iter()
                .filter(|p| p.extension().is_some_and(|s| s == "xcodeproj"))
                .collect();
            require!(choices.len() == 1, "Specify a project with -project");
            choices.pop().unwrap()
        }
        .canonicalize()?;
        require!(
            project.extension().is_some_and(|s| s == "xcodeproj")
                && project.join("project.pbxproj").is_file(),
            "Expected a valid project"
        );
        let root = project.parent().unwrap().to_owned();
        let data = resolved(
            &options
                .get("-derivedDataPath")
                .map(|p| cwd.join(p))
                .unwrap_or_else(|| root.join(".build/rapid")),
        )?;
        require!(
            !root.starts_with(&data)
                && (!data.starts_with(&root)
                    || data.starts_with(root.join(".build")) && data != root.join(".build"))
                && !data
                    .iter()
                    .any(|p| p == ".git" || p == "Vendor" || p == "Snapshots")
                && env::var_os("HOME").is_none_or(|home| Path::new(&home) != data),
            "Choose a private output directory outside the project or under .build"
        );
        let jobs = options
            .get("-jobs")
            .map(|s| s.parse::<usize>())
            .transpose()?
            .unwrap_or_else(|| std::thread::available_parallelism().map_or(8, |n| n.get().min(18)));
        require!((1..=64).contains(&jobs), "Choose 1 to 64 jobs");
        let existing = |key: &str| -> Result<Option<PathBuf>> {
            let Some(value) = options.get(key) else {
                return Ok(None);
            };
            let p = Path::new(value);
            require!(!p.is_symlink(), "Unexpected link for {key}");
            Ok(Some(p.canonicalize()?))
        };
        let mirror = existing("--packages")?;
        let config = existing("--config")?;
        let shared = existing("--prebuilt")?;
        let plan = action.as_deref() == Some("plan");
        let cold = switches.contains("--cold");
        let repair = switches.contains("--repair");
        require!(
            !repair || !(cold || plan),
            "Use --repair only with a regular build"
        );
        if let Some(src) = &mirror {
            separate(src, &data)?;
            require!(src.join("checkouts").is_dir(), "Expected package checkouts");
        }
        if let Some(src) = &shared {
            require!(!cold && !plan, "Use --prebuilt only with a regular build");
            separate(src, &data)?;
            if let Some(m) = &mirror {
                separate(src, m)?
            }
        }
        let mut device = None;
        for (key, a, b) in [
            ("-sdk", "iphoneos", "iphonesimulator"),
            (
                "-destination",
                "generic/platform=iOS",
                "generic/platform=iOS Simulator",
            ),
        ] {
            if let Some(v) = options.get(key) {
                require!(v == a || v == b, "Unknown {key}");
                require!(
                    device.is_none_or(|d| d == (v == a)),
                    "Conflicting destinations"
                );
                device = Some(v == a);
            }
        }
        let release = match options.get("-configuration").map(String::as_str) {
            Some("Release") => true,
            Some("Debug") | None => false,
            _ => fail!("Expected Debug or Release"),
        };
        let reuse = switches.contains("--reuse-dependencies");
        require!(
            !reuse || !(cold || plan || device.unwrap_or(false) || release),
            "--reuse-dependencies supports simulator Debug builds without --cold"
        );
        let cache = data.join("Rapid.noindex");
        let state = if cold {
            file::unique(&cache, "cold")
        } else {
            cache.join("entries")
        };
        Ok(Self {
            root,
            project,
            data,
            state,
            shared,
            mirror,
            config,
            scheme: options.remove("-scheme"),
            jobs,
            plan,
            device: device.unwrap_or(false),
            release,
            cold,
            reuse,
            json: switches.contains("--json"),
            repair,
        })
    }
    pub fn sdk(&self) -> &'static str {
        if self.device {
            "iphoneos"
        } else {
            "iphonesimulator"
        }
    }
    pub fn conf(&self) -> &'static str {
        if self.release { "Release" } else { "Debug" }
    }
    pub fn source(&self) -> Option<PathBuf> {
        self.shared
            .as_ref()
            .map(|p| p.join("Rapid.noindex/entries"))
    }
    pub fn prepare(&self) -> Result<(File, Option<File>)> {
        fs::create_dir_all(&self.data)?;
        file::private(&self.data)?;
        file::confine(&self.data)?;
        let cache = self.data.join("Rapid.noindex");
        fs::create_dir_all(&cache)?;
        let local = file::lock(&cache, false)?;
        let shared = if let Some(src) = &self.shared {
            file::private(src)?;
            let held = file::lock(&src.join("Rapid.noindex"), true)?;
            file::private(&self.source().unwrap())?;
            Some(held)
        } else {
            None
        };
        if self.state.try_exists()? {
            file::private(&self.state)?;
            require!(!self.cold, "Cold state already exists");
            if self.repair {
                fs::rename(&self.state, file::unique(&cache, "quarantine"))?
            }
        }
        fs::create_dir_all(&self.state)?;
        file::private(&self.state)?;
        Ok((local, shared))
    }
}
