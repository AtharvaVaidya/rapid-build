# Rapid

Build an unsigned arm64 iOS app from a project and its pinned packages. Rapid reads the target graph, schedules compilation and resource work, links each executable and prints the path to the finished bundle.

This is an experimental build driver for a subset of projects. It uses the installed Swift compiler, resource tools and linker. Its main use today is local simulator development.

## Reuse dependencies with the experimental Rust driver

For simulator Debug builds, keep the same checkout and build directory between runs. The first run compiles everything. Later runs restore verified package objects, module interfaces, SDK imports, resources and unaffected extensions. The launch target always compiles and links.

```sh
cargo build --release
(cd Examples/Counter && xcodegen generate)
target/release/rapid build -project Examples/Counter/Counter.xcodeproj \
  -scheme Counter --config Examples/Counter/rapid.json \
  -derivedDataPath .build/native-example --reuse-dependencies --json
```

Run the last command again after an edit. Inspect `compiled_units`, `resources_reused` and `dependencies_cache`. The import counters distinguish files restored from files generated during compilation.

Rapid checks complete units and their transitive dependencies. A shared module edit rebuilds all consumers. Graph or toolchain changes can invalidate more. The cache is local to one build location because compiled imports embed paths. Use only trusted package sources and build directories. If a local entry fails verification, rebuild with `--repair`. For a clean control, replace `--reuse-dependencies` with `--cold`.

Run `cargo test` for the local checks and `cargo test --test reuse -- --ignored` for the SDK integration test.

## Try the example

Use an arm64 Mac with the developer toolchain, an iOS Simulator SDK, Python 3.9 or later and the `xcodegen` command for the example. Run these commands from the repository root.

```sh
make
(cd Examples/Counter && xcodegen generate)
bin/rapid build -project Examples/Counter/Counter.xcodeproj \
  -scheme Counter --config Examples/Counter/rapid.json --json
```

Edit `Examples/Counter/Library/Sources/Components/Title.swift` and run the build again. The JSON lists which modules compiled and which executables were relinked. Add `--cold` for an independent build in an empty work directory. Use `make verify` to exercise the example in a temporary checkout.

## Build a project

```sh
bin/rapid plan -project /path/to/App.xcodeproj -scheme App --packages /path/to/packages
bin/rapid build -project /path/to/App.xcodeproj -scheme App --packages /path/to/packages \
  -derivedDataPath /path/to/private-output -configuration Debug -sdk iphonesimulator --json
```

- Pick the app target by name. Custom layouts can use a [project description](Examples/Counter/rapid.json). Include all source, resource and configuration roots. Use a dedicated output directory outside the source tree or under its `.build` directory.
- Omit `--packages` for local dependencies. For remote dependencies, supply an offline directory with `checkouts/` matching the resolved revisions and extracted binary frameworks under `artifacts/`. Checkouts and binaries must come from a trusted source. Fingerprinting detects changes and cannot establish provenance.
- `-jobs N` controls the scheduler. By default the driver recompiles a changed Swift module as a unit. The optional `incremental` list enables isolated primary file jobs for named package modules in simulator Debug builds. The compiler may schedule affected files in addition to those edited.
- To check a large module in parallel, try `"interfaceParts": {"Components": 4}`. This splits the compiler's interface work into fixed groups. Every group sees the full source list. The compiler merges the results in source order before clients start. This can shorten edits while spending more CPU time on a clean build. Use it for incremental simulator modules without generated headers. Paired builds do not support this option.
- For a large incremental module, try `"incrementalBatches": {"Components": 4}` to compile four groups. The module must also be listed in `incremental`. A single edit recompiles every file in its original group because a caller can embed another primary’s opaque result type. The driver compares the full frontend request with the clean build and rebuilds the module if the requests differ or other files need compilation. This can cost more than isolated files. The reported file count includes discarded attempts. Grouped modules never use early primary predictions.
- Set `"earlyPrimary": true` to start a likely single-file job while the compiler driver checks dependencies. This experiment requires at least three jobs for the module. A candidate can replace only an identical request from the driver. A diagnostic or argument mismatch runs the regular job. Check `incremental.<module>.early` in the JSON output. The extra work can slow a build when the prediction misses.
- Set `"earlyLink": true` to link a simulator Debug app while one incremental module finishes checking its interface. The linker uses the new objects and predicts unchanged clients from the previous local build. Every client must pass normal dependency checks and the ordered input paths must match exactly. A rebuild, a mismatch or any linker diagnostic discards the prediction. `early_links` lists the executables accepted on a build. Cold, shared and paired builds skip this step.
- With early linking enabled, set `"predictObjects": ["Components"]` to try linking during compilation of a single edited file in a listed incremental module. This optional experiment handles some ASCII string changes, references to numbered members and small changes to eight-digit hexadecimal literals. The compiler still runs. Every object in that module must match the final compiler output byte for byte. A wrong guess can cost an extra link. Unsupported edits use the regular build path.
- `--cold` bypasses all earlier project products, module outputs and generated imports. It leaves the app and build trace in the output directory and skips writing disposable cache entries. It still uses the installed SDK, existing packages and normal filesystem caches. Build timing excludes installing the app and displaying the first frame.

