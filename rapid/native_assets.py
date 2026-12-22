"""Generate resource accessors, compile catalogs, and assemble iOS bundles."""
from __future__ import annotations

from pathlib import Path
import plistlib
import re
import shutil
import subprocess

from inputs import PLATFORMS
from native_embedded import package_framework
from native_project import expand, inside
from native_tools import plist, version
from native_packages import identifier


def minimum(node, tool):
    default = tool.triple["MinimumDeploymentTarget"]
    declared = next((p["version"] for p in node.manifest.get("platforms", [])
                     if p["platformName"] == "ios"), default)
    return max(declared, default, key=version)


def write_plist(path, data):
    path.write_bytes(plistlib.dumps(data, fmt=plistlib.FMT_BINARY))


def substitute(value, settings):
    if isinstance(value, list):
        return [substitute(v, settings) for v in value]
    if isinstance(value, dict):
        return {k: substitute(v, settings) for k, v in value.items()}
    return expand(value, settings)


def info(entry, project):
    s = entry.settings
    metadata = {}
    if s.get("INFOPLIST_FILE"):
        metadata = substitute(plist(inside(project.root, s["INFOPLIST_FILE"])), s)
    metadata.update(
        CFBundleExecutable=s["PRODUCT_NAME"], CFBundleName=s["PRODUCT_NAME"],
        CFBundleIdentifier=s["PRODUCT_BUNDLE_IDENTIFIER"], CFBundleInfoDictionaryVersion="6.0",
        CFBundlePackageType="XPC!" if entry.extension else "APPL",
        CFBundleDevelopmentRegion=project.pbx["developmentRegion"],
        CFBundleShortVersionString=s["MARKETING_VERSION"], CFBundleVersion=s["CURRENT_PROJECT_VERSION"],
        CFBundleSupportedPlatforms=[PLATFORMS[project.destination]], MinimumOSVersion=s["IPHONEOS_DEPLOYMENT_TARGET"],
        UIDeviceFamily=[int(x) for x in s["TARGETED_DEVICE_FAMILY"].split(",")])
    if not entry.extension:
        metadata["LSRequiresIPhoneOS"] = True
    for k, value in s.items():
        if not k.startswith("INFOPLIST_KEY_"):
            continue
        name = k.removeprefix("INFOPLIST_KEY_")
        if name == "UIApplicationSceneManifest_Generation":
            if value == "YES":
                metadata["UIApplicationSceneManifest"] = {"UIApplicationSupportsMultipleScenes": True,
                                                          "UISceneConfigurations": {}}
        elif name == "UILaunchScreen_Generation":
            if value == "YES":
                metadata["UILaunchScreen"] = {}
        elif name == "UISupportedInterfaceOrientations":
            metadata[name] = value.split()
        else:
            metadata[name] = (value == "YES") if value in ("YES", "NO") else value
    return metadata


def copy(source, dest):
    if dest.exists():
        raise ValueError(f"Duplicate resource {dest.name}")
    if source.is_dir():
        shutil.copytree(source, dest, symlinks=True)
    else:
        shutil.copy2(source, dest)


def contents(folder, resources, exclude):
    catalogs = []
    def add(source, mode):
        if source in exclude or source.name.startswith("."):
            return
        if mode == "copy" or source.suffix in (".lproj", ".bundle"):
            copy(source, folder / source.name)
        elif source.suffix in (".xcassets", ".icon"):
            catalogs.append(source)
        elif source.suffix in (".xib", ".storyboard", ".xcdatamodeld", ".xcstrings", ".metal", ".mlmodel"):
            raise ValueError(f"Unimplemented resource compiler for {source.name}")
        elif source.is_dir():
            for child in sorted(source.iterdir()):
                add(child, mode)
        else:
            copy(source, folder / source.name)
    for f, kind in resources:
        add(f, kind)
    return catalogs


