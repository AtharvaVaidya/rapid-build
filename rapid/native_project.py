"""Read the explicit and synchronized target inputs for an iOS configuration."""
from __future__ import annotations

from dataclasses import dataclass
from fnmatch import fnmatchcase
import json
from pathlib import Path
import re
import subprocess

from inputs import PLATFORMS
from project import ROOT, CONFIG, TARGETS


def inside(parent, relative):
    path = (parent / relative).resolve()
    if path != parent and parent not in path.parents:
        raise ValueError(f"Path escapes its input directory: {relative}")
    return path


def expand(text, fields):
    if not isinstance(text, str):
        return text
    seen = set()
    pattern = re.compile(r"\$\(([^()]+)\)|\$\{([^{}]+)\}")
    while pattern.search(text):
        if text in seen or len(seen) > 32:
            raise ValueError("Recursive configuration variable")
        seen.add(text)
        text = pattern.sub(lambda m: fields.get(m[1] or m[2], ""), text)
    return text


def xcconfig(path, fields, root, stack=(), inputs=None):
    if inputs is not None:
        inputs.add(path)
    if path in stack:
        raise ValueError(f"Circular include at {path}")
    for raw in path.read_text().replace("\\\n", "").splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        include = re.fullmatch(r'#include(\??)\s+"([^"]+)"', line)
        if include:
            child = inside(root, path.parent / expand(include[2], fields))
            if inputs is not None:
                inputs.add(child)
            if not include[1] or child.exists():
                xcconfig(child, fields, root, (*stack, path), inputs)
            continue
        match = re.fullmatch(r"(\w+)(?:\[sdk=([^\]]+)\])?\s*=\s*(.*)", line)
        if not match:
            raise ValueError(f"Unsupported configuration syntax in {path.name}")
        key, sdk, value = match.groups()
        if not sdk or fnmatchcase(fields["SDK_NAME"], sdk):
            fields[key] = value.replace("$(inherited)", fields.get(key, ""))


@dataclass
class Entry:
    name: str
    settings: dict
    products: list
    sources: list
    resources: list
    path: Path
    extension: bool


def read_project(directory):
    return json.loads(subprocess.check_output(
        ["/usr/bin/plutil", "-convert", "json", "-o", "-", directory / "project.pbxproj"]))


