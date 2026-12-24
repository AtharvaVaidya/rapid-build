"""Lower an iOS target graph to frontend, Clang and link actions."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import shlex

from early_link import accept
from inputs import atomic_bytes, clone, digest
from schedule import compile_jobs, schedule
from native_assets import minimum
from native_packages import identifier
from native_project import inside
from paths import source_paths
from project import CONFIG, TARGETS, ROOT


def header_map(node, directory, cache):
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / "module.modulemap"
    if node.language == "clang":
        headers = node.headers
        explicit = headers / "module.modulemap"
        if explicit.is_file():
            return explicit
        name = node.module + ".h"
        umbrella = next((p for p in [headers / name, headers / node.module / name] if p.is_file()), None)
        rule = "umbrella " + ("header " if umbrella else "") + json.dumps(str(umbrella or headers))
    else:
        rule = f'header "{node.module}-Swift.h"'
    # The importer records the module map's path and modification time in its PCM.
    # Clone the exact input so an unchanged map retains its original timestamp.
    data = f"module {node.module} {{\n{rule}\nexport *\n}}\n".encode()
    if cache.is_symlink():
        raise ValueError("Unexpected header map cache")
    cache.mkdir(exist_ok=True)
    original = cache / digest(data)
    if original.is_symlink() or (original.exists() and not original.is_file()):
        raise ValueError("Invalid module map path")
    if not original.exists() or original.read_bytes() != data:
        atomic_bytes(original, data)
    clone(original, path)
    return path


def swift_settings(node):
    spec = node.manifest
    tools_version = spec["toolsVersion"]["_version"].split(".")[0]
    dialect = max(spec.get("swiftLanguageVersions") or [tools_version])
    result = ["-D", "SWIFT_PACKAGE", "-D",
              "SWIFT_MODULE_RESOURCE_BUNDLE_" + ("AVAILABLE" if node.resources else "UNAVAILABLE"),
              "-Xcc", "-DSWIFT_PACKAGE"]
    if node.spec.get("packageAccess"):
        result.extend(["-package-name", identifier(node.package)])
    for name in sorted(node.traits):
        result.extend(["-D", name])
    for key, val in node.settings("swift"):
        if key == "treatAllWarnings" and val == "error":
            result.append("-warnings-as-errors")
        elif key == "swiftLanguageMode":
            dialect = val
        elif key in {"defaultIsolation", "enableExperimentalFeature", "enableUpcomingFeature", "define"}:
            option = {"defaultIsolation": "-default-isolation", "enableExperimentalFeature": "-enable-experimental-feature",
                      "enableUpcomingFeature": "-enable-upcoming-feature", "define": "-D"}[key]
            result.extend([option, val])
        else:
            raise ValueError(f"Unsupported Swift setting: {key}")
    return ["-swift-version", dialect, *result]


def target_settings(entry):
    s = entry.settings
    args = ["-swift-version", s["SWIFT_VERSION"].removesuffix(".0")]
    if entry.extension:
        args.append("-application-extension")
    if s.get("SWIFT_TREAT_WARNINGS_AS_ERRORS") == "YES":
        args.append("-warnings-as-errors")
    if s.get("SWIFT_DEFAULT_ACTOR_ISOLATION"):
        args.extend(["-default-isolation", s["SWIFT_DEFAULT_ACTOR_ISOLATION"]])
    for condition in s.get("SWIFT_ACTIVE_COMPILATION_CONDITIONS", "").split():
        if condition != "DEBUG" or s.get("CONFIGURATION", "Debug") == "Release":
            args.extend(["-D", condition])
    return args


def link_command(tool, spec, products, listing, output):
    target = tool.target(spec["deployment"])
    dedup = "" if tool.release else ",-no_deduplicate"
    cmd = [tool.bin / "clang", "-Xlinker", "-reproducible", "-target", target,
           "-isysroot", tool.sdk, "-Os" if tool.release else "-O0", "-F" + str(products), "-L" + str(products),
           "-filelist", listing, f"-Wl,-dead_strip{dedup},-objc_abi_version,2,-x,-S,-objc_stubs_small",
           "-fobjc-link-runtime", "-L" + str(tool.lib / tool.sdk_name), "-L/usr/lib/swift"]
    for runpath in spec["runpaths"]:
        cmd += ["-Xlinker", "-rpath", "-Xlinker", runpath]
    if spec["extension"]:
        cmd += ["-fapplication-extension", "-Wl,-e,_NSExtensionMain"]
    for framework in spec["frameworks"]:
        cmd.extend(["-framework", framework])
    cmd += ["-l" + lib for lib in spec["libraries"]]
    return cmd + ["-o", output]


def link_executable(tool, name, spec, products, listing, output, log):
    """Give newly linked entry points the same deployment mode as the packaged runtime."""
    cmd = link_command(tool, spec, products, listing, output)
    tool.run(name + ".link", cmd, log)
    if output.is_symlink() or not output.is_file() or output.stat().st_nlink != 1:
        raise ValueError("Invalid linked executable")
    output.chmod(0o755)


def primary_modules(config, tool, modules, objects):
    """Use a separate, single-process reference for selected ordered primary files."""
    names = config.get("primaryModules", [])
    if (type(names) is not list or not all(type(name) is str and name for name in names)
            or names != sorted(set(names)) or not set(names) <= modules.keys()
            or (names and (tool.release or tool.destination != "simulator"))):
        raise ValueError("Invalid all-primary Debug configuration")
    for name in names:
        count = config.get("batches", {}).get(name, 1)
        if type(count) is not int or count != 1 or not objects.get(name):
            raise ValueError("Each all-primary reference needs one complete group")
    return frozenset(names)


class Compiler:
    def __init__(self, build):
        self.build, self.tool, self.graph = build, build.tool, build.graph
        self.nodes = self.graph.targets
        self.entries = self.graph.project.entries
        self.modules = {n: t for n, t in self.nodes.items() if t.language == "swift"}
        self.clang = {n: t for n, t in self.nodes.items() if t.language == "clang"}
        self.root, self.products = build.output, build.products
        self.closure = {n: self.graph.closure(t.dependencies) for n, t in self.nodes.items()}
        self.closure.update(self.graph.entry)
        self.headers = set(k for n in self.clang for k in self.closure[n] if k in self.modules)
        self.imports = build.root / "imports"
        self.imports.mkdir()
        self.maps = {k: header_map(t, build.root / "headers" / k, build.tool.state / "maps") for k, t in self.nodes.items()
                     if k in self.clang or k in self.headers}
        self.commands = {}
        self.objects = {}
        self.package_outputs = {}
        self.early = {}
        self.used_early = set()
        self.names = {}

    def plan_sources(self, prepared):
        for name, files in self.build.sources.items():
            directory = self.root / name
            directory.mkdir()
            self.objects[name] = {str(f): directory / f"{i}.o" for i, f in enumerate(files)}
        self.primary_modules = primary_modules(CONFIG, self.tool, self.modules, self.objects)
        self.build.units.load(self, prepared)
        # Restored units need no new source overlays or compiler commands.
        for name in self.objects:
            if name not in self.clang and name not in self.build.units.hits:
                self.commands[name], self.names[name] = self.swift(name)

    def c_imports(self, name, objc=False):
        args = []
        for lib in self.closure[name]:
            if lib in self.clang:
                args.extend(["-I" + str(self.clang[lib].headers), "-fmodule-map-file=" + str(self.maps[lib])])
            elif objc and lib in self.headers:
                args.extend(["-I" + str(self.maps[lib].parent), "-fmodule-map-file=" + str(self.maps[lib])])
        return args

    def headers_and_defines(self, node):
        args = []
        for k, value in node.settings("c"):
            if k == "headerSearchPath":
                args += ["-I" + str(inside(node.base, node.path / value))]
            elif k == "define":
                args += ["-D" + value]
            else:
                raise ValueError(f"Unsupported C setting: {k}")
        return args

    def swift(self, name):
        if name in self.modules:
            node = self.modules[name]
            deployment = minimum(node, self.tool)
            options = swift_settings(node)
            c_options = self.headers_and_defines(node)
        else:
            entry = self.entries[name]
            deployment = entry.settings["IPHONEOS_DEPLOYMENT_TARGET"]
            options, c_options = target_settings(entry), []
        cmd = self.tool.swift(name, deployment, self.products, self.build.map, self.build.cache)
        cmd[cmd.index("-I") + 1] = str(self.imports)
        cmd += options
        for arg in [*self.c_imports(name), *c_options]:
            cmd += ["-Xcc", arg]
        aliases, overlay = source_paths(list(self.objects[name]), self.root / name / "files.json",
                                        packages=self.graph.packages.packages / "checkouts",
                                        generated=self.build.generated)
        return cmd + overlay, aliases

    def frontend(self, name, files=None, part="module", *, emit_module=False):
        cmd = self.commands[name].copy()
        if name in self.constants and part != "constants":
            self.constants[name].redirect(cmd, self.root / name / "files.json")
        whole = (files is not None and len(files) == len(self.objects[name])
                 and name not in self.primary_modules)
        if emit_module and (not whole or name not in self.modules or name in self.headers):
            raise ValueError("Combined module emission requires all sources and no generated header")
        primary = set(files) if files and not whole else set()
        if name in self.primary_modules and files is not None:
            ordered = [source for source in self.objects[name] if source in primary]
            if not ordered or ordered != list(files):
                raise ValueError("Unordered or incomplete primary membership")
        inputs = []
        for source in self.objects[name]:
            if source in primary:
                inputs.append("-primary-file")
            inputs.append(self.names[name].get(source, source))
        index = cmd.index("{sources}")
        cmd[index:index + 1] = inputs
        if files is None:
            cmd[cmd.index("-c")] = "-emit-module"
            cmd += ["-experimental-skip-non-inlinable-function-bodies-without-types",
                    "-o", self.imports / (name + ".swiftmodule")]
            if name in self.headers:
                cmd += ["-emit-objc-header-path", self.maps[name].parent / (name + "-Swift.h")]
        else:
            if whole:
                cmd += ["-whole-module-optimization", "-num-threads", "3"]
            if emit_module:
                cmd += ["-emit-module-path", self.imports / (name + ".swiftmodule")]
            listing = self.root / name / (str(part) + ".list")
            listing.write_text("".join(str(self.objects[name][s]) + "\n" for s in files))
            cmd += ["-output-filelist", listing]
            if self.tool.destination == "simulator" and not self.tool.release:
                # Outputs are always new. The incremental hash would embed temporary paths.
                cmd.append("-disable-incremental-llvm-codegen")
        self.tool.run(f"{name}.{part}", cmd, self.root / name / (str(part) + ".log"))

    def c_flags(self, name, ext):
        node = self.clang[name]
        sdk = self.tool
        cmd = [sdk.bin / "clang", "-target", sdk.target(minimum(node, sdk)), "-isysroot", sdk.sdk,
               *(["-Os"] if sdk.release else ["-O0", "-DDEBUG=1"]), "-fblocks", "-DSWIFT_PACKAGE", "-DXcode",
               "-I" + str(node.headers), "-F" + str(self.products), *self.c_imports(name, True),
               *self.headers_and_defines(node)]
        if CONFIG.get("canonicalSources"):
            mirror = self.graph.packages.packages / "checkouts"
            for path, alias in [(ROOT, "/^wt"), (mirror, "/^packages"), (self.build.generated, "/^generated")]:
                cmd.append(f"-fmacro-prefix-map={path}={alias}")
        if ext in (".m", ".mm"):
            cmd += ["-fobjc-arc", "-fobjc-weak", "-fmodules", "-fmodule-name=" + node.module,
                    "-fmodules-cache-path=" + str(self.build.cache), "-DOBJC_OLD_DISPATCH_PROTOTYPES=1"]
            if node.resources:
                cmd += ["-include", self.build.generated / name / "resource_bundle_accessor.h"]
        if ext in (".mm", ".cpp", ".cc", ".cxx"):
            cmd += ["-std=" + (node.manifest.get("cxxLanguageStandard") or "gnu++20"), "-stdlib=libc++"]
        elif ext in (".c", ".m") and node.manifest.get("cLanguageStandard"):
            cmd += ["-std=" + node.manifest["cLanguageStandard"]]
        return cmd

    def c_compile(self, name, batch):
        first = Path(batch[0])
        flags = self.c_flags(name, first.suffix)
        outputs = self.objects[name]
        # Relative environment include paths depend on the invoking directory.
        include_env = ("CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH", "OBJCPLUS_INCLUDE_PATH")
        # The toolchain launcher may supply an absolute CPATH even in a clean
        # environment. An empty path component also denotes the current directory.
        if len(batch) == 1 or any(
            not os.path.isabs(path)
            for key in include_env if key in os.environ
            for path in os.environ[key].split(os.pathsep)
        ):
            for source in batch:
                dest = outputs[source]
                self.tool.run(f"{name}.{dest.stem}", [*flags, "-c", source, "-o", dest], dest.with_suffix(".log"))
            return
        # With multiple inputs the driver derives each output from its basename.
        # Keep those outputs private until the whole invocation succeeds.
        directory = outputs[batch[0]].with_suffix(".group")
        directory.mkdir()
        moves = {directory / Path(src).with_suffix(".o").name: outputs[src] for src in batch}
        if len(moves) != len(batch) or any(not Path(src).is_absolute() or Path(src).suffix != first.suffix
                                           for src in batch):
            raise ValueError(f"Incompatible translation units in {name}")
        self.tool.run(f"clang.{name}.{directory.stem}", [*flags, "-fintegrated-cc1", "-c", *batch],
                      directory.with_suffix(".log"), cwd=directory)
        if set(directory.iterdir()) != moves.keys() or any(
            path.is_symlink() or not path.is_file() or path.stat().st_nlink != 1 or os.path.lexists(dest)
            for path, dest in moves.items()
        ):
            raise ValueError(f"Unexpected compiler outputs in {name}")
        for path, dest in moves.items():
            path.rename(dest)
        directory.rmdir()

    def link_spec(self, name):
        entry = self.entries[name]
        libraries, frameworks = set(), set()
        for lib in self.graph.entry[name]:
            node = self.nodes[lib]
            if node.language == "binary":
                frameworks.add(node.name)
            for option, value in node.settings("linker"):
                if option == "linkedFramework":
                    frameworks.add(value)
                elif option == "linkedLibrary":
                    libraries.add(value)
                else:
                    raise ValueError(f"Unrecognized linker setting {option}")
        if not entry.extension:
            frameworks.update(TARGETS[self.build.args.target].get("frameworks", []))
        return dict(deployment=entry.settings["IPHONEOS_DEPLOYMENT_TARGET"], extension=entry.extension,
                    runpaths=list(dict.fromkeys(shlex.split(entry.settings["LD_RUNPATH_SEARCH_PATHS"]))),
                    frameworks=sorted(frameworks), libraries=sorted(libraries),
                    binary=str(entry.path / entry.settings["PRODUCT_NAME"]),
                    units=[k for k in [name, *self.graph.entry[name]] if k in self.objects])

    def combine(self, name):
        """Retain the package boundary and its public symbols before the final device link."""
        node = self.nodes[name]
        folder = self.root / name
        listing = folder / "package.list"
        listing.write_text("".join(str(p) + "\n" for p in self.objects[name].values()))
        output = folder / "package.o"
        tool = self.tool
        cmd = [tool.bin / ("clang++" if name in self.clang else "clang"), "-Xlinker", "-reproducible",
               "-target", tool.target(minimum(node, tool)), "-r", "-isysroot", tool.sdk,
               "-Os" if tool.release else "-O0", "-filelist", listing, "-nostdlib", "-fobjc-link-runtime"]
        if name in self.clang:
            cmd.append("-fobjc-arc")
        tool.run(name + ".package", [*cmd, "-o", output], folder / "package.log")
        return name, output

    def link(self, name):
        spec = self.link_spec(name)
        if self.build.units.restore_link(name, spec) or accept(self, name, spec):
            return
        objects = []
        for lib in spec["units"]:
            if lib in self.package_outputs:
                objects.append(self.package_outputs[lib])
            else:
                objects.extend(self.objects[lib].values())
        listing = self.root / (name + ".link")
        listing.write_text("".join(str(obj) + "\n" for obj in objects))
        link_executable(self.tool, name, spec, self.products, listing, self.build.app / spec["binary"],
                        self.root / (name + ".log"))

    def interface(self, name):
        for task in self.build.tasks[name][:1]:
            task.result()
        if name in self.modules and name not in self.build.units.hits:
            if name not in self.constants or not self.constants[name].restored:
                self.frontend(name)
        self.build.units.finish_interface(name, self)

    def execute(self):
        width = self.build.args.jobs
        jobs = compile_jobs(self)
        if self.build.args.pair:
            from pairing import execute
            report = execute(self, jobs, width)
            if self.build.args.pair == "send":
                return report
        else:
            report = None
            schedule(jobs, width)
        with ThreadPoolExecutor(width) as workers:
            if self.tool.destination == "device":
                packages = [n for n in self.objects if n not in self.entries]
                self.package_outputs = dict(workers.map(self.combine, packages))
            self.build.bundles()
            links = [workers.submit(self.link, n) for n in self.entries]
            # Linkers use objects and framework paths, never the compiler's import cache.
            if self.build.units.imports:
                units = self.build.units
                units.retirement = units.pool.submit(units.imports.retire_clone)
            for task in links:
                task.result()
        return report
