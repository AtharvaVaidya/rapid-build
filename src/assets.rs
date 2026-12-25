//! Stage each resource bundle separately, including both the compiler inputs
//! and runtime files. The assets action never contains a linked app executable.
use super::*;
use assembly::Build;
use file::clone_tree;
use graph::{Language, Node};
use project::Entry;
use std::{collections::BTreeSet, os::unix::fs::PermissionsExt};

pub fn family(device: bool) -> &'static str {
    if device {
        "iPhoneOS"
    } else {
        "iPhoneSimulator"
    }
}
fn metadata(v: &mut Value, t: &Tools) -> Result<()> {
    v.as_object_mut()
        .ok_or("Invalid metadata")?
        .extend(t.metadata.object()?.clone());
    if t.device {
        if v["UIRequiredDeviceCapabilities"].is_null() {
            v["UIRequiredDeviceCapabilities"] = json!([])
        }
        let cap = &mut v["UIRequiredDeviceCapabilities"];
        match cap {
            Value::Array(values) => {
                if !values.iter().any(|s| s == "arm64") {
                    values.push(json!("arm64"))
                }
            }
            Value::Object(m) => {
                require!(
                    m.get("arm64") != Some(&Value::Bool(false)),
                    "Target excludes arm64"
                );
                m.insert("arm64".into(), Value::Bool(true));
            }
            _ => fail!("Unsupported device capabilities"),
        }
    }
    Ok(())
}
fn substitute(v: &mut Value, s: &Map<String>) -> Result<()> {
    match v {
        Value::String(st) => *st = project::expand(st, s)?,
        Value::Array(a) => {
            for value in a {
                substitute(value, s)?
            }
        }
        Value::Object(o) => {
            for value in o.values_mut() {
                substitute(value, s)?
            }
        }
        _ => (),
    }
    Ok(())
}
fn info(e: &Entry, b: &Build) -> Result<Value> {
    let s = &e.settings;
    let mut v = json!({});
    if let Some(p) = s.get("INFOPLIST_FILE").filter(|s| !s.is_empty()) {
        v = plist(&inside(&b.a.root, p)?)?;
        substitute(&mut v, s)?;
    }
    let families = s["TARGETED_DEVICE_FAMILY"]
        .split(',')
        .map(|s| s.trim().parse::<u8>())
        .collect::<std::result::Result<Vec<_>, _>>()?;
    let props = json!({"CFBundleExecutable":e.name,"CFBundleName":e.name,"CFBundleIdentifier":s["PRODUCT_BUNDLE_IDENTIFIER"],
        "CFBundleInfoDictionaryVersion":"6.0","CFBundlePackageType":if e.extension{"XPC!"}else{"APPL"},
        "CFBundleDevelopmentRegion":b.p.region,"CFBundleShortVersionString":s["MARKETING_VERSION"],"CFBundleVersion":s["CURRENT_PROJECT_VERSION"],
        "CFBundleSupportedPlatforms":[family(b.t.device)],"MinimumOSVersion":s["IPHONEOS_DEPLOYMENT_TARGET"],"UIDeviceFamily":families});
    v.as_object_mut()
        .ok_or("Invalid app property list")?
        .extend(props.object()?.clone());
    if !e.extension {
        v["LSRequiresIPhoneOS"] = json!(true)
    }
    for (k, x) in s {
        let Some(key) = k.strip_prefix("INFOPLIST_KEY_") else {
            continue;
        };
        match key {
            "UIApplicationSceneManifest_Generation" => {
                if x == "YES" {
                    v["UIApplicationSceneManifest"] = json!({"UIApplicationSupportsMultipleScenes":true,"UISceneConfigurations":{}})
                }
            }
            "UILaunchScreen_Generation" => {
                if x == "YES" {
                    v["UILaunchScreen"] = json!({})
                }
            }
            "UISupportedInterfaceOrientations" => {
                v[key] = json!(x.split_whitespace().collect::<Vec<_>>())
            }
            _ => {
                v[key] = match x.as_str() {
                    "YES" => json!(true),
                    "NO" => json!(false),
                    _ => json!(x),
                }
            }
        }
    }
    if !e.extension
        && let Some(k) = b.p.config["sourceKey"].as_str()
        && v.get(k).is_some()
    {
        v[k] = json!(b.a.root);
    }
    metadata(&mut v, b.t)?;
    Ok(v)
}
fn resource(
    p: &Path,
    copy: bool,
    omit: &BTreeSet<PathBuf>,
    dest: &Path,
    catalogs: &mut Vec<PathBuf>,
) -> Result<()> {
    let name = child(p)?;
    if omit.contains(p) || name.starts_with('.') {
        return Ok(());
    }
    require!(!p.is_symlink(), "Unsupported linked resource {name}");
    let ext = p.extension().and_then(|s| s.to_str()).unwrap_or("");
    if copy || matches!(ext, "lproj" | "bundle") {
        return clone_tree(p, &dest.join(name));
    }
    match ext {
        "xcassets" | "icon" => catalogs.push(p.to_owned()),
        "xib" | "storyboard" | "xcdatamodeld" | "xcstrings" | "metal" | "mlmodel" => {
            fail!("Unsupported resource compiler for {name}")
        }
        _ if p.is_dir() => {
            for item in listing(p)? {
                resource(&item, false, omit, dest, catalogs)?
            }
        }
        _ => clone_tree(p, &dest.join(name))?,
    }
    Ok(())
}
fn locales(root: &Path, node: &Node, visit: &mut impl FnMut(&Path) -> Result<()>) -> Result<()> {
    for p in listing(root)? {
        if node.excludes.contains(&p)
            || node.resources.iter().any(|(r, _)| r == &p)
            || !p.is_dir()
            || p.is_symlink()
        {
            continue;
        }
        if p.extension().is_some_and(|e| e == "lproj") {
            visit(&p)?
        } else {
            locales(&p, node, visit)?
        }
    }
    Ok(())
}
struct Catalog<'a> {
    name: &'a str,
    dir: &'a Path,
    paths: &'a [PathBuf],
    flags: &'a [String],
    props: &'a Value,
    main: bool,
}
impl Catalog<'_> {
    fn run(&self, b: &Build, symbols: bool) -> Result<Value> {
        let role = if symbols { "symbols" } else { "assets" };
        let generated = self.dir.join("generated");
        let dest = if symbols {
            generated.clone()
        } else {
            self.dir.join("bundle")
        };
        let partial = self.dir.join(format!("{role}.plist"));
        let mut cmd = args![text(&b.t.dir.join("usr/bin/actool"))];
        cmd.extend(self.paths.iter().map(|p| text(p).to_owned()));
        cmd.extend(args![
            "--compile",
            text(&dest),
            "--output-partial-info-plist",
            text(&partial),
            "--compress-pngs",
            "--enable-on-demand-resources",
            if b.a.device && self.main { "YES" } else { "NO" },
            "--development-region",
            &b.p.region,
            "--minimum-deployment-target",
            self.props.field("MinimumOSVersion")?,
            "--platform",
            b.a.sdk()
        ]);
        cmd.extend_from_slice(self.flags);
        if symbols {
            cmd.extend(args![
                "--bundle-identifier",
                self.props.field("CFBundleIdentifier")?,
                "--generate-swift-asset-symbol-extensions",
                "NO",
                "--generate-swift-asset-symbols",
                text(&generated.join("GeneratedAssetSymbols.swift"))
            ]);
        }
        b.t.run(&format!("{role}.{}", self.name), &cmd, &b.a.root)?;
        if partial.is_file() {
            plist(&partial)
        } else {
            Ok(json!({}))
        }
    }
    fn compile(&self, b: &Build, emit: bool) -> Result<Value> {
        let (symbols, archive) = rayon::join(
            || {
                if emit {
                    self.run(b, true).map(|_| ())
                } else {
                    Ok(())
                }
            },
            || self.run(b, false),
        );
        symbols?;
        archive
    }
}
fn app(b: &Build, e: &Entry, dir: &Path) -> Result<()> {
    let dest = dir.join("bundle");
    fs::create_dir(&dest)?;
    let mut props = info(e, b)?;
    let mut catalogs = vec![];
    for path in &e.resources {
        resource(path, false, &BTreeSet::new(), &dest, &mut catalogs)?
    }
    if !e.extension
        && e.settings
            .get("GENERATE_PKGINFO_FILE")
            .is_none_or(|s| s == "YES")
    {
        let signature = props["CFBundleSignature"].as_str().unwrap_or("????");
        require!(
            signature.is_ascii() && signature.len() == 4,
            "Unsupported bundle signature"
        );
        write(&dest.join("PkgInfo"), format!("APPL{signature}"))?;
    }
    if !catalogs.is_empty() {
        let mut flags = vec![];
        for code in props["UIDeviceFamily"].list()? {
            let device = match code.as_u64() {
                Some(1) => "iphone",
                Some(2) => "ipad",
                _ => fail!("Unsupported device family"),
            };
            flags.extend(args!["--target-device", device]);
        }
        if let Some(name) = e
            .settings
            .get("ASSETCATALOG_COMPILER_APPICON_NAME")
            .filter(|s| !s.is_empty())
        {
            flags.extend(args!["--app-icon", name]);
        }
        if e.settings
            .get("ASSETCATALOG_COMPILER_INCLUDE_STICKER_CONTENT")
            .is_some_and(|s| s == "YES")
        {
            let role = e
                .settings
                .get("ASSETCATALOG_COMPILER_TARGET_STICKERS_ICON_ROLE")
                .ok_or("Missing sticker icon role")?;
            flags.extend(args![
                "--include-sticker-content",
                "--stickers-icon-role",
                role
            ]);
        }
        let result = Catalog {
            name: &e.name,
            dir,
            paths: &catalogs,
            flags: &flags,
            props: &props,
            main: !e.extension,
        }
        .compile(b, true)?;
        props
            .as_object_mut()
            .unwrap()
            .extend(result.object()?.clone());
    }
    bundle::store(&dest, &props)
}
fn tree_has_catalog(p: &Path, omit: &BTreeSet<PathBuf>) -> bool {
    if omit.contains(p) {
        return false;
    }
    let Ok(name) = child(p) else { return false };
    if name.starts_with('.') || p.is_symlink() {
        return false;
    }
    let ext = p.extension().and_then(|s| s.to_str()).unwrap_or("");
    if matches!(ext, "xcassets" | "icon") {
        return true;
    }
    if matches!(ext, "lproj" | "bundle") {
        return false;
    }
    if p.is_dir()
        && let Ok(items) = listing(p)
    {
        return items.iter().any(|it| tree_has_catalog(it, omit));
    }
    false
}

