# Rapid

[![License: MITNC-1.1](https://img.shields.io/badge/License-MITNC--1.1-red.svg)](LICENSE)

**A fast, content-verified iOS build driver written in Rust.**

Rapid replaces the build orchestration layer around Apple's toolchain for supported iOS apps. It reads your Xcode project and Swift package graph, schedules `swift-frontend`, `clang`, `actool`, and `ld` directly, caches verified build artifacts, and publishes a finished `.app` bundle—without modifying the Swift compiler.

> **Status:** Experimental. Built and benchmarked for local arm64 iOS Simulator Debug workflows on Apple Silicon Macs. Unsigned device builds exist; signing, archiving, and full Xcode build-system parity are out of scope today.

---

## Why Rapid

Large Swift apps spend a surprising share of build time doing everything *except* compiling the line you just edited:

- **Re-evaluating package graphs and manifests** on every invocation.
- **Regenerating hundreds of identical Clang module imports (`.pcm`)** across compiler jobs (in one real app benchmark, 798 implicit `.pcm` files turned out to be just 132 distinct Clang modules compiled up to 12× each).
- **Copying unchanged build outputs**—object files, resource bundles, and `.app` scaffolding—into fresh staging directories.
- **Serializing resource compilation** (`actool`) ahead of Swift compilation even when most targets don't depend on the asset catalog.
- **Relinking unchanged dependencies** from hundreds or thousands of static `.o` files on every one-line edit.

Rapid exists to test a simple idea: **keep the real compiler and linker, strip out every redundant step around them, and refuse to trade correctness for speed.**

Every cached unit is fingerprinted by content (sources, generated headers, `headerSearchPath` trees, compiler flags, dependency closure, package inputs, and toolchain identity), verified before reuse, and tested against independent `--cold` controls.

---

## Measured Performance

Benchmarked on a modular production iOS app (~222,000 lines of first-party Swift, 1,180 Swift files, 53 compiled modules, 30 resource groups), **16-core M4 Max, Xcode 27.3, Swift 6.4.4, arm64 iOS Simulator Debug, `-jobs 16`**, with pre-resolved packages and warm OS filesystem caches. Timings measure the driver process through `.app` publication (simulator install and launch excluded).

| Scenario | Baseline Rust Driver (`--reuse-dependencies`) | Current `main` | What happens |
|---|---:|---:|---|
| No edit (rebuild) | `2.05 s` | **`0.14 s`** | Whole-product fast hit (`0` units compiled) |
| Switch scheme back to app | `29.93 s` | **`0.14 s`** | Scoped cache keys + whole-product hit |
| One-line app edit (`dynamicDeps`) | `2.23 s` | **`1.14 s`** | `52/53` zero-clone hits, cached `.app` skeleton, `RapidDeps.dylib` cuts link `0.51 s → 0.35 s` |
| One-line app edit (stock link) | `2.23 s` | **`1.24 s`** | `52/53` zero-clone hits, cached `.app` skeleton, live PCM cache |
| Feature module edit | `3.34 s` | **`2.95 s`** | Rebuilds 2 units, reuses `51/53` + bundle skeleton |
| Add a new Swift file in a local package | `30.21 s` | **`4.04 s`** | Scoped keys avoid wiping unrelated cached units (`51/53` reused) |
| Switch to a companion scheme | `31.56 s` | **`11.5–13.7 s`** | Reuses `51/55` units and `28/30` resource bundles |
| Shared design-token edit (21 dependents) | `17.81 s` | **`13.8 s`** *(idle)* | Rebuilds 21 units; Swift serializes `static let` literals into `.swiftmodule` |
| Empty-cache build (cold) | `35.66 s` | **`30.4 s`** *(idle)* | Unified simulator target flags + resource/compile overlap |

**Correctness checks run on the same app:**
- Edited builds (app tweak, feature module edit, shared token edit) matched independent `--cold` builds **byte for byte** by executable SHA-256.
- Both stock-linked and `dynamicDeps` (`RapidDeps.dylib`) `.app` bundles installed and launched on a throwaway iPhone 17 Pro iOS Simulator.
- Whole-unit invalidation is intentional: earlier experiments showed file-level incremental batching can silently miss changes to functions returning opaque Swift types (`some P`). Rapid's integration suite explicitly tests same-size, same-timestamp edits to opaque return types.

*(Cold and shared-token numbers depend heavily on machine load; a contended run during final verification measured `34.4–35.8 s` cold and `22.0 s` for the 21-unit edit.)*

---

## How It Works

```text
  .xcodeproj + Swift packages + rapid.json
                     │
                     ▼
        Content fingerprints + APFS gen hints
          (sources, flags, headerSearchPath,
           dependency closure, toolchain ID)
                     │
          ┌──────────┴──────────┐
          │ unchanged product?  │
          ▼ yes                 ▼ no
   0.14 s fast hit    ┌─────────┴────────────────────────────────┐
                      │ Schedule DAG across N cores              │
                      │  • Restore verified units (read-only .o) │
                      │  • Reuse persistent pcm-live imports     │
                      │  • Overlap uncached actool / binary prep │
                      │    with Swift & Clang frontend jobs      │
                      └─────────┬────────────────────────────────┘
                                ▼
             Restore cached .app skeleton (if resources hit)
                                │
                                ▼
            Link launch target (stock static or RapidDeps.dylib)
                                │
                                ▼
         Verify inputs unchanged → atomic RENAME_SWAP publish
```

Key design choices in the Rust driver (`src/`):

- **Whole-product fast hit:** When the full input hash and APFS generation stamp match the published `.app`, Rapid returns in ~`0.14 s` without spawning a compiler or linker.
- **Scoped unit invalidation:** Each compiled module is keyed on its own inputs, transitive closure, and compiler flags—not the global build task. Adding a file to one module or switching schemes preserves unrelated modules and resources.
- **Zero-clone verified reads:** Verified cache hits pass read-only `.o` paths directly to the linker instead of cloning every object into a temporary workspace.
- **Persistent live import cache (`pcm-live`):** Repeat local builds keep compiled Clang modules in place instead of copying ~700 `.pcm` files per run, gated by a key and APFS generation check.
- **Cached `.app` bundle skeleton:** Code-only edits skip re-assembling resources, icons, and embedded frameworks—only the newly linked executable is dropped in.
- **Overlapped resource compilation:** Pure-Rust resource accessors are emitted upfront so `actool` and binary framework prep run in parallel with Swift/Clang compilation instead of forming a serial barrier (cutting the barrier from `4.3 s` to `~0.1 s` on the benchmark app).
- **Optional `dynamicDeps` (`RapidDeps.dylib`):** In simulator Debug builds, third-party package objects can be linked once into a cached `@rpath/RapidDeps.dylib`, reducing per-edit link time (`0.51 s → 0.35 s` in the benchmark).

---

## Quickstart

### Prerequisites

- Apple Silicon (`arm64`) Mac
- Xcode with an iOS Simulator SDK
- Rust `1.89+` (for the native Rust driver)
- [`xcodegen`](https://github.com/yonaskolb/XcodeGen) (to generate the example project)
- Python 3.9+ (only for legacy scripts / `make verify`)

### Run the bundled example

```sh
cargo build --release
(cd Examples/Counter && xcodegen generate)

# First build (compiles everything and populates local cache)
target/release/rapid build \
  -project Examples/Counter/Counter.xcodeproj \
  -scheme Counter \
  --config Examples/Counter/rapid.json \
  -derivedDataPath .build/rapid-example \
  --reuse-dependencies --json
```

Run the same command again to see a whole-product fast hit (`"cache": "product"`, `"compiled_units": []`). Then edit `Examples/Counter/Library/Sources/Components/Title.swift` and rebuild—inspect `compiled_units`, `resources_reused`, and `dependencies_cache` in the JSON output.

- **Clean control:** replace `--reuse-dependencies` with `--cold`.
- **Recover from damaged cache entries:** pass `--repair` to quarantine bad entries and rebuild cleanly without clobbering the previous app until publication succeeds.

### Run the test suite

```sh
# Unit tests (no SDK required beyond toolchain basics)
cargo test

# End-to-end SDK integration tests (requires iOS Simulator SDK + xcodegen)
cargo test --test reuse -- --ignored

# Lint & formatting
cargo fmt --check
cargo clippy --all-targets -- -D warnings
```

---

## Using Rapid on Your Project

```sh
# Inspect the discovered build graph
target/release/rapid plan \
  -project /path/to/App.xcodeproj \
  -scheme App \
  --packages /path/to/packages

# Build with verified local reuse
target/release/rapid build \
  -project /path/to/App.xcodeproj \
  -scheme App \
  --packages /path/to/packages \
  -derivedDataPath /path/to/output \
  -configuration Debug \
  -sdk iphonesimulator \
  -jobs 16 \
  --reuse-dependencies --json
```

For remote Swift packages, `--packages` expects an offline mirror containing `checkouts/` matching resolved revisions and extracted binary frameworks under `artifacts/`. Custom project layouts can pass `--config rapid.json` (see [Examples/Counter/rapid.json](Examples/Counter/rapid.json)).

### Notable `rapid.json` options

| Option | Purpose |
|---|---|
| `batches` | Map of module name → number of parallel Swift frontend batches |
| `unifySimDebugTarget` | Unifies simulator Debug target flags across targets to cut duplicate Clang `.pcm` compilations (`799 → 682` in benchmark) |
| `dynamicDeps` | Links pinned external package objects into a cached `@rpath/RapidDeps.dylib` for faster simulator Debug relinks |
| `canonicalSources` | Maps checkout paths to virtual VFS prefixes (`/^src`, `/^packages`, `/^wt`) |
| `wmoThreads` | Thread count when a module compiles as a single whole-module batch |

### Repository layout

- `src/` — **Current native Rust build driver** (`cargo build --release`).
- `Sources/Generation.{c,h}` — APFS `getattrlistbulk` directory generation scanner compiled into the driver via `build.rs`.
- `Examples/Counter/` — Minimal self-contained XcodeGen + SwiftPM sample app.
- `tests/reuse.rs` — End-to-end reuse, corruption recovery, and opaque-return-type correctness tests.
- `rapid/` & `bin/rapid` — Earlier Python prototype retained for reference and legacy experiments (`make test`).

---

## Current Boundaries & Security

Rapid intentionally prioritizes correctness and small surface area over trying to match every corner of Xcode:

- **Primary target:** unsigned `arm64` iOS Simulator Debug builds. Device output is unsigned only; code signing, provisioning, and App Store archives are not generated.
- **Unsupported build features:** custom shell build phases, SwiftPM plugins, user-defined Swift macros, custom package traits, XIB/Storyboard/CoreData/String Catalog/Metal/CoreML compilers, indexing, Xcode Previews, and App Intents metadata extraction.
- **Local cache only (for now):** Compiled Clang `.pcm` and `.swiftmodule` files still embed absolute paths, so `--reuse-dependencies` requires keeping the same checkout and output path between runs.
- **Trust model:** Fingerprinting detects accidental changes and corruption, not provenance. Build only trusted checkouts and keep the output/cache directory private—anyone who can write to a build cache can supply executable code.

Always compare your app's behavior, resources, and extensions against an independent clean build before relying on Rapid for a workflow.

---

## Where Rapid Is Going

1. **Cross-path & remote artifact caching** — Turn implicit Clang modules into explicit modules via `swift-frontend -scan-dependencies` and eliminate remaining absolute-path leaks in `.swiftmodule` files so clean CI runners and different developer checkouts can share cached outputs safely. *(Early probes already produced path-free `.pcm` and `.o` files; closing the remaining `.swiftmodule` path leak is next.)*
2. **Sub-10-second cold builds via distributed compilation** — On the 16-core benchmark app (`~400–435 s` total compile CPU, longest single batch `~10–11.5 s`), list-scheduling floors drop from `~24–27 s` (16 cores) → `~12–14 s` (32 cores) → `~10–11.5 s` (48 cores). Combining explicit portable modules with multi-Mac fan-out pushes empty-cache builds toward the single-job wall.
3. **Sub-500 ms incremental edits** — On a one-line edit today (`1.14 s`), remaining time is `0.35 s` linker + `0.15 s` Swift frontend + `~0.64 s` driver/hashing overhead. Moving hot local modules to dynamic libraries and keeping a warm resident driver daemon targets sub-half-second edits.
4. **Broader CI & device coverage** — Expand SwiftPM/Xcode build-setting coverage and support signed physical-device builds once simulator parity is rock-solid.

---

## Contributing & License

Rapid is currently in early experimental development. Issues and minimal reproducible bug reports (especially around unsupported project layouts, invalidation edge cases, or compiler-output mismatches against `--cold`) are very welcome.

Rapid is licensed under the [MIT + No Capture License (MITNC-1.1)](LICENSE) (`LicenseRef-MITNC-1.1`) — a source-available license granting MIT permissions to everyone except AI labs practicing asymmetric research restrictions or VIP gating, with text-and-data-mining rights reserved (EU 2019/790 Art. 4(3)) while still permitting ephemeral AI tool use by non-excluded users.
