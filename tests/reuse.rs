//! End-to-end checks use a private copy of the bundled fixture and a separate
//! build directory for the clean control.
use serde_json::{Value, json};
use std::{
    env, fs,
    path::PathBuf,
    process::{Command, Output},
    time::{SystemTime, UNIX_EPOCH},
};

struct Fixture(PathBuf);
impl Drop for Fixture {
    fn drop(&mut self) {
        let _ = fs::remove_dir_all(&self.0);
    }
}
impl Fixture {
    fn new() -> Self {
        use std::sync::atomic::{AtomicUsize, Ordering};
        static NEXT: AtomicUsize = AtomicUsize::new(0);
        let stamp = SystemTime::now()
            .duration_since(UNIX_EPOCH)
            .unwrap()
            .as_nanos();
        let seq = NEXT.fetch_add(1, Ordering::Relaxed);
        let root = env::temp_dir()
            .canonicalize()
            .unwrap()
            .join(format!("reuse-{}-{stamp}-{seq}", std::process::id()));
        fs::create_dir(&root).unwrap();
        let fixture = Self(root);
        for name in ["project", "home", "temp"] {
            fs::create_dir(fixture.0.join(name)).unwrap();
        }
        let copy = fixture
            .command("/bin/cp")
            .current_dir("Examples/Counter")
            .args(["-R", "App", "Library", "project.yml", "rapid.json"])
            .arg(fixture.0.join("project"))
            .output()
            .unwrap();
        success(&copy);
        success(
            &fixture
                .command("xcodegen")
                .arg("generate")
                .output()
                .unwrap(),
        );
        fixture
    }
    fn command(&self, tool: &str) -> Command {
        let mut cmd = Command::new(tool);
        cmd.current_dir(self.0.join("project"))
            .env("HOME", self.0.join("home"))
            .env("CFFIXED_USER_HOME", self.0.join("home"))
            .env("TMPDIR", self.0.join("temp"));
        cmd
    }
    fn build(&self, reuse: bool) -> Output {
        self.command(env!("CARGO_BIN_EXE_rapid"))
            .args([
                "build",
                "-project",
                "Counter.xcodeproj",
                "-scheme",
                "Counter",
                "--config",
                "rapid.json",
                "-jobs",
                "4",
                "--json",
                "-derivedDataPath",
            ])
            .arg(self.0.join(if reuse { "repeat" } else { "check" }))
            .arg(if reuse {
                "--reuse-dependencies"
            } else {
                "--cold"
            })
            .output()
            .unwrap()
    }
    fn run(&self, reuse: bool) -> (Value, Vec<u8>) {
        let result = self.build(reuse);
        success(&result);
        let stats: Value = serde_json::from_slice(&result.stdout).unwrap();
        let bytes =
            fs::read(PathBuf::from(stats["product"].as_str().unwrap()).join("Counter")).unwrap();
        (stats, bytes)
    }
}
fn success(o: &Output) {
    assert!(o.status.success(), "{}", String::from_utf8_lossy(&o.stderr));
}

#[test]
#[ignore = "requires the simulator SDK and xcodegen"]
fn verified_dependency_reuse() {
    let f = Fixture::new();
    let (first, original) = f.run(true);
    assert_eq!(first["dependencies_cache"]["reused"], json!([]));
    assert_eq!(first["import_tasks"], 1);
    let (warm, bytes) = f.run(true);
    assert_eq!(bytes, original);
    assert_eq!(warm["cache"], json!("product"));
    assert_eq!(warm["compiled_units"], json!([]));
    assert!(warm["import_tasks"].is_null());
    assert_eq!(warm["dependencies_cache"]["generated_imports"], 0);

    let src = f.0.join("project/Library/Sources");
    let title = src.join("Components/Title.swift");
    let initial = fs::read_to_string(&title).unwrap();
    fs::write(&title, "func title(").unwrap();
    assert!(!f.build(true).status.success());
    fs::write(&title, initial.replace("Total", "Count")).unwrap();
    let (edited, next) = f.run(true);
    assert!(edited["import_tasks"].is_null());
    assert_eq!(edited["dependencies_cache"]["reused"], json!(["Model"]));
    assert_ne!(next, original);
    assert_eq!(next, f.run(false).1);

    let model = src.join("Model/Count.swift");
    fs::write(
        &model,
        fs::read_to_string(&model).unwrap().replace("+= 1", "+= 2"),
    )
    .unwrap();
    let (changed, last) = f.run(true);
    assert_eq!(changed["dependencies_cache"]["reused"], json!([]));
    assert_ne!(last, next);
    assert_eq!(last, f.run(false).1);
    let slot_dir = f.0.join("repeat/Rapid.noindex/entries/reuse-v1/unit.Model");
    for entry in fs::read_dir(&slot_dir).unwrap() {
        let object = entry.unwrap().path().join("data/0");
        fs::write(object, b"broken").unwrap();
    }
    // Touch a leaf consumer so whole-product cache misses and unit.Model is consulted.
    fs::write(&title, initial.replace("Total", "BrokenCheck")).unwrap();
    let bad = f.build(true);
    assert!(!bad.status.success());
    assert!(String::from_utf8_lossy(&bad.stderr).contains("Damaged dependency entry"));
}

#[test]
#[ignore = "requires the simulator SDK and xcodegen"]
fn opaque_result_change_rebuilds_caller_even_with_same_size_and_time() {
    let f = Fixture::new();
    let folder = f.0.join("project/Library/Sources/Components");
    fs::write(
        folder.join("Title.swift"),
        "func title() -> String { labelValue().description }\n",
    )
    .unwrap();
    let helper = folder.join("Payload.swift");
    let before = "func labelValue() -> some CustomStringConvertible { 1234 }\n";
    let after = before.replace("1234", "\"ok\"");
    assert_eq!(before.len(), after.len());
    fs::write(&helper, before).unwrap();
    let modified = helper.metadata().unwrap().modified().unwrap();
    let (_, baseline) = f.run(true);

    // The signature is unchanged. The caller can still depend on the concrete
    // type selected by the other source file in the same module.
    fs::write(&helper, after).unwrap();
    fs::File::options()
        .write(true)
        .open(&helper)
        .unwrap()
        .set_modified(modified)
        .unwrap();
    assert_eq!(helper.metadata().unwrap().modified().unwrap(), modified);
    let (report, changed) = f.run(true);
    assert_eq!(report["dependencies_cache"]["reused"], json!(["Model"]));
    assert_eq!(report["dependencies_cache"]["generated_imports"], 0);
    assert_ne!(baseline, changed);
    assert_eq!(changed, f.run(false).1);
}
