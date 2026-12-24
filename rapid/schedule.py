"""Schedule module interfaces and object code on independent dependency edges."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from functools import partial
from graphlib import TopologicalSorter
from heapq import heappop, heappush
from pathlib import Path

import interfaces
from batches import partition, translation_units
from constants import candidates
from early_link import attach
from incremental import configured as incremental_modules, compile_objects
from prefetch import framework_probes
from project import CONFIG, ROOT


@dataclass(frozen=True)
class Job:
    requires: tuple
    perform: object
    weight: int = 1
    outputs: object = None


def schedule(jobs, capacity, incoming=None):
    """Prefer actions that unlock the longest remaining chain. Never exceed the job limit."""
    incoming = incoming or {}
    if not incoming.keys() <= jobs.keys():
        raise ValueError("Unknown incoming job")
    deps = {k: job.requires for k, job in jobs.items()}
    order = tuple(TopologicalSorter(deps).static_order())
    if len(order) != len(jobs):
        raise ValueError("Missing build dependency")
    cost = {k: jobs[k].weight for k in order}
    for key in reversed(order):
        for parent in deps[key]:
            cost[parent] = max(cost[parent], cost[key] + jobs[parent].weight)
    queue = TopologicalSorter(deps)
    queue.prepare()
    ready, pending = [], {}
    with ThreadPoolExecutor(capacity) as pool:
        try:
            while queue.is_active():
                for key in queue.get_ready():
                    if key in incoming:
                        pending[incoming[key]] = key
                    else:
                        heappush(ready, (-cost[key], key))
                # Waiting for a peer must never occupy a local compiler slot.
                free = capacity - sum(key not in incoming for key in pending.values())
                while ready and free:
                    _, key = heappop(ready)
                    pending[pool.submit(jobs[key].perform)] = key
                    free -= 1
                finished, _ = wait(pending, return_when=FIRST_COMPLETED)
                for task in finished:
                    task.result()
                    queue.done(pending.pop(task))
        except BaseException:
            for task, key in pending.items():
                if key not in incoming:
                    task.cancel()
            raise


def warm_sdk(compiler, name, libraries=()):
    """Load framework imports while package interfaces are still being emitted."""
    flags = compiler.commands[name].copy()
    source = compiler.root / name / "Imports.swift"
    modules = libraries or ("Foundation", "SwiftUI", "UIKit")
    source.write_text("".join(f"import {module}\n" for module in modules))
    flags[flags.index("-c")] = "-typecheck"
    flags[flags.index("{sources}")] = str(source)
    flags[flags.index("-module-name") + 1] = "ImportProbe"
    compiler.tool.run(name + ".imports", flags, source.with_suffix(".log"), speculative=bool(libraries))


def compile_jobs(compiler):
    """Clients read imported interfaces. Object emission only needs the same imports."""
    graph = {n: t.dependencies for n, t in compiler.nodes.items()}
    graph.update(compiler.graph.entry)
    hits = compiler.build.units.hits
    incremental = incremental_modules(compiler)
    widths = interfaces.widths(compiler, incremental)
    compiler.constants = candidates(compiler, incremental)
    configured = CONFIG.get("batches", {})
    weights = {}
    for path, weight in CONFIG.get("sourceWeights", {}).items():
        if (not path or Path(path).is_absolute() or ".." in Path(path).parts
                or type(weight) is not int or not 1 <= weight <= 1000):
            raise ValueError("Invalid relative source weight")
        weights[str(ROOT / path)] = weight
    result = {}
    for name, libraries in framework_probes(compiler).items():
        # Staging these binaries is the only prerequisite. The normal consumer
        # keeps its full dependency list and issues its own imports.
        before = tuple(("interface", item) for item in libraries)
        result["imports", name] = Job(before, partial(warm_sdk, compiler, name, libraries), 150)

    def batch_count(name, sources):
        count = 1 if compiler.tool.release else configured.get(name, min(6, (len(sources) + 23) // 24))
        if type(count) is not int or not 1 <= count <= 64:
            raise ValueError(f"Invalid batch count in {name}")
        return min(len(sources), count)

    def cost(sources):
        # Generated sources might still be in flight. Account for ordinary files
        # without putting resource generation on the scheduling path.
        total = 0
        for path in sources:
            if compiler.build.generated in Path(path).parents:
                total += 4096
            else:
                total += (Path(path).stat().st_size + 1800) * weights.get(path, 1)
        return total

    def inputs(name):
        for generated in compiler.build.tasks[name][:1]:
            generated.result()

    def batch_files(name, files, part, count):
        inputs(name)
        if files is None:
            return partition(list(compiler.objects[name]), count, weights)[part]
        return files

    def objects(name, files, part, count):
        return [compiler.objects[name][source] for source in batch_files(name, files, part, count)]

    def interface_files(name, combined=False):
        inputs(name)
        paths = [compiler.imports / (name + ".swiftmodule")]
        if combined:
            paths.extend(compiler.objects[name].values())
        return paths

    def emit(name, files, part, count):
        if name in hits:
            return
        if name in compiler.constants:
            inputs(name)
            primary = compiler.constants[name]
            if primary.restored or not primary.groups[part]:
                return
            files = primary.groups[part]
        else:
            files = batch_files(name, files, part, count)
        compiler.frontend(name, files, part)

    def emit_module_and_objects(name):
        # A lookup may have restored this job's outputs while we waited for dependencies.
        if name not in hits:
            inputs(name)
            compiler.frontend(name, list(compiler.objects[name]), 0, emit_module=True)
        compiler.build.units.finish_interface(name, compiler)

    # Preserve file-level parallelism in smaller builds. The compiler still
    # processes each translation unit separately, including its preprocessor.
    native_count = sum(len(compiler.objects[n]) for n in compiler.clang if n not in hits)
    c_width = min(12, max(1, native_count // compiler.build.args.jobs))
    if compiler.tool.release or compiler.tool.destination != "simulator":
        c_width = 1

    def clang(name, batch):
        if name not in hits:
            inputs(name)
            compiler.c_compile(name, batch)

    for name, upstream in graph.items():
        imports = tuple(("interface", n) for n in upstream)
        if (name in compiler.objects and name not in hits and imports and compiler.build.units.cutoff):
            result["lookup", name] = Job(imports, partial(compiler.build.units.check_imports, name, compiler))
            imports = (("lookup", name),)
        primary = compiler.constants.get(name)
        if primary:
            count = batch_count(name, compiler.objects[name])
            result["prepare", name] = Job(imports, partial(primary.prepare, compiler, name, count, weights), 80)
            imports = (("prepare", name),)
            result["constants", name] = Job(imports, partial(primary.emit, compiler, name), 100)
        interface = 1
        if name in compiler.modules and name not in hits:
            interface = 24 + cost(compiler.objects[name]) // 60000
        outputs = partial(interface_files, name) if name in compiler.modules and name not in compiler.headers else None
        if widths.get(name, 1) > 1 and name not in hits:
            # A stable partition, independent of the job limit and completion order.
            width = widths[name]
            groups = tuple(("part", name, i) for i in range(width))
            for i, key in enumerate(groups):
                result[key] = Job(imports, partial(interfaces.emit, compiler, name, i, width), interface)
            result["interface", name] = Job(groups, partial(interfaces.merge, compiler, name), 6, outputs)
        else:
            result["interface", name] = Job(imports, partial(compiler.interface, name), interface, outputs)
        if name in hits or name not in compiler.objects:
            continue
        imports_cache = compiler.build.units.imports
        if (name in compiler.entries and imports and compiler.build.args.jobs > 2
                and not compiler.tool.prefetched and not hits and not (imports_cache and imports_cache.offered)):
            result["imports", name] = Job((), partial(warm_sdk, compiler, name))
        sources = compiler.objects[name]
        if not sources:
            raise ValueError(f"No sources to compile in {name}")
        if name in compiler.clang:
            for i, batch in enumerate(translation_units(sources, c_width)):
                result["object", name, i] = Job(imports, partial(clang, name, batch), 1 + len(batch) // 3)
        else:
            count = batch_count(name, sources)
            if name in incremental:
                width = min(count, compiler.build.args.jobs)
                weight = 24 + cost(sources) // (12000 * width) + len(sources) * 6 // width
                result["object", name, 0] = Job(imports, partial(compile_objects, compiler, name, width), weight)
                continue
            if (count == 1 and not primary and name in compiler.modules and name not in compiler.headers
                    and name not in compiler.primary_modules and not compiler.tool.release
                    and compiler.tool.destination == "simulator"):
                result["interface", name] = Job(imports, partial(emit_module_and_objects, name),
                                                interface + 8, partial(interface_files, name, True))
                continue
            groups = None
            if count > 1 and not primary and not compiler.build.tasks[name]:
                groups = partition(list(sources), count, weights)
            for i in range(count):
                files = groups[i] if groups else None
                size = cost(files) if files else cost(sources) // count
                weight = 10 + min(85, size // 12000)
                outputs = partial(objects, name, files, i, count) if name in compiler.modules else None
                result["object", name, i] = Job(imports, partial(emit, name, files, i, count), weight, outputs)
    attach(compiler, result, incremental)
    return result
