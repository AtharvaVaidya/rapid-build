//! Overlap imports for late targets with prerequisite work on an empty cache.
//! The real jobs still perform all imports and retain every dependency.
use super::*;

fn identifier(s: &str) -> bool {
    s.as_bytes().first().is_some_and(u8::is_ascii_alphabetic)
        && s.bytes().all(|c| c.is_ascii_alphanumeric() || c == b'_')
}

fn scan(text: &str, candidates: &Set, found: &mut Set) {
    for line in text.lines() {
        let mut words = line.split_ascii_whitespace();
        if words.next() != Some("import") {
            continue;
        }
        if let Some(name) = words.next()
            && identifier(name)
            && candidates.contains(name)
        {
            found.insert(name.to_string());
        }
    }
}

fn imports(unit: &Unit, candidates: &Set) -> Set {
    let mut found = Set::new();
    if !candidates.is_empty() {
        for file in &unit.files {
            if let Ok(bytes) = file::contents(file)
                && let Ok(text) = std::str::from_utf8(&bytes)
            {
                scan(text, candidates, &mut found);
            }
        }
    }
    found
}

fn command(cmd: &[String], file: &Path, index: usize) -> Option<Vec<String>> {
    if cmd.get(2)? != "-c" || cmd.get(3)? != "{sources}" {
        return None;
    }
    let mut out = cmd[..2].to_vec();
    out.extend(args!["-typecheck", text(file)]);
    let mut tail = cmd[4..].iter();
    let mut named = false;
    while let Some(arg) = tail.next() {
        match arg.as_str() {
            "-vfsoverlay" => {
                tail.next()?;
            }
            "-module-name" if !named => {
                tail.next()?;
                named = true;
                out.extend(args![arg, format!("ImportPreparation{index}")]);
            }
            "-Xcc" => out.extend([arg.clone(), tail.next()?.clone()]),
            "-module-name"
            | "-o"
            | "-emit-module-path"
            | "-output-filelist"
            | "-emit-objc-header-path" => return None,
            _ => out.push(arg.clone()),
        }
    }
    named.then_some(out)
}

fn textual_only(root: &Path, name: &str) -> bool {
    if !identifier(name) {
        return false;
    }
    let module = root.join("Modules").join(format!("{name}.swiftmodule"));
    if module.is_symlink() || !module.is_dir() {
        return false;
    }
    let Ok(items) = fs::read_dir(&module) else {
        return false;
    };
    let mut textual = false;
    for path in items.flatten().map(|f| f.path()) {
        let stem = path.file_stem().and_then(|v| v.to_str()).unwrap_or("");
        if !stem.starts_with("arm64-")
            || !stem.ends_with("-simulator")
            || path.is_symlink()
            || !path.is_file()
        {
            continue;
        }
        match ext(&path) {
            "swiftmodule" => return false,
            "swiftinterface" => textual = true,
            _ => (),
        }
    }
    textual
}

