//! Explicit and synchronized native targets, including their configuration inputs.
use super::*;
use std::collections::BTreeSet;

#[derive(Debug, Serialize)]
pub struct Entry {
    pub name: String,
    pub settings: Map<String>,
    pub products: Vec<(Option<String>, String)>,
    pub sources: Vec<PathBuf>,
    pub resources: Vec<PathBuf>,
    pub path: PathBuf,
    pub extension: bool,
}
pub struct Project {
    pub config: Value,
    pub task: String,
    pub product: String,
    pub region: String,
    pub entries: Vec<Entry>,
    pub packages: Map<PathBuf>,
    pub remote: Map<(String, Value)>,
    pub inputs: BTreeSet<PathBuf>,
}
impl Project {
    pub fn description(&self) -> &Value {
        &self.config["targets"][&self.task]
    }
    pub fn canonical(&self) -> bool {
        self.config["canonicalSources"] == true
    }
}
pub fn expand(input: &str, fields: &Map<String>) -> Result<String> {
    let mut value = input.to_owned();
    for _ in 0..=32 {
        let mut result = String::new();
        let mut rest = value.as_str();
        let mut found = false;
        while let Some(i) = rest.find('$') {
            result.push_str(&rest[..i]);
            let tail = &rest[i + 1..];
            let close = match tail.as_bytes().first() {
                Some(b'(') => ')',
                Some(b'{') => '}',
                _ => {
                    result.push('$');
                    rest = tail;
                    continue;
                }
            };
            if tail[1..]
                .split(close)
                .next()
                .is_some_and(|s| s.contains("$(") || s.contains("${"))
            {
                result.push('$');
                rest = tail;
                continue;
            }
            let (key, after) = tail[1..]
                .split_once(close)
                .ok_or("Unterminated configuration variable")?;
            require!(
                !key.contains(['$', ':']),
                "Unsupported configuration substitution: {key}"
            );
            if let Some(replacement) = fields.get(key) {
                result.push_str(replacement)
            }
            rest = after;
            found = true;
        }
        if !found {
            return Ok(value);
        }
        result.push_str(rest);
        require!(result.len() < 1024 * 1024, "Oversized configuration value");
        value = result;
    }
    fail!("Recursive configuration variable")
}
fn xcconfig(
    path: &Path,
    fields: &mut Map<String>,
    root: &Path,
    stack: &mut BTreeSet<PathBuf>,
    inputs: &mut BTreeSet<PathBuf>,
) -> Result<()> {
    require!(
        stack.len() < 64 && stack.insert(path.to_owned()),
        "Circular configuration include: {}",
        path.display()
    );
    inputs.insert(path.to_owned());
    for line in fs::read_to_string(path)?.replace("\\\n", "").lines() {
        let line = line.split("//").next().unwrap().trim();
        if line.is_empty() {
            continue;
        }
        if let Some(inc) = line.strip_prefix("#include") {
            let optional = inc.starts_with('?');
            let quoted = inc.trim_start_matches('?').trim();
            let rel = quoted
                .strip_prefix('"')
                .and_then(|s| s.strip_suffix('"'))
                .ok_or("Invalid configuration include")?;
            let file = inside(root, path.parent().unwrap().join(expand(rel, fields)?))?;
            inputs.insert(file.clone());
            if !optional || file.try_exists()? {
                xcconfig(&file, fields, root, stack, inputs)?
            }
            continue;
        }
        let end = line
            .find(['[', '='])
            .ok_or("Expected configuration assignment")?;
        let key = line[..end].trim();
        require!(
            !key.is_empty() && ident(key) == key,
            "Invalid configuration setting"
        );
        let mut tail = &line[end..];
        if let Some(cond) = tail.strip_prefix("[sdk=") {
            let (pattern, more) = cond.split_once(']').ok_or("Unterminated SDK condition")?;
            tail = more.trim();
            let value = fields["SDK_NAME"].as_str();
            require!(
                !pattern.trim_end_matches('*').contains(['*', '?', '[']),
                "Unsupported SDK condition"
            );
            if !pattern
                .strip_suffix('*')
                .map_or(value == pattern, |prefix| value.starts_with(prefix))
            {
                continue;
            }
        }
        let val = tail
            .strip_prefix('=')
            .ok_or("Unsupported configuration condition")?
            .trim();
        fields.insert(
            key.to_owned(),
            val.replace("$(inherited)", fields.get(key).map_or("", String::as_str)),
        );
    }
    stack.remove(path);
    Ok(())
}
fn scan(
    folder: &Path,
    dir: &Path,
    omit: &Set,
    sources: &mut Vec<PathBuf>,
    resources: &mut Vec<PathBuf>,
) -> Result<()> {
    for p in listing(dir)? {
        if child(&p)?.starts_with('.') || omit.contains(text(p.strip_prefix(folder)?)) {
            continue;
        }
        require!(!p.is_symlink(), "Unexpected link: {}", p.display());
        match p.extension().and_then(|s| s.to_str()).unwrap_or("") {
            "xcassets" | "icon" => resources.push(p),
            _ if p.is_dir() => scan(folder, &p, omit, sources, resources)?,
            "swift" => sources.push(p),
            "entitlements" | "md" | "xcconfig" => (),
            _ => resources.push(p),
        }
    }
    Ok(())
}
struct Reader<'a> {
    args: &'a Args,
    tools: &'a Tools,
    objects: &'a Value,
    pbx: &'a Value,
    files: Map<PathBuf>,
    seen: Set,
}
impl Reader<'_> {
    fn paths(&mut self, key: &str, parent: &Path) -> Result<()> {
        let node = &self.objects[key];
        let base = match node["sourceTree"].as_str().unwrap_or("<group>") {
            "BUILT_PRODUCTS_DIR" => return Ok(()),
            "<group>" => parent,
            "SOURCE_ROOT" => &self.args.root,
            other => fail!("Unsupported source tree {other}"),
        };
        require!(
            !self.files.contains_key(key),
            "Duplicate group or file: {key}"
        );
        let path = inside(
            &self.args.root,
            base.join(node["path"].as_str().unwrap_or("")),
        )?;
        self.files.insert(key.to_owned(), path.clone());
        for child in node.many("children")? {
            self.paths(child.string()?, &path)?
        }
        Ok(())
    }
    fn file(&self, key: &str) -> Result<&PathBuf> {
        self.files
            .get(key)
            .ok_or_else(|| format!("Missing project file {key}").into())
    }
    fn settings(&self, target: &Value, inputs: &mut BTreeSet<PathBuf>) -> Result<Map<String>> {
        let name = target.field("name")?;
        let root = &self.args.root;
        let mut fields = Map::new();
        for (k, v) in [
            ("TARGET_NAME", name),
            ("CONFIGURATION", self.args.conf()),
            ("SRCROOT", text(root)),
            ("PROJECT_DIR", text(root)),
            ("PLATFORM_NAME", self.args.sdk()),
            ("ARCHS", "arm64"),
            ("CURRENT_ARCH", "arm64"),
        ] {
            fields.insert(k.into(), v.into());
        }
        fields.insert(
            "SDK_NAME".into(),
            format!("{}{}", self.args.sdk(), self.tools.version),
        );
        for owner in [self.pbx, target] {
            let list = &self.objects[owner.field("buildConfigurationList")?];
            let ids = list["buildConfigurations"].strings()?;
            let mut matches = ids
                .iter()
                .map(|s| &self.objects[s])
                .filter(|v| v["name"] == self.args.conf());
            let config = matches.next().ok_or("Missing configuration")?;
            require!(matches.next().is_none(), "Ambiguous configuration");
            if let Some(k) = config["baseConfigurationReference"].as_str() {
                xcconfig(
                    self.file(k)?,
                    &mut fields,
                    root,
                    &mut BTreeSet::new(),
                    inputs,
                )?;
            }
            for (k, v) in config["buildSettings"].object()? {
                require!(!k.contains('['), "Unsupported conditional setting {k}");
                let value = if v.is_array() {
                    v.strings()?.join(" ")
                } else {
                    v.string()?.to_owned()
                };
                fields.insert(
                    k.clone(),
                    value.replace("$(inherited)", fields.get(k).map_or("", String::as_str)),
                );
            }
        }
        for (k, v) in [
            ("PRODUCT_NAME", name),
            ("SWIFT_VERSION", "5.0"),
            ("TARGETED_DEVICE_FAMILY", "1,2"),
            ("MARKETING_VERSION", "1.0"),
            ("CURRENT_PROJECT_VERSION", "1"),
            ("LD_RUNPATH_SEARCH_PATHS", "@executable_path/Frameworks"),
            ("EXECUTABLE_NAME", "$(PRODUCT_NAME)"),
            ("PRODUCT_MODULE_NAME", "$(PRODUCT_NAME)"),
        ] {
            fields.entry(k.into()).or_insert_with(|| v.to_owned());
        }
        fields
            .iter()
            .map(|(k, v)| Ok((k.clone(), expand(v, &fields)?)))
            .collect()
    }
    fn add(&mut self, key: &str, project: &mut Project) -> Result<()> {
        let objects = self.objects;
        let target = &objects[key];
        let name = target.field("name")?.to_owned();
        require!(
            self.seen.insert(name.clone())
                && label(&name)? == ident(&name)
                && !name.as_bytes()[0].is_ascii_digit(),
            "Invalid or repeated target: {name}"
        );
        let kind = target
            .field("productType")?
            .rsplit(".product-type.")
            .next()
            .unwrap();
        let extension = kind.starts_with("app-extension");
        require!(
            (kind == "application" || extension)
                && project.entries.is_empty() != extension
                && target.many("buildRules")?.is_empty(),
            "Unsupported target: {name}"
        );
        let settings = self.settings(target, &mut project.inputs)?;
        for key in [
            "OTHER_SWIFT_FLAGS",
            "OTHER_LDFLAGS",
            "SWIFT_OBJC_BRIDGING_HEADER",
            "OTHER_CFLAGS",
            "EXCLUDED_SOURCE_FILE_NAMES",
            "INCLUDED_SOURCE_FILE_NAMES",
            "MODULEMAP_FILE",
        ] {
            require!(
                settings.get(key).is_none_or(|s| s.trim().is_empty()),
                "Unsupported {key} on {name}"
            );
        }
        for key in ["IPHONEOS_DEPLOYMENT_TARGET", "PRODUCT_BUNDLE_IDENTIFIER"] {
            require!(
                settings.get(key).is_some_and(|s| !s.is_empty()),
                "Missing {key} on {name}"
            );
        }
        let filename = objects[target.field("productReference")?].field("path")?;
        let suffix = if extension { "appex" } else { "app" };
        require!(
            filename == format!("{name}.{suffix}")
                && settings["PRODUCT_NAME"] == name
                && settings["PRODUCT_MODULE_NAME"] == name
                && settings["EXECUTABLE_NAME"] == name,
            "Unsupported product name on {name}"
        );
        let path = if extension {
            Path::new("PlugIns").join(filename)
        } else {
            PathBuf::new()
        };
        let mut sources = vec![];
        let mut resources = vec![];
        let mut products = vec![];
        let mut copies = Set::new();
        let product_ids = target.many("packageProductDependencies")?;
        for id in product_ids {
            let item = &objects[id.string()?];
            let owner = item["package"]
                .as_str()
                .and_then(|p| project.remote.get(p))
                .map(|x| x.0.clone());
            products.push((owner, item.field("productName")?.to_owned()));
        }
        for phase in target["buildPhases"].list()? {
            let data = &objects[phase.string()?];
            let typ = data.field("isa")?;
            require!(
                matches!(
                    typ,
                    "PBXSourcesBuildPhase"
                        | "PBXResourcesBuildPhase"
                        | "PBXFrameworksBuildPhase"
                        | "PBXCopyFilesBuildPhase"
                ),
                "Unsupported phase {typ} on {name}"
            );
            for f in data["files"].list()? {
                let item = &objects[f.string()?];
                match typ {
                    "PBXCopyFilesBuildPhase"
                        if data["dstSubfolderSpec"] == "13" || data["dstSubfolderSpec"] == 13 =>
                    {
                        copies.insert(item.field("fileRef")?.to_owned());
                    }
                    "PBXFrameworksBuildPhase" if product_ids.contains(&item["productRef"]) => (),
                    "PBXSourcesBuildPhase" | "PBXResourcesBuildPhase"
                        if item["settings"].is_null() =>
                    {
                        let p = self.file(item.field("fileRef")?)?.clone();
                        if typ == "PBXSourcesBuildPhase" {
                            sources.push(p)
                        } else {
                            resources.push(p)
                        }
                    }
                    _ => fail!("Unsupported input on {name} in {typ}"),
                }
            }
        }
        for group in target.many("fileSystemSynchronizedGroups")? {
            let group = group.string()?;
            let folder = self.file(group)?;
            project.inputs.insert(folder.clone());
            let mut omit = Set::new();
            for ex in objects[group].many("exceptions")? {
                let item = &objects[ex.string()?];
                if item["target"] == key {
                    require!(
                        item.object()?.keys().all(|k| matches!(
                            k.as_str(),
                            "target" | "isa" | "membershipExceptions"
                        )),
                        "Unsupported synchronized exception"
                    );
                    omit.extend(item["membershipExceptions"].strings()?);
                }
            }
            scan(folder, folder, &omit, &mut sources, &mut resources)?;
        }
        require!(
            !sources.is_empty()
                && sources
                    .iter()
                    .all(|p| p.extension().is_some_and(|x| x == "swift")),
            "Expected Swift sources on {name}"
        );
        if let Some(file) = settings.get("INFOPLIST_FILE").filter(|p| !p.is_empty()) {
            project.inputs.insert(inside(&self.args.root, file)?);
        }
        project
            .inputs
            .extend(sources.iter().chain(&resources).cloned());
        project.entries.push(Entry {
            name,
            settings,
            products,
            sources,
            resources,
            path,
            extension,
        });
        for dependency in target.many("dependencies")? {
            let child = objects[dependency.string()?].field("target")?;
            require!(
                copies.remove(objects[child].field("productReference")?),
                "Unsupported embedded dependency"
            );
            self.add(child, project)?;
        }
        require!(copies.is_empty(), "Missing embedded target");
        Ok(())
    }
}

