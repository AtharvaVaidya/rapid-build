"""Produce an unsigned executable directly from the resolved source graph."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import stat

from early_link import remember
from inputs import clone, digest, packed
from native_assets import Resources, copy
from native_compile import Compiler
from native_embedded import runtime_modes
from native_units import Units
from project import TARGETS
from store import stream_hash


class Assembly:
    def __init__(self, tool, graph, args):
        self.tool, self.graph, self.args = tool, graph, args
        self.root = tool.state / "txn-active"
        self.output = self.root / "out"
        self.inputs = self.root / "inputs"
        self.products = self.inputs / "products"
        self.generated = self.inputs / "sources"
        self.template = self.products / (TARGETS[args.target]["product"] + ".app")
        self.app = self.root / self.template.name
        self.map = self.root / "sdk.json"
        self.cache = self.root / "pcm"
        self.sources, self.tasks = {}, {}
        self.output.mkdir()
        tool.sdk_modules(self.map)
        self.resources = Resources(tool, graph, self.generated, self.products)

    def stage(self, pool, *, archives=True):
        self.generated.mkdir(parents=True)
        self.template.mkdir(parents=True)
        for n, node in self.graph.targets.items():
            if node.language == "binary":
                self.tasks[n] = [pool.submit(self.resources.binary, node, self.template)]
                continue
            extra, self.tasks[n] = self.resources.package(node, pool, archives=archives)
            self.sources[n] = node.sources + extra
        for name, entry in self.graph.project.entries.items():
            extra, self.tasks[name] = self.resources.entry(entry, self.template, pool, archives=archives)
            self.sources[name] = entry.sources + extra

    def bundles(self):
        for tasks in self.tasks.values():
            for task in tasks:
                task.result()
        if self.units.asset_hit:
            # The template is already a private copy of the checked resource tree.
            self.template.rename(self.app)
            return
        for name, entry in self.graph.project.entries.items():
            for lib in self.graph.entry[name]:
                node = self.graph.targets[lib]
                if node.resources:
                    bundle = node.bundle + ".bundle"
                    copy(self.products / bundle, self.template / entry.path / bundle)
        runtime_modes(self.template)
        clone(self.template, self.app)


def executable_stamp(bundle, compiler, expected):
    """Use the same ordered executable stamps as a checked rebuild."""
    stamps = {}
    for name in compiler.entries:
        relative = compiler.link_spec(name)["binary"]
        image = bundle / relative
        if (Path(relative).is_absolute() or bundle not in image.parents or image.resolve(strict=True) != image
                or not image.is_file() or relative in stamps or image.stat().st_nlink != 1):
            raise ValueError("Invalid linked executable")
        stamps[relative] = [stat.S_IMODE(image.stat().st_mode), stream_hash(image)]
    actual = digest(packed(stamps))
    if not stamps or (expected is not None and actual != expected):
        raise ValueError(f"Linked executables differ from control, measured {actual}")
    return actual


def assemble(tool, graph, args, products):
    build = Assembly(tool, graph, args)
    with ThreadPoolExecutor(6) as pool:
        build.units = Units(build, products, pool)
        if result := build.units.catalog.product():
            return result
        compiler = Compiler(build)
        imports = pool.submit(build.units.prepare_imports, compiler)
        modules = pool.submit(build.units.prepare_modules)
        if not build.units.restore_assets():
            build.stage(pool, archives=args.pair != "send")
        compiler.plan_sources(modules.result())
        build.units.bind_imports(compiler, imports.result())
        pair = compiler.execute()
        if args.pair:
            for tasks in build.tasks.values():
                for task in tasks:
                    task.result()
        if args.pair == "send":
            products.unchanged()
            return pair
        expected = getattr(args, "expect_links", None)
        evidence = {}
        if compiler.primary_modules or expected is not None:
            evidence = dict(link_digest=executable_stamp(build.app, compiler, expected),
                            primary_modules=sorted(compiler.primary_modules))
        result = build.units.publish(compiler)
    if getattr(args, "export_modules", False) or getattr(args, "export_product", False):
        from reuse import export
        result.update(export(compiler, products))
    remember(compiler)
    result["early_links"] = sorted(compiler.used_early)
    if pair:
        result["pair"] = pair
    return dict(product=str(build.app), source_count=sum(len(v) for v in build.sources.values()), **result, **evidence)