pub fn has_catalog(b: &Build, name: &str) -> bool {
    if let Some(n) = b.g.nodes.get(name) {
        if n.language != Language::Swift {
            return false;
        }
        n.resources
            .iter()
            .any(|(p, mode)| mode != "copy" && tree_has_catalog(p, &n.excludes))
    } else if let Ok(e) = b.entry(name) {
        let empty = BTreeSet::new();
        e.resources.iter().any(|p| tree_has_catalog(p, &empty))
    } else {
        false
    }
}

pub fn has_resource_work(b: &Build, name: &str) -> bool {
    if let Some(n) = b.g.nodes.get(name) {
        n.language == Language::Binary || !n.resources.is_empty()
    } else {
        true
    }
}

pub fn emit_accessor_only(b: &Build, name: &str) -> Result<()> {
    let dir = b.resource(name).join("generated");
    fs::create_dir_all(&dir)?;
    if let Some(n) = b.g.nodes.get(name)
        && n.language != Language::Binary
        && !n.resources.is_empty()
    {
        accessor::emit(n, &dir)?;
    }
    Ok(())
}

pub fn resource_slot(b: &Build, name: &str) -> Result<Option<reuse::Slot>> {
    if b.a.reuse {
        cached_resources(b, name)
    } else {
        Ok(None)
    }
}

