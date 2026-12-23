"""Incremental object emission within a module, using the toolchain's dependency records."""
from __future__ import annotations

from dataclasses import dataclass
import os
from pathlib import Path
import time

from inputs import atomic_bytes, atomic_json, clone, digest, packed, read_json
from project import CONFIG
from publish import exchange
from store import stream_hash, tree


def configured(compiler):
    modules = CONFIG.get("incremental", [])
    if type(CONFIG.get("earlyPrimary", False)) is not bool:
        raise ValueError("earlyPrimary must be a boolean")
    if compiler.tool.release or compiler.tool.destination != "simulator":
        return set()
    if (not isinstance(modules, list) or set(modules) - compiler.modules.keys()
            or set(modules) & compiler.primary_modules):
        raise ValueError("Expected names of regular Swift modules for incremental compilation")
    batches = CONFIG.get("incrementalBatches", {})
    if (not isinstance(batches, dict) or not batches.keys() <= set(modules)
            or any(type(n) is not int or not 1 <= n <= 64 for n in batches.values())):
        raise ValueError("Expected a batch count from 1 to 64 for each selected incremental module")
    return set(modules)


def options(compiler, name):
    """Translate the shared frontend recipe to the driver options with the same meaning."""
    cwd = compiler.build.root
    args = iter(map(str, compiler.commands[name][1:]))
    flags = []
    # The driver derives these for the selected SDK and target.
    derived = {"-target-sdk-version", "-target-sdk-name", "-in-process-plugin-server-path", "-Xllvm"}
    while arg := next(args, None):
        if arg in ("-frontend", "-c", "{sources}", "-enable-objc-interop", "-disable-clang-spi"):
            continue
        if arg in derived:
            next(args)
        elif arg == "-no-serialize-debugging-options":
            flags.extend(["-Xfrontend", arg])
        elif arg == "-explicit-swift-module-map-file":
            flags.extend(["-Xfrontend", arg, "-Xfrontend", next(args)])
        elif arg == "-vfsoverlay":
            path = next(args)
            if Path(path).name != "files.json":
                flags.extend([arg, path])
        else:
            flags.append(arg)
    flags = [f.replace(str(cwd) + "/", "") for f in flags]
    return flags


def inputs(compiler, name, constant):
    cwd = compiler.build.root
    mapping, aliases, versions = {}, {}, {}
    for path, output in compiler.objects[name].items():
        p = Path(path)
        label = str(p.relative_to(cwd)) if cwd in p.parents else path
        if constant and path == constant.source:
            output = compiler.root / name / output.name
        relative = output.relative_to(cwd)
        mapping[label] = {"object": str(relative),
                          "swift-dependencies": str(relative.with_suffix(".swiftdeps"))}
        versions[label] = stream_hash(p)
        if path in compiler.names[name]:
            aliases[label] = compiler.names[name][path]
    if CONFIG.get("canonicalSources") and (aliases.keys() != mapping.keys() or
                                           len(set(aliases.values())) != len(mapping)):
        raise ValueError("Incomplete or ambiguous virtual source paths")
    return mapping, aliases, versions


def read(seed, key, folder, versions, mapping):
    if seed.is_symlink() or seed.parent.is_symlink():
        raise ValueError("Unexpected symlink in compiler state")
    if not seed.is_dir():
        return
    receipt = seed / "metadata.json"
    if receipt.is_symlink():
        raise ValueError("Unexpected incremental receipt")
    record = read_json(receipt)
    files = seed / "files"
    if (record["key"] != key or set(record["versions"]) != set(versions)
            or tree(files) != record["files"] or record["seal"] != seal(record)):
        raise ValueError("Compiler state failed verification")
    for child in files.iterdir():
        clone(child, folder / child.name)
    changed = []
    for source, current in versions.items():
        if record["versions"][source] != current:
            # Source timestamps can be restored by a checkout. A changed input must
            # have its object rebuilt even if its size and timestamp were preserved.
            (folder / Path(mapping[source]["object"]).name).unlink()
            changed.append(source)
    return changed[0] if len(changed) == 1 else None


def driver_options(count):
    # A co-primary caller can embed its callee's concrete opaque result type.
    # Only isolated primaries are safe to replace independently across edits.
    return ["-c", "-incremental", "-enable-incremental-file-hashing", "-verify-incremental-dependencies",
            "-driver-show-job-lifecycle", "-disable-batch-mode", "-j", str(count)]