def accessor(node, directory):
    name = node.bundle
    if not re.fullmatch(r"[\w.-]+", name):
        raise ValueError(f"Unsupported bundle name for {node.name}")
    if node.language == "swift":
        swift = directory / "resource_bundle_accessor.swift"
        swift.write_text(f'''import Foundation

private class BundleFinder {{}}

extension Bundle {{
    static nonisolated let module: Bundle = {{
        var search: [URL?] = []
        #if DEBUG
        let variables = ProcessInfo.processInfo.environment
        if let path = variables["PACKAGE_RESOURCE_BUNDLE_PATH"] ?? variables["PACKAGE_RESOURCE_BUNDLE_URL"] {{
            search.append(URL(fileURLWithPath: path))
        }}
        #endif
        search.append(Bundle.main.resourceURL)
        search.append(Bundle(for: BundleFinder.self).resourceURL)
        search.append(Bundle.main.bundleURL)
        for root in search {{
            if let url = root?.appendingPathComponent("{name}.bundle"), let bundle = Bundle(url: url) {{
                return bundle
            }}
        }}
        fatalError("unable to find bundle named {name}")
    }}()
}}
''')
        return swift
    symbol = identifier(name) + "_SWIFTPM_MODULE_BUNDLE"
    finder = symbol + "R_FINDER"
    header = directory / "resource_bundle_accessor.h"
    header.write_text(f'''#ifdef __OBJC__
#import <Foundation/Foundation.h>
__BEGIN_DECLS
NSBundle *{symbol}(void);
__END_DECLS
#define SWIFTPM_MODULE_BUNDLE {symbol}()
#endif
''')
    objc = directory / "resource_bundle_accessor.m"
    objc.write_text(f'''#import "resource_bundle_accessor.h"
@interface {finder} : NSObject
@end
@implementation {finder}
@end

NSBundle *{symbol}(void) {{
    NSBundle *owner = [NSBundle bundleForClass:[{finder} class]];
    for (NSURL *root in @[NSBundle.mainBundle.resourceURL, owner.resourceURL, NSBundle.mainBundle.bundleURL]) {{
        NSBundle *candidate = [NSBundle bundleWithURL:[root URLByAppendingPathComponent:@"{name}.bundle"]];
        if (candidate) return candidate;
    }}
    @throw [NSException exceptionWithName:@"SwiftPMResourcesAccessor"
                                   reason:@"unable to find bundle named {name}" userInfo:nil];
}}
''')
    return objc


def deployment_metadata(data, tool):
    data.update(tool.metadata)
    if tool.destination == "device":
        capabilities = data.setdefault("UIRequiredDeviceCapabilities", [])
        if isinstance(capabilities, dict):
            if capabilities.get("arm64") is False:
                raise ValueError("Target explicitly rejects arm64")
            capabilities["arm64"] = True
        elif "arm64" not in capabilities:
            capabilities.append("arm64")
    return data