pub fn prepare_uncached(
    b: &Build,
    name: &str,
    dir: &Path,
    slot: Option<&reuse::Slot>,
) -> Result<()> {
    stage(b, name, dir)?;
    if let Some(slot) = slot {
        slot.stage(b, &[dir.to_path_buf()])?;
    }
    Ok(())
}

pub fn try_restore_resource(
    b: &Build,
    name: &str,
    dir: &Path,
    slot: Option<&reuse::Slot>,
) -> Result<bool> {
    let Some(slot) = slot else {
        return Ok(false);
    };
    let dest = dir.to_path_buf();
    if dest.try_exists()? {
        let tmp = file::unique(&b.work.join("restore"), &format!("res-{name}"));
        fs::create_dir_all(tmp.parent().unwrap())?;
        if slot.restore_into(b, &tmp)? {
            let old = file::unique(&b.work.join("retired"), &format!("res-{name}"));
            fs::create_dir_all(old.parent().unwrap())?;
            fs::rename(&dest, &old)?;
            fs::rename(&tmp, &dest)?;
            return Ok(true);
        }
        return Ok(false);
    }
    slot.restore(b, std::slice::from_ref(&dest))
}

pub fn skeleton_key(b: &Build, res_keys: &Map<String>) -> Result<String> {
    let meta = json!({
        "entries": b.p.entries.iter().map(|e| json!({
            "name": e.name, "path": e.path, "extension": e.extension
        })).collect::<Vec<_>>(),
        "nodes": b.g.nodes.iter().filter(|(_, n)| !n.resources.is_empty() || n.language == Language::Binary).map(|(k, n)| json!({
            "name": k, "bundle": n.bundle, "lang": n.language
        })).collect::<Vec<_>>(),
    });
    hash((&b.t.identity, &b.p.task, &b.a.root, meta, res_keys))
}

