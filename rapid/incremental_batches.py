"""Recompile an entire clean batch whenever one of its primaries changes.

A primary may embed the concrete result of an opaque function in a co-primary.
Keep the compiler driver in charge of other dependencies. If it schedules a
different job, discard the attempt and compile the entire module from scratch.
"""
from __future__ import annotations

import os
from pathlib import Path

from early_primary import helper
from inputs import atomic_json, digest, read_json


def ordered_inputs(mapping, cwd, count):
    """Spread large files across the driver's contiguous, nearly equal partitions."""
    files = list(mapping)
    count = min(count, len(files))
    base, extra = divmod(len(files), count)
    groups = [[] for _ in range(count)]
    loads = [0] * count
    sizes = [(cwd / f).stat().st_size for f in files]
    # Coarse classes avoid moving a file to another job for every small edit.
    weights = [1800 + (1 << max(0, n - 1).bit_length()) for n in sizes]
    for i in sorted(range(len(files)), key=lambda i: -weights[i]):
        available = (j for j, group in enumerate(groups) if len(group) < base + (j < extra))
        slot = min(available, key=lambda j: (loads[j], len(groups[j]), j))
        groups[slot].append(i)
        loads[slot] += weights[i]
    return [files[i] for group in groups for i in sorted(group)]


def request(data, order, mapping):
    """Require the ordered inputs and the matching pair of outputs for every primary."""
    args = [os.fsdecode(arg) for arg in data.split(b"\0")]
    if args[1:3] != ["-frontend", "-c"] or args[-1] or not args[0].startswith("/"):
        raise ValueError("Invalid frontend request")
    i, sources = 3, []
    for source in order:
        if args[i:i+1] == ["-primary-file"]:
            sources.append(source)
            i += 1
        if args[i:i+1] != [source]:
            raise ValueError("Unexpected source order in incremental batch")
        i += 1
    if not sources or any(flag in args[i:] for flag in ("-primary-file", "-primary-filelist", "-filelist")):
        raise ValueError("Unexpected primary inputs")
    for flag, kind in [("-emit-reference-dependencies-path", "swift-dependencies"), ("-o", "object")]:
        outputs = [args[j + 1] for j in range(i, len(args) - 1) if args[j] == flag]
        if outputs != [mapping[path][kind] for path in sources]:
            raise ValueError("Unexpected output order in incremental batch")
    return {"sources": sources, "request": digest(data)}


def clear(folder):
    """Reset this module's private driver state. Keep the generated maps and logs."""
    for path in folder.iterdir():
        if path.name == "groups.json" or path.suffix in (".o", ".swiftdeps", ".priors", ".swiftmodule~", ".swiftdeps~"):
            if path.is_symlink() or not path.is_file():
                raise ValueError("Unexpected file in incremental workspace")
            path.unlink()


def run(tool, cmd, name, folder, cwd, mapping, order, count, changed, virtual, *, overlay=None):
    relative = folder.relative_to(cwd)
    groups = folder / "groups.json"
    records = folder / "requests"
    flags = ["-driver-use-frontend-path", str(helper()), "-driver-filelist-threshold", "50000",
             "-Xfrontend", "-disable-incremental-llvm-codegen",
             "-Xfrontend", "-rapid-job-records=" + str(relative / "requests")]
    if virtual:
        flags += ["-Xfrontend", "-rapid-source-map=" + str(relative / "paths.map")]
    if virtual or overlay:
        flags += ["-Xfrontend", "-vfsoverlay", "-Xfrontend", str(overlay or relative / "files.json")]

    def execute(number, label):
        records.mkdir()
        args = cmd.copy()
        pos = args.index("-disable-batch-mode")
        args[pos:pos + 1] = ["-enable-batch-mode", "-driver-batch-count", str(number)]
        tool.run(name + "." + label, [*args, *flags, *order], folder / (label + ".log"), cwd=cwd)
        observed = []
        for path in records.iterdir():
            if path.is_symlink() or not path.is_file() or not path.name.startswith("request."):
                raise ValueError("Unexpected frontend trace")
            observed.append(request(path.read_bytes(), order, mapping))
            path.unlink()
        records.rmdir()
        return sorted(observed, key=lambda job: job["sources"])

    attempted = 0
    if changed and groups.is_file():
        prior = read_json(groups)
        source_set = [s for job in prior for s in job["sources"]]
        if sorted(source_set) != sorted(mapping):
            raise ValueError("Incomplete incremental batch record")
        target, = [job for job in prior if changed in job["sources"]]
        for source in target["sources"]:
            # read() removed the changed primary. Invalidate its co-primaries too.
            if source != changed:
                (cwd / mapping[source]["object"]).unlink()
        actual = execute(1, "batch")
        attempted = sum(len(job["sources"]) for job in actual)
        if actual == [target]:
            return attempted
    clear(folder)
    full = execute(count, "complete")
    if sorted(s for job in full for s in job["sources"]) != sorted(mapping):
        raise ValueError("Incomplete clean batch execution")
    atomic_json(groups, full)
    return attempted + len(mapping)
