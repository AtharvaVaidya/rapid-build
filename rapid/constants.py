"""Isolate a file of typed constants in simulator Debug builds.

The real primary sees the original initializer. The interface and its other
primaries see an equivalent private getter so the literal stays in a body.
Only the checked value spans can vary when reusing the remaining objects.
"""
from __future__ import annotations

import json
from pathlib import Path
import re
import subprocess

from batches import partition
from inputs import HERE, atomic_json, clone, digest, packed, read_json
from project import CONFIG, ROOT


def checker():
    path = HERE.parent / ".build/constants"
    if not path.is_file() or path.resolve() != path:
        raise ValueError("Run make constants before using constantFiles")
    return path


def project(data, positions):
    """Preserve every byte outside the initializer, including declaration order and trivia."""
    mask, output, helpers = bytearray(data), bytearray(), bytearray()
    previous = 0
    for i, position in enumerate(positions):
        lo, hi, kind = position["start"], position["end"], position["type"]
        if (type(lo) is not int or type(hi) is not int or not previous <= lo < hi <= len(data)
                or kind not in ("Double", "CGFloat") or not re.fullmatch(rb"[0-9]{1,9}", data[lo:hi])):
            raise ValueError("Invalid constant initializer range")
        # Use a separate namespace per file. Private names cannot become entry points.
        name = f"_rapidValue_{i}".encode()
        if name in data:
            return None
        mask[lo:hi] = b" " * (hi - lo)
        output.extend(data[previous:lo] + name + b"()")
        helpers.extend(b"\nprivate nonisolated func " + name + b"() -> " + kind.encode()
                       + b" { " + data[lo:hi] + b" }\n")
        previous = hi
    if not helpers:
        return None
    output.extend(data[previous:])
    # Binding spans as well as the masked bytes prevents ambiguous whitespace matches.
    return bytes(output + helpers), digest(packed([digest(mask), positions]))


def candidates(compiler, incremental):
    requested = CONFIG.get("constantFiles", {})
    if not isinstance(requested, dict):
        raise ValueError("Expected constantFiles to map module names to source paths")
    if not requested or compiler.tool.release or compiler.tool.destination != "simulator":
        return {}
    result = {}
    for name, relative in requested.items():
        if (not isinstance(relative, str) or Path(relative).is_absolute()
                or Path(relative).suffix != ".swift" or ".." in Path(relative).parts):
            raise ValueError("Use a relative Swift file in constantFiles")
        path = ROOT / relative
        sources = compiler.objects.get(name, {})
        if name in incremental and name not in CONFIG.get("incrementalBatches", {}):
            continue
        if (name not in compiler.modules or name in compiler.primary_modules
                or name in compiler.headers or name in compiler.build.units.hits or len(sources) < 2
                or str(path) not in sources or path.resolve() != path or path.stat().st_size > 262144):
            continue
        data = path.read_bytes()
        if digest(data) != compiler.build.units.products.files[str(path.relative_to(ROOT))]:
            raise ValueError("Constant source changed during planning")
        checked = subprocess.run([checker()], input=data, capture_output=True, check=True, timeout=15)
        projected = project(data, json.loads(checked.stdout))
        if projected is not None:
            result[name] = Primary(str(path), *projected)
    return result


class Primary:
    def __init__(self, source, projected, shape):
        self.source, self.projected, self.shape = source, projected, shape
        self.restored = False

    def prepare(self, compiler, name, count, weights):
        units = compiler.build.units
        if name in units.hits:
            return
        for task in compiler.build.tasks[name][:1]:
            task.result()
        sources = list(compiler.objects[name])
        self.groups = [[s for s in group if s != self.source] for group in partition(sources, count, weights)]
        directory = compiler.root / name
        model = directory / "Constants.swift"
        model.write_bytes(self.projected)
        self.overlay = directory / "constants.json"
        names = compiler.names[name]
        if names:
            table = read_json(directory / "files.json")
            row, = [item for item in table["roots"] if item["external-contents"] == self.source]
            row["external-contents"] = str(model)
        else:
            table = {"version": 0, "use-external-names": False,
                     "roots": [{"type": "file", "name": self.source, "external-contents": str(model)}]}
        atomic_json(self.overlay, table)
        inputs = [(names.get(s, s), self.shape if s == self.source else digest(Path(s).read_bytes())) for s in sources]
        layout = [[names.get(s, s) for s in group] for group in self.groups]
        imports = [(n, units.exports[n]) for n in compiler.closure[name]]
        self.signature = digest(packed(["constants-v1", units.common, units.asset_key, name, inputs, layout, imports]))
        self.index = units.local / "constants" / (self.signature + ".json")
        if self.index.is_symlink() or self.index.parent.is_symlink():
            raise ValueError("Invalid constant index path")
        if name in CONFIG.get("incrementalBatches", {}):
            # The driver owns a complete set of objects for its overlay. Put the
            # real initializer in a separate directory so only it reaches the link.
            output = compiler.objects[name][self.source]
            literal = directory / "literal"
            literal.mkdir()
            compiler.objects[name][self.source] = literal / output.name
        if not self.index.exists():
            return
        key = read_json(self.index)
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            raise ValueError("Invalid constant index")
        prior = units.candidate(key, "modules")
        if not prior:
            return
        files, record = prior
        if (record.get("constants") != self.signature or record["module"] != name
                or record["files"].keys() != units.pieces(name, compiler).keys()):
            raise ValueError("Mismatched constant group")
        clone(files / "interface.swiftmodule", compiler.imports / (name + ".swiftmodule"))
        for source, output in compiler.objects[name].items():
            if source != self.source:
                compiler.objects[name][source] = files / output.name
        self.restored = True

    def emit(self, compiler, name):
        if name not in compiler.build.units.hits:
            compiler.frontend(name, [self.source], "constants")

    def redirect(self, command, original):
        if str(original) in command:
            command[command.index(str(original))] = str(self.overlay)
        else:
            command.extend(["-vfsoverlay", str(self.overlay)])

    def save(self, key):
        self.index.parent.mkdir(exist_ok=True)
        atomic_json(self.index, key)
