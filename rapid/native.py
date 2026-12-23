"""Build one selected product without invoking a second build system."""
from __future__ import annotations

import json
import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import nullcontext
from pathlib import Path
import subprocess
import tempfile
import time

from inputs import PLATFORMS, atomic_json
from native_cache import Products, covered
from native_packages import Graph, Manifests
from native_project import Project, read_project
from native_tools import Tools, layout_options
from project import CONFIG, ROOT, TARGETS, configure
from prefetch import prefetch
from publish import publish
from store import exclusive
from workspace import local_cache, transaction


def check_profile():
    try:
        subprocess.run(["/usr/bin/false"])
    except PermissionError:
        subprocess.run(["/usr/bin/true"], check=True)
        return
    raise ValueError("The build service exclusion profile is inactive")


def select(args, version):
    if args.config:
        configure(json.loads(args.config.read_bytes()))
        if CONFIG["project"] != args.project.stem:
            raise ValueError("Configured project name differs from -project")
        names = [n for n, t in TARGETS.items() if t["scheme"] == args.scheme] if args.scheme else ["app"]
        if len(names) != 1 or names[0] not in TARGETS:
            raise ValueError("Choose a configured app scheme")
        args.target = names[0]
        return None

    document = read_project(args.project)
    objects = document["objects"]
    ids = objects[document["rootObject"]]["targets"]
    apps = {objects[k]["name"]: k for k in ids if objects[k].get("productType", "").endswith(".application")}
    if args.scheme:
        apps = {k: v for k, v in apps.items() if k == args.scheme}
    if len(apps) != 1:
        raise ValueError("Use -scheme with the name of a single app target")
    (name, main), = apps.items()
    entries = [name]
    for dependency in objects[main].get("dependencies", []):
        entries.append(objects[objects[dependency]["target"]]["name"])
    args.target = "app"
    configure({"project": args.project.stem, "inputs": [args.project.name], "targets": {
        "app": {"scheme": name, "product": name, "entry": entries, "inputs": []}
    }})
    project = Project(args.target, version, destination=args.destination, configuration=args.configuration)
    files = {project.dir, *project.input_paths, *project.packages.values()}
    for entry in project.entries.values():
        files.update(entry.sources)
        files.update(entry.resources)
        if entry.settings.get("INFOPLIST_FILE"):
            files.add(ROOT / entry.settings["INFOPLIST_FILE"])
    roots = {p.relative_to(ROOT).parts[0] for p in files}
    if ".build" in roots or ".git" in roots:
        raise ValueError("Keep all inputs outside build state and version control metadata")
    CONFIG["inputs"] = sorted(roots)
    return project


def compile_product(args, state, defer=None):
    started = time.monotonic()
    tool = Tools(state, args.destination, args.configuration)
    if args.pair:
        from pairing import tool_identity
        args.pair_tools = args.pair_pool.submit(lambda: dict(tool_identity(tool.info["tools"])))
    if args.cold:
        # The private compiler state disappears before the caller reads failures.
        tool.diagnostics = args.data / "Rapid.noindex" / "diagnostics"
    selected = select(args, tool.version)
    tool.layout_options = layout_options(CONFIG, args.destination, args.configuration)
    # The resolved target and root inventory are part of every artifact key.
    from inputs import digest, packed
    tool.info["project"] = digest(packed(CONFIG))
    products = None if args.plan else Products(state, args.target, tool.info, packages=args.packages, config=args.config)
    if products:
        args.products = products
        tool.mirror = products.compiler['mirror']
        if not selected and (hit := products.lookup()):
            atomic_json(state / "events.json", [])
            return hit
    project = selected or Project(args.target, tool.version, destination=args.destination,
                                  configuration=args.configuration)
    mirror = args.packages
    if mirror is None:
        mirror = state / "offline"
        (mirror / "checkouts").mkdir(parents=True, exist_ok=True)
    packages = Manifests(tool, state, mirror)
    try:
        with (nullcontext() if args.plan else transaction(state, defer)) as work:
            with prefetch(tool, project, work, args.jobs):
                # A configured build declares its whole input set up front. In
                # discovery mode a local manifest can add roots outside the project.
                packages.read(project, products.include_local if selected and products else None)
                if selected and products:
                    tool.info["project"] = products.compiler["project"]
                    if hit := products.lookup():
                        atomic_json(state / "events.json", [])
                        return hit
                graph = Graph(project, packages)
            data = dict(entries={key: len(edges) for key, edges in graph.entry.items()},
                        packages=len(packages.docs), evaluated=packages.loaded, modules=len(graph.targets),
                        plan=time.monotonic() - started)
            if args.plan:
                data["dependencies"] = {n: node.dependencies for n, node in graph.targets.items()}
                data["dependencies"].update(graph.entry)
                return data
            from native_build import assemble
            covered(graph, products.files, args.target)
            data.update(assemble(tool, graph, args, products))
            if args.pair == "send":
                return data
            product = Path(data["product"])
            if product.parent != work:
                raise ValueError("Unexpected work directory")
            if args.cold:
                from store import rebase
                bundle = state / products.store.app
                product.rename(bundle)
                rebase(bundle)
                data.update(products.result(state, data, "miss"))
            else:
                data.update(products.publish(product, data))
        return data
    finally:
        atomic_json(state / "events.json", sorted(tool.events, key=lambda x: x["start"]))


def build(args):
    args.shared, args.rebuild, args.cold_pcm = None, False, False
    cache = args.data / "Rapid.noindex"
    if cache.is_symlink():
        raise ValueError("Invalid cache directory")
    cache.mkdir(mode=0o700, exist_ok=True)

    def run(state):
        # Join even on exceptions before releasing the lock or deleting cold state.
        with ThreadPoolExecutor(1) as pool:
            if args.pair:
                args.pair_pool = pool
            return prepare(state, pool)

    def prepare(state, pool):
        cleanup = None

        def defer(action, *parameters):
            nonlocal cleanup
            cleanup = pool.submit(action, *parameters)

        try:
            report = compile_product(args, state, defer)
        finally:
            log = state / "events.json"
            if log.is_file() and not log.is_symlink():
                from inputs import atomic_bytes
                atomic_bytes(cache / "events.json", log.read_bytes())
        report.update(destination=args.destination, configuration=args.configuration,
                      build_service="denied", cold=args.cold)
        if not args.plan and args.pair != "send":
            source = Path(report["product"])
            folder = args.configuration + "-" + PLATFORMS[args.destination].lower()
            report["product"] = str(publish(args.data, source, folder, report["key"], cleanup))
            if not args.cold:
                from recent import write_receipt
                write_receipt(args, args.products.compiler, args.products.files, report)
        return report

    with exclusive(cache / "build.lock", wait=not args.pair):
        if args.cold:
            with tempfile.TemporaryDirectory(dir=cache, prefix="cold-") as fresh:
                return run(Path(fresh))
        state, saved = local_cache(cache, args.repair)
        result = run(state)
        if saved:
            result["quarantine"] = str(saved)
        return result
