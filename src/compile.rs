//! Lower the graph to frontend jobs. The order of the primary inputs and their
//! corresponding output paths is fixed even when jobs complete out of order.
use super::*;
use assembly::Build;
use flags::{map, swift};
use graph::Language;
use jobs::{Task, Tasks};
use std::os::unix::fs::PermissionsExt;
mod prepare;

pub struct Unit {
    pub lang: Language,
    pub files: Vec<PathBuf>,
    pub sources: Vec<String>,
    pub outputs: Vec<PathBuf>,
    pub groups: Vec<Vec<usize>>,
    pub cmd: Vec<String>,
    pub header: Option<PathBuf>,
    pub interface: Option<PathBuf>,
    pub parts: usize,
    pub weights: Vec<u64>,
    pub primary: bool,
    pub combined_abi_sound: bool,
    pub wmo_threads: usize,
}
pub struct Compiler<'a, 'b> {
    pub b: &'a Build<'b>,
    pub units: Map<Unit>,
    pub maps: Map<PathBuf>,
}
fn ext(p: &Path) -> &str {
    p.extension().and_then(|s| s.to_str()).unwrap_or("")
}
fn batches(weights: &[u64], count: usize, fixed: bool) -> Vec<Vec<usize>> {
    let n = weights.len();
    let mut groups = vec![Vec::new(); count];
    let mut loads = vec![0; count];
    let mut order: Vec<_> = (0..n).collect();
    order.sort_by_key(|&i| std::cmp::Reverse(weights[i]));
    for i in order {
        let group = (0..count)
            .filter(|&k| !fixed || groups[k].len() < n / count + usize::from(k < n % count))
            .min_by_key(|&k| loads[k])
            .unwrap();
        groups[group].push(i);
        loads[group] += weights[i];
    }
    for group in &mut groups {
        group.sort_unstable()
    }
    groups
}
fn clang_groups(files: &[PathBuf], width: usize) -> Result<Vec<Vec<usize>>> {
    let mut groups = vec![];
    let mut batch = vec![];
    let mut stems = Set::new();
    for (i, p) in files.iter().enumerate() {
        let stem = p
            .file_stem()
            .and_then(|s| s.to_str())
            .ok_or("Invalid translation unit")?
            .to_lowercase();
        if !batch.is_empty()
            && (batch.len() >= width
                || stems.contains(&stem)
                || files[i - 1].parent() != p.parent()
                || ext(&files[i - 1]) != ext(p)
                || !matches!(ext(p), "m" | "mm" | "c" | "cc" | "cpp" | "cxx"))
        {
            groups.push(std::mem::take(&mut batch));
            stems.clear();
        }
        stems.insert(stem);
        batch.push(i);
    }
    if !batch.is_empty() {
        groups.push(batch)
    }
    Ok(groups)
}
fn aliases(b: &Build, k: &str, files: &[PathBuf], cmd: &mut Vec<String>) -> Result<Vec<String>> {
    if !b.p.canonical() {
        return Ok(files.iter().map(|p| text(p).to_owned()).collect());
    }
    let package = b.a.root.join(b.p.config.field("package")?);
    let mut names = vec![];
    let mut roots = vec![];
    for p in files {
        let name = if let Ok(f) = p.strip_prefix(b.generated(k)) {
            format!("/^generated/{k}/{}", text(f))
        } else if let Some(m) = &b.a.mirror
            && let Ok(f) = p.strip_prefix(m.join("checkouts"))
        {
            format!("/^packages/{}", text(f))
        } else if let Ok(f) = p.strip_prefix(&package) {
            format!("/^src/{}", text(f))
        } else {
            format!("/^wt/{}", text(p.strip_prefix(&b.a.root)?))
        };
        roots.push(json!({"type":"file","name":name,"external-contents":p}));
        names.push(name);
    }
    let overlay = b.out.join(k).join("files.json");
    save(
        &overlay,
        json!({"version":0,"use-external-names":false,"roots":roots}),
    )?;
    cmd.extend(args!["-vfsoverlay", text(&overlay)]);
    Ok(names)
}
fn number(v: &Value, default: usize, max: usize) -> Result<usize> {
    if v.is_null() {
        return Ok(default);
    }
    let n = v.as_u64().ok_or("Expected an integer")? as usize;
    require!(
        (1..=max).contains(&n),
        "Invalid compilation width or source weight"
    );
    Ok(n)
}
impl<'a, 'b> Compiler<'a, 'b> {
    pub fn plan(b: &'a Build<'b>) -> Result<Self> {
        let mut maps = Map::new();
        let mut headers = Set::new();
        let mut native = 0;
        for (n, t) in &b.g.nodes {
            if t.language == Language::Clang {
                maps.insert(n.clone(), map(b, t)?);
                native += t.sources.len();
                for k in &b.g.closure[n] {
                    if b.g.nodes[k].language == Language::Swift {
                        headers.insert(k.clone());
                    }
                }
            }
        }
        for k in &headers {
            maps.insert(k.clone(), map(b, &b.g.nodes[k])?);
        }
        let mut units = Map::new();
        let config = &b.p.config;
        let debug = !b.a.release && !b.a.device;
        let width = if debug {
            (native / b.a.jobs).clamp(1, 12)
        } else {
            1
        };
        for k in b.names() {
            let folder = b.out.join(k);
            fs::create_dir(&folder)?;
            let (lang, mut files) = if let Some(n) = b.g.nodes.get(k) {
                if n.language == Language::Binary {
                    continue;
                }
                (n.language, n.sources.clone())
            } else {
                (Language::Swift, b.entry(k)?.sources.clone())
            };
            for extra in [
                "resource_bundle_accessor.swift",
                "resource_bundle_accessor.m",
                "GeneratedAssetSymbols.swift",
            ] {
                let path = b.generated(k).join(extra);
                if path.is_file()
                    || (extra == "GeneratedAssetSymbols.swift"
                        && lang == Language::Swift
                        && assets::has_catalog(b, k))
                {
                    files.push(path)
                }
            }
            let count = files.len();
            require!(count > 0, "Missing sources for {k}");
            let mut weights = vec![];
            let incremental = debug && config.many("incremental")?.iter().any(|v| v == k);
            let fixed = incremental && !config["incrementalBatches"][k].is_null();
            let generated_sym = b.generated(k).join("GeneratedAssetSymbols.swift");
            for path in &files {
                let size = if path == &generated_sym {
                    0
                } else {
                    path.metadata().map(|m| m.len()).unwrap_or(0)
                };
                let scale = if let Ok(rel) = path.strip_prefix(&b.a.root) {
                    number(&config["sourceWeights"][text(rel)], 1, 1000)? as u64
                } else {
                    1
                };
                weights.push(if fixed {
                    size.next_power_of_two() + 1800
                } else {
                    (size + 1800) * scale
                });
            }
            let mut cmd = vec![];
            let mut sources = vec![];
            let groups = if lang == Language::Clang {
                clang_groups(&files, width)?
            } else {
                cmd = swift(b, k, &maps)?;
                sources = aliases(b, k, &files, &mut cmd)?;
                let n = if b.a.release {
                    1
                } else if fixed {
                    number(&config["incrementalBatches"][k], 1, 64)?
                } else if incremental {
                    count
                } else {
                    number(&config["batches"][k], count.div_ceil(24).min(6), 64)?
                };
                batches(&weights, n.min(count), fixed)
            };
            let outputs = (0..count).map(|i| folder.join(format!("{i}.o"))).collect();
            let header = headers
                .contains(k)
                .then(|| maps[k].parent().unwrap().join(format!("{k}-Swift.h")));
            let interface = (lang == Language::Swift && b.g.nodes.contains_key(k))
                .then(|| b.imports.join(format!("{k}.swiftmodule")));
            let parts = if incremental && header.is_none() {
                number(&config["interfaceParts"][k], 1, 64)?.min(count)
            } else {
                1
            };
            let primary =
                incremental || debug && config.many("primaryModules")?.iter().any(|s| s == k);
            let combined_abi_sound = interface.is_some()
                && groups.len() == 1
                && !primary
                && header.is_none()
                && !b.a.device
                && !b.a.release;
            let wmo_threads = number(&config["wmoThreads"], 3, 16)?.min(b.a.jobs.max(1));
            units.insert(
                k.into(),
                Unit {
                    lang,
                    files,
                    sources,
                    outputs,
                    groups,
                    cmd,
                    header,
                    interface,
                    parts,
                    weights,
                    primary,
                    combined_abi_sound,
                    wmo_threads,
                },
            );
        }
        Ok(Self { b, units, maps })
    }
    fn swift_job(&self, k: &str, job: SwiftJob) -> Result<()> {
        let u = &self.units[k];
        let b = self.b;
        let mut cmd = u.cmd.clone();
        let mut args = vec![];
        let mut extra = vec![];
        let folder = b.out.join(k);
        let mut selected = vec![false; u.sources.len()];
        let mut merge = false;
        let suffix = match job {
            SwiftJob::Objects(i, combined) => {
                let group = &u.groups[i];
                if group.len() == u.sources.len() && !u.primary {
                    extra.extend(args![
                        "-whole-module-optimization",
                        "-num-threads",
                        u.wmo_threads.to_string()
                    ])
                } else {
                    for &index in group {
                        selected[index] = true
                    }
                }
                if combined {
                    extra.extend(args![
                        "-emit-module-path",
                        text(u.interface.as_ref().unwrap())
                    ]);
                }
                let listing = folder.join(format!("{i}.list"));
                list(&listing, group.iter().map(|&index| &u.outputs[index]))?;
                extra.extend(args!["-output-filelist", text(&listing)]);
                if !b.a.device && !b.t.release {
                    extra.push("-disable-incremental-llvm-codegen".into())
                }
                i.to_string()
            }
            SwiftJob::Interface => {
                cmd[2] = "-emit-module".into();
                extra.extend(args![
                    "-experimental-skip-non-inlinable-function-bodies-without-types",
                    "-o",
                    text(u.interface.as_ref().unwrap())
                ]);
                if let Some(p) = &u.header {
                    extra.extend(args!["-emit-objc-header-path", text(p)])
                }
                "module".into()
            }
            SwiftJob::Part(part) => {
                cmd[2] = "-emit-module".into();
                extra.push("-experimental-skip-non-inlinable-function-bodies-without-types".into());
                for i in (part..u.files.len()).step_by(u.parts) {
                    selected[i] = true;
                    extra.extend(args![
                        "-o",
                        text(&folder.join(format!("{i}.part.swiftmodule")))
                    ]);
                }
                format!("part{part}")
            }
            SwiftJob::Merge => {
                merge = true;
                cmd[2] = "-merge-modules".into();
                extra.extend(args![
                    "-emit-module",
                    "-o",
                    text(u.interface.as_ref().unwrap())
                ]);
                "merge".into()
            }
        };
        for (i, p) in u.sources.iter().enumerate() {
            if selected[i] {
                args.push("-primary-file".into())
            }
            args.push(if merge {
                text(&folder.join(format!("{i}.part.swiftmodule"))).to_owned()
            } else {
                p.clone()
            });
        }
        cmd.splice(3..4, args);
        cmd.extend(extra);
        b.t.run(&format!("{k}.{suffix}"), &cmd, &b.a.root)?;
        Ok(())
    }
    fn clang_job(&self, k: &str, i: usize) -> Result<()> {
        let b = self.b;
        let u = &self.units[k];
        let group = &u.groups[i];
        let first = group[0];
        let mut cmd = flags::clang(b, &b.g.nodes[k], ext(&u.files[first]), &self.maps)?;
        let label = format!("clang.{k}.{first}");
        if group.len() == 1 {
            cmd.extend(args![
                "-c",
                text(&u.files[first]),
                "-o",
                text(&u.outputs[first])
            ]);
            b.t.run(&label, &cmd, &b.a.root)?;
            return Ok(());
        }
        let dest = u.outputs[first].with_extension("group");
        fs::create_dir(&dest)?;
        cmd.extend(args!["-fintegrated-cc1", "-c"]);
        cmd.extend(group.iter().map(|&j| text(&u.files[j]).to_owned()));
        b.t.run(&label, &cmd, &dest)?;
        require!(
            listing(&dest)?.len() == group.len(),
            "Unexpected object count in {k}"
        );
        for &j in group {
            let path = dest.join(child(&u.files[j])?).with_extension("o");
            require!(
                path.symlink_metadata()?.is_file() && !u.outputs[j].try_exists()?,
                "Unexpected object file in {k}"
            );
            fs::rename(path, &u.outputs[j])?;
        }
        fs::remove_dir(dest)?;
        Ok(())
    }
    pub fn execute(
        &self,
        report: &mut Value,
        deps: &mut dependencies::Dependencies,
        res_missing: &Map<Option<reuse::Slot>>,
    ) -> Result<()> {
        let b = self.b;
        let reused = &deps.hits;
        let mut tasks = Tasks::new();
        // Schedule missed resource tasks (actool / binary frameworks) in parallel with compile!
        for (res_name, slot_opt) in res_missing {
            let rn = res_name.as_str();
            let dir = b.resource(rn);
            let slot_ref = slot_opt.as_ref();
            let weight = if assets::has_catalog(b, rn) { 140 } else { 110 };
            tasks.insert(
                format!("res:{rn}"),
                Task::new(vec![], weight, move || {
                    assets::prepare_uncached(b, rn, &dir, slot_ref)?;
                    if b.g
                        .nodes
                        .get(rn)
                        .is_some_and(|node| node.language == Language::Binary)
                    {
                        let dst = b.products.join(format!("{rn}.framework"));
                        if !dst.try_exists()? {
                            file::clone_tree(&dir.join("input"), &dst)?;
                        }
                    }
                    Ok(())
                }),
            );
        }
        let prepare_imports = !b.a.device && !b.a.release && b.a.jobs >= 4 && deps.empty_imports();
        if prepare_imports {
            report["import_tasks"] = json!(prepare::enqueue(self, &mut tasks, reused, res_missing));
        }
        for (name, u) in &self.units {
            if reused.contains(name) {
                continue;
            }
            let k = name.as_str();
            let mut before: Vec<String> = b.g.closure[k]
                .iter()
                .filter(|s| self.units.contains_key(*s) && !reused.contains(*s))
                .map(|s| format!("api:{s}"))
                .collect();
            if res_missing.contains_key(k)
                && (assets::has_catalog(b, k)
                    || (u.lang == Language::Clang
                        && b.g.nodes.get(k).is_some_and(|n| !n.resources.is_empty())))
            {
                before.push(format!("res:{k}"));
            }
            for dep in &b.g.closure[k] {
                if res_missing.contains_key(dep)
                    && b.g
                        .nodes
                        .get(dep)
                        .is_some_and(|n| n.language == Language::Binary)
                {
                    before.push(format!("res:{dep}"));
                }
            }
            let combined = u.combined_abi_sound;
            let cost = 24 + u.weights.iter().sum::<u64>() / 60000;
            let mut needed = before.clone();
            if u.parts > 1 {
                needed.clear();
                for i in 0..u.parts {
                    let part = format!("part:{k}:{i}");
                    needed.push(part.clone());
                    tasks.insert(
                        part,
                        Task::new(before.clone(), cost, move || {
                            self.swift_job(k, SwiftJob::Part(i))
                        }),
                    );
                }
            }
            tasks.insert(
                format!("api:{k}"),
                Task::new(needed, cost, move || {
                    if u.interface.is_some() {
                        self.swift_job(
                            k,
                            if combined {
                                SwiftJob::Objects(0, true)
                            } else if u.parts > 1 {
                                SwiftJob::Merge
                            } else {
                                SwiftJob::Interface
                            },
                        )?;
                    }
                    Ok(())
                }),
            );
            if !combined {
                for (i, group) in u.groups.iter().enumerate() {
                    let weight = if u.lang == Language::Clang {
                        60 + group.len() as u64 * 4
                    } else if prepare_imports && !b.g.nodes.contains_key(k) {
                        // A short entry file can load the full dependency closure.
                        // Give it a worker as soon as its imported modules are ready.
                        110
                    } else {
                        10 + (group.iter().map(|&j| u.weights[j]).sum::<u64>() / 12000).min(85)
                    };
                    tasks.insert(
                        format!("obj:{k}:{i}"),
                        Task::new(before.clone(), weight, move || {
                            if u.lang == Language::Clang {
                                self.clang_job(k, i)
                            } else {
                                self.swift_job(k, SwiftJob::Objects(i, false))
                            }
                        }),
                    );
                }
            }
        }
        jobs::schedule(&tasks, b.a.jobs)?;
        report["compiled_units"] = json!(
            self.units
                .keys()
                .filter(|k| !deps.all_hits.contains(*k))
                .collect::<Vec<_>>()
        );
        report["source_count"] = json!(self.units.values().map(|u| u.files.len()).sum::<usize>());
        Ok(())
    }
    pub fn link(&self, e: &project::Entry, deps: &dependencies::Dependencies) -> Result<()> {
        let b = self.b;
        let listing = b.work.join(format!("{}.link", e.name));
        let keys: Vec<&String> = std::iter::once(&e.name)
            .chain(&b.g.entries[&e.name])
            .filter(|n| self.units.contains_key(*n))
            .collect();
        let outputs_for = |k: &String| -> &[PathBuf] {
            deps.resolved_outputs
                .get(k)
                .map(Vec::as_slice)
                .unwrap_or(&self.units[k].outputs)
        };
        let mut extra_frameworks: Vec<PathBuf> = Vec::new();
        let use_dylib =
            !b.a.device && !b.a.release && !e.extension && b.p.config["dynamicDeps"] == true;
        if b.a.device {
            let files = keys
                .iter()
                .flat_map(|&k| {
                    if k == &e.name {
                        self.units[k].outputs.clone()
                    } else {
                        vec![b.out.join(k).join("package.o")]
                    }
                })
                .collect::<Vec<_>>();
            list(&listing, files.iter())?;
        } else if use_dylib {
            let (ext_keys, local_keys): (Vec<_>, Vec<_>) = keys.into_iter().partition(|k| {
                k.as_str() != e.name
                    && b.g
                        .nodes
                        .get(k.as_str())
                        .is_some_and(|n| b.pack.pins.contains_key(&n.owner))
            });
            if !ext_keys.is_empty() {
                let ext_list = b.work.join("ext-deps.list");
                list(
                    &ext_list,
                    ext_keys.iter().flat_map(|k| outputs_for(k).iter()),
                )?;
                let ext_key_material: Vec<_> = ext_keys
                    .iter()
                    .map(|k| (k.as_str(), deps.inputs.get(k.as_str()).map(String::as_str)))
                    .collect();
                let slot =
                    reuse::Slot::new("dylib.ext".into(), (&deps.context, &ext_key_material))?;
                let cached = if b.a.reuse {
                    slot.resolve_local_data(b, 1)?.map(|d| d.join("0"))
                } else {
                    None
                };
                let dylib_path = if let Some(p) = cached {
                    p
                } else {
                    let tmp_out = b.work.join("RapidDeps.dylib");
                    let mut cmd = args![
                        text(&b.t.bin.join("clang")),
                        "-dynamiclib",
                        "-Xlinker",
                        "-reproducible",
                        "-target",
                        b.t.target(&e.settings["IPHONEOS_DEPLOYMENT_TARGET"])?,
                        "-isysroot",
                        text(&b.t.sdk),
                        "-O0",
                        format!("-F{}", text(&b.products)),
                        format!("-L{}", text(&b.products)),
                        "-filelist",
                        text(&ext_list),
                        "-Wl,-objc_abi_version,2,-all_load,-undefined,dynamic_lookup",
                        "-fobjc-link-runtime",
                        format!("-L{}", text(&b.t.lib.join(&b.t.name))),
                        "-L/usr/lib/swift",
                        "-install_name",
                        "@rpath/RapidDeps.dylib",
                        "-o",
                        text(&tmp_out)
                    ];
                    let mut frameworks = Set::new();
                    let mut libs = Set::new();
                    for k in &ext_keys {
                        let n = &b.g.nodes[*k];
                        for (key, v) in n.flags("linker") {
                            match key.as_str() {
                                "linkedFramework" => {
                                    frameworks.insert(v.string()?.to_owned());
                                }
                                "linkedLibrary" => {
                                    libs.insert(v.string()?.to_owned());
                                }
                                _ => (),
                            }
                        }
                    }
                    for f in &b.g.entries[&e.name] {
                        let n = &b.g.nodes[f];
                        if n.language == Language::Binary {
                            frameworks.insert(f.clone());
                        }
                    }
                    for f in frameworks {
                        cmd.extend(args!["-framework", f]);
                    }
                    for l in libs {
                        cmd.push(format!("-l{l}"));
                    }
                    b.t.run("RapidDeps.dylib", &cmd, &b.a.root)?;
                    if b.a.reuse {
                        slot.stage_external(b, &tmp_out)?
                    } else {
                        tmp_out
                    }
                };
                let fw_dir = b.app.join("Frameworks");
                fs::create_dir_all(&fw_dir)?;
                let embedded = fw_dir.join("RapidDeps.dylib");
                if !embedded.try_exists()? {
                    file::clone_tree(&dylib_path, &embedded)?;
                }
                extra_frameworks.push(dylib_path);
            }
            list(
                &listing,
                local_keys.iter().flat_map(|k| outputs_for(k).iter()),
            )?;
        } else {
            list(&listing, keys.iter().flat_map(|k| outputs_for(k).iter()))?;
        }
        let dest = b.app.join(&e.path).join(&e.name);
        require!(
            !dest.try_exists()? && !dest.is_symlink(),
            "Unexpected executable in resource bundle"
        );
        let mut cmd = flags::linker(b, e, &listing, &dest)?;
        if let Some(dylib) = extra_frameworks.first() {
            cmd.push(text(dylib).to_owned());
        }
        b.t.run(&format!("{}.link", e.name), &cmd, &b.a.root)?;
        require!(
            dest.symlink_metadata()?.is_file(),
            "Invalid linked executable"
        );
        fs::set_permissions(dest, fs::Permissions::from_mode(0o755))?;
        Ok(())
    }
    pub fn combine(&self, k: &str) -> Result<()> {
        let b = self.b;
        let Some(n) = b.g.nodes.get(k) else {
            return Ok(());
        };
        let u = &self.units[k];
        let dir = b.out.join(k);
        let listing = dir.join("package.list");
        list(&listing, u.outputs.iter())?;
        let clang = u.lang == Language::Clang;
        let mut cmd = args![
            text(&b.t.bin.join(if clang { "clang++" } else { "clang" })),
            "-Xlinker",
            "-reproducible",
            "-target",
            b.t.target(&n.minimum)?,
            "-r",
            "-isysroot",
            text(&b.t.sdk),
            if b.t.release { "-Os" } else { "-O0" },
            "-filelist",
            text(&listing),
            "-nostdlib",
            "-fobjc-link-runtime"
        ];
        if clang {
            cmd.push("-fobjc-arc".into())
        }
        cmd.extend(args!["-o", text(&dir.join("package.o"))]);
        b.t.run(&format!("{k}.package"), &cmd, &b.a.root)?;
        Ok(())
    }
}
pub fn list<'a>(path: &Path, files: impl Iterator<Item = &'a PathBuf>) -> Result<()> {
    let mut s = String::new();
    for f in files {
        let p = text(f);
        require!(!p.contains(['\n', '\r']), "Invalid compiler input");
        s.push_str(p);
        s.push('\n');
    }
    write(path, s)
}
enum SwiftJob {
    Objects(usize, bool),
    Interface,
    Part(usize),
    Merge,
}
