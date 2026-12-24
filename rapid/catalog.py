"""Rebuild one package's image catalog without invalidating unchanged compiler inputs."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
import re
import shutil

from inputs import ROOT, atomic_json, clone, digest, packed, read_json
from native_assets import Resources
from project import CONFIG
from store import tree


def images(files, catalog):
    """Only contents of existing image files may vary. Names and metadata stay in the key."""
    prefix = catalog + "/"
    return {k: v for k, v in files.items() if k.startswith(prefix)
            and Path(k).parent.suffix == ".imageset" and Path(k).suffix in {".png", ".jpg", ".jpeg", ".svg", ".pdf"}}


def owner(graph, catalog):
    """An app resource or a second consumer could require an additional copy."""
    folder = ROOT / catalog
    if any(part.startswith(".") or Path(part).suffix in {".bundle", ".icon", ".lproj", ".xcassets"}
           for part in Path(catalog).parts[:-1]):
        return None
    if any(r == folder or r in folder.parents or folder in r.parents
           for entry in graph.project.entries.values() for r in entry.resources):
        return None
    matches = []
    for name, node in graph.targets.items():
        for path, mode in node.resources:
            if folder in path.parents:
                return None
            if path == folder or path in folder.parents:
                if (name != node.name or node.package in graph.packages.pins
                        or node.language != "swift" or mode != "process"
                        or node.excludes.intersection((folder, *folder.parents))):
                    return None
                matches.append(node)
    return matches[0] if len(matches) == 1 else None


def inventory(units, catalog):
    path = Path(catalog)
    if (path.is_absolute() or not path.parts or ".." in path.parts or str(path) != catalog
            or path.suffix != ".xcassets" or (ROOT / path).resolve() != ROOT / path):
        raise ValueError("Expected a relative package catalog path")
    files = images(units.products.files, catalog)
    if not files:
        return None
    node = owner(units.build.graph, catalog)
    if not node:
        return None
    return node, files


def baseline(key, files):
    return dict(key=key, files=files, seal=digest(packed([key, files])))


def refresh(build, node, before, extras):
    """Run both normal resource actions. Keep the old object keys only on a byte match."""
    stage = build.root / "catalog"
    products = stage / "products"
    products.mkdir(parents=True)
    tools = Resources(build.tool, build.graph, stage / "sources", products)
    with ThreadPoolExecutor(2) as pool:
        generated, tasks = tools.package(node, pool)
        for task in tasks:
            task.result()
    if [file.name for file in generated] != extras or "GeneratedAssetSymbols.swift" not in extras:
        return None
    for file in generated:
        previous = before / "sources" / node.name / file.name
        if previous.read_bytes() != file.read_bytes():
            return None
    folder = products / (node.bundle + ".bundle")
    previous = tree(before / "products" / folder.name)
    current = tree(folder)
    if ("Assets.car" not in current or "Assets.car" not in previous
            or previous["Assets.car"][0] != current["Assets.car"][0]):
        return None
    del current["Assets.car"], previous["Assets.car"]
    if current == previous:
        return folder / "Assets.car"
    return None


class Catalog:
    """A verified resource template plus one complete, independently compiled archive."""

    def __init__(self, units, recipe):
        self.units = units
        self.marker = units.local / "catalog.json"
        self.base = None
        self.new = None
        self.record = None
        self.module = None
        self.reference_count = None
        catalog = CONFIG.get("resourceOnlyCatalog")
        if catalog is None:
            return
        if type(catalog) is not str:
            raise ValueError("Expected a relative package catalog path")
        build = units.build
        if (units.args.cold or units.args.pair or units.args.rebuild or build.tool.release
                or build.tool.destination != "simulator"):
            return
        selected = inventory(units, catalog)
        if not selected:
            return
        node, files = selected
        self.record = baseline(units.asset_key, files)
        if self.marker.is_symlink() or self.marker.parent.is_symlink():
            raise ValueError("Invalid resource template pointer")
        if not self.marker.is_file():
            return
        saved = read_json(self.marker)
        if not isinstance(saved, dict) or not {"key", "files", "seal"} <= saved.keys():
            raise ValueError("Invalid resource template receipt")
        prior = saved["files"]
        if (not isinstance(prior, dict) or not isinstance(saved["key"], str)
                or not re.fullmatch("[a-f0-9]{64}", saved["key"]) or saved != baseline(saved["key"], prior)
                or not all(isinstance(x, str) and re.fullmatch("[a-f0-9]{64}", x) for x in prior.values())):
            raise ValueError("Invalid resource template receipt")
        if prior == files or prior.keys() != files.keys():
            return
        inputs = recipe(build.graph, units.products, prior)
        if inputs[0] != saved["key"]:
            return
        base = units.candidate(inputs[0], "assets")
        if not base:
            return
        original, info = base
        # Bind the archive to both templates, including the current image bytes.
        self.key = digest(packed([inputs[0], units.asset_key, node.name]))
        # Check a private copy while the full catalog compiles. Only ordinary
        # local builds can reuse an app without materializing every object.
        args = units.args
        reference = None
        if not (args.shared or args.export_modules or args.export_product or getattr(args, "expect_links", None)
                or CONFIG.get("primaryModules")):
            self.reference = build.root / "previous" / build.app.name
            self.reference.parent.mkdir()
            reference = units.pool.submit(units.products.reference, prior, self.reference)
        hit = units.candidate(self.key, "catalogs")
        if hit:
            if set(hit[1]["files"]) != {"Assets.car"}:
                raise ValueError("Invalid catalog receipt")
            archive = hit[0] / "Assets.car"
        else:
            archive = refresh(build, node, original, info["extras"][node.name])
            if archive is None:
                if reference:
                    reference.result()
                return
            self.new = archive
        if reference:
            self.reference_count = reference.result()
        self.module, self.archive, self.base = node.name, archive, base
        # Only the code and template keys use the baseline. The final product key
        # still contains every image byte as well as all current source hashes.
        units.asset_key, units.common, units.keys, units.direct = inputs

    def product(self):
        if self.reference_count is None:
            return None
        units = self.units
        build = units.build
        self.reference.rename(build.app)
        self.install(build.app)
        units.products.unchanged()
        self.save()
        entries = sorted(build.graph.entry)
        count = len(entries) + sum(t.language in ("swift", "clang") for t in build.graph.targets.values())
        return dict(product=str(build.app), source_count=self.reference_count, reused_product=True,
                    updated_catalog=self.module, compiled_units=[], reused=count,
                    reused_links=entries, relinked=[], early_links=[], imports={"used": False},
                    asset_hit=True, incremental={}, constant_files={}, unchanged_imports=[], unit_lookup=0, unit_save=0)

    def install(self, product=None):
        if not self.base:
            return
        build = self.units.build
        leaf = Path(build.graph.targets[self.module].bundle + ".bundle") / "Assets.car"
        root = product or build.inputs
        destinations = [] if product else [build.products / leaf]
        destinations.extend((product or build.template) / entry.path / leaf
                            for name, entry in build.graph.project.entries.items()
                            if self.module in build.graph.entry[name])
        if product and not destinations:
            raise ValueError("No catalog consumers in reference app")
        before = (self.base[0] / "products" / leaf).read_bytes() if product else None
        for dest in destinations:
            if (dest.resolve() != dest or root not in dest.parents
                    or not dest.is_file() or dest.stat().st_nlink != 1):
                raise ValueError("Missing or invalid catalog destination")
            if before is not None and dest.read_bytes() != before:
                raise ValueError("Unexpected catalog in reference app")
            shutil.copyfile(self.archive, dest)

    def save(self):
        if self.new:
            def pack(folder):
                folder.mkdir()
                clone(self.new, folder / "Assets.car")
                return {}
            self.units.write("catalogs", self.key, pack)
        elif self.record and not self.base and not self.units.asset_hit:
            atomic_json(self.marker, self.record)