### Reuse a checked build in a fresh output directory

Run `make`, then use either export flag or both on a Debug simulator build. Each export starts with empty project caches. Save the paths from the JSON receipt.

```sh
bin/rapid build -project App.xcodeproj --export-modules --export-product \
  -derivedDataPath .build/producer --json
bin/rapid relink "$relink_kit" -project App.xcodeproj -derivedDataPath .build/linked
bin/rapid restore "$restore_kit" -project App.xcodeproj -derivedDataPath .build/restored
```

- `relink_kit` contains objects and resources. Rapid links each executable again.
- `restore_kit` contains the finished app. Rapid checks a private copy before publishing it. With an explicit project and a new output directory on a volume supporting clones, `--json` reports `"verifier": "native"` when the fast path succeeds.

Use only your own trusted exports. Keep the same driver, toolchain and package mirror, and repeat any `--config` and `--packages` options. A configuration with `canonicalSources` can relocate the source checkout. Rapid rewrites the configured `sourceKey` in the app property list for the new path.

Both commands verify the source inventory and output files. They refuse changed inputs or occupied destinations. Run `build` after an edit. Measure export, relink and restore separately. Only the export compiles source.

### Split a cold build between two Macs

Use two trusted machines with the same toolchain, Rapid version, checkout and offline packages at identical absolute paths. Each needs its own private output directory. With `bin/rapid` on both paths, run this from the receiving machine.

```sh
set -o pipefail
ssh -T builder 'cd /work/App && rapid build -project App.xcodeproj -scheme App --packages /work/packages --cold --send-objects' |
  rapid build -project /work/App/App.xcodeproj -scheme App --packages /work/packages --cold --receive-objects --json
```

Both machines plan the Debug simulator build independently. The sender reserves stdout for compiler outputs. The receiver checks the inputs, each object group and the generated sources before publishing the app. A broken pipe or mismatch fails the build. Use an authenticated connection to a trusted peer because the transferred files contain executable code. This mode requires automatic project discovery and at least one eligible package module.

### Updating images

Set `"resourceOnlyCatalog": "Library/Sources/Components/Artwork.xcassets"` to opt in for one local Swift package catalog in Debug simulator builds. Use it only for a processed catalog whose images have no other consumers during the build. Leave it off if a manifest, source directive or other build tool reads the image data directly.

Rapid recompiles the complete package catalog and regenerates its Swift symbols when existing image bytes change. It compares generated code and the rest of the bundle before reusing compiled objects. The app and each extension receive the new archive. Resource names, catalog metadata and unrelated inputs stay in the ordinary dependency checks. `updated_catalog` names the module, and `reused_links` lists reused executables. Run a separate `--cold` build to check the result.

### Editing shared constants

For simulator Debug builds, run `make constants` once and add `"constantFiles": {"Components": "Library/Sources/Components/Metrics.swift"}` to the example configuration. Each entry selects one file in a package module. Either remove `Components` from `incremental` or give it an `incrementalBatches` count.

Rapid compiles that file from the original source. While compiling the interface and sibling files it puts the same values in private function bodies. This keeps values out of the serialized declarations. A same-width edit to a decimal integer can then reuse the other objects. Check `constant_files` in the JSON result for the decision.

With grouped compilation, the driver keeps a complete set of objects for the projected sources. It links the original initializer from a separate compiler job. An edit to a sibling can reuse its unchanged groups. Changing the initializer starts a new batch history the next time a sibling changes.

The syntax check accepts simple enums and numeric extensions with explicitly typed `static let` properties of type `CGFloat` or `Double`. Other files use ordinary compilation. Changes to the declaration, other sources, compiler inputs or job grouping prevent sibling reuse. Compare the resulting app against a clean build with this option removed when adopting it.

## Boundaries

Use projects with Swift app targets, ordinary package targets, supported framework dependencies and standard resources. Project settings support is partial. In particular, custom build phases, package plugins, user-defined macro targets, custom package traits and dependency overrides can require the full development toolchain. Package manifests must describe a stable graph from their declared inputs.

Rapid generates neither signing credentials nor a distributable archive. The device build path produces unsigned output only. Debug symbols, indexing, previews and intent metadata extraction are outside this driver's build contract. Confirm your app's resources, extensions and behavior against an independent build before relying on it.

## Cache behavior

The default output directory is `.build/rapid` under the project. It contains local compiler state and a separately published app. Repeated builds validate the inputs, cached app and installed copy in the products directory. Unmanaged products and edits to a published app stop publication. A failed compilation keeps diagnostics under `Rapid.noindex/entries/diagnostics`.

If a local cache entry is damaged, repeat the build with `--repair`. Rapid moves the old entries into a separate quarantine directory and rebuilds from source. The JSON result prints that directory. This preserves the existing app until the replacement is ready. It does not authorize replacing an externally edited app.

A changed source can stop recompilation at a module boundary if the compiler emits the same importable interface and generated headers. Extension links may be reused when every input in the ordered link closure matches. Every build starts with a disposable work directory at a stable path. A lock protects compiler records that refer to it.

Keep the output directory private. Anyone who controls a local build cache can supply executable code. Build only trusted checkouts.
