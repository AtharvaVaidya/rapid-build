"""Resolve the reachable Swift package products in a pinned, offline source tree."""
from __future__ import annotations

from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait
from dataclasses import dataclass
from pathlib import Path
import os
import plistlib
import re
import subprocess

from inputs import atomic_json, digest, packed, read_json, scope
from native_project import inside

MANIFEST_WORKERS = 12


def identifier(name):
    return re.sub("[^A-Za-z_0-9]", "_", name)


def conditions(condition, traits, configuration="Debug"):
    if not condition:
        return True
    if condition.keys() - {"platformNames", "config", "traits"}:
        raise ValueError("Unsupported dependency condition")
    platforms = condition.get("platformNames")
    return (not platforms or "ios" in platforms) and condition.get("config", configuration.lower()) == configuration.lower() and \
        set(condition.get("traits") or []) <= traits


def defaults(manifest):
    traits = {t["name"]: t["enabledTraits"] for t in manifest.get("traits", [])}
    seen = set()
    pending = list(traits.get("default", []))
    while pending:
        name = pending.pop()
        if name not in seen:
            seen.add(name)
            pending += traits[name]
    return seen


def git(path, *args):
    return subprocess.check_output(["git", "--no-optional-locks", "-C", path, *args], text=True).strip()


def version(value):
    if not re.fullmatch(r"[0-9]+(?:\.[0-9]+){2}", value):
        raise ValueError(f"Unsupported version range bound: {value}")
    return tuple(map(int, value.split(".")))


def matches(requirement, pin):
    (kind, (value,)), = requirement.items()
    if kind in {"revision", "branch", "exact"}:
        return pin.get("version" if kind == "exact" else kind) == value
    if kind == "range" and pin.get("version"):
        return version(value["lowerBound"]) <= version(pin["version"]) < version(value["upperBound"])
    raise ValueError(f"Unsupported package requirement: {kind}")


def portable(doc, path):
    """Normalize the two location fields in the package description, leaving source code untouched."""
    if doc.pop("packageKind") != {"root": [str(path)]}:
        raise ValueError("Unexpected manifest location")
    for dep in doc["dependencies"]:
        for entry in dep.get("fileSystem", []):
            entry["path"] = os.path.relpath(entry["path"], path)
    if str(path).encode() in packed(doc):
        raise ValueError("Manifest embeds its absolute path")
    return doc


def restore(doc, path):
    doc["packageKind"] = {"root": [str(path)]}
    for dep in doc["dependencies"]:
        for entry in dep.get("fileSystem", []):
            if Path(entry["path"]).is_absolute():
                raise ValueError("Nonportable package reference")
            entry["path"] = str((path / entry["path"]).resolve())
    return doc


def pinned(req, pin):
    kind = req["kind"]
    if kind in ("revision", "branch"):
        return pin.get(kind) == req[kind]
    if kind == "exactVersion":
        return pin.get("version") == req["version"]
    if not pin.get("version"):
        return False
    actual = version(pin["version"])
    low = version(req["minimumVersion"])
    if kind == "versionRange":
        return low <= actual < version(req["maximumVersion"])
    if kind in ("upToNextMajorVersion", "upToNextMinorVersion"):
        width = 1 if kind == "upToNextMajorVersion" else 2
        return low <= actual and low[:width] == actual[:width]
    return False


