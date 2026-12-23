"""Overlap linking with a changed Swift module's interface check.

The previous build predicts only the locations of client objects. Regular
dependency checks still select every input. A prediction can never add a hit.
"""
from __future__ import annotations

from functools import partial
from pathlib import Path
import re
import subprocess
import time

from inputs import atomic_json, read_json
from project import CONFIG
from store import verify_trees


def enabled(build):
    flag = CONFIG.get("earlyLink", False)
    if type(flag) is not bool:
        raise ValueError("earlyLink must be a boolean")
    return (flag and not build.args.cold and not build.args.pair and not build.args.shared
            and not build.args.rebuild and not build.tool.release and build.tool.destination == "simulator")


def remember(compiler):
    if enabled(compiler.build):
        units = compiler.build.units
        keys = {k: units.restored.get(k, units.keys[k]) for k in compiler.objects}
        atomic_json(units.local / "link-inputs.json", {"direct": units.direct, "keys": keys})


def previous(units):
    path = units.local / "link-inputs.json"
    if path.is_symlink() or not path.is_file():
        return None
    try:
        record = read_json(path)
        if (isinstance(record, dict) and isinstance(record.get("keys"), dict)
                and isinstance(record.get("direct"), dict) and record["direct"].keys() == units.direct.keys()):
            return record
    except (OSError, ValueError, RecursionError):
        pass
    return None


def attach(compiler, jobs, incremental):
    from schedule import Job
    if not enabled(compiler.build) or not incremental:
        return
    units = compiler.build.units
    if not units.asset_hit or not units.cutoff:
        return
    record = previous(units)
    if not record:
        return
    changes = [k for k, value in units.direct.items() if value != record["direct"][k]]
    if len(changes) != 1 or changes[0] not in incremental or changes[0] in units.hits:
        return
    module = changes[0]
    dependencies = [("object", module, 0), ("clients", module)]
    if module in compiler.constants:
        dependencies.append(("constants", module))
    # Snapshot the plan before check_imports can replace any object lists.
    targets = {name: compiler.link_spec(name) for name in compiler.entries}
    targets = {name: spec for name, spec in targets.items() if module in spec["units"]}
    if not targets:
        return
    clients = {k for spec in targets.values() for k in spec["units"] if k != module}
    plan = {k: tuple(compiler.objects[k].values()) for k in clients}
    pending = {k: record["keys"].get(k) for k in clients - units.hits}
    prepared = {}
    jobs["clients", module] = Job((), partial(prepare, units, plan, pending, prepared))
    for name, spec in targets.items():
        jobs["prelink", name] = Job(tuple(dependencies), partial(attempt, compiler, name, module, spec, prepared))


def prepare(units, plan, pending, prepared):
    """Validate each immutable cache tree once, including clients shared by two targets."""
    from native_units import _receipt
    trees, checked = {}, {}
    try:
        for name, key in pending.items():
            if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
                return
            directory = units._find(key, "modules")
            if not directory:
                return
            folder, record = _receipt(directory, key, "modules")
            files = tuple(folder / path.name for path in plan[name])
            if record.get("module") != name or any(f.name not in record["files"] for f in files):
                return
            trees[folder] = record["files"]
            checked[key] = (folder, record)
            plan[name] = files
        if verify_trees(trees):
            # Make only the complete, checked set visible to concurrent lookups.
            # The scheduler still has to select the same key for each client.
            units.checked_clients = checked
            prepared.update(plan)
    except (OSError, ValueError, KeyError, TypeError, RecursionError):
        return


def attempt(compiler, name, module, spec, prepared):
    from native_compile import link_command
    units = compiler.build.units
    if not prepared or module in units.exports or module not in units.driver_jobs:
        return
    # The edited objects, including the separate literal job, are now final.
    paths = dict(prepared)
    paths[module] = tuple(compiler.objects[module].values())
    ordered = [str(p) for k in spec["units"] for p in paths[k]]
    if any("\n" in path or "\r" in path for path in ordered):
        return
    try:
        stage = compiler.root / (name + ".early")
        stage.mkdir()
        listing, output = stage / "objects.list", stage / Path(spec["binary"]).name
        listing.write_text("\n".join(ordered) + "\n")
        tool = compiler.tool
        args = link_command(tool, spec, compiler.products, listing, output)
        start = time.monotonic()
        result = subprocess.run(args, stdin=subprocess.DEVNULL, capture_output=True)
        tool.events.append(dict(job=name + ".early", start=start - tool.start,
                                seconds=time.monotonic() - start, exit=result.returncode))
        # A warning or failure must be reproduced with the actual inputs.
        if not (result.returncode or result.stderr or result.stdout):
            compiler.early[name] = module, spec, paths, output
    except OSError:
        return


def accept(compiler, name, spec):
    if name not in compiler.early or compiler.package_outputs:
        return False
    module, predicted, paths, output = compiler.early[name]
    if predicted != spec or output.is_symlink() or not output.is_file() or output.stat().st_nlink != 1:
        return False
    for k in spec["units"]:
        if k != module and k not in compiler.build.units.hits:
            return False
        if paths[k] != tuple(compiler.objects[k].values()):
            return False
    output.chmod(0o755)
    output.rename(compiler.build.app / spec["binary"])
    compiler.used_early.add(name)
    return True