pub fn restore_skeleton(b: &Build, skel_key: &str) -> Result<bool> {
    if !b.a.reuse {
        return Ok(false);
    }
    let slot = reuse::Slot::new(format!("skeleton.{}", b.p.task), skel_key)?;
    if !b.app.try_exists()? && slot.restore_into(b, &b.app)? {
        return Ok(true);
    }
    Ok(false)
}

pub fn assemble_and_stage(b: &Build, skel_key: &str) -> Result<()> {
    assemble(b)?;
    if b.a.reuse {
        let slot = reuse::Slot::new(format!("skeleton.{}", b.p.task), skel_key)?;
        slot.stage(b, std::slice::from_ref(&b.app))?;
    }
    Ok(())
}

fn package(b: &Build, n: &Node, dir: &Path) -> Result<()> {
    let dest = dir.join("bundle");
    if dest.try_exists()? {
        fs::remove_dir_all(&dest)?;
    }
    fs::create_dir(&dest)?;
    let acc_swift = dir.join("generated/resource_bundle_accessor.swift");
    let acc_m = dir.join("generated/resource_bundle_accessor.m");
    if !acc_swift.is_file() && !acc_m.is_file() {
        accessor::emit(n, &dir.join("generated"))?;
    }
    let locale = b.pack.docs[&n.owner]["defaultLocalization"].as_str();
    let mut props = json!({"CFBundleIdentifier":format!("{}.{}.resources",n.owner,n.name),"CFBundleName":n.bundle,
        "UIDeviceFamily":[1,2],"CFBundleSupportedPlatforms":[family(b.a.device)],"CFBundlePackageType":"BNDL",
        "CFBundleInfoDictionaryVersion":"6.0","CFBundleDevelopmentRegion":locale.unwrap_or("en"),
        "MinimumOSVersion":b.t.minimum(&n.minimum)?});
    metadata(&mut props, b.t)?;
    bundle::store(&dest, &props)?;
    let mut catalogs = vec![];
    for (path, mode) in &n.resources {
        resource(path, mode == "copy", &n.excludes, &dest, &mut catalogs)?
    }
    if locale.is_some() {
        locales(&n.path, n, &mut |p| clone_tree(p, &dest.join(child(p)?)))?
    }
    if !catalogs.is_empty() {
        let flags = args!["--target-device", "iphone", "--target-device", "ipad"];
        Catalog {
            name: &n.name,
            dir,
            paths: &catalogs,
            flags: &flags,
            props: &props,
            main: false,
        }
        .compile(b, n.language == Language::Swift)?;
    }
    Ok(())
}
fn binary(b: &Build, n: &Node, dir: &Path) -> Result<()> {
    let root = n.framework(b.a)?;
    let name = n.name.as_str();
    let image = root.join(name);
    let command = args!["/usr/bin/file", "-b", text(&image)];
    let kind = String::from_utf8(b.t.run(&format!("inspect.{name}"), &command, &b.a.root)?)?;
    let dynamic = kind.contains("dynamically linked shared library");
    require!(
        dynamic || kind.contains("ar archive"),
        "Unexpected binary kind for {name}"
    );
    let framework = dir.join("input");
    clone_tree(&root, &framework)?;
    let slice = framework.join(name);
    if kind.contains("universal binary") {
        b.t.run(
            &format!("thin.{name}"),
            &args![fixed;
                text(&b.t.bin.join("lipo")),
                text(&image),
                "-thin",
                "arm64",
                "-output",
                text(&slice)
            ],
            dir,
        )?;
    }
    let mut items = vec![];
    for f in listing(&framework)? {
        let k = child(&f)?;
        if k == name
            || matches!(
                k,
                "Headers" | "PrivateHeaders" | "Modules" | ".DS_Store" | ".git" | "_CodeSignature"
            )
            || k.ends_with(".tbd")
        {
            continue;
        }
        items.push(f);
    }
    if !dynamic && items.iter().all(|p| p.ends_with("Info.plist")) {
        return Ok(());
    }
    require!(
        items.iter().any(|p| p.ends_with("Info.plist")),
        "Missing framework metadata for {name}"
    );
    let runtime = dir.join("embed");
    fs::create_dir(&runtime)?;
    for src in items {
        require!(!src.is_symlink(), "Unexpected framework link");
        clone_tree(&src, &runtime.join(child(&src)?))?;
    }
    let lib = if dynamic {
        let result =
            b.t.command(&args![fixed; "/usr/bin/codesign", "-d", text(&slice)])
                .output()?;
        if result.status.success() {
            slice.clone()
        } else {
            require!(
                String::from_utf8_lossy(&result.stderr).contains("not signed at all"),
                "Unexpected signing state for {name}"
            );
            let out = dir.join("stripped");
            b.t.run(
                &format!("strip.{name}"),
                &args![fixed;
                    text(&b.t.bin.join("strip")),
                    "-D",
                    "-S",
                    "-x",
                    "-o",
                    text(&out),
                    text(&slice)
                ],
                dir,
            )?;
            out
        }
    } else {
        let target = b.t.target("100.0")?;
        let stub = dir.join(target.split("-ios").next().ok_or("Missing target OS")?);
        let obj = stub.with_extension("o");
        let clang = b.t.bin.join("clang");
        b.t.run(
            &format!("empty.{name}"),
            &args![fixed;
                text(&clang),
                "-isysroot",
                text(&b.t.sdk),
                "-x",
                "c",
                "-c",
                "/dev/null",
                "-target",
                &target,
                "-o",
                text(&obj)
            ],
            dir,
        )?;
        b.t.run(
            &format!("wrapper.{name}"),
            &args![fixed;
                text(&clang),
                "-isysroot",
                text(&b.t.sdk),
                "-dynamiclib",
                "-Xlinker",
                "-adhoc_codesign",
                "-target",
                &target,
                "-install_name",
                format!("@rpath/{name}.framework/{name}"),
                "-o",
                text(&stub),
                text(&obj)
            ],
            dir,
        )?;
        stub
    };
    let out = runtime.join(name);
    b.t.run(
        &format!("embed.{name}"),
        &args![fixed;
            text(&b.t.bin.join("lipo")),
            "-create",
            "-output",
            text(&out),
            text(&lib)
        ],
        dir,
    )?;
    fs::set_permissions(out, fs::Permissions::from_mode(0o755))?;
    if lib != slice {
        fs::remove_file(lib)?
    }
    Ok(())
}
fn cached_resources(b: &Build, name: &str) -> Result<Option<reuse::Slot>> {
    let mut sources = Vec::new();
    let plan = if let Some(n) = b.g.nodes.get(name) {
        if n.language == Language::Binary {
            // Include the selected slice, even for a local package.
            sources.push(n.framework(b.a)?);
        } else if !n.resources.is_empty() {
            sources.extend(n.resources.iter().map(|(p, _)| p.clone()));
            if b.pack.docs[&n.owner]["defaultLocalization"].is_string() {
                locales(&n.path, n, &mut |p| {
                    sources.push(p.to_owned());
                    Ok(())
                })?;
            }
        } else {
            return Ok(None);
        }
        hash((n, &b.pack.docs[&n.owner]))?
    } else {
        let e = b.entry(name)?;
        sources.extend(e.resources.iter().cloned());
        if let Some(p) = e.settings.get("INFOPLIST_FILE").filter(|p| !p.is_empty()) {
            sources.push(inside(&b.a.root, p)?);
        }
        hash(e)?
    };
    let use_cache = b.a.reuse && !b.a.cold && !b.a.repair;
    let files = sources
        .into_iter()
        .map(|p| Ok((b.gen_cache.outputs(&p, use_cache)?, p)))
        .collect::<Result<Vec<_>>>()?;
    Ok(Some(reuse::Slot::new(
        format!("resources.{name}"),
        (
            &b.t.identity,
            &b.a.root,
            &b.work,
            &b.p.region,
            &b.p.config["sourceKey"],
            &b.p.config["canonicalSources"],
            &b.p.config["unifySimDebugTarget"],
            &b.p.config["simulatorLayout"],
            plan,
            files,
        ),
    )?))
}

