"""Launch one likely primary while the compiler driver reads its dependency graph."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import fcntl
import os
from pathlib import Path
import subprocess

from inputs import plugin_paths


def helper():
    path = Path(__file__).resolve().parents[1] / ".build/primary"
    if path.is_symlink() or not path.is_file() or not os.access(path, os.X_OK):
        raise ValueError("Run make before using the incremental frontend helper")
    return path


def forecast(tool, flags, mapping, source):
    """Derive a candidate solely from the current build. Unsupported flags use the driver."""
    switches = {"-enable-testing", "-Onone", "-parse-as-library", "-warnings-as-errors"}
    pairs = {"-target", "-sdk", "-I", "-F", "-module-cache-path", "-swift-version",
             "-D", "-file-prefix-map", "-Xfrontend", "-enable-experimental-feature",
             "-default-isolation", "-plugin-path", "-Xcc", "-module-name", "-package-name"}
    groups = {}
    args = iter(flags)
    for key in args:
        if key in pairs:
            value = next(args, None)
            if not value or value.startswith("@"):
                return
            if key == "-Xfrontend":
                groups.setdefault(key, []).append(value)
            else:
                groups.setdefault(key, []).extend([key, value])
        elif key in switches:
            groups.setdefault(key, []).append(key)
        else:
            return
    if groups.get("-Xfrontend") != ["-no-serialize-debugging-options", "-explicit-swift-module-map-file", "sdk.json"]:
        return
    if any(key not in groups for key in ["-sdk", "-target", "-Onone", "-module-name", "-parse-as-library"]):
        return

    def take(*keys):
        return [v for key in keys for v in groups.get(key, ())]

    files = list(mapping)
    if any(s.startswith(("-", "@")) or not s.endswith(".swift") for s in files):
        return
    files.insert(files.index(source), "-primary-file")
    outputs = mapping[source]
    paths = plugin_paths(tool.dev)
    server = tool.dev / "Platforms/iPhoneOS.platform/Developer/usr/bin/swift-plugin-server"
    external = [v for p in paths[:2] for v in ("-external-plugin-path", f"{p}#{server}")]
    return [str(tool.bin / "swift-frontend"), "-frontend", "-c", *files,
            "-emit-reference-dependencies-path", outputs["swift-dependencies"],
            *take("-target"), "-Xllvm", "-aarch64-use-tbi", "-enable-objc-interop",
            *take("-sdk", "-I", "-F", "-module-cache-path"),
            "-no-color-diagnostics", "-Xcc", "-fno-color-diagnostics",
            *take("-enable-testing", "-warnings-as-errors", "-swift-version", "-Onone", "-D", "-file-prefix-map"),
            "-new-driver-path", str(tool.bin / "swift-driver"), *take("-Xfrontend"),
            "-disable-incremental-llvm-codegen", *take("-enable-experimental-feature", "-default-isolation"),
            "-empty-abi-descriptor", *take("-plugin-path", "-Xcc"), "-no-auto-bridging-header-chaining",
            *take("-module-name", "-package-name"), "-disable-clang-spi", "-target-sdk-version", tool.version,
            "-target-sdk-name", tool.sdk_name + tool.version, *external, "-in-process-plugin-server-path",
            str(tool.lib / "host/libSwiftInProcPluginServer.dylib"),
            "-plugin-path", str(paths[2]), "-plugin-path", str(paths[4]), "-parse-as-library", "-o", outputs["object"]]


def produce(hold, command, cwd, *, remap=False):
    with hold:
        try:
            launch = command.copy()
            for flag in ("-o", "-emit-reference-dependencies-path"):
                if launch.count(flag) != 1:
                    return
                launch[launch.index(flag) + 1] += ".provisional"
            if remap:
                launch[0] = helper()
            result = subprocess.run(launch, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True)
            if not result.returncode and not result.stdout and not result.stderr:
                hold.write(b"".join(os.fsencode(arg) + b"\0" for arg in command) + b"\1")
        except OSError:
            # The authoritative job will run unmodified on a missing or incomplete claim.
            return


def dispatch(tool, cmd, flags, folder, cwd, mapping, changed, name, *, virtual, predict):
    """Overlap a tentative job with dependency analysis. The driver still schedules every job."""
    candidate = forecast(tool, flags, mapping, changed) if changed else None
    command = list(cmd)
    if virtual:
        # A private option makes a stale or bypassed helper a compiler error.
        # Keep sources and per-primary outputs explicit for order validation.
        extra = ["-rapid-source-map=" + str(virtual / "paths.map"), "-vfsoverlay", str(virtual / "files.json")]
        command.extend(["-driver-filelist-threshold", "50000"])
        for value in extra:
            command.extend(["-Xfrontend", value])
        if candidate:
            index = candidate.index("-disable-incremental-llvm-codegen")
            candidate[index:index] = extra
    if predict:
        # Exclude provisional output filenames from the code generation
        # fingerprint, including on clean builds.
        command.extend(["-Xfrontend", "-disable-incremental-llvm-codegen"])
    if virtual or candidate:
        command.extend(["-driver-use-frontend-path", str(helper())])
    if not candidate:
        tool.run(name + ".incremental", command, folder / "driver.log", cwd=cwd)
        return False
    output = cwd / mapping[changed]["object"]
    claim = Path(str(output) + ".claim")
    with claim.open("xb") as hold, ThreadPoolExecutor(1) as pool:
        fcntl.flock(hold, fcntl.LOCK_EX)
        job = pool.submit(produce, hold, candidate, cwd, remap=bool(virtual))
        tool.run(name + ".incremental", command, folder / "driver.log", cwd=cwd)
        job.result()
    return Path(str(output) + ".used").is_file()