impl Project {
    pub fn load(args: &Args, tools: &Tools) -> Result<Self> {
        let doc = plist(&args.project.join("project.pbxproj"))?;
        let objects = &doc["objects"];
        let pbx = &objects[doc.field("rootObject")?];
        let mut r = Reader {
            args,
            tools,
            objects,
            pbx,
            files: Map::new(),
            seen: Set::new(),
        };
        r.paths(pbx.field("mainGroup")?, &args.root)?;
        let mut packages = Map::new();
        let mut remote = Map::new();
        for id in pbx.many("packageReferences")? {
            let key = id.string()?;
            let pkg = &objects[key];
            match pkg.field("isa")? {
                "XCLocalSwiftPackageReference" => {
                    let path = inside(&args.root, pkg.field("relativePath")?)?;
                    let id = child(&path)?.to_lowercase();
                    require!(
                        packages.insert(id.clone(), path).is_none(),
                        "Duplicate package: {id}"
                    );
                }
                "XCRemoteSwiftPackageReference" => {
                    let end = pkg
                        .field("repositoryURL")?
                        .trim_end_matches('/')
                        .rsplit('/')
                        .next()
                        .unwrap();
                    let owner = label(end.strip_suffix(".git").unwrap_or(end))?.to_lowercase();
                    remote.insert(key.to_owned(), (owner, pkg["requirement"].clone()));
                }
                _ => fail!("Unknown package reference"),
            }
        }
        let config: Value = if let Some(path) = &args.config {
            read(path)?
        } else {
            Value::Null
        };
        let (task, product) = if args.config.is_some() {
            require!(
                args.project.file_stem().and_then(|v| v.to_str()) == config["project"].as_str(),
                "Configured project differs from -project"
            );
            let mut wanted = config["targets"].object()?.iter().filter(|(k, t)| {
                args.scheme
                    .as_ref()
                    .map_or(*k == "app", |s| t["scheme"] == s.as_str())
            });
            let (k, t) = wanted.next().ok_or("Unknown configured scheme")?;
            require!(wanted.next().is_none(), "Ambiguous scheme");
            (label(k)?.to_owned(), Some(t.field("product")?.to_owned()))
        } else {
            ("app".into(), args.scheme.clone())
        };
        let ids = pbx["targets"].strings()?;
        let mut candidates = ids.iter().filter(|k| {
            objects[*k]["productType"]
                .as_str()
                .is_some_and(|s| s.ends_with(".application"))
                && product
                    .as_ref()
                    .is_none_or(|p| objects[*k]["name"] == p.as_str())
        });
        let main = candidates.next().ok_or("Missing application target")?;
        require!(
            candidates.next().is_none(),
            "Select one application with -scheme"
        );
        let product = objects[main].field("name")?.into();
        let mut inputs = BTreeSet::from([args.project.clone()]);
        inputs.extend(packages.values().cloned());
        let mut project = Self {
            config,
            task,
            product,
            region: pbx.field("developmentRegion")?.into(),
            entries: vec![],
            packages,
            remote,
            inputs,
        };
        r.add(main, &mut project)?;
        if args.config.is_some() {
            let declared: Set = project.description()["entry"]
                .strings()?
                .into_iter()
                .collect();
            require!(
                declared == r.seen,
                "Entry targets differ from the configuration"
            );
            if project.canonical() {
                require!(
                    project.config["sourceEnvironment"]
                        .as_str()
                        .is_some_and(|s| !s.is_empty()),
                    "Virtual paths need a source environment key"
                );
            }
        }
        Ok(project)
    }
}
#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn expansion_is_bounded() {
        let f = Map::from([("A".into(), "$(B)".into()), ("B".into(), "ok".into())]);
        assert_eq!(expand("$(A) $", &f).unwrap(), "ok $");
        assert!(expand("$(A)", &Map::from([("A".into(), "$(A)".into())])).is_err());
    }
}
