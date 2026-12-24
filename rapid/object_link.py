"""Plan one speculative object and compare all final inputs before use."""
from __future__ import annotations

from pathlib import Path
import re

from inputs import ROOT
from project import CONFIG


def selected():
    names = CONFIG.get("predictObjects", [])
    if (not isinstance(names, list) or not all(isinstance(name, str) for name in names)
            or not set(names) <= set(CONFIG.get("incremental", []))):
        raise ValueError("predictObjects must list incremental modules")
    return set(names)


def source_keys(compiler, module):
    inputs = compiler.build.units.products.files
    return [inputs.get(str(Path(p).relative_to(ROOT))) if ROOT in Path(p).parents else None
            for p in compiler.objects[module]]


def predict(compiler, module, record, snapshot, proposed):
    """Look up a single edited source. All paths come from the current plan."""
    from object_prediction import MAX_OBJECT, MAX_SOURCE, suggest
    try:
        key = record["keys"].get(module)
        if not isinstance(key, str) or not re.fullmatch("[0-9a-f]{64}", key):
            return
        old = record.get("versions", {}).get(module)
        if not isinstance(old, list) or len(old) != len(snapshot):
            return
        choices = [(p, name, a) for (p, name, b), a in zip(snapshot, old) if a != b]
        if len(choices) != 1:
            return
        p, name, prior = choices[0]
        if not prior or not re.fullmatch("[0-9a-f]{64}", prior) or p.stat().st_size > MAX_SOURCE:
            return
        found = compiler.build.units.candidate(key, "modules")
        if not found:
            return
        files, info = found
        if info.get("module") != module or any(n not in info["files"] for _, n, _ in snapshot):
            return
        original = files / name
        if original.stat().st_size > MAX_OBJECT:
            return
        predicted = suggest(p.read_bytes(), prior, original.read_bytes())
        if predicted is None:
            return
        folder = compiler.root / "proposed"
        folder.mkdir()
        (folder / name).write_bytes(predicted)
        proposed[module] = tuple((folder if n == name else files) / n for _, n, _ in snapshot)
    except (KeyError, TypeError, AttributeError, ValueError, OSError, RecursionError):
        # A damaged hint cannot stop or authorize an ordinary compile.
        return


def same_file(left, right):
    if (left.is_symlink() or right.is_symlink() or not left.is_file() or not right.is_file()
            or left.stat().st_nlink != 1 or right.stat().st_nlink != 1
            or left.stat().st_size != right.stat().st_size):
        return False
    with left.open("rb") as a, right.open("rb") as b:
        while True:
            block = a.read(1 << 20)
            if block != b.read(1 << 20):
                return False
            if not block:
                return True


def matches(paths, actual):
    """Use no timestamp or digest shortcuts when approving the linker inputs."""
    try:
        return len(paths) == len(actual) and all(same_file(a, b) for a, b in zip(paths, actual))
    except OSError:
        return False
