//! Native build driver. Inputs are resolved once and checked again before publication.
use serde::{Serialize, de::DeserializeOwned};
use serde_json::{Value, json};
use std::{
    env, fs, io,
    path::{Path, PathBuf},
    process::{Command, Stdio},
    time::Instant,
};
type Error = Box<dyn std::error::Error + Send + Sync>;
type Result<T> = std::result::Result<T, Error>;
type Map<T> = std::collections::BTreeMap<String, T>;
type Set = std::collections::BTreeSet<String>;
macro_rules! fail {
    ($($arg:tt)*) => {return Err(format!($($arg)*).into())};
}
macro_rules! require {
    ($condition:expr, $($arg:tt)*) => {if !$condition {fail!($($arg)*)}};
}
macro_rules! args {
    (fixed; $($arg:expr),* $(,)?) => {[$(($arg).to_string()),*]};
    ($($arg:expr),* $(,)?) => {vec![$(($arg).to_string()),*]};
}
mod accessor;
mod assembly;
mod assets;
mod bundle;
mod cli;
mod compile;
mod dependencies;
mod file;
mod flags;
mod graph;
mod jobs;
mod packages;
mod project;
mod reuse;
mod tools;
mod tree;
use cli::Args;
use file::{child, digest, hash, inside, listing, plist, read, save, text, write};
use graph::Graph;
use packages::Packages;
use project::Project;
use tools::Tools;

trait Data {
    fn string(&self) -> Result<&str>;
    fn field(&self, key: &str) -> Result<&str>;
    fn list(&self) -> Result<&[Value]>;
    fn many(&self, key: &str) -> Result<&[Value]>;
    fn one(&self) -> Result<(&str, &Value)>;
    fn object(&self) -> Result<&serde_json::Map<String, Value>>;
    fn strings(&self) -> Result<Vec<String>>;
}
impl Data for Value {
    fn string(&self) -> Result<&str> {
        self.as_str().ok_or_else(|| "Expected text".into())
    }
    fn field(&self, k: &str) -> Result<&str> {
        self[k]
            .as_str()
            .ok_or_else(|| format!("Missing string {k}").into())
    }
    fn list(&self) -> Result<&[Value]> {
        self.as_array()
            .map(Vec::as_slice)
            .ok_or_else(|| "Expected an array".into())
    }
    fn many(&self, k: &str) -> Result<&[Value]> {
        if self[k].is_null() {
            Ok(&[])
        } else {
            self[k].list()
        }
    }
    fn one(&self) -> Result<(&str, &Value)> {
        let m = self.object()?;
        require!(m.len() == 1, "Expected exactly one variant");
        let (k, v) = m.iter().next().unwrap();
        Ok((k, v))
    }
    fn object(&self) -> Result<&serde_json::Map<String, Value>> {
        self.as_object()
            .ok_or_else(|| "Expected a dictionary".into())
    }
    fn strings(&self) -> Result<Vec<String>> {
        self.list()?
            .iter()
            .map(|v| Ok(v.string()?.to_owned()))
            .collect()
    }
}
fn label(name: &str) -> Result<&str> {
    require!(
        !name.is_empty()
            && !matches!(name, "." | "..")
            && name
                .bytes()
                .all(|c| c.is_ascii_alphanumeric() || b"._-".contains(&c)),
        "Invalid label {name:?}"
    );
    Ok(name)
}
fn ident(name: &str) -> String {
    name.chars()
        .map(|c| if c.is_ascii_alphanumeric() { c } else { '_' })
        .collect()
}
fn run() -> Result<()> {
    let started = Instant::now();
    let args = Args::parse(env::args().skip(1))?;
    let _lock = args.prepare()?;
    let tools = Tools::new(&args, started)?;
    let project = Project::load(&args, &tools)?;
    let packages = Packages::load(&project, &tools, &args)?;
    let graph = Graph::resolve(&project, &packages, &args)?;
    let mut report = graph.report(&packages);
    report["plan"] = json!(started.elapsed().as_secs_f64());
    let result = if args.plan {
        Ok(())
    } else {
        assembly::build(&args, &tools, &project, &packages, &graph, &mut report)
    };
    tools.save_events()?;
    result?;
    report["total"] = json!(started.elapsed().as_secs_f64());
    if args.json || args.plan {
        println!("{}", report)
    } else {
        println!("{}", report.field("product")?);
    }
    Ok(())
}
fn main() {
    // A private build should never create group-writable outputs.
    unsafe {
        libc::umask(0o077);
    }
    if let Err(error) = run() {
        eprintln!("rapid: {error}");
        std::process::exit(1);
    }
}
