"""Resolve compiler tools from one installation, without any build-service discovery."""
from __future__ import annotations

import json
import os
from pathlib import Path
import plistlib
import subprocess
import time

from inputs import PLATFORMS, atomic_bytes, atomic_json, plugin_paths, toolchain
from project import CONFIG


def layout_options(config, destination, configuration):
    """Choose a whole-build ABI profile from the hashed project settings."""
    name = config.get("simulatorLayout", "standard")
    if name == "standard":
        return ()
    if name != "compact":
        raise ValueError("Unknown simulatorLayout")
    if (destination, configuration) != ("simulator", "Debug"):
        raise ValueError("Compact layout requires a Debug simulator build")
    return (
        "-enable-type-layout",
        "-enable-layout-string-value-witnesses",
        "-enable-experimental-feature", "LayoutStringValueWitnesses",
        "-enable-layout-string-value-witnesses-instantiation",
        "-enable-experimental-feature", "LayoutStringValueWitnessesInstantiation",
    )


def plist(path):
    return plistlib.loads(path.read_bytes())


def version(value):
    return tuple(map(int, value.split(".")))


class Tools:
    def __init__(self, state, destination="simulator", configuration="Debug"):
        self.layout_options = layout_options(CONFIG, destination, configuration)
        self.state = state
        self.diagnostics = state / "diagnostics"
        self.info = toolchain(destination, configuration)
        self.destination = destination
        self.configuration = configuration
        self.release = configuration == "Release"
        self.sdk_name = PLATFORMS[destination].lower()
        self.dev = Path(self.info["developer"])
        self.tc = self.dev / "Toolchains/XcodeDefault.xctoolchain/usr"
        self.bin = self.tc / "bin"
        self.lib = self.tc / "lib/swift"
        self.sdk = Path(self.info["sdk"])
        self.platform = self.sdk.parent.parent
        details = plist(self.sdk / "SDKSettings.plist")
        self.version = details["Version"]
        self.triple = details["SupportedTargets"][self.sdk_name]
        expected_env = "simulator" if destination == "simulator" else ""
        if (self.triple["LLVMTargetTripleEnvironment"] != expected_env or
                "arm64" not in self.triple["Archs"] or self.triple["LLVMTargetTripleSys"] != "ios"):
            raise ValueError("The selected SDK does not describe the requested arm64 destination")
        major, minor, patch, *_ = (*version(self.info["version"]), 0, 0)
        self.metadata = dict(
            BuildMachineOSBuild=self.info["system_build"], DTCompiler=details["DefaultProperties"]["DEFAULT_COMPILER"],
            DTPlatformBuild=self.info["sdk_build"],
            DTPlatformName=self.sdk_name, DTPlatformVersion=self.version,
            DTSDKBuild=self.info["sdk_build"], DTSDKName=self.sdk_name + self.version,
            DTXcode=f"{major:02}{minor}{patch}", DTXcodeBuild=self.info["build"],
        )
        self.environment()
        self.start = time.monotonic()
        self.events = []

    def environment(self):
        tmp = self.state / "tmp"
        tmp.mkdir(parents=True, exist_ok=True)
        os.environ.update(
            PATH=f"{self.bin}:{self.dev}/usr/bin:/usr/bin:/bin:/usr/sbin:/sbin",
            DEVELOPER_DIR=str(self.dev), TMPDIR=str(tmp) + "/",
            SDKROOT=str(self.dev / "Platforms/MacOSX.platform/Developer/SDKs/MacOSX.sdk"),
            XDG_CACHE_HOME=str(self.state / "cache"),
            SWIFTPM_MODULECACHE_OVERRIDE=str(self.state / "manifest-pcm"),
            CLANG_MODULE_CACHE_PATH=str(self.state / "pcm"),
            MACOSX_DEPLOYMENT_TARGET="14.0", GIT_OPTIONAL_LOCKS="0")
        for key, tool in {"LIBTOOL": "libtool", "AR": "ar", "LD": "ld", "CC": "clang", "CXX": "clang++",
                          "SWIFT_EXEC": "swiftc", "SWIFT_EXEC_MANIFEST": "swiftc",
                          "SWIFT_DRIVER_SWIFT_FRONTEND_EXEC": "swift-frontend", "SWIFT_DRIVER_CLANG_EXEC": "clang"}.items():
            os.environ[key] = str(self.bin / tool)

    def run(self, label, args, log, cwd=None, *, speculative=False):
        start = time.monotonic()
        result = subprocess.run(args, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True)
        self.events.append({"job": label, "start": start - self.start, "seconds": time.monotonic() - start,
                            "exit": result.returncode})
        if speculative and result.returncode == 1 and "-typecheck" in args:
            # A dependency can be conditionally imported. The actual source
            # remains authoritative and its errors always fail the build.
            log.write_bytes(result.stderr + result.stdout)
            return None
        if result.returncode:
            folder = self.diagnostics
            if folder.is_symlink():
                raise ValueError("Unexpected diagnostics folder")
            folder.mkdir(exist_ok=True)
            log = folder / (label + ".log")
            if log.is_symlink():
                raise ValueError("Unexpected diagnostics link")
            atomic_bytes(log, result.stderr + result.stdout)
            raise ValueError(f"Failed {label} ({result.returncode}), see {log}")
        if result.stderr:
            log.write_bytes(result.stderr)
        return result.stdout

    def manifest(self, args, out):
        # The whole subprocess tree is already confined. A second profile cannot be nested.
        return json.loads(self.run("manifest." + out.name, [*args, "--disable-sandbox", "dump-package"], out / "stderr"))

    def target(self, minimum):
        t = self.triple
        minimum = max(t["MinimumDeploymentTarget"], minimum, key=version)
        parts = ["arm64", t["LLVMTargetTripleVendor"], t["LLVMTargetTripleSys"] + minimum]
        if t["LLVMTargetTripleEnvironment"]:
            parts.append(t["LLVMTargetTripleEnvironment"])
        return "-".join(parts)

    def sdk_modules(self, path):
        prebuilt = self.lib / self.sdk_name / "prebuilt-modules" / self.version
        # The device SDK supplies signed-pointer system interfaces for arm64 clients.
        tag = "arm64e-*-ios" if self.destination == "device" else "arm64-*-ios-simulator"
        frameworks = self.sdk / "System/Library/Frameworks"
        modules = [{"moduleName": p.parent.stem, "modulePath": str(p),
                    "isFramework": (frameworks / f"{p.parent.stem}.framework").is_dir()}
                   for p in sorted(prebuilt.glob(f"*.swiftmodule/{tag}.swiftmodule"))]
        if not modules:
            raise ValueError("Missing SDK modules")
        atomic_json(path, modules)

    def swift(self, module, minimum, products, sdk_map, cache):
        host = self.lib / "host"
        paths = plugin_paths(self.dev)
        options = (["-O"] if self.release else ["-enable-testing", "-Onone", "-D", "DEBUG"])
        clang = (["-Xcc", "-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_FAST"] if self.release else
                 ["-Xcc", "-D_LIBCPP_HARDENING_MODE=_LIBCPP_HARDENING_MODE_DEBUG", "-Xcc", "-DDEBUG=1"])
        return [str(self.bin / "swift-frontend"), "-frontend", "-c", "{sources}", "-target", self.target(minimum),
                "-Xllvm", "-aarch64-use-tbi", "-enable-objc-interop", "-sdk", str(self.sdk),
                "-I", str(products), "-F", str(products), "-module-cache-path", str(cache),
                *options, *self.layout_options, "-D", "Xcode",
                "-no-serialize-debugging-options", "-enable-experimental-feature", "DebugDescriptionMacro",
                *clang, "-module-name", module, "-disable-clang-spi",
                "-target-sdk-version", self.version, "-target-sdk-name", self.sdk_name + self.version,
                *[v for p in paths[:2] for v in ("-plugin-path", str(p))],
                "-in-process-plugin-server-path", str(host / "libSwiftInProcPluginServer.dylib"),
                *[v for p in paths[2:] for v in ("-plugin-path", str(p))],
                "-parse-as-library", "-explicit-swift-module-map-file", str(sdk_map)]
