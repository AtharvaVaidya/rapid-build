//! The edges carry dependency order as well as reachability. Both affect link output.
use super::*;
use std::collections::BTreeSet;
#[derive(Debug, PartialEq, Eq, Clone, Copy, Serialize)]
pub enum Language {
    Swift,
    Clang,
    Binary,
}
#[derive(Debug, Serialize)]
pub struct Node {
    pub name: String,
    pub module: String,
    pub owner: String,
    pub bundle: String,
    pub base: PathBuf,
    pub path: PathBuf,
    pub deps: Vec<String>,
    pub sources: Vec<PathBuf>,
    pub resources: Vec<(PathBuf, String)>,
    pub headers: Option<PathBuf>,
    pub language: Language,
    pub traits: Set,
    pub spec: Value,
    pub settings: Map<Vec<(String, Value)>>,
    pub minimum: String,
    pub dialect: String,
    pub excludes: BTreeSet<PathBuf>,
}
pub struct Graph {
    pub nodes: Map<Node>,
    pub order: Vec<String>,
    pub entries: Map<Vec<String>>,
    pub closure: Map<Vec<String>>,
}
fn conditions(v: &Value, traits: &Set, args: &Args) -> Result<bool> {
    if v.is_null() {
        return Ok(true);
    }
    require!(
        v.object()?
            .keys()
            .all(|k| matches!(k.as_str(), "platformNames" | "config" | "traits")),
        "Unsupported condition"
    );
    let p = v.many("platformNames")?;
    Ok((p.is_empty() || p.iter().any(|p| p == "ios"))
        && (v["config"].is_null() || v["config"] == args.conf().to_lowercase())
        && v.many("traits")?
            .iter()
            .all(|s| s.as_str().is_some_and(|k| traits.contains(k))))
}
fn defaults(doc: &Value) -> Result<Set> {
    let mut choices = Map::new();
    for t in doc.many("traits")? {
        choices.insert(t.field("name")?.into(), t["enabledTraits"].strings()?);
    }
    let mut enabled = Set::new();
    let mut pending = choices.get("default").cloned().unwrap_or_default();
    while let Some(k) = pending.pop() {
        if enabled.insert(k.clone()) {
            pending.extend_from_slice(choices.get(&k).ok_or("Unknown trait")?);
        }
    }
    Ok(enabled)
}
fn discover(path: &Path, omit: &BTreeSet<PathBuf>, files: &mut BTreeSet<PathBuf>) -> Result<()> {
    if omit.contains(path) {
        return Ok(());
    }
    let ext = path.extension().and_then(|s| s.to_str()).unwrap_or("");
    if path.is_symlink() {
        require!(ext == "h", "Source link in {}", path.display());
        return Ok(());
    }
    if path.is_dir() {
        for f in listing(path)? {
            if child(&f)?.starts_with('.')
                || matches!(
                    f.extension().and_then(|s| s.to_str()),
                    Some("xcodeproj" | "xcassets" | "xcframework" | "lproj")
                )
            {
                continue;
            }
            discover(&f, omit, files)?;
        }
    } else if matches!(
        ext,
        "swift" | "m" | "mm" | "c" | "cc" | "cpp" | "cxx" | "S" | "s"
    ) {
        require!(path.is_file(), "Missing source {}", path.display());
        files.insert(path.to_owned());
    }
    Ok(())
}
impl Node {
    pub fn flags(&self, tool: &str) -> &[(String, Value)] {
        self.settings.get(tool).map_or(&[], Vec::as_slice)
    }
    pub fn framework(&self, args: &Args) -> Result<PathBuf> {
        let root = if self.spec["path"].is_string() {
            self.path.clone()
        } else {
            args.mirror
                .as_ref()
                .ok_or("Missing package artifacts")?
                .join("artifacts")
                .join(&self.owner)
                .join(&self.name)
                .join(format!("{}.xcframework", self.name))
        };
        require!(root.canonicalize()? == root, "Unexpected framework link");
        let info = plist(&root.join("Info.plist"))?;
        let mut choices = info["AvailableLibraries"].list()?.iter().filter(|row| {
            row["SupportedPlatform"] == "ios"
                && (if args.device {
                    row["SupportedPlatformVariant"].is_null()
                } else {
                    row["SupportedPlatformVariant"] == "simulator"
                })
                && row["SupportedArchitectures"]
                    .as_array()
                    .is_some_and(|a| a.iter().any(|s| s == "arm64"))
        });
        let variant = choices
            .next()
            .ok_or_else(|| format!("Missing framework slice for {}", self.name))?;
        let p = inside(
            &root,
            Path::new(variant.field("LibraryIdentifier")?).join(variant.field("LibraryPath")?),
        )?;
        require!(
            choices.next().is_none()
                && child(&p)? == format!("{}.framework", self.name)
                && p.join(&self.name).is_file(),
            "Unexpected framework for {}",
            self.name
        );
        Ok(p)
    }
    fn discover(&mut self, args: &Args) -> Result<()> {
        let spec = &self.spec;
        require!(
            spec.many("pluginUsages")?.is_empty(),
            "Package plugins are unsupported: {}",
            self.name
        );
        match spec.field("type")? {
            "binary" => {
                self.language = Language::Binary;
                return Ok(());
            }
            "regular" => (),
            t => fail!("Unsupported package target type: {t}"),
        }
        for rule in spec.many("resources")? {
            let (kind, data) = rule["rule"].one()?;
            require!(
                matches!(kind, "copy" | "process") && data.object()?.is_empty(),
                "Unsupported resource rule in {}",
                self.name
            );
            let file = inside(&self.path, rule.field("path")?)?;
            require!(file.try_exists()?, "Missing resource: {}", file.display());
            self.resources.push((file, kind.into()));
        }
        for p in spec.many("exclude")? {
            self.excludes.insert(inside(&self.path, p.string()?)?);
        }
        let mut ignored = self.excludes.clone();
        ignored.extend(self.resources.iter().map(|(p, _)| p.clone()));
        let mut files = BTreeSet::new();
        let src = spec.many("sources")?;
        if src.is_empty() {
            discover(&self.path, &ignored, &mut files)?
        }
        for s in src {
            discover(&inside(&self.path, s.string()?)?, &ignored, &mut files)?
        }
        let swift = files
            .iter()
            .filter(|p| p.extension().is_some_and(|s| s == "swift"))
            .count();
        require!(
            !files.is_empty() && (swift == 0 || swift == files.len()),
            "Empty or mixed-language target: {}",
            self.name
        );
        self.sources = files.into_iter().collect();
        if swift == 0 {
            self.language = Language::Clang;
            self.headers = Some(inside(
                &self.path,
                spec["publicHeadersPath"].as_str().unwrap_or("include"),
            )?);
        }
        for setting in spec.many("settings")? {
            if conditions(&setting["condition"], &self.traits, args)? {
                let (k, detail) = setting["kind"].one()?;
                self.settings
                    .entry(setting.field("tool")?.to_owned())
                    .or_default()
                    .push((k.into(), detail["_0"].clone()));
            }
        }
        Ok(())
    }
}
struct Resolver<'a> {
    args: &'a Args,
    p: &'a Packages,
    active: Set,
    nodes: Map<Node>,
    order: Vec<String>,
}
fn named<'a>(doc: &'a Value, key: &str, name: &str) -> Result<&'a Value> {
    let mut rows = doc[key].list()?.iter().filter(|r| r["name"] == name);
    let v = rows
        .next()
        .ok_or_else(|| format!("Missing {key} entry for {name}"))?;
    require!(rows.next().is_none(), "Duplicate {key} entry for {name}");
    Ok(v)
}
impl Resolver<'_> {
    fn product<'a>(
        &mut self,
        package: Option<&str>,
        product: &str,
        choices: impl Iterator<Item = &'a String>,
    ) -> Result<Vec<String>> {
        let owner = if let Some(name) = package {
            name.to_lowercase()
        } else {
            let mut options = choices
                .filter(|k| {
                    self.p
                        .docs
                        .get(*k)
                        .is_some_and(|d| named(d, "products", product).is_ok())
                })
                .cloned()
                .collect::<Set>();
            require!(options.len() == 1, "Ambiguous or missing product {product}");
            options.pop_first().unwrap()
        };
        let item = named(
            self.p
                .docs
                .get(&owner)
                .ok_or_else(|| format!("Unpinned package: {owner}"))?,
            "products",
            product,
        )?;
        require!(
            item["type"]["library"].is_array()
                && !item["type"]["library"]
                    .list()?
                    .iter()
                    .any(|v| v == "dynamic"),
            "Unsupported product linkage for {product}"
        );
        let names = item["targets"].strings()?;
        for name in &names {
            self.visit(&owner, name)?
        }
        Ok(names)
    }
    fn visit(&mut self, owner: &str, name: &str) -> Result<()> {
        label(name)?;
        if let Some(node) = self.nodes.get(name) {
            require!(node.owner == owner, "Ambiguous module {name}");
            return Ok(());
        }
        require!(self.active.insert(name.into()), "Package cycle at {name}");
        let doc = self
            .p
            .docs
            .get(owner)
            .ok_or_else(|| format!("Unresolved package: {owner}"))?;
        let spec = named(doc, "targets", name)?;
        let base = self.p.dirs[owner].clone();
        let path = inside(
            &base,
            spec["path"]
                .as_str()
                .map(PathBuf::from)
                .unwrap_or_else(|| Path::new("Sources").join(name)),
        )?;
        let traits = defaults(doc)?;
        let mut choices = Map::new();
        let mut deps = vec![];
        for dep in doc["dependencies"].list()? {
            let (kind, rows) = dep.one()?;
            let [row] = rows.list()? else {
                fail!("Expected one dependency")
            };
            let id = row.field("identity")?;
            require!(
                row["traits"].is_null() || row["traits"] == json!([{"name":"default"}]),
                "Unsupported trait override for {id}"
            );
            if kind == "sourceControl"
                && let Some(pin) = self.p.pins.get(id)
            {
                require!(
                    packages::matches(&row["requirement"], pin)?,
                    "Stale pin for {id}"
                );
            }
            let key = row["nameForTargetDependencyResolutionOnly"]
                .as_str()
                .unwrap_or(id)
                .to_lowercase();
            require!(
                choices.insert(key, id.to_owned()).is_none(),
                "Duplicate dependency {id}"
            );
        }
        for dep in spec.many("dependencies")? {
            let (kind, detail) = dep.one()?;
            let detail = detail.list()?;
            require!(
                detail.len() == if kind == "product" { 4 } else { 2 },
                "Unexpected target dependency"
            );
            if !conditions(detail.last().unwrap(), &traits, self.args)? {
                continue;
            }
            let other = detail[0].string()?;
            if kind == "target" || kind == "byName" && named(doc, "targets", other).is_ok() {
                self.visit(owner, other)?;
                deps.push(other.to_owned());
            } else if matches!(kind, "product" | "byName") {
                let pkg = if kind == "product" {
                    require!(detail[2].is_null(), "Module aliases are unsupported");
                    if let Some(id) = detail[1].as_str() {
                        Some(
                            choices
                                .get(&id.to_lowercase())
                                .ok_or_else(|| format!("Unknown package {id}"))?
                                .as_str(),
                        )
                    } else {
                        None
                    }
                } else {
                    None
                };
                deps.extend(self.product(pkg, other, choices.values())?);
            } else {
                fail!("Unknown dependency type {kind}")
            }
        }
        let mut seen = Set::new();
        deps.retain(|k| seen.insert(k.clone()));
        let minimum = doc
            .many("platforms")?
            .iter()
            .find(|p| p["platformName"] == "ios")
            .map(|p| p.field("version"))
            .transpose()?
            .unwrap_or("0")
            .to_owned();
        let dialect = if let Some(max) = doc
            .many("swiftLanguageVersions")?
            .iter()
            .map(|v| v.string())
            .collect::<Result<Vec<_>>>()?
            .into_iter()
            .max()
        {
            max
        } else {
            doc["toolsVersion"]
                .field("_version")?
                .split('.')
                .next()
                .unwrap()
        };
        let mut node = Node {
            name: name.into(),
            owner: owner.into(),
            module: ident(name),
            bundle: format!("{}_{name}", label(doc.field("name")?)?),
            base,
            path,
            deps,
            traits,
            spec: spec.clone(),
            minimum,
            dialect: dialect.into(),
            language: Language::Swift,
            sources: vec![],
            resources: vec![],
            headers: None,
            settings: Map::new(),
            excludes: BTreeSet::new(),
        };
        node.discover(self.args)?;
        self.active.remove(name);
        self.nodes.insert(name.to_owned(), node);
        self.order.push(name.to_owned());
        Ok(())
    }
    fn closure(&self, roots: &[String]) -> Vec<String> {
        fn collect(nodes: &Map<Node>, name: &str, result: &mut Vec<String>) {
            if !result.iter().any(|s| s == name) {
                result.push(name.to_owned());
                for dep in &nodes[name].deps {
                    collect(nodes, dep, result)
                }
            }
        }
        let mut result = vec![];
        for name in roots {
            collect(&self.nodes, name, &mut result)
        }
        result
    }
}
impl Graph {
    pub fn resolve(project: &Project, p: &Packages, args: &Args) -> Result<Self> {
        let mut r = Resolver {
            args,
            p,
            active: Set::new(),
            nodes: Map::new(),
            order: vec![],
        };
        let mut entries = Map::new();
        let mut names = Set::new();
        for entry in &project.entries {
            let mut deps = vec![];
            for (owner, product) in &entry.products {
                deps.extend(r.product(owner.as_deref(), product, project.packages.keys())?)
            }
            entries.insert(entry.name.clone(), r.closure(&deps));
            names.insert(entry.name.clone());
        }
        let mut closure = entries.clone();
        for (k, node) in &r.nodes {
            require!(
                names.insert(node.module.clone()),
                "Duplicate module name {k}"
            );
            closure.insert(k.clone(), r.closure(&node.deps));
        }
        Ok(Self {
            order: r.order,
            nodes: r.nodes,
            entries,
            closure,
        })
    }
    pub fn report(&self, p: &Packages) -> Value {
        let mut dependencies: Map<_> = self
            .nodes
            .iter()
            .map(|(k, n)| (k.clone(), &n.deps))
            .collect();
        dependencies.extend(self.entries.iter().map(|(k, v)| (k.clone(), v)));
        let entries: Map<_> = self
            .entries
            .iter()
            .map(|(k, v)| (k.clone(), v.len()))
            .collect();
        json!({"modules":self.nodes.len(),"dependencies":dependencies,"entries":entries,
            "evaluated":p.evaluated,"packages":p.docs.len(),"build_service":"denied"})
    }
}
