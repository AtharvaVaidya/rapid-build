"""Split fresh simulator builds across two trusted machines with the same sources."""
from __future__ import annotations

from concurrent.futures import Future, ThreadPoolExecutor
from dataclasses import replace
from functools import partial
import os
from pathlib import Path
import stat
import sys
import threading

from pair_stream import MAGIC, Reader, fingerprint, packet, require
from schedule import schedule
from store import stream_hash


def select(jobs, modules, closure):
    """Keep the final imports near the linker. Send interleaved batches and their interfaces."""
    groups = {name: [] for name in modules}
    for key in jobs:
        if key[0] == "object" and key[1] in groups:
            groups[key[1]].append(key)
    candidates = [key for name, group in groups.items() if len(group) > 1
                  and 3 * len(closure[name]) <= len(closure) for key in group]
    selected = set()
    credit = 0
    for key in sorted(candidates, key=lambda k: (k[2], -jobs[k].weight, k)):
        weight = jobs[key].weight
        credit += 56 * weight
        if credit >= 50 * weight:
            credit -= 100 * weight
            selected.add(key)
    if not selected:
        # Small projects can have a single combined module and object job.
        combined = [("interface", name) for name, group in groups.items() if not group]
        require(combined, "No independent package module to send")
        selected.add(max(combined, key=lambda k: (jobs[k].weight, k)))

    required = set()
    pending = list(selected)
    while pending:
        key = pending.pop()
        if key not in required:
            required.add(key)
            pending.extend(jobs[key].requires)
    selected.update(k for k in required if k[0] == "interface" and k[1] in modules)
    require(all(jobs[k].outputs for k in selected), "Missing output description")
    return sorted(selected), required


def tool_identity(files):
    """Use file contents in place of local inode numbers and timestamps."""
    hashes = {}
    for name, metadata in sorted(files.items()):
        if not metadata:
            yield name, None
            continue
        device, inode, mode, size, *_ = metadata
        content = None
        if stat.S_ISREG(mode):
            if (device, inode) not in hashes:
                hashes[device, inode] = stream_hash(Path(name))
            content = hashes[device, inode]
        yield name, (mode, size if content else None, content)


def argument(value, root):
    text = str(value)
    for flag in ("", "-I", "-F", "-fmodule-map-file="):
        prefix = flag + str(root) + "/"
        if text.startswith(prefix):
            return [flag, text[len(prefix):]]
    return text


def identity(compiler, jobs, selected):
    build = compiler.build
    products = build.units.products
    options = dict(products.compiler, tools=build.args.pair_tools.result())
    state = compiler.tool.state

    def arguments(items):
        return [argument(item, state) for item in items]

    return fingerprint(dict(
        target=products.target, root=str(build.args.project), files=products.files, options=options,
        sources={name: arguments(paths) for name, paths in compiler.objects.items()},
        commands={name: arguments(flags) for name, flags in compiler.commands.items()},
        jobs=[[k, sorted(v.requires), v.weight] for k, v in sorted(jobs.items())], selected=selected,
        sdk=stream_hash(build.map), hashing=os.environ.get("SWIFT_DETERMINISTIC_HASHING"),
    ))


def generated(build):
    """Check actual generated inputs before committing the paired result."""
    result = {}
    for name in sorted(build.sources):
        for task in build.tasks[name][:1]:
            task.result()
        for path in map(Path, build.sources[name]):
            if build.generated in path.parents:
                result[str(path.relative_to(build.generated))] = stream_hash(path)
    return fingerprint(result)


def produce(jobs, width, selected, required, contract, output):
    output.write(MAGIC + contract)
    output.flush()
    lock = threading.Lock()
    packets = []
    # Limit both the compression backlog and the number of simultaneous writes.
    space = threading.Semaphore(6)

    def send(index, paths):
        try:
            record = packet(contract, index, paths)
            with lock:
                output.write(record)
                output.flush()
        finally:
            space.release()

    def compile_and_queue(index, job):
        job.perform()
        space.acquire()
        packets.append(pool.submit(send, index, job.outputs()))

    with ThreadPoolExecutor(min(3, width)) as pool:
        work = {k: job for k, job in jobs.items() if k in required}
        for index, key in enumerate(selected):
            work[key] = replace(jobs[key], perform=partial(compile_and_queue, index, jobs[key]))
        schedule(work, width)
        for future in packets:
            future.result()
        require(len(packets) == len(selected), "Incomplete compiler work")


def consume(compiler, jobs, width, selected, contract, reader):
    incoming = {key: Future() for key in selected}

    def complete(index):
        key = selected[index]
        if key[0] == "interface":
            compiler.build.units.finish_interface(key[1], compiler)
        incoming[key].set_result(None)

    def receive():
        try:
            outputs = [jobs[k].outputs for k in selected]
            return reader.receive(contract, outputs, complete)
        except BaseException as error:
            for future in incoming.values():
                if not future.done():
                    future.set_exception(error)
            raise

    with ThreadPoolExecutor(1) as pool:
        transfer = pool.submit(receive)
        try:
            schedule(jobs, width, incoming)
            require(transfer.result() == generated(compiler.build), "Different generated source files")
        finally:
            reader.stop.set()
    return dict(groups=len(selected), bytes=reader.size, contract=contract.hex())


def execute(compiler, jobs, width):
    build = compiler.build
    require(build.args.cold and not build.units.hits and not compiler.constants
            and not compiler.primary_modules, "Expected fresh compiler state")
    selected, required = select(jobs, compiler.modules.keys() - compiler.headers, compiler.closure)
    contract = identity(compiler, jobs, selected)
    if build.args.pair == "send":
        produce(jobs, width, selected, required, contract, sys.stdout.buffer)
        return {"seal": generated(build)}
    require(build.args.pair == "receive", "Unknown build role")
    return consume(compiler, jobs, width, selected, contract, Reader(sys.stdin.fileno()))
