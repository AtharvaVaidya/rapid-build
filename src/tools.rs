use super::*;
use std::{os::unix::fs::MetadataExt, sync::Mutex};

pub fn version(s: &str) -> Result<Vec<u32>> {
    s.split('.').map(|n| Ok(n.parse()?)).collect()
}

pub struct Tools {
    pub dir: PathBuf,
    pub bin: PathBuf,
    pub lib: PathBuf,
    pub sdk: PathBuf,
    pub state: PathBuf,
    pub plugins: Vec<PathBuf>,
    pub name: String,
    pub version: String,
    pub metadata: Value,
    pub identity: String,
    pub release: bool,
    pub device: bool,
    triple: Value,
    env: Map<String>,
    started: Instant,
    events: Mutex<Vec<Value>>,
}
fn locations(dir: &Path) -> Vec<PathBuf> {
    let usr = dir.join("Toolchains/XcodeDefault.xctoolchain/usr");
    let platform = dir.join("Platforms/iPhoneOS.platform/Developer/usr");
    let host = usr.join("lib/swift/host");
    vec![
        platform.join("lib/swift/host/plugins"),
        platform.join("local/lib/swift/host/plugins"),
        host.join("plugins"),
        host.join("plugins/testing"),
        usr.join("local/lib/swift/host/plugins"),
    ]
}
fn system(path: &Path) -> Result<String> {
    Ok(
        plist(&path.join("System/Library/CoreServices/SystemVersion.plist"))?
            .field("ProductBuildVersion")?
            .to_owned(),
    )
}
fn stamp(path: &Path, files: &mut Map<Value>) -> Result<()> {
    if files.contains_key(text(path)) {
        return Ok(());
    }
    if !path.try_exists()? {
        files.insert(text(path).into(), Value::Null);
        return Ok(());
    }
    let m = path.metadata()?;
    files.insert(
        text(path).into(),
        json!([
            m.dev(),
            m.ino(),
            m.mode(),
            m.len(),
            m.mtime(),
            m.mtime_nsec(),
            m.ctime(),
            m.ctime_nsec()
        ]),
    );
    if m.is_dir() {
        require!(!path.is_symlink(), "Unsupported tool link");
        for p in listing(path)? {
            stamp(&p, files)?
        }
    }
    Ok(())
}
fn binary_digest(path: &Path) -> Result<String> {
    Ok(digest(&file::contents(path)?))
}
impl Tools {
    pub fn new(args: &Args, started: Instant) -> Result<Self> {
        require!(
            cfg!(target_arch = "aarch64") && cfg!(target_os = "macos"),
            "Requires an arm64 host"
        );
        for key in ["TOOLCHAINS", "XCODE_XCCONFIG_FILE"] {
            require!(
                env::var_os(key).is_none_or(|v| v.is_empty()),
                "Unsupported environment override: {key}"
            );
        }
        let mut dir = if let Some(d) = env::var_os("DEVELOPER_DIR") {
            PathBuf::from(d)
        } else {
            let o = Command::new("/usr/bin/xcode-select").arg("-p").output()?;
            require!(o.status.success(), "No active developer directory");
            PathBuf::from(std::str::from_utf8(&o.stdout)?.trim())
        }
        .canonicalize()?;
        if dir.extension().is_some_and(|s| s == "app") {
            dir.push("Contents/Developer")
        }
        let family = if args.device {
            "iPhoneOS"
        } else {
            "iPhoneSimulator"
        };
        let sdk = dir
            .join(format!(
                "Platforms/{family}.platform/Developer/SDKs/{family}.sdk"
            ))
            .canonicalize()?;
        let usr = dir.join("Toolchains/XcodeDefault.xctoolchain/usr");
        let bin = usr.join("bin");
        let lib = usr.join("lib/swift");
        let plugins = locations(&dir);
        let (a, b) = rayon::join(
            || {
                rayon::join(
                    || plist(&sdk.join("SDKSettings.plist")),
                    || plist(&dir.parent().unwrap().join("version.plist")),
                )
            },
            || rayon::join(|| system(Path::new("/")), || system(&sdk)),
        );
        let details = a.0?;
        let build = a.1?;
        let host = b.0?;
        let sdk_build = b.1?;
        let name = args.sdk().to_owned();
        let v = details.field("Version")?.to_owned();
        let triple = details["SupportedTargets"][&name].clone();
        require!(
            triple["LLVMTargetTripleEnvironment"] == (if args.device { "" } else { "simulator" })
                && triple["LLVMTargetTripleSys"] == "ios"
                && triple["Archs"].list()?.iter().any(|x| x == "arm64"),
            "Invalid SDK target"
        );
        let mut numbers = version(build.field("CFBundleShortVersionString")?)?;
        numbers.extend([0, 0]);
        let metadata = json!({"BuildMachineOSBuild":host,"DTCompiler":details["DefaultProperties"]["DEFAULT_COMPILER"],
            "DTPlatformBuild":sdk_build,"DTPlatformName":name,"DTPlatformVersion":v,"DTSDKBuild":sdk_build,
            "DTSDKName":format!("{name}{v}"),"DTXcode":format!("{:02}{}{}",numbers[0],numbers[1],numbers[2]),"DTXcodeBuild":build["ProductBuildVersion"]});
        let state = args.state.clone();
        let tmp = state.join("tmp");
        fs::create_dir_all(&tmp)?;
        let mut env = Map::new();
        for (k, p) in [
            ("DEVELOPER_DIR", dir.clone()),
            (
                "SDKROOT",
                dir.join("Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"),
            ),
            ("XDG_CACHE_HOME", state.join("cache")),
            ("SWIFTPM_MODULECACHE_OVERRIDE", state.join("manifest-pcm")),
            ("CLANG_MODULE_CACHE_PATH", state.join("pcm")),
            ("HOME", state.join("home")),
            ("CFFIXED_USER_HOME", state.join("home")),
        ] {
            env.insert(k.to_owned(), text(&p).to_owned());
        }
        env.insert(
            "PATH".into(),
            format!(
                "{}:{}/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin",
                text(&bin),
                text(&dir)
            ),
        );
        env.insert("TMPDIR".into(), format!("{}/", text(&tmp)));
        env.insert("GIT_OPTIONAL_LOCKS".into(), "0".into());
        env.insert("MACOSX_DEPLOYMENT_TARGET".into(), "14.0".into());
        env.insert("LANG".into(), "en_US.UTF-8".into());
        env.insert("TZ".into(), "UTC".into());
        for (k, t) in [
            ("LIBTOOL", "libtool"),
            ("AR", "ar"),
            ("LD", "ld"),
            ("CC", "clang"),
            ("CXX", "clang++"),
            ("SWIFT_EXEC", "swiftc"),
            ("SWIFT_EXEC_MANIFEST", "swiftc"),
            ("SWIFT_DRIVER_SWIFT_FRONTEND_EXEC", "swift-frontend"),
            ("SWIFT_DRIVER_CLANG_EXEC", "clang"),
        ] {
            env.insert(k.to_owned(), text(&bin.join(t)).to_owned());
        }
        fs::create_dir_all(state.join("home"))?;
        let mut tool = Self {
            dir,
            bin,
            lib,
            sdk,
            state,
            plugins,
            name,
            version: v,
            triple,
            metadata,
            identity: String::new(),
            env,
            started,
            events: Mutex::new(Vec::new()),
            release: args.release,
            device: args.device,
        };
        tool.identity = tool.fingerprint()?;
        Ok(tool)
    }
    pub fn fingerprint(&self) -> Result<String> {
        let mut files = Map::new();
        for tool in [
            "swiftc",
            "swift-frontend",
            "swift-package",
            "clang",
            "clang++",
            "ld",
            "lipo",
            "strip",
        ] {
            stamp(&self.bin.join(tool), &mut files)?;
        }
        for path in [
            self.dir.join("usr/bin/actool"),
            self.lib.join("host/libSwiftInProcPluginServer.dylib"),
            self.dir.parent().unwrap().join("version.plist"),
            self.sdk.join("SDKSettings.plist"),
        ] {
            stamp(&path, &mut files)?;
        }
        for plugin in &self.plugins {
            stamp(plugin, &mut files)?
        }
        let exe = binary_digest(&env::current_exe()?)?;
        hash((
            &self.metadata,
            &self.sdk,
            &self.dir,
            &files,
            &exe,
            self.release,
        ))
    }
    pub fn minimum<'a>(&'a self, minimum: &'a str) -> Result<&'a str> {
        let limit = self.triple.field("MinimumDeploymentTarget")?;
        Ok(if version(minimum)? > version(limit)? {
            minimum
        } else {
            limit
        })
    }
    pub fn target(&self, minimum: &str) -> Result<String> {
        let v = self.minimum(minimum)?;
        let vendor = self.triple.field("LLVMTargetTripleVendor")?;
        let suffix = if self.device { "" } else { "-simulator" };
        Ok(format!("arm64-{vendor}-ios{v}{suffix}"))
    }
    pub fn target_for_build(&self, b: &assembly::Build, minimum: &str) -> Result<String> {
        let mut eff = self.minimum(minimum)?.to_owned();
        if !self.device
            && !self.release
            && b.p.config["unifySimDebugTarget"] == true
            && let Some(app_entry) = b.p.entries.iter().find(|e| !e.extension)
            && let Some(app_min) = app_entry.settings.get("IPHONEOS_DEPLOYMENT_TARGET")
            && version(app_min)? > version(&eff)?
        {
            eff = app_min.clone();
        }
        let vendor = self.triple.field("LLVMTargetTripleVendor")?;
        let suffix = if self.device { "" } else { "-simulator" };
        Ok(format!("arm64-{vendor}-ios{eff}{suffix}"))
    }
    pub fn sdk_modules(&self) -> Result<Vec<Value>> {
        let mut mods = vec![];
        let root = self
            .lib
            .join(&self.name)
            .join("prebuilt-modules")
            .join(&self.version);
        let frameworks = self.sdk.join("System/Library/Frameworks");
        let (prefix, suffix) = if self.device {
            ("arm64e-", "-ios.swiftmodule")
        } else {
            ("arm64-", "-ios-simulator.swiftmodule")
        };
        for dir in listing(&root)? {
            let Some(name) = child(&dir)?.strip_suffix(".swiftmodule") else {
                continue;
            };
            for p in listing(&dir)? {
                let n = child(&p)?;
                if n.starts_with(prefix) && n.ends_with(suffix) {
                    mods.push(json!({"moduleName":name,"modulePath":p,"isFramework":frameworks.join(format!("{name}.framework")).is_dir()}));
                }
            }
        }
        require!(!mods.is_empty(), "Missing prebuilt SDK modules");
        Ok(mods)
    }
    pub fn command(&self, cmd: &[String]) -> Command {
        let mut p = Command::new(&cmd[0]);
        p.args(&cmd[1..])
            .stdin(Stdio::null())
            .env_clear()
            .envs(&self.env);
        p
    }
    pub fn run(&self, job: &str, cmd: &[String], cwd: &Path) -> Result<Vec<u8>> {
        label(job)?;
        let start = Instant::now();
        let mut c = self.command(cmd);
        let result = c
            .current_dir(cwd)
            .output()
            .map_err(|e| format!("Start {job}: {e}"))?;
        let duration = start.elapsed().as_secs_f64();
        self.events.lock().unwrap().push(json!({"job":job,"start":start.duration_since(self.started).as_secs_f64(),"seconds":duration,"exit":result.status.code()}));
        if !result.status.success() {
            let path = self.state.join("diagnostics").join(format!("{job}.log"));
            let mut data = result.stderr;
            data.extend(&result.stdout);
            write(&path, data)?;
            fail!("Failed {job} ({}). See {}", result.status, path.display())
        }
        Ok(result.stdout)
    }
    pub fn save_events(&self) -> Result<()> {
        let mut events = self.events.lock().unwrap();
        events.sort_by(|a, b| {
            a["start"]
                .as_f64()
                .partial_cmp(&b["start"].as_f64())
                .unwrap()
        });
        save(&self.state.parent().unwrap().join("events.json"), &*events)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::time::{Duration, SystemTime};

    #[test]
    fn binary_digest_tracks_contents_not_path_or_metadata() -> Result<()> {
        let root = file::unique(&env::temp_dir().canonicalize()?, "rapid-exe-digest");
        fs::create_dir(&root)?;
        let result = (|| -> Result<()> {
            let a = root.join("one/rapid");
            let b = root.join("two/rapid");
            fs::create_dir(a.parent().unwrap())?;
            fs::create_dir(b.parent().unwrap())?;
            write(&a, b"rapid-binary-v1")?;
            write(&b, b"rapid-binary-v1")?;
            fs::File::options()
                .write(true)
                .open(&b)?
                .set_modified(SystemTime::UNIX_EPOCH + Duration::from_secs(1_700_000_000))?;
            let first = binary_digest(&a)?;
            let second = binary_digest(&b)?;
            assert_eq!(first, second);
            write(&b, b"rapid-binary-v2")?;
            assert_ne!(first, binary_digest(&b)?);
            Ok(())
        })();
        fs::remove_dir_all(&root)?;
        result
    }
}