class Manifests:
    def __init__(self, tool, state, packages, shared=None):
        self.tool = tool
        self.state = state / "manifests"
        self.readers = [self.state]
        if shared:
            self.readers.append(shared.resolve() / "manifests")
        self.packages = packages
        self.loaded = 0

    def evaluate(self, item):
        identity, (path, revision) = item
        if path.name.lower() != identity or not (path / "Package.swift").is_file():
            raise ValueError(f"Invalid package root for {identity}")
        files = {m.name: digest(m.read_bytes()) for m in path.glob("Package*.swift")}
        mirror = getattr(self.tool, "mirror", None)
        key = digest(packed([5, self.tool.info["build"], self.tool.info["tools"], identity, files, revision,
                             mirror, scope()]))
        # A checked manifest already binds the pin to all checkout and artifact contents.
        # A plan without a mirror digest must validate the checkout again.
        readers = self.readers if not revision or mirror else ()
        for parent in readers:
            response = parent / identity / (key + ".json")
            if any(p.is_symlink() for p in (response, response.parent, parent)):
                raise ValueError("Unexpected symlink in manifest cache")
            if response.exists():
                record = read_json(response)
                if record["key"] != key or record["digest"] != digest(packed([key, record["manifest"]])):
                    raise ValueError(f"Damaged manifest for {identity}")
                return identity, restore(record["manifest"], path), False
        if revision:
            if git(path, "rev-parse", "HEAD") != revision or git(path, "status", "--porcelain", "--untracked-files=normal"):
                raise ValueError(f"Package checkout differs from pinned revision for {identity}")
        out = self.state / identity
        out.mkdir(parents=True, exist_ok=True)
        cmd = [self.tool.bin / "swift-package", "--package-path", path, "--manifest-cache", "local"]
        for name in ["scratch", "cache", "security", "config"]:
            cmd += [f"--{name}-path", out / name]
        doc = portable(self.tool.manifest(cmd, out), path)
        atomic_json(out / (key + ".json"), {"key": key, "digest": digest(packed([key, doc])), "manifest": doc})
        return identity, restore(doc, path), True

    def read(self, project, include_local=None):
        lock = project.dir / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
        self.pins = {v["identity"]: v["state"] for v in read_json(lock)["pins"]} if lock.exists() else {}
        checkouts = {c.name.lower(): c for c in (self.packages / "checkouts").iterdir()}
        for identity, req in project.remote.values():
            if identity not in self.pins or not pinned(req, self.pins[identity]):
                raise ValueError(f"Unmatched locked requirement for {identity}")
        self.dirs, self.docs = {}, {}
        wave = {i: (path, None) for i, path in project.packages.items()}
        for identity, pin in self.pins.items():
            if identity in wave:
                raise ValueError(f"Conflicting local and locked package: {identity}")
            if identity not in checkouts:
                raise ValueError(f"Missing pinned checkout: {identity}")
            wave[identity] = (checkouts[identity], pin["revision"])
        # Local manifests often reveal other local dependencies. Submit them as
        # soon as they are known, independently of unrelated pinned checkouts.
        with ThreadPoolExecutor(min(MANIFEST_WORKERS, os.cpu_count() or 1)) as pool:
            pending = set()

            def submit(identity, path, revision):
                if identity in self.dirs:
                    if self.dirs[identity] != path:
                        raise ValueError(f"Ambiguous local package: {identity}")
                    return
                if revision is None and include_local:
                    include_local(path)
                self.dirs[identity] = path
                pending.add(pool.submit(self.evaluate, (identity, (path, revision))))

            for identity, (path, revision) in wave.items():
                submit(identity, path, revision)
            while pending:
                ready, pending = wait(pending, return_when=FIRST_COMPLETED)
                for task in ready:
                    name, doc, evaluated = task.result()
                    self.loaded += int(evaluated)
                    self.docs[name] = doc
                    for dep in doc["dependencies"]:
                        if "fileSystem" in dep:
                            detail, = dep["fileSystem"]
                            submit(detail["identity"], inside(project.root, detail["path"]), None)
        self.dirs = dict(sorted(self.dirs.items()))
        self.docs = dict(sorted(self.docs.items()))


@dataclass
class PackageTarget:
    name: str
    package: str
    manifest: dict
    spec: dict
    base: Path
    path: Path
    dependencies: list
    traits: set
    configuration: str = "Debug"
    destination: str = "simulator"

    @property
    def module(self):
        return identifier(self.name)

    @property
    def bundle(self):
        return self.manifest["name"] + "_" + self.name

    def settings(self, tool):
        for setting in self.spec.get("settings", []):
            if setting["tool"] == tool and conditions(setting.get("condition"), self.traits, self.configuration):
                (flag, detail), = setting["kind"].items()
                yield flag, detail["_0"]

    def discover(self):
        if self.spec["type"] == "binary":
            self.language = "binary"
            self.sources = []
            self.resources = []
            self.excludes = set()
            return
        if self.spec["type"] != "regular" or self.spec.get("pluginUsages"):
            raise ValueError(f"Unsupported target kind: {self.name}")
        self.resources = []
        for rule in self.spec.get("resources", []):
            kind, = rule["rule"]
            if kind not in ("copy", "process") or rule["rule"][kind]:
                raise ValueError(f"Unsupported resource rule in {self.name}")
            file = inside(self.path, rule["path"])
            if not file.exists():
                raise ValueError(f"Missing resource: {file}")
            self.resources.append((file, kind))
        self.excludes = {inside(self.path, f) for f in self.spec.get("exclude", [])}
        ignored = self.excludes | {r for r, _ in self.resources}
        result = set()
        def visit(folder):
            if folder in ignored:
                return
            if folder.is_dir():
                for file in folder.iterdir():
                    if file.name.startswith(".") or file.suffix in (".xcodeproj", ".xcassets", ".xcframework", ".lproj"):
                        continue
                    if file.is_symlink():
                        if file.suffix == ".h":
                            continue
                        raise ValueError(f"Source symlink within {self.name}: {file.name}")
                    visit(file)
            elif folder.suffix in {".swift", ".c", ".m", ".mm", ".cc", ".cpp", ".cxx", ".S", ".s"}:
                result.add(folder)
        for directory in self.spec.get("sources") or ["."]:
            visit(inside(self.path, directory))
        self.sources = sorted(result)
        if not self.sources or len({f.suffix == ".swift" for f in result}) != 1:
            raise ValueError(f"Empty or mixed-language target: {self.name}")
        self.language = "swift" if self.sources[0].suffix == ".swift" else "clang"
        if self.language == "clang":
            self.headers = inside(self.path, self.spec.get("publicHeadersPath", "include"))

    def framework(self, packages):
        root = self.path if self.spec.get("path") else packages / "artifacts" / self.package / self.name / (self.name + ".xcframework")
        libs = plistlib.loads((root / "Info.plist").read_bytes())["AvailableLibraries"]
        kind = "simulator" if self.destination == "simulator" else None
        variant, = [x for x in libs if x["SupportedPlatform"] == "ios" and
                    x.get("SupportedPlatformVariant") == kind and "arm64" in x["SupportedArchitectures"]]
        file = inside(root, Path(variant["LibraryIdentifier"]) / variant["LibraryPath"])
        if file.name != self.name + ".framework" or not (file / self.name).is_file():
            raise ValueError(f"Unavailable {self.destination} framework: {self.name}")
        return file


