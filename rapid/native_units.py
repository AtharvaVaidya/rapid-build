"""Checked reuse of independently compiled units and generated resources."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import graphlib
import re
from pathlib import Path
import tempfile
import time

from catalog import Catalog
from inputs import ROOT, atomic_json, clone, digest, packed, read_json, scope
from sdk_cache import ImportStore
from store import tree, stream_hash, verify_trees


def fingerprints(graph, products, images=None):
    """Bind every action to the ordered inputs it reads and to the transitive keys of its producers."""
    spec = {**graph.targets, **graph.project.entries}
    deps = {n: v.dependencies for n, v in graph.targets.items()}
    deps.update(graph.entry)
    used = {}
    external = graph.packages.pins
    direct = {}
    source_set = set()
    for name, node in spec.items():
        if getattr(node, "package", None) in external:
            direct[name] = ["pin", node.package, external[node.package],
                            [str(p.relative_to(node.base)) for p in node.sources]]
            continue
        files = []
        for path in node.sources:
            relative = str(path.relative_to(ROOT))
            if path.suffix == ".swift":
                source_set.add(relative)
            files.append((relative, products.files[relative]))
        direct[name] = ["files", files]
    other = {n: d for n, d in products.files.items() if n not in source_set}
    if images is not None:
        other.update(images)
    base = [scope(), products.compiler, sorted(external.items())]
    common = digest(packed([base, other]))
    assets = digest(packed([base, products.target, other, sorted(graph.targets)]))
    for name in graphlib.TopologicalSorter(deps).static_order():
        context = assets if name in graph.entry else common
        used[name] = digest(packed([name, context, direct[name], [(k, used[k]) for k in deps[name]]]))
    recipes = {n: digest(packed([n, common, assets, sources, list(deps[n])])) for n, sources in direct.items()}
    return assets, common, used, recipes


def _receipt(directory, key, kind):
    receipt = directory / "receipt.json"
    files = directory / "files"
    if any(p.is_symlink() for p in (directory, receipt, files)):
        raise ValueError(f"Unexpected symlink in {kind} cache")
    record = read_json(receipt)
    if record["key"] != key or record["kind"] != kind or not isinstance(record["files"], dict):
        raise ValueError(f"Invalid {kind} receipt {key}")
    return files, record


def validate(directory, key, kind):
    files, record = _receipt(directory, key, kind)
    valid = (verify_trees({files: record["files"]}) if kind == "assets"
             else tree(files) == record["files"])
    if not valid:
        raise ValueError(f"Damaged {kind} cache entry {key}")
    return files, record


class Units:
    def __init__(self, build, products, pool):
        self.build = build
        self.products = products
        self.args = build.args
        self.local = build.tool.state / "units"
        self.readers = [self.local]
        if self.args.shared:
            self.readers.append(self.args.shared.resolve() / "units")
        self.asset_key, self.common, self.keys, self.direct = fingerprints(build.graph, products)
        self.prebuilt = set()
        self.prebuilt_assets = False
        self.exports = {}
        self.restored = {}
        self.linked = {}
        self.saved_links = {}
        self.driver_jobs = {}
        self.seeds = {}
        self.retirement = None
        self.pool = pool
        self.unchanged_imports = set()
        self.checked_clients = {}
        self.cutoff = (not self.args.rebuild and not build.tool.release
                       and build.tool.destination == "simulator" and (self.local / "lookup").is_dir())
        self.imports = None
        self.hits = set()
        self.asset_hit = False
        self.lookup = 0.0
        self.catalog = Catalog(self, fingerprints)

    def _find(self, key, kind, *, local=False):
        if not self.args.rebuild:
            for root in self.readers:
                # Only packages and their inputs can come from another build.
                # Entry modules and finished executables stay local.
                if root != self.local and (local or kind == "links"):
                    continue
                path = root / kind / key
                if path.exists() or path.is_symlink():
                    return path
        return None

    def candidate(self, key, kind):
        path = self._find(key, kind)
        return validate(path, key, kind) if path else None

    def prepare_modules(self):
        # Keys are known before generated sources are available. Validate all direct
        # hits together while the compiler imports and resource template are prepared.
        start = time.monotonic()
        checked, trees = {}, {}
        for name, key in self.keys.items():
            path = self._find(key, "modules", local=name in self.build.graph.project.entries)
            if path:
                files, record = _receipt(path, key, "modules")
                checked[name] = files, record
                trees[files] = record["files"]
        if not verify_trees(trees):
            raise ValueError("Damaged modules cache")
        return checked, time.monotonic() - start

    def restore_assets(self):
        start = time.monotonic()
        found = self.catalog.base or self.candidate(self.asset_key, "assets")
        if not found:
            return False
        files, record = found
        build = self.build
        self.prebuilt_assets = not files.is_relative_to(self.local)
        clone(files, build.inputs)
        self.catalog.install()
        for name, node in {**build.graph.targets, **build.graph.project.entries}.items():
            build.tasks[name] = []
            if getattr(node, "language", None) == "binary":
                continue
            generated = []
            for f in record["extras"][name]:
                path = build.generated / name / f
                if f not in {"GeneratedAssetSymbols.swift", "resource_bundle_accessor.swift",
                             "resource_bundle_accessor.m"} or not path.is_file():
                    raise ValueError("Unexpected cached source")
                generated.append(path)
            build.sources[name] = node.sources + generated
        self.asset_hit = True
        self.lookup += time.monotonic() - start
        return True

    def pieces(self, name, compiler):
        parts = {path.name: path for path in compiler.objects[name].values()}
        if name in compiler.modules:
            parts["interface.swiftmodule"] = compiler.imports / (name + ".swiftmodule")
        if name in compiler.headers:
            parts["header.h"] = compiler.maps[name].parent / (name + "-Swift.h")
        return parts

    def restore(self, name, compiler, source, previous=None, check=None):
        files, record = source
        if check is not None and record.get("imports") != check:
            raise ValueError(f"Import cache mismatch for {name}")
        parts = self.pieces(name, compiler)
        if record.get("module") != name or set(parts) != set(record["files"]):
            raise ValueError(f"Unexpected module outputs for {name}")
        for part, path in parts.items():
            if not part.endswith(".o"):
                clone(files / part, path)
        # Link from the immutable store only after checking every part, including the interface.
        compiler.objects[name] = {s: files / o.name for s, o in compiler.objects[name].items()}
        if not files.is_relative_to(self.local):
            if name in self.build.graph.project.entries:
                raise ValueError("Unexpected prebuilt entry module")
            self.prebuilt.add(name)
        self.restored[name] = previous or self.keys[name]
        return name

    def restore_link(self, name, spec):
        # A restored module can have been selected by its interface alias.
        # Bind the linker to the exact producer chosen, in file-list order.
        path = self.build.app / spec["binary"]
        if self.build.tool.destination != "simulator" or not (spec["extension"] or self.catalog.record):
            self.linked[name] = None
            return False
        inputs = [(n, self.restored.get(n, self.keys[n])) for n in spec["units"]]
        key = digest(packed(["link", self.asset_key, spec, inputs]))
        if all(n in self.hits for n in spec["units"]):
            found = self.candidate(key, "links")
            if found:
                folder, record = found
                if record["name"] != name or set(record["files"]) != {"image"}:
                    raise ValueError("Invalid cached executable")
                clone(folder / "image", path)
                self.saved_links[name] = key
                return True
        self.linked[name] = (key, path)
        return False

    def save_link(self, name, key, path):
        def pack(folder):
            folder.mkdir()
            clone(path, folder / "image")
            return {"name": name}
        self.write("links", key, pack)

    def load(self, compiler, prepared):
        checked, elapsed = prepared
        if checked.keys() - compiler.objects.keys():
            raise ValueError("Unexpected module in cache")
        start = time.monotonic()
        with ThreadPoolExecutor(8) as pool:
            self.hits = set(pool.map(lambda n: self.restore(n, compiler, checked[n]), checked))
        self.lookup += elapsed + time.monotonic() - start

    def finish_interface(self, name, compiler):
        """Only propagate a changed import when its *actual* compiler inputs differ."""
        exported = self.keys[name]
        if name in compiler.modules:
            module = compiler.imports / (name + ".swiftmodule")
            header = compiler.maps[name].parent / (name + "-Swift.h") if name in compiler.headers else None
            exported = digest(packed([stream_hash(module), stream_hash(header) if header else None]))
        self.exports[name] = exported

    def import_key(self, name, compiler):
        imports = [(n, self.exports[n]) for n in compiler.closure[name]]
        return digest(packed(["import-v1", self.direct[name], imports]))

    def check_imports(self, name, compiler):
        """An unchanged client may be reused after an upstream source edit.

        The closure includes transitive imports in search order, generated compatibility
        headers, and conservative full input keys for binary and non-Swift producers.
        """
        key = self.import_key(name, compiler)
        index = self.local / "lookup" / (key + ".json")
        if index.is_symlink() or index.parent.is_symlink():
            raise ValueError("Invalid import cache path")
        if not index.exists():
            return
        candidate = read_json(index)
        if not isinstance(candidate, str) or not re.fullmatch("[0-9a-f]{64}", candidate):
            raise ValueError("Invalid import cache key")
        source = self.checked_clients.get(candidate)
        if source is None:
            source = self.candidate(candidate, "modules")
        if source:
            self.restore(name, compiler, source, candidate, key)
            self.hits.add(name)
            self.unchanged_imports.add(name)

    def prepare_imports(self, compiler):
        """Prepare the checked SDK inputs independently of generated sources and module lookups."""
        if self.args.cold_pcm:
            return
        # Compatibility headers may depend on Swift declarations. Include their producer keys.
        headers = {k: self.keys[k] for k in compiler.headers}
        context = ["native", self.common, headers]
        store = ImportStore(self.build.tool.state, context, self.args.shared)
        return store, store.open(self.build.cache, populate=False, reuse=not self.args.rebuild,
                                 prefetched=self.build.tool.prefetched)

    def bind_imports(self, compiler, prepared):
        if prepared is None or not compiler.objects.keys() - self.hits:
            return
        self.imports, flags = prepared
        self.imports.write = not self.args.cold and not self.hits and not self.imports.offered
        if self.imports.offered and not self.imports.in_place:
            # A binary framework's textual interface otherwise gets recompiled under each
            # new framework search path, bringing along a second set of system imports.
            names = {row["moduleName"] for row in read_json(self.build.map)}
            binary = {n for n, t in compiler.nodes.items() if t.language == "binary"}
            for path in sorted(self.build.cache.glob("*.swiftmodule")):
                name = path.stem.rsplit("-", 1)[0]
                if name in binary:
                    if name in names:
                        raise ValueError(f"Ambiguous precompiled framework: {name}")
                    names.add(name)
                    # Keep transient paths out of the serialized SDK map.
                    clone(path, compiler.imports / (name + ".swiftmodule"))
        for cmd in compiler.commands.values():
            cmd.extend(flags)

    def write(self, kind, key, populate):
        root = self.local / kind
        root.mkdir(parents=True, exist_ok=True)
        dest = root / key
        if dest.exists() or dest.is_symlink():
            validate(dest, key, kind)
            return
        with tempfile.TemporaryDirectory(dir=root, prefix="write-") as directory:
            stage = Path(directory) / "entry"
            stage.mkdir()
            files = stage / "files"
            more = populate(files)
            atomic_json(stage / "receipt.json", dict(kind=kind, key=key, files=tree(files, parallel=kind == "assets"),
                                                      **more))
            stage.rename(dest)

    def save_assets(self):
        def pack(folder):
            clone(self.build.inputs, folder)
            extras = {n: [f.name for f in sources if self.build.generated in f.parents]
                      for n, sources in self.build.sources.items()}
            return {"extras": extras}
        self.write("assets", self.asset_key, pack)

    def save_module(self, name, compiler):
        def pack(folder):
            folder.mkdir()
            for part, source in self.pieces(name, compiler).items():
                clone(source, folder / part)
            record = {"module": name, "imports": alias}
            if name in compiler.constants:
                record["constants"] = compiler.constants[name].signature
            return record
        alias = self.import_key(name, compiler)
        self.write("modules", self.keys[name], pack)
        if name in compiler.constants:
            compiler.constants[name].save(self.keys[name])
        if not self.build.tool.release and self.build.tool.destination == "simulator":
            directory = self.local / "lookup"
            if directory.is_symlink():
                raise ValueError("Invalid import index")
            directory.mkdir(exist_ok=True)
            atomic_json(directory / (alias + ".json"), self.keys[name])

    def check_inputs(self):
        """Recheck selected clients together while checking the checkout and packages."""
        selected = {key: entry for key, entry in self.checked_clients.items()
                    if self.restored.get(entry[1]["module"]) == key}
        if not selected:
            self.products.unchanged()
            return

        def check_clients():
            trees = {}
            for key, (folder, record) in selected.items():
                if _receipt(folder.parent, key, "modules") != (folder, record):
                    raise ValueError("Client receipt changed during compilation")
                trees[folder] = record["files"]
            if not verify_trees(trees):
                raise ValueError("Client outputs changed during compilation")

        with ThreadPoolExecutor(1) as pool:
            check = pool.submit(check_clients)
            self.products.unchanged()
            check.result()

    def publish(self, compiler):
        start = time.monotonic()
        # Join every private copy before checking inputs or publishing the first seed.
        seeds = [task.result() for task in self.seeds.values()]
        self.check_inputs()
        if self.retirement is not None:
            self.retirement.result()
        pending = sorted(compiler.objects.keys() - self.hits)
        if self.args.cold:
            # This transaction is discarded. Report the work without copying its outputs.
            imports = self.imports.finish() if self.imports else {"used": False}
        else:
            with ThreadPoolExecutor(8) as pool:
                import_task = pool.submit(self.imports.finish) if self.imports else None
                # The private app contains all final images. Reuse its measurement
                # only if the independently cloned installation agrees byte for byte.
                inspect = (self.asset_hit and not self.args.pair and self.build.tool.destination == "simulator"
                           and not self.args.export_modules and not self.args.export_product)
                inspection = pool.submit(self.products.inspect, self.build.app) if inspect else None
                tasks = [] if self.asset_hit else [pool.submit(self.save_assets)]
                tasks.extend(pool.submit(self.save_module, name, compiler) for name in pending)
                tasks.extend(pool.submit(self.save_link, name, *link) for name, link in self.linked.items() if link)
                for task in tasks:
                    task.result()
                imports = import_task.result() if import_task else {"used": False}
                if inspection:
                    self.products.prepared = inspection.result()
            self.catalog.save()
            for seed in seeds:
                seed.publish()
        constants = {name: "reused siblings" if primary.restored else "prepared"
                     for name, primary in compiler.constants.items() if name in pending}
        return {"updated_catalog": self.catalog.module, "incremental": self.driver_jobs, "imports": imports,
                "constant_files": constants,
                "prebuilt": sorted(self.prebuilt), "prebuilt_assets": self.prebuilt_assets,
                "asset_hit": self.asset_hit, "reused": len(self.hits),
                "unchanged_imports": sorted(self.unchanged_imports), "compiled_units": pending,
                "relinked": sorted(self.linked), "reused_links": sorted(self.saved_links),
                "unit_lookup": self.lookup, "unit_save": time.monotonic() - start}
