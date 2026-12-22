"""Construct embedded runtime frameworks separately from compiler inputs."""
from __future__ import annotations

import os
from pathlib import Path
import shutil
import stat
import subprocess


def runtime_modes(root):
    """Source mirrors may be private or read-only. Set deployment modes on the copied tree."""
    for directory, children, names in os.walk(root):
        folder = Path(directory)
        if folder.is_symlink() or any((folder / name).is_symlink() for name in children):
            raise ValueError("Unexpected link in packaged resources")
        if stat.S_IMODE(folder.stat().st_mode) != 0o755:
            folder.chmod(0o755)
        for name in names:
            file = folder / name
            st = file.lstat()
            if not stat.S_ISREG(st.st_mode) or st.st_nlink != 1:
                raise ValueError("Unexpected bundled file type")
            mode = 0o755 if st.st_mode & 0o111 else 0o644
            if stat.S_IMODE(st.st_mode) != mode:
                file.chmod(mode)


def wrapper(tool, name, folder, work):
    """A statically linked package may still need its resource bundle at runtime."""
    base = "arm64-" + tool.triple["LLVMTargetTripleVendor"]
    empty = work / (base + ".o")
    library = work / base
    flags = ["-target", tool.target("100.0")]
    driver = [tool.bin / "clang", "-isysroot", tool.sdk]
    tool.run("empty." + name, [*driver, "-x", "c", "-c", "/dev/null", *flags, "-o", empty],
             work / "empty.log")
    tool.run("wrapper." + name, [*driver, "-dynamiclib", "-Xlinker", "-adhoc_codesign", *flags,
                                "-install_name", "@rpath/" + folder.name + "/" + name,
                                "-o", library, empty], work / "wrapper.log")
    return library


def process_library(tool, name, source, work):
    status = subprocess.run(["/usr/bin/codesign", "-d", source], capture_output=True)
    if status.returncode == 0:
        return source
    if b"not signed at all" not in status.stderr:
        raise ValueError(f"Unrecognized signing state for {name}")
    library = work / "stripped"
    tool.run("strip." + name, [tool.bin / "strip", "-D", "-S", "-x", "-o", library, source],
             work / "strip.log")
    return library


def package_framework(tool, name, framework, app, generated, dynamic):
    # Headers and textual modules belong only on the compiler's framework search path.
    ignored = {name, "Headers", "PrivateHeaders", "Modules", ".DS_Store", ".git", "_CodeSignature"}
    resources = [p for p in sorted(framework.iterdir()) if p.name not in ignored and p.suffix != ".tbd"]
    if not dynamic and not any(p.name != "Info.plist" for p in resources):
        return
    if not any(p.name == "Info.plist" for p in resources):
        raise ValueError(f"Framework has no metadata: {name}")
    folder = app / "Frameworks" / framework.name
    folder.mkdir(parents=True)
    work = generated / name
    work.mkdir()
    for source in resources:
        if source.is_symlink():
            raise ValueError("Unexpected link in framework")
        if source.is_dir():
            shutil.copytree(source, folder / source.name, symlinks=True)
        else:
            shutil.copy2(source, folder / source.name)
    if dynamic:
        image = process_library(tool, name, framework / name, work)
    else:
        image = wrapper(tool, name, folder, work)
    tool.run("embed." + name, [tool.bin / "lipo", "-create", "-output", folder / name, image],
             work / "embed.log")
    (folder / name).chmod(0o755)
