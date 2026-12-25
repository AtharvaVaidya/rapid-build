use std::{env, path::PathBuf, process::Command};

fn main() {
    println!("cargo:rerun-if-changed=Sources/Generation.c");
    println!("cargo:rerun-if-changed=Sources/Generation.h");
    let dir = PathBuf::from(env::var_os("OUT_DIR").unwrap());
    let obj = dir.join("generation.o");
    let library = dir.join("libgeneration.a");
    let status = Command::new("/usr/bin/xcrun")
        .args([
            "--sdk",
            "macosx",
            "clang",
            "-std=c17",
            "-Wall",
            "-Wextra",
            "-Werror",
            "-O2",
            "-c",
            "Sources/Generation.c",
            "-o",
        ])
        .arg(&obj)
        .status()
        .unwrap();
    assert!(status.success(), "Cannot build the filesystem reader");
    assert!(
        Command::new("/usr/bin/ar")
            .arg("rcs")
            .arg(&library)
            .arg(&obj)
            .status()
            .unwrap()
            .success()
    );
    println!("cargo:rustc-link-search=native={}", dir.display());
    println!("cargo:rustc-link-lib=static=generation");
}