class Project:
    def __init__(self, target, version, root=ROOT, *, destination="simulator", configuration="Debug"):
        self.destination, self.configuration = destination, configuration
        self.sdk_name = PLATFORMS[destination].lower()
        self.root = root
        self.dir = inside(root, CONFIG["project"] + ".xcodeproj")
        project = read_project(self.dir)
        self.o = project["objects"]
        self.pbx = self.o[project["rootObject"]]
        self.version = version
        self.files = {}
        self.paths(self.pbx["mainGroup"], root)
        self.packages = {}
        self.remote = {}
        for key in self.pbx.get("packageReferences", []):
            pkg = self.o[key]
            if pkg["isa"] == "XCLocalSwiftPackageReference":
                path = inside(root, pkg["relativePath"])
                self.packages[path.name.lower()] = path
            elif pkg["isa"] == "XCRemoteSwiftPackageReference":
                identity = pkg["repositoryURL"].rstrip("/").split("/")[-1].removesuffix(".git").lower()
                self.remote[key] = (identity, pkg["requirement"])
            else:
                raise ValueError("Unsupported package reference")
        targets = {self.o[k]["name"]: k for k in self.pbx["targets"]}
        main = targets[TARGETS[target]["product"]]
        self.input_paths = set()
        self.entries = {}
        self.add(main)
        if set(self.entries) != set(TARGETS[target]["entry"]):
            raise ValueError("The selected product and its dependencies disagree with configured entry targets")

    def paths(self, key, parent):
        node = self.o[key]
        tree = node.get("sourceTree", "<group>")
        if tree == "BUILT_PRODUCTS_DIR":
            return
        if tree not in ("<group>", "SOURCE_ROOT"):
            raise ValueError(f"Unsupported source tree {tree}")
        path = inside(self.root, (self.root if tree == "SOURCE_ROOT" else parent) / node.get("path", ""))
        self.files[key] = path
        for child in node.get("children", []):
            self.paths(child, path)

    def settings(self, target):
        fields = {"TARGET_NAME": target["name"], "CONFIGURATION": self.configuration,
                  "SDK_NAME": self.sdk_name + self.version,
                  "SRCROOT": str(self.root), "PROJECT_DIR": str(self.root), "PLATFORM_NAME": self.sdk_name,
                  "ARCHS": "arm64", "CURRENT_ARCH": "arm64"}
        for owner in (self.pbx, target):
            configs = self.o[owner["buildConfigurationList"]]["buildConfigurations"]
            config, = [self.o[c] for c in configs if self.o[c]["name"] == fields["CONFIGURATION"]]
            if "baseConfigurationReference" in config:
                xcconfig(self.files[config["baseConfigurationReference"]], fields, self.root, inputs=self.input_paths)
            for k, v in config["buildSettings"].items():
                if "[" in k:
                    raise ValueError(f"Conditional build setting {k} requires evaluation")
                fields[k] = (" ".join(v) if isinstance(v, list) else v).replace("$(inherited)", fields.get(k, ""))
        defaults = {"PRODUCT_NAME": target["name"], "SWIFT_VERSION": "5.0", "TARGETED_DEVICE_FAMILY": "1,2",
                    "MARKETING_VERSION": "1.0", "CURRENT_PROJECT_VERSION": "1",
                    "LD_RUNPATH_SEARCH_PATHS": "@executable_path/Frameworks"}
        for key, value in defaults.items():
            fields.setdefault(key, value)
        fields.setdefault("EXECUTABLE_NAME", "$(PRODUCT_NAME)")
        fields.setdefault("PRODUCT_MODULE_NAME", "$(PRODUCT_NAME)")
        return {k: expand(v, fields) for k, v in fields.items()}

    def add(self, key):
        target = self.o[key]
        name = target["name"]
        if name in self.entries:
            return
        kind = target["productType"].split(".product-type.")[-1]
        extension = kind.startswith("app-extension")
        if (kind != "application" and not extension) or target.get("buildRules"):
            raise ValueError(f"Unsupported native target {name}")
        settings = self.settings(target)
        for setting in ("OTHER_SWIFT_FLAGS", "OTHER_LDFLAGS", "SWIFT_OBJC_BRIDGING_HEADER", "OTHER_CFLAGS",
                        "EXCLUDED_SOURCE_FILE_NAMES", "INCLUDED_SOURCE_FILE_NAMES", "MODULEMAP_FILE"):
            if settings.get(setting, "").strip():
                raise ValueError(f"Unsupported build setting {setting} on {name}")
        if not settings.get("IPHONEOS_DEPLOYMENT_TARGET") or not settings.get("PRODUCT_BUNDLE_IDENTIFIER"):
            raise ValueError(f"Set the deployment target and bundle identifier for {name}")
        filename = Path(self.o[target["productReference"]]["path"])
        if (filename.stem != settings["PRODUCT_NAME"] or len(filename.parts) != 1
                or not re.fullmatch(r"[A-Za-z_][A-Za-z_0-9]*", name) or settings["PRODUCT_MODULE_NAME"] != name):
            raise ValueError(f"Invalid product name for {name}")
        path = Path("PlugIns") / filename if extension else Path(".")
        products = []
        sources, resources, copies = [], [], set()
        for ident in target.get("packageProductDependencies", []):
            product = self.o[ident]
            pkg = self.remote[product["package"]][0] if product.get("package") in self.remote else None
            products.append((pkg, product["productName"]))
        for phase in target["buildPhases"]:
            data = self.o[phase]
            typ = data["isa"]
            if typ not in {"PBXSourcesBuildPhase", "PBXResourcesBuildPhase", "PBXFrameworksBuildPhase", "PBXCopyFilesBuildPhase"}:
                raise ValueError(f"Unsupported phase {typ} in {name}")
            for item in data["files"]:
                ref = self.o[item]
                if typ == "PBXCopyFilesBuildPhase" and str(data["dstSubfolderSpec"]) == "13":
                    copies.add(ref["fileRef"])
                elif typ == "PBXFrameworksBuildPhase" and ref.get("productRef") in target.get("packageProductDependencies", ()):
                    continue
                elif typ in ("PBXSourcesBuildPhase", "PBXResourcesBuildPhase") and not ref.get("settings"):
                    (sources if typ == "PBXSourcesBuildPhase" else resources).append(self.files[ref["fileRef"]])
                else:
                    raise ValueError(f"Unsupported input in {name} {typ}")
        for group in target.get("fileSystemSynchronizedGroups", []):
            folder = self.files[group]
            self.input_paths.add(folder)
            if not folder.is_dir():
                raise ValueError(f"Missing synchronized group for {name}")
            omit = set()
            for ident in self.o[group].get("exceptions", []):
                ex = self.o[ident]
                if ex.get("target") == key:
                    if set(ex) - {"target", "isa", "membershipExceptions"}:
                        raise ValueError(f"Unsupported synchronized exceptions in {name}")
                    omit.update(ex["membershipExceptions"])
            def scan(directory):
                for file in sorted(directory.iterdir()):
                    if file.name.startswith(".") or str(file.relative_to(folder)) in omit:
                        continue
                    if file.is_symlink():
                        raise ValueError(f"Unexpected link in {name}")
                    if file.suffix in (".xcassets", ".icon"):
                        resources.append(file)
                    elif file.is_dir():
                        scan(file)
                    elif file.suffix == ".swift":
                        sources.append(file)
                    elif file.suffix not in (".entitlements", ".md", ".xcconfig"):
                        resources.append(file)
            scan(folder)
        if any(f.suffix != ".swift" for f in sources):
            raise ValueError(f"Only Swift entry files are supported in {name}")
        self.entries[name] = Entry(name, settings, products, sources, resources, path, extension)
        depends = [self.o[d]["target"] for d in target.get("dependencies", [])]
        if {self.o[k]["productReference"] for k in depends} != copies:
            raise ValueError(f"Unsupported embedded dependencies in {name}")
        for child in depends:
            self.add(child)
