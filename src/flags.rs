//! Convert supported target settings to compiler and linker options.
use super::*;
use assembly::Build;
use graph::{Language, Node};
use project::Entry;

pub fn map(b: &Build, n: &Node) -> Result<PathBuf> {
    let dir = b.work.join("headers").join(&n.name);
    fs::create_dir_all(&dir)?;
    let rule = if let Some(headers) = &n.headers {
        let explicit = headers.join("module.modulemap");
        if explicit.is_file() {
            return Ok(explicit);
        }
        let name = format!("{}.h", n.module);
        let header = [headers.join(&name), headers.join(&n.module).join(&name)]
            .into_iter()
            .find(|p| p.is_file());
        match header {
            Some(h) => format!("umbrella header {}", json!(h)),
            None => format!("umbrella {}", json!(headers)),
        }
    } else {
        format!("header \"{}-Swift.h\"", n.module)
    };
    let data = format!("module {} {{\n{rule}\nexport *\n}}\n", n.module);
    let path = dir.join("module.modulemap");
    let cache = b.t.state.join("maps");
    require!(!cache.is_symlink(), "Unexpected map link");
    let source = cache.join(digest(data.as_bytes()));
    if !source.try_exists()? {
        let prior =
            b.a.source()
                .filter(|_| b.a.reuse)
                .map(|p| p.join("maps").join(digest(data.as_bytes())));
        if let Some(map) = prior.filter(|p| p.is_file()) {
            file::private(map.parent().unwrap())?;
            require!(
                !map.is_symlink() && file::contents(&map)? == data.as_bytes(),
                "Damaged input map"
            );
            fs::create_dir_all(&cache)?;
            file::clone_tree(&map, &source)?;
        } else {
            write(&source, &data)?;
        }
    }
    require!(
        file::contents(&source)? == data.as_bytes(),
        "Damaged module map"
    );
    file::clone_tree(&source, &path)?;
    Ok(path)
}
fn swift_settings(n: &Node) -> Result<Vec<String>> {
    let mut dialect = n.dialect.as_str();
    let mut flags = args![
        "-D",
        "SWIFT_PACKAGE",
        "-D",
        if n.resources.is_empty() {
            "SWIFT_MODULE_RESOURCE_BUNDLE_UNAVAILABLE"
        } else {
            "SWIFT_MODULE_RESOURCE_BUNDLE_AVAILABLE"
        },
        "-Xcc",
        "-DSWIFT_PACKAGE"
    ];
    if n.spec["packageAccess"] == true {
        flags.extend(args!["-package-name", ident(&n.owner)])
    }
    for k in &n.traits {
        flags.extend(args!["-D", k])
    }
    for (key, v) in n.flags("swift") {
        let option = match key.as_str() {
            "treatAllWarnings" if v == "error" => {
                flags.push("-warnings-as-errors".into());
                continue;
            }
            "swiftLanguageMode" => {
                dialect = v.string()?;
                continue;
            }
            "defaultIsolation" => "-default-isolation",
            "enableExperimentalFeature" => "-enable-experimental-feature",
            "enableUpcomingFeature" => "-enable-upcoming-feature",
            "define" => "-D",
            _ => fail!("Unsupported Swift setting {key}"),
        };
        flags.extend(args![option, v.string()?]);
    }
    flags.splice(0..0, args!["-swift-version", dialect]);
    Ok(flags)
}
fn target_settings(e: &Entry) -> Vec<String> {
    let s = &e.settings;
    let version = &s["SWIFT_VERSION"];
    let mut flags = args![
        "-swift-version",
        version.strip_suffix(".0").unwrap_or(version)
    ];
    if e.extension {
        flags.push("-application-extension".into())
    }
    if s.get("SWIFT_TREAT_WARNINGS_AS_ERRORS")
        .is_some_and(|v| v == "YES")
    {
        flags.push("-warnings-as-errors".into())
    }
    if let Some(v) = s
        .get("SWIFT_DEFAULT_ACTOR_ISOLATION")
        .filter(|s| !s.is_empty())
    {
        flags.extend(args!["-default-isolation", v])
    }
    if let Some(v) = s.get("SWIFT_ACTIVE_COMPILATION_CONDITIONS") {
        for flag in v.split_whitespace() {
            if flag != "DEBUG" || s["CONFIGURATION"] == "Release" {
                flags.extend(args!["-D", flag])
            }
        }
    }
    flags
}
fn c_imports(b: &Build, k: &str, maps: &Map<PathBuf>, objc: bool) -> Result<Vec<String>> {
    let mut flags = vec![];
    for dep in &b.g.closure[k] {
        let n = &b.g.nodes[dep];
        let folder = if let Some(headers) = &n.headers {
            headers.as_path()
        } else if objc && maps.contains_key(dep) {
            maps[dep].parent().unwrap()
        } else {
            continue;
        };
        flags.extend(args![
            format!("-I{}", text(folder)),
            format!("-fmodule-map-file={}", text(&maps[dep]))
        ]);
    }
    if let Some(n) = b.g.nodes.get(k) {
        for (name, value) in n.flags("c") {
            let v = value.string()?;
            match name.as_str() {
                "headerSearchPath" => {
                    flags.push(format!("-I{}", text(&inside(&n.base, n.path.join(v))?)))
                }
                "define" => flags.push(format!("-D{v}")),
                _ => fail!("Unsupported C setting {name}"),
            }
        }
    }
    Ok(flags)
}
pub fn swift(b: &Build, k: &str, maps: &Map<PathBuf>) -> Result<Vec<String>> {
    let t = b.t;
    let (deployment, settings) = if let Some(n) = b.g.nodes.get(k) {
        (
            b.t.target_for_build(b, n.minimum.as_str())?,
            swift_settings(n)?,
        )
    } else {
        let e = b.entry(k)?;
        (
            b.t.target_for_build(b, e.settings["IPHONEOS_DEPLOYMENT_TARGET"].as_str())?,
            target_settings(e),
        )
    };
    let mut cmd = args![
        text(&t.bin.join("swift-frontend")),
        "-frontend",
        "-c",
        "{sources}",
        "-target",
        deployment,
        "-Xllvm",
        "-aarch64-use-tbi",
        "-enable-objc-interop",
        "-sdk",
        text(&t.sdk),
        "-I",
        text(&b.imports),
        "-F",
        text(&b.products),
        "-module-cache-path",
        text(&b.pcm)
    ];
    if t.release {
        cmd.push("-O".into())
    } else {
        cmd.extend(args!["-enable-testing", "-Onone", "-D", "DEBUG"])
    }
    match b.p.config["simulatorLayout"].as_str().unwrap_or("standard") {
        "standard" => (),
        "compact" if !t.device && !t.release => cmd.extend(args![
            "-enable-type-layout",
            "-enable-layout-string-value-witnesses",
            "-enable-experimental-feature",
            "LayoutStringValueWitnesses",
            "-enable-layout-string-value-witnesses-instantiation",
            "-enable-experimental-feature",
            "LayoutStringValueWitnessesInstantiation"
        ]),
        _ => fail!("Unsupported simulator layout"),
    }
    cmd.extend(args![
        "-D",
        "Xcode",
        "-no-serialize-debugging-options",
        "-enable-experimental-feature",
        "DebugDescriptionMacro",
        "-Xcc"
    ]);
    if t.release {
        cmd.push("-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST".into())
    } else {
        cmd.extend(args![
            "-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG",
            "-Xcc",
            "-DDEBUG=1"
        ])
    }
    cmd.extend(args![
        "-module-name",
        k,
        "-disable-clang-spi",
        "-target-sdk-version",
        &t.version,
        "-target-sdk-name",
        format!("{}{}", t.name, t.version)
    ]);
    for (index, path) in t.plugins.iter().enumerate() {
        if index == 2 {
            cmd.extend(args![
                "-in-process-plugin-server-path",
                text(&t.lib.join("host/libSwiftInProcPluginServer.dylib"))
            ])
        }
        cmd.extend(args!["-plugin-path", text(path)]);
    }
    cmd.extend(args![
        "-parse-as-library",
        "-explicit-swift-module-map-file",
        text(&b.sdk_map)
    ]);
    cmd.extend(settings);
    for flag in c_imports(b, k, maps, false)? {
        cmd.extend(args!["-Xcc", flag])
    }
    Ok(cmd)
}
pub fn clang(b: &Build, n: &Node, ext: &str, maps: &Map<PathBuf>) -> Result<Vec<String>> {
    let t = b.t;
    let mut cmd = args![
        text(&t.bin.join("clang")),
        "-target",
        t.target_for_build(b, &n.minimum)?,
        "-isysroot",
        text(&t.sdk)
    ];
    if t.release {
        cmd.push("-Os".into())
    } else {
        cmd.extend(args!["-O0", "-DDEBUG=1"])
    }
    cmd.extend(args![
        "-fblocks",
        "-DSWIFT_PACKAGE",
        "-DXcode",
        format!("-I{}", text(n.headers.as_ref().ok_or("Missing headers")?)),
        format!("-F{}", text(&b.products))
    ]);
    cmd.extend(c_imports(b, &n.name, maps, true)?);
    if b.p.canonical() {
        let checkout = b.a.mirror.as_ref().unwrap_or(&t.state).join("checkouts");
        for (root, alias) in [
            (&b.a.root, "/^wt"),
            (&checkout, "/^packages"),
            (&b.work.join("resources"), "/^generated"),
        ] {
            cmd.push(format!("-fmacro-prefix-map={}={alias}", text(root)));
        }
    }
    if matches!(ext, "m" | "mm") {
        cmd.extend(args![
            "-fobjc-arc",
            "-fobjc-weak",
            "-fmodules",
            format!("-fmodule-name={}", n.module),
            format!("-fmodules-cache-path={}", text(&b.pcm)),
            "-DOBJC_OLD_DISPATCH_PROTOTYPES=1"
        ]);
        if !n.resources.is_empty() {
            cmd.extend(args![
                "-include",
                text(&b.generated(&n.name).join("resource_bundle_accessor.h"))
            ]);
        }
    }
    let manifest = &b.pack.docs[&n.owner];
    if matches!(ext, "mm" | "cpp" | "cc" | "cxx") {
        cmd.extend(args![
            format!(
                "-std={}",
                manifest["cxxLanguageStandard"]
                    .as_str()
                    .unwrap_or("gnu++20")
            ),
            "-stdlib=libc++"
        ]);
    } else if matches!(ext, "m" | "c")
        && let Some(s) = manifest["cLanguageStandard"].as_str()
    {
        cmd.push(format!("-std={s}"))
    }
    Ok(cmd)
}
pub fn linker(b: &Build, e: &Entry, list: &Path, dest: &Path) -> Result<Vec<String>> {
    let mut frameworks = Set::new();
    let mut libs = Set::new();
    for k in &b.g.entries[&e.name] {
        let n = &b.g.nodes[k];
        if n.language == Language::Binary {
            frameworks.insert(k.clone());
        }
        for (key, v) in n.flags("linker") {
            let set = match key.as_str() {
                "linkedFramework" => &mut frameworks,
                "linkedLibrary" => &mut libs,
                _ => fail!("Unsupported link setting {key}"),
            };
            set.insert(v.string()?.to_owned());
        }
    }
    if !e.extension {
        for f in b.p.description().many("frameworks")? {
            frameworks.insert(f.string()?.to_owned());
        }
    }
    let t = b.t;
    let dedup = if t.release { "" } else { "-no_deduplicate," };
    let strip = if !t.device && !t.release && b.p.config["skipDeadStripDebug"] == true {
        ""
    } else {
        "-dead_strip,"
    };
    let mut cmd = args![
        text(&t.bin.join("clang")),
        "-Xlinker",
        "-reproducible",
        "-target",
        t.target(&e.settings["IPHONEOS_DEPLOYMENT_TARGET"])?,
        "-isysroot",
        text(&t.sdk),
        if t.release { "-Os" } else { "-O0" },
        format!("-F{}", text(&b.products)),
        format!("-L{}", text(&b.products)),
        "-filelist",
        text(list),
        format!("-Wl,{strip}{dedup}-objc_abi_version,2,-x,-S,-objc_stubs_small"),
        "-fobjc-link-runtime",
        format!("-L{}", text(&t.lib.join(&t.name))),
        "-L/usr/lib/swift"
    ];
    let mut seen = Set::new();
    for value in e.settings["LD_RUNPATH_SEARCH_PATHS"].split_whitespace() {
        let path = value.trim_matches('"');
        require!(
            !path.contains(['"', '\\', '\'']),
            "Unsupported library search path"
        );
        if seen.insert(path.into()) {
            cmd.extend(args!["-Xlinker", "-rpath", "-Xlinker", path]);
        }
    }
    if e.extension {
        cmd.extend(args!["-fapplication-extension", "-Wl,-e,_NSExtensionMain"])
    }
    for f in frameworks {
        cmd.extend(args!["-framework", f]);
    }
    for l in libs {
        cmd.push(format!("-l{l}"))
    }
    cmd.extend(args!["-o", text(dest)]);
    Ok(cmd)
}