pub(super) fn enqueue<'a>(
    c: &'a Compiler,
    tasks: &mut Tasks<'a>,
    hits: &Set,
    missing: &Map<Option<reuse::Slot>>,
) -> usize {
    let b = c.b;
    let Ok(modules) = read::<Vec<Value>>(&b.sdk_map) else {
        return 0;
    };
    let sdk: Set = modules
        .iter()
        .filter_map(|m| m["moduleName"].as_str())
        .filter(|&m| !c.units.contains_key(m) && !b.g.nodes.contains_key(m))
        .map(str::to_owned)
        .collect();
    let interfaces: Set =
        b.g.nodes
            .iter()
            .filter(|(key, node)| {
                node.language == Language::Binary
                    && node.module == **key
                    && node
                        .framework(b.a)
                        .is_ok_and(|root| textual_only(&root, key))
            })
            .map(|(key, _)| key.clone())
            .collect();
    let mut prepared = Set::new();
    let mut n = 0;
    for (key, unit) in &c.units {
        let deps = &b.g.closure[key];
        if hits.contains(key)
            || unit.lang != Language::Swift
            || !deps
                .iter()
                .any(|d| c.units.contains_key(d) && !hits.contains(d))
        {
            continue;
        }
        let mut candidates: Set = deps
            .iter()
            .filter(|d| interfaces.contains(*d) && !prepared.contains(*d))
            .cloned()
            .collect();
        if !b.g.nodes.contains_key(key) {
            candidates.extend(sdk.iter().cloned());
        }
        let names = imports(unit, &candidates);
        if names.is_empty() {
            continue;
        }
        let stub = b.work.join(format!("imports{n}.swift"));
        let Some(cmd) = command(&unit.cmd, &stub, n) else {
            continue;
        };
        let src: String = names
            .iter()
            .map(|name| format!("import {name}\n"))
            .collect();
        if write(&stub, src).is_err() {
            continue;
        }
        let mut needs = vec![];
        if !names.is_disjoint(&interfaces) {
            prepared.extend(names.intersection(&interfaces).cloned());
            needs = deps
                .iter()
                .filter(|d| {
                    missing.contains_key(*d)
                        && b.g
                            .nodes
                            .get(*d)
                            .is_some_and(|node| node.language == Language::Binary)
                })
                .map(|d| format!("res:{d}"))
                .collect();
        }
        let label = format!("prepare.{n}.imports");
        tasks.insert(
            format!("prepare:{n}"),
            Task::new(needs, 180, move || {
                // A conditional import may be inactive. Only the real job can report errors.
                let _ = b.t.run(&label, &cmd, &b.a.root);
                Ok(())
            }),
        );
        n += 1;
        if n >= b.a.jobs / 3 {
            break;
        }
    }
    n
}

#[cfg(test)]
mod tests {
    use super::*;
    #[test]
    fn select_textual_simulator_only() -> Result<()> {
        let root = file::unique(&env::temp_dir().canonicalize()?, "module-scan");
        let module = root.join("Modules/Example.swiftmodule");
        fs::create_dir_all(&module)?;
        for name in [
            "arm64-os.swiftinterface",
            "arm64-os-simulator.private.swiftinterface",
            "x86_64-os-simulator.swiftinterface",
        ] {
            write(&module.join(name), "")?;
        }
        assert!(!textual_only(&root, "Example"));
        write(&module.join("arm64-os-simulator.swiftinterface"), "")?;
        assert!(textual_only(&root, "Example"));
        write(&module.join("arm64-os-simulator.swiftmodule"), "")?;
        assert!(!textual_only(&root, "Example"));
        fs::remove_dir_all(root)?;
        Ok(())
    }
    #[test]
    fn only_allowed_imports() {
        let allowed = Set::from_iter(args!["Ready", "Unknown;", "Not.Valid", "AlsoReady"]);
        let mut names = Set::new();
        scan(
            "import Ready // comment\nimport Ready\nimport Other\n  import AlsoReady\nimport Unknown;\nimport Not.Valid\n",
            &allowed,
            &mut names,
        );
        assert_eq!(names, Set::from_iter(args!["AlsoReady", "Ready"]));
    }

    #[test]
    fn hints_cannot_request_outputs() {
        let file = Path::new("empty.swift");
        let mut args = args![
            "swift-frontend",
            "-frontend",
            "-c",
            "{sources}",
            "-module-name",
            "Real",
            "-Xcc",
            "-DVALUE",
            "-vfsoverlay",
            "plan",
            "-sdk",
            "/sdk/version"
        ];
        let probe = command(&args, file, 3).unwrap();
        assert_eq!(
            probe,
            args![
                "swift-frontend",
                "-frontend",
                "-typecheck",
                "empty.swift",
                "-module-name",
                "ImportPreparation3",
                "-Xcc",
                "-DVALUE",
                "-sdk",
                "/sdk/version"
            ]
        );
        args.extend(args!["-o", "real.o"]);
        assert!(command(&args, file, 0).is_none());
    }
}
