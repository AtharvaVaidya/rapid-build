"""Checked local application products and read-only imports from an explicitly trusted producer."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import subprocess
import tempfile

from inputs import (HERE, ROOT, atomic_json, clone, digest, identity, inventory,
                    inventory_roots, packed, read_json, toolchain)
from project import CONFIG, TARGETS
from recent import IGNORED
from store import Store, contents, rebase


def mirror_stamp(path, state):
    if not path:
        return None, None
    helper = HERE.parent / ".build/recent"
    if not helper.is_file():
        raise ValueError("Run make before using an offline mirror")
    marker = state / "mirror.json"
    if marker.is_symlink():
        raise ValueError("Unexpected mirror receipt")
    old = ["-", "-"]
    if marker.is_file():
        try:
            data = read_json(marker)
            pair = data["identity"]
            if (type(pair) is list and len(pair) == 2 and
                    all(isinstance(x, str) and re.fullmatch("[0-9a-f]{64}", x) for x in pair)
                    and data["seal"] == digest(packed([2, str(path), pair]))):
                old = pair
        except (KeyError, TypeError, ValueError):
            pass
    value = subprocess.run([helper, "--mirror-identity", path, *old], text=True, capture_output=True)
    pair = value.stdout.split()
    if (value.returncode or len(pair) != 2 or not re.fullmatch("[0-9a-f]{64}", pair[1])
            or (pair[0] != "-" and not re.fullmatch("[0-9a-f]{64}", pair[0]))):
        raise ValueError("Package inputs changed or could not be verified")
    if pair != old and pair[0] != "-":
        atomic_json(marker, {"identity": pair, "seal": digest(packed([2, str(path), pair]))})
    return pair[1], None if pair[0] == "-" else pair[0]


def implementation():
    files = [*HERE.glob("*.py"), *(HERE.parent / "Sources").glob("*.*")]
    if CONFIG.get("constantFiles"):
        from constants import checker
        files.append(checker())
    if (CONFIG.get("earlyPrimary") or CONFIG.get("incrementalBatches")
            or (CONFIG.get("canonicalSources") and CONFIG.get("incremental"))):
        from early_primary import helper
        files.append(helper())
    return digest(packed([(f.name, digest(f.read_bytes())) for f in sorted(files) if f.is_file()]))


def validate(entry, key, target, bundle):
    meta = entry / "receipt.json"
    if entry.is_symlink() or meta.is_symlink() or bundle.is_symlink():
        raise ValueError("Invalid product entry")
    receipt = read_json(meta)
    if (receipt["key"] != key or receipt["target"] != target or receipt["files"] != contents(bundle)
            or receipt.get("origin") != "native"):
        kind = receipt.get("destination", "simulator")
        raise ValueError(f"Damaged {kind} product {key}")
    return receipt


def covered(graph, files, target):
    roots = CONFIG["inputs"] + TARGETS[target]["inputs"]
    paths = [ROOT / path for path in roots]
    required = [graph.project.dir, *graph.project.input_paths]
    required.extend(path for identity, path in graph.packages.dirs.items() if identity not in graph.packages.pins)
    for entry in graph.project.entries.values():
        required.extend([*entry.sources, *entry.resources])
        if entry.settings.get("INFOPLIST_FILE"):
            required.append(ROOT / entry.settings["INFOPLIST_FILE"])
    for file in required:
        if not any(base == file or base in file.parents for base in paths):
            raise ValueError(f"Unlisted compiler input: {file}")
        if file.is_file() and str(file.relative_to(ROOT)) not in files:
            raise ValueError(f"Unsupported input path: {file}")


class Products:
    def __init__(self, state, target, compiler, shared=None, packages=None, config=None):
        self.target = target
        self.shared = shared
        self.store = Store(state, target)
        self.state = state
        self.packages = packages
        self.config = config
        self.key = None
        self.prepared = None
        with ThreadPoolExecutor(1) as pool:
            stamp = pool.submit(mirror_stamp, packages, state)
            self.files = inventory(target)
            checksum, self.generation = stamp.result()
            self.compiler = dict(compiler, native=implementation(), mirror=checksum,
                                 packages=str(packages) if packages else None)

    def include_local(self, path):
        """Bind an inferred local dependency before evaluating its manifest."""
        if self.config or self.key is not None:
            raise ValueError("Cannot extend a fixed input set")
        relative = path.relative_to(ROOT)
        if not relative.parts or IGNORED.intersection(relative.parts) or path.resolve() != path:
            raise ValueError(f"Unsupported local package root: {path}")
        roots = [Path(p) for p in CONFIG["inputs"]]
        if any(relative.is_relative_to(p) for p in roots):
            return
        # An enclosing package can subsume a previously discovered child.
        # Keep the original hashes so the publication check catches concurrent edits.
        discovered = inventory_roots([relative], ROOT)
        self.files = {**discovered, **self.files}
        roots = [p for p in roots if relative not in p.parents]
        CONFIG["inputs"] = sorted(str(p) for p in [*roots, relative])
        self.compiler["project"] = digest(packed(CONFIG))

    def unchanged(self):
        current = toolchain(self.compiler.get("destination", "simulator"), self.compiler.get("configuration", "Debug"))
        with ThreadPoolExecutor(1) as pool:
            stamp = pool.submit(mirror_stamp, self.packages, self.state)
            files = inventory(self.target)
            checksum, self.generation = stamp.result()
            now = dict(current, native=implementation(), mirror=checksum, packages=self.compiler["packages"])
            if (files != self.files or now != self.compiler or
                    (self.config and read_json(self.config) != CONFIG)):
                raise ValueError("Build inputs changed before publication")

    def lookup(self):
        self.key = identity(self.files, self.target, self.compiler)
        dest = self.store.products / self.key
        source = (self.shared / self.target / "products" / self.key) if self.shared else None
        if dest.exists() or dest.is_symlink():
            entry = dest
        elif source and (source.exists() or source.is_symlink()):
            entry = source
        else:
            return None
        bundle = entry / self.store.app
        if bundle.is_symlink() or entry.is_symlink():
            raise ValueError("Invalid product path")
        with ThreadPoolExecutor(1) as pool:
            stable = pool.submit(self.unchanged)
            if source and entry != dest:
                with tempfile.TemporaryDirectory(dir=self.store.products, prefix="receiving-") as temp:
                    stage = Path(temp) / "product"
                    stage.mkdir()
                    received = stage / self.store.app
                    clone(bundle, received)
                    receipt = validate(entry, self.key, self.target, received)
                    rebase(received)
                    receipt["checkout"] = str(ROOT)
                    info = received / "Info.plist"
                    receipt["files"]["Info.plist"][1] = digest(info.read_bytes())
                    atomic_json(stage / "receipt.json", receipt)
                    stable.result()
                    stage.rename(dest)
                method = "shared"
            else:
                receipt = validate(entry, self.key, self.target, bundle)
                if receipt["checkout"] != str(ROOT) and CONFIG.get("sourceKey"):
                    raise ValueError("Choose separate local state for this checkout and supply the old state via --shared")
                stable.result()
                method = "local"
        return self.result(dest, receipt, method)

    def result(self, entry, receipt, method):
        return dict(product=str(entry / self.store.app), key=self.key, cache=method, target=self.target,
                    source_count=receipt["source_count"], entries=receipt["entries"])

    def reference(self, images, destination):
        """Recover a verified local app with identical inputs apart from the image bytes."""
        key = identity({**self.files, **images}, self.target, self.compiler)
        folder = self.store.products / key
        bundle = folder / self.store.app
        if folder.is_symlink() or bundle.is_symlink():
            raise ValueError("Invalid reference app")
        if not folder.exists():
            return None
        clone(bundle, destination)
        receipt = validate(folder, key, self.target, destination)
        if receipt["checkout"] == str(ROOT):
            return receipt["source_count"]
        return None

    @staticmethod
    def inspect(product):
        rebase(product)
        return contents(product)

    def publish(self, product, result):
        dest = self.store.products / self.key
        if dest.exists() or dest.is_symlink():
            rebase(product)
            with ThreadPoolExecutor(1) as pool:
                check = pool.submit(validate, dest, self.key, self.target, dest / self.store.app)
                rebuilt = contents(product)
                receipt = check.result()
            original = receipt["files"]
            changed = sorted(f for f in original.keys() | rebuilt.keys() if original.get(f) != rebuilt.get(f))
            if changed:
                raise ValueError(f"Rebuild disagrees with stored product: {changed[:8]}. Inspect {product}")
            return self.result(dest, receipt, "bypass")
        with tempfile.TemporaryDirectory(dir=self.store.products, prefix="saving-") as temp:
            stage = Path(temp) / "product"
            stage.mkdir()
            bundle = stage / self.store.app
            product.rename(bundle)
            files = self.prepared or self.inspect(bundle)
            receipt = dict(key=self.key, files=files, target=self.target, origin="native", checkout=str(ROOT),
                           destination=self.compiler.get("destination", "simulator"),
                           configuration=self.compiler.get("configuration", "Debug"),
                           source_count=result["source_count"], entries=result["entries"])
            atomic_json(stage / "receipt.json", receipt)
            stage.rename(dest)
        return self.result(dest, receipt, "miss")