#[allow(dead_code)]
pub fn prepare(b: &Build, name: &str, dir: &Path) -> Result<bool> {
    let Some(slot) = (if b.a.reuse {
        cached_resources(b, name)?
    } else {
        None
    }) else {
        stage(b, name, dir)?;
        return Ok(false);
    };
    let dest = dir.to_path_buf();
    if slot.restore(b, std::slice::from_ref(&dest))? {
        return Ok(true);
    }
    stage(b, name, dir)?;
    slot.stage(b, &[dest])?;
    Ok(false)
}
fn stage(b: &Build, name: &str, dir: &Path) -> Result<()> {
    fs::create_dir_all(dir.join("generated"))?;
    if let Some(n) = b.g.nodes.get(name) {
        if n.language == Language::Binary {
            binary(b, n, dir)?
        } else if !n.resources.is_empty() {
            package(b, n, dir)?
        }
    } else {
        app(b, b.entry(name)?, dir)?
    }
    Ok(())
}
pub fn assemble(b: &Build) -> Result<()> {
    for e in &b.p.entries {
        let dest = if e.extension {
            b.app.join(&e.path)
        } else {
            b.app.clone()
        };
        if e.extension {
            fs::create_dir_all(dest.parent().unwrap())?
        }
        clone_tree(&b.resource(&e.name).join("bundle"), &dest)?;
        for k in &b.g.entries[&e.name] {
            let n = &b.g.nodes[k];
            if !n.resources.is_empty() {
                clone_tree(
                    &b.resource(k).join("bundle"),
                    &dest.join(format!("{}.bundle", n.bundle)),
                )?
            }
        }
    }
    for (k, n) in &b.g.nodes {
        let src = b.resource(k).join("embed");
        if n.language == Language::Binary && src.is_dir() {
            let dir = b.app.join("Frameworks");
            fs::create_dir_all(&dir)?;
            clone_tree(&src, &dir.join(format!("{k}.framework")))?;
        }
    }
    bundle::modes(&b.app)
}