def compiled_count(log):
    return sum(line.startswith(b"remark: Finished Compiling ") for line in log.read_bytes().splitlines())


def compile_objects(compiler, name, count):
    units = compiler.build.units
    if name in units.hits:
        return
    for task in compiler.build.tasks[name][:1]:
        task.result()
    cwd = compiler.build.root
    folder = compiler.root / name
    relative = folder.relative_to(cwd)
    constant = compiler.constants.get(name)
    if constant and constant.restored:
        return
    mapping, aliases, versions = inputs(compiler, name, constant)
    upstream = [(n, units.exports[n]) for n in compiler.closure[name]]
    batches = CONFIG.get("incrementalBatches", {}).get(name)
    if batches:
        from incremental_batches import ordered_inputs
        order = ordered_inputs(mapping, cwd, batches)
    else:
        order = list(mapping)
    # Only the dedicated constant action can reuse a different initializer.
    projection = digest(constant.projected) if constant else None
    key = digest(packed(["driver-v5", str(cwd), name, units.common, units.asset_key, upstream,
                         mapping, aliases, order, batches, projection]))
    seed = compiler.tool.state / "incremental" / key
    start = time.monotonic()
    changed = None
    if not units.args.rebuild:
        changed = read(seed, key, folder, versions, mapping)
    master = {"swift-dependencies": str(relative / "build.swiftdeps")}
    atomic_json(folder / "map.json", {"": master, **mapping})
    flags = options(compiler, name)
    cmd = [compiler.tool.bin / "swiftc", *driver_options(count), "-output-file-map", relative / "map.json",
           *flags]
    early = False
    predict = CONFIG.get("earlyPrimary", False)
    if aliases:
        data = b"".join(os.fsencode(s) + b"\0" for f in order for s in (f, aliases[f]))
        atomic_bytes(folder / "paths.map", data)
    if batches:
        from incremental_batches import run
        overlay = constant.overlay.relative_to(cwd) if constant else None
        written = run(compiler.tool, cmd, name, folder, cwd, mapping, order, batches, changed,
                      bool(aliases), overlay=overlay)
    else:
        cmd.extend(order)
        if aliases or predict:
            from early_primary import dispatch
            candidate = changed if count >= 3 and predict else None
            early = dispatch(compiler.tool, cmd, flags, folder, cwd, mapping, candidate, name,
                             virtual=relative if aliases else None, predict=predict)
        else:
            compiler.tool.run(name + ".incremental", cmd, folder / "driver.log", cwd=cwd)
        written = compiled_count(folder / "driver.log")
    units.driver_jobs[name] = dict(inputs=len(versions), compiled=written, seconds=time.monotonic() - start, early=early)
    if not units.args.cold:
        units.seeds[name] = units.pool.submit(stage_seed, folder, seed, versions)


def seal(record):
    return digest(packed([record["key"], record["versions"], record["files"]]))


@dataclass(frozen=True)
class Seed:
    staged: Path
    destination: Path

    def publish(self):
        # Both paths are on the build volume. After a swap the old seed belongs
        # to the disposable transaction and will be removed with its other files.
        self.destination.parent.mkdir(exist_ok=True)
        if self.destination.is_symlink() or self.destination.parent.is_symlink():
            raise ValueError("Unexpected symlink in compiler state")
        if self.destination.exists():
            exchange(self.staged, self.destination)
        else:
            self.staged.rename(self.destination)


def stage_seed(folder, destination, versions):
    """Copy only finished driver outputs. Linking and client checks can continue."""
    stage = folder / "seed"
    stage.mkdir()
    files = stage / "files"
    files.mkdir()
    for path in folder.iterdir():
        if path.name == "groups.json" or path.suffix in (
                ".swiftdeps", ".priors", ".o", ".swiftmodule~", ".swiftdeps~"):
            if not path.is_file() or path.is_symlink():
                raise ValueError("Invalid compiler output")
            clone(path, files / path.name)
    record = {"files": tree(files), "key": destination.name, "versions": versions}
    record["seal"] = seal(record)
    atomic_json(stage / "metadata.json", record)
    return Seed(stage, destination)
