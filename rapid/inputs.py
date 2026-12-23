"""Identity of a build, independent of Git state and mtimes."""
from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
from pathlib import Path
import platform
import plistlib
import re
import shutil
import stat
import subprocess
import tempfile

from project import CONFIG, TARGETS, ROOT
from recent import IGNORED

HERE = Path(__file__).resolve().parent
FLAGS = [
    "ARCHS=arm64", "CODE_SIGNING_ALLOWED=NO", "ENABLE_PREVIEWS=NO",
    "COMPILER_INDEX_STORE_ENABLE=NO", "DEBUG_INFORMATION_FORMAT=",
    "SWIFT_SERIALIZE_DEBUGGING_OPTIONS=NO", "ENABLE_APP_INTENTS_METADATA_GENERATION=NO",
    "SWIFT_EMIT_LOC_STRINGS=NO", "ONLY_ACTIVE_ARCH=YES",
]
LAYOUT = 3


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def packed(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


PLATFORMS = {"simulator": "iPhoneSimulator", "device": "iPhoneOS"}
CONFIGURATIONS = ("Debug", "Release")


def plugin_paths(developer):
    usr = developer / "Toolchains/XcodeDefault.xctoolchain/usr"
    platform_usr = developer / "Platforms/iPhoneOS.platform/Developer/usr"
    host = usr / "lib/swift/host/plugins"
    return (platform_usr / "lib/swift/host/plugins", platform_usr / "local/lib/swift/host/plugins",
            host, host / "testing", usr / "local/lib/swift/host/plugins")


def tool_files(developer):
    """Observe tool replacements within one local installation, including newly installed plugins."""
    usr = developer / "Toolchains/XcodeDefault.xctoolchain/usr"
    names = ("swiftc", "swift-frontend", "swift-package", "clang", "clang++", "ld", "lipo", "strip")
    files = [usr / "bin" / name for name in names]
    files.extend((developer / "usr/bin/actool", usr / "lib/swift/host/libSwiftInProcPluginServer.dylib"))
    result = {}

    def visit(path, optional=False):
        if str(path) in result:
            return
        try:
            meta = path.stat()
        except FileNotFoundError:
            if not optional:
                raise
            result[str(path)] = []
            return
        result[str(path)] = [meta.st_dev, ctypes.c_int64(meta.st_ino).value, meta.st_mode,
                             meta.st_size, meta.st_mtime_ns, meta.st_ctime_ns]
        if stat.S_ISDIR(meta.st_mode):
            if path.is_symlink():
                raise ValueError("Unsupported plugin directory symlink")
            for child in path.iterdir():
                visit(child)
        elif not stat.S_ISREG(meta.st_mode):
            raise ValueError("Unexpected compiler input")

    for path in files:
        visit(path)
    for path in plugin_paths(developer):
        visit(path, optional=True)
    return result


def toolchain(destination="simulator", configuration="Debug") -> dict:
    if platform.machine() != "arm64":
        raise RuntimeError("The build requires an arm64 host")
    path = os.environ.get("DEVELOPER_DIR") or subprocess.check_output(["xcode-select", "-p"], text=True).strip()
    developer = Path(path).resolve()
    if developer.suffix == ".app":
        developer /= "Contents/Developer"
    if destination not in PLATFORMS or configuration not in CONFIGURATIONS:
        raise ValueError("Unknown destination or configuration")
    family = PLATFORMS[destination]
    sdk = (developer / f"Platforms/{family}.platform/Developer/SDKs/{family}.sdk").resolve()
    version = plistlib.loads((developer.parent / "version.plist").read_bytes())
    if os.environ.get("TOOLCHAINS") or os.environ.get("XCODE_XCCONFIG_FILE"):
        raise RuntimeError("Custom compiler and build setting overrides require the normal build")
    return {
        "layout": LAYOUT, "project": digest(packed(CONFIG)), "arch": platform.machine(), "developer": str(developer),
        "build": version["ProductBuildVersion"], "sdk": str(sdk),
        "destination": destination, "configuration": configuration,
        "system_build": plistlib.loads(Path("/System/Library/CoreServices/SystemVersion.plist").read_bytes())["ProductBuildVersion"],
        "sdk_build": plistlib.loads((sdk / "System/Library/CoreServices/SystemVersion.plist").read_bytes())["ProductBuildVersion"],
        "version": version["CFBundleShortVersionString"],
        "sdk_settings": digest((sdk / "SDKSettings.plist").read_bytes()),
        "tools": tool_files(developer), "flags": FLAGS,
    }


def walk(path: Path):
    with os.scandir(path) as items:
        for item in items:
            if item.name in IGNORED:
                continue
            if item.is_symlink():
                raise ValueError(f"Unsupported symlink in build inputs: {item.path}")
            if item.is_dir():
                yield from walk(Path(item.path))
            elif item.is_file():
                yield item.path


def inventory(target: str, root: Path = ROOT) -> dict[str, str]:
    return inventory_roots([*CONFIG["inputs"], *TARGETS[target]["inputs"]], root)


def source_digests(root, roots):
    """Read exact file contents in parallel when the native helper supports the tree."""
    helper = HERE.parent / ".build/recent"
    if not roots or not helper.is_file():
        return None
    result = subprocess.run([helper, "--input-digests", root, *roots], capture_output=True)
    if result.returncode:
        return None
    count, *rows = result.stdout.split(b"\0")
    if not rows or rows.pop() or count != str(len(rows)).encode():
        raise ValueError("Incomplete input inventory")
    files = {}
    for row in rows:
        key, name = row[:64], row[64:].decode()
        if not name or not re.fullmatch(b"[0-9a-f]{64}", key):
            raise ValueError("Invalid input inventory")
        value = key.decode("ascii")
        if files.setdefault(name, value) != value:
            raise ValueError("Overlapping input changed during inventory")
    return files


def inventory_roots(roots, root: Path = ROOT) -> dict[str, str]:
    names = [str(Path(r)) for r in roots]
    native = source_digests(root, names)
    if native is not None:
        return native
    return portable_inventory(names, root)


def portable_inventory(roots, root):
    files = {}
    prefix = len(str(root)) + 1
    for folder in roots:
        path = root / folder
        if path.is_symlink():
            raise ValueError(f"Unsupported symlink in build inputs: {path}")
        for name in ([str(path)] if path.is_file() else walk(path)):
            with open(name, "rb") as stream:
                files[name[prefix:]] = digest(stream.read())
    return files


def scope(root=ROOT):
    if CONFIG.get("canonicalSources"):
        return "virtual-v1"
    return str(root)


def identity(inputs: dict, target: str, compiler: dict) -> str:
    return digest(packed([target, compiler, inputs, scope()]))


def clone(source: Path, destination: Path):
    if destination.exists() or destination.is_symlink():
        raise FileExistsError(destination)
    if platform.system() == "Darwin":
        # Clone a directory in a single filesystem operation, preserving independent file identities.
        native = ctypes.CDLL(None, use_errno=True).clonefile
        native.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_int]
        native.restype = ctypes.c_int
        if native(os.fsencode(source), os.fsencode(destination), 1) == 0:
            return
        failure = ctypes.get_errno()
        if failure not in (errno.EXDEV, errno.ENOTSUP, errno.EINVAL):
            raise OSError(failure, os.strerror(failure), str(source))
    if source.is_dir():
        shutil.copytree(source, destination, symlinks=True)
    else:
        shutil.copy2(source, destination, follow_symlinks=False)


def read_json(file: Path):
    return json.loads(file.read_bytes())


def atomic_json(file: Path, value):
    atomic_bytes(file, packed(value))


def atomic_bytes(file: Path, data: bytes):
    fd, staged = tempfile.mkstemp(dir=file.parent, prefix="." + file.name + "-")
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
        os.replace(staged, file)
    finally:
        Path(staged).unlink(missing_ok=True)
