"""Emit an importable module from fixed groups of primary files."""
from __future__ import annotations

from project import CONFIG


def widths(compiler, incremental):
    configured = CONFIG.get("interfaceParts", {})
    if configured == {} or compiler.tool.release or compiler.tool.destination != "simulator":
        return {}
    if (not isinstance(configured, dict) or not configured.keys() <= incremental
            or configured.keys() & compiler.headers or compiler.build.args.pair
            or any(type(width) is not int or not 2 <= width <= 32 for width in configured.values())):
        raise ValueError("interfaceParts requires incremental modules without generated headers and widths from 2 to 32")
    return {name: min(width, len(compiler.objects[name])) for name, width in configured.items()}


def needed(compiler, name):
    primary = compiler.constants.get(name)
    return name not in compiler.build.units.hits and not (primary and primary.restored)


def command(compiler, name):
    args = compiler.commands[name].copy()
    folder = compiler.root / name
    if name in compiler.constants:
        compiler.constants[name].redirect(args, folder / "files.json")
    inputs = [compiler.names[name].get(path, path) for path in compiler.objects[name]]
    parts = [folder / f"{i}.part.swiftmodule" for i in range(len(inputs))]
    return args, folder, inputs, parts


def emit(compiler, name, group, width):
    if not needed(compiler, name):
        return
    for task in compiler.build.tasks[name][:1]:
        task.result()
    args, folder, inputs, parts = command(compiler, name)
    selected = range(group, len(inputs), width)
    args[args.index("-c")] = "-emit-module"
    files = []
    for i, path in enumerate(inputs):
        if i in selected:
            files.append("-primary-file")
        files.append(path)
    index = args.index("{sources}")
    args[index:index + 1] = files
    args.append("-experimental-skip-non-inlinable-function-bodies-without-types")
    for i in selected:
        args.extend(["-o", parts[i]])
    compiler.tool.run(f"{name}.part{group}", args, folder / f"part{group}.log")


def merge(compiler, name):
    if needed(compiler, name):
        args, folder, _, parts = command(compiler, name)
        args[args.index("-c")] = "-merge-modules"
        index = args.index("{sources}")
        args[index:index + 1] = parts
        args.extend(["-emit-module", "-o", compiler.imports / (name + ".swiftmodule")])
        compiler.tool.run(name + ".merge", args, folder / "merge.log")
    compiler.build.units.finish_interface(name, compiler)