class Graph:
    def __init__(self, project, packages):
        self.project = project
        self.packages = packages
        self.targets = {}
        self.entry = {}
        self.resolving = set()
        self.products = {(k, prod["name"]): prod for k, doc in packages.docs.items() for prod in doc["products"]}
        self.specs = {(k, spec["name"]): spec for k, doc in packages.docs.items() for spec in doc["targets"]}
        for entry in project.entries.values():
            direct = []
            for package, product in entry.products:
                direct += self.product(package, product, project.packages)
            self.entry[entry.name] = self.closure(direct)
        modules = [node.module for node in self.targets.values()]
        if len(modules) != len(set(modules)) or set(modules) & set(project.entries):
            raise ValueError("Duplicate module labels")

    def product(self, owner, product, choices):
        if owner is None:
            possible = [p for p in choices if (p, product) in self.products]
            if len(possible) != 1:
                raise ValueError(f"Ambiguous or unavailable product: {product}")
            owner, = possible
        key = (owner.lower(), product)
        if key not in self.products:
            raise ValueError(f"Product missing in locked graph: {key}")
        spec = self.products[key]
        if "library" not in spec["type"] or "dynamic" in spec["type"]["library"]:
            raise ValueError(f"Unsupported product linkage: {key}")
        return [self.visit(key[0], n) for n in spec["targets"]]

    def visit(self, package, name):
        if name in self.resolving:
            raise ValueError(f"Cycle at {name}")
        if name in self.targets:
            if self.targets[name].package != package:
                raise ValueError(f"Duplicate target name: {name}")
            return name
        if not re.fullmatch(r"[\w.-]+", name) or name in (".", ".."):
            raise ValueError("Invalid target name")
        self.resolving.add(name)
        data = self.packages.docs[package]
        spec = self.specs[package, name]
        base = self.packages.dirs[package]
        folder = inside(base, spec.get("path", "Sources/" + name))
        deps = []
        traits = defaults(data)
        choices = {}
        for dep in data["dependencies"]:
            (kind, (row,)), = dep.items()
            identity = row["identity"]
            if "traits" in row and row["traits"] != [{"name": "default"}]:
                raise ValueError(f"Unsupported package trait override for {identity}")
            if kind == "sourceControl" and identity in self.packages.pins:
                if not matches(row["requirement"], self.packages.pins[identity]):
                    raise ValueError(f"Stale lockfile for {identity}")
            choices[(row.get("nameForTargetDependencyResolutionOnly") or identity).lower()] = identity
        for edge in spec.get("dependencies", []):
            (kind, detail), = edge.items()
            if not conditions(detail[-1], traits, self.project.configuration):
                continue
            other = detail[0]
            if kind == "target" or kind == "byName" and (package, other) in self.specs:
                deps.append(self.visit(package, other))
            elif kind in ("product", "byName"):
                owner = choices[detail[1].lower()] if kind == "product" and detail[1] else None
                if kind == "product" and detail[2]:
                    raise ValueError("Module aliases are not supported")
                deps += self.product(owner, other, choices.values())
            else:
                raise ValueError(f"Unknown dependency: {kind}")
        node = PackageTarget(name, package, data, spec, base, folder, list(dict.fromkeys(deps)), traits,
                             self.project.configuration, self.project.destination)
        node.discover()
        self.resolving.remove(name)
        self.targets[name] = node
        return name

    def closure(self, roots):
        result = {}
        def add(name):
            if name not in result:
                result[name] = None
                for dep in self.targets[name].dependencies:
                    add(dep)
        for name in roots:
            add(name)
        return list(result)