class Resources:
    def __init__(self, tool, graph, root, products):
        self.tool = tool
        self.graph = graph
        self.root = root
        self.products = products

    def catalog(self, name, paths, folder, generated, deployment, flags, emit):
        tool = self.tool
        mode = "symbols" if emit else "assets"
        partial = generated / (mode + ".plist")
        primary = self.graph.project.entries.get(name)
        demand = "YES" if primary and not primary.extension and tool.destination == "device" else "NO"
        args = [tool.dev / "usr/bin/actool", *paths, "--compile", generated if emit else folder,
                "--output-partial-info-plist", partial, "--compress-pngs", "--enable-on-demand-resources", demand,
                "--development-region", self.graph.project.pbx["developmentRegion"], "--minimum-deployment-target",
                deployment, "--platform", tool.sdk_name, *flags]
        if emit:
            args += ["--generate-swift-asset-symbol-extensions", "NO", "--generate-swift-asset-symbols",
                     generated / "GeneratedAssetSymbols.swift"]
        tool.run(mode + "." + name, args, generated / (mode + ".log"))
        return plist(partial) if partial.exists() else {}

    def package(self, node, pool, *, archives=True):
        generated = self.root / node.name
        generated.mkdir(parents=True, exist_ok=True)
        sources, tasks = [], []
        if not node.resources:
            return sources, tasks
        sources.append(accessor(node, generated))
        folder = self.products / (node.bundle + ".bundle")
        folder.mkdir()
        deployment = minimum(node, self.tool)
        language = node.manifest.get("defaultLocalization") or "en"
        name = node.package + "." + node.name + ".resources"
        data = dict(CFBundleIdentifier=name, CFBundleName=node.bundle, UIDeviceFamily=[1, 2],
                    CFBundleSupportedPlatforms=[PLATFORMS[self.tool.destination]],
                    CFBundlePackageType="BNDL", CFBundleInfoDictionaryVersion="6.0",
                    CFBundleDevelopmentRegion=language, MinimumOSVersion=deployment)
        write_plist(folder / "Info.plist", deployment_metadata(data, self.tool))
        catalogs = contents(folder, node.resources, node.excludes)
        if node.manifest.get("defaultLocalization"):
            for local in node.path.rglob("*.lproj"):
                if any(parent in node.excludes or parent in {f for f, _ in node.resources}
                       for parent in [local, *local.parents]):
                    continue
                copy(local, folder / local.name)
        if catalogs:
            flags = ["--target-device", "iphone", "--target-device", "ipad"]
            args = [node.name, catalogs, folder, generated, deployment]
            if node.language == "swift":
                sources.append(generated / "GeneratedAssetSymbols.swift")
                tasks.append(pool.submit(self.catalog, *args, [*flags, "--bundle-identifier", name], True))
            if archives:
                tasks.append(pool.submit(self.catalog, *args, flags, False))
        return sources, tasks

    def entry(self, entry, product, pool, *, archives=True):
        generated = self.root / entry.name
        generated.mkdir(parents=True, exist_ok=True)
        folder = product / entry.path
        folder.mkdir(parents=True, exist_ok=True)
        settings = entry.settings
        catalogs = contents(folder, [(f, "process") for f in entry.resources], set())
        metadata = deployment_metadata(info(entry, self.graph.project), self.tool)
        if not entry.extension and settings.get("GENERATE_PKGINFO_FILE", "YES") == "YES":
            signature = metadata.get("CFBundleSignature", "????")
            if not isinstance(signature, str) or len(signature) != 4:
                raise ValueError("Invalid bundle signature field")
            (folder / "PkgInfo").write_bytes(("APPL" + signature).encode("mac_roman"))
        if not catalogs:
            write_plist(folder / "Info.plist", metadata)
            return [], []
        flags = []
        for code in metadata["UIDeviceFamily"]:
            flags += ["--target-device", {1: "iphone", 2: "ipad"}[code]]
        if settings.get("ASSETCATALOG_COMPILER_APPICON_NAME"):
            flags += ["--app-icon", settings["ASSETCATALOG_COMPILER_APPICON_NAME"]]
        if settings.get("ASSETCATALOG_COMPILER_INCLUDE_STICKER_CONTENT") == "YES":
            flags += ["--include-sticker-content", "--stickers-icon-role",
                      settings["ASSETCATALOG_COMPILER_TARGET_STICKERS_ICON_ROLE"]]
        args = [entry.name, catalogs, folder, generated, metadata["MinimumOSVersion"]]
        def compile_catalog():
            metadata.update(self.catalog(*args, flags, False))
            write_plist(folder / "Info.plist", metadata)
        symbol_flags = [*flags, "--bundle-identifier", metadata["CFBundleIdentifier"]]
        tasks = [pool.submit(self.catalog, *args, symbol_flags, True)]
        if archives:
            tasks.append(pool.submit(compile_catalog))
        return [generated / "GeneratedAssetSymbols.swift"], tasks

    def binary(self, node, product):
        framework = node.framework(self.graph.packages.packages)
        file = framework / node.name
        kind = subprocess.check_output(["/usr/bin/file", "-b", file], text=True)
        dynamic = "dynamically linked shared library" in kind
        if not dynamic and "ar archive" not in kind:
            raise ValueError(f"Unsupported binary framework: {node.name}")
        dest = self.products / framework.name
        copy(framework, dest)
        if "universal binary" in kind:
            self.tool.run("thin." + node.name, [self.tool.bin / "lipo", file, "-thin", "arm64", "-output",
                                                dest / node.name], self.root / (node.name + ".log"))
        package_framework(self.tool, node.name, dest, product, self.root, dynamic)
        return dynamic
