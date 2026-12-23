"""Command-line entry point for unsigned arm64 app builds."""
from __future__ import annotations

import argparse
import json
import os
from pathlib import Path
import subprocess
import sys
import time

SCOPES = {"iphonesimulator": "simulator", "iphoneos": "device"}
DESTINATIONS = {"generic/platform=iOS Simulator": "simulator", "generic/platform=iOS": "device"}
SETTINGS = {"ARCHS=arm64", "ONLY_ACTIVE_ARCH=YES", "CODE_SIGNING_ALLOWED=NO",
            "COMPILER_INDEX_STORE_ENABLE=NO", "ENABLE_PREVIEWS=NO", "ENABLE_DEBUG_DYLIB=NO"}


def options(argv):
    p = argparse.ArgumentParser(prog="rapid", description=__doc__, allow_abbrev=False)
    p.add_argument("-project", type=Path, metavar="APP.xcodeproj")
    p.add_argument("-scheme", metavar="NAME", help="App target, or a scheme named in --config")
    p.add_argument("-configuration", choices=["Debug", "Release"], default="Debug")
    p.add_argument("-sdk", choices=SCOPES)
    p.add_argument("-destination", choices=DESTINATIONS)
    p.add_argument("-derivedDataPath", type=Path, metavar="DIR", help="Dedicated Rapid output directory")
    p.add_argument("-clonedSourcePackagesDirPath", "--packages", type=Path, dest="packages", metavar="DIR",
                   help="Offline mirror with pinned checkouts and binary artifacts")
    p.add_argument("-jobs", type=int, default=min(os.cpu_count() or 1, 18), metavar="N")
    p.add_argument("--config", type=Path, help="Optional project description for custom layouts")
    p.add_argument("--cold", action="store_true", help="Start with empty build and import caches")
    roles = p.add_mutually_exclusive_group()
    roles.add_argument("--send-objects", dest="pair", action="store_const", const="send",
                       help="Stream part of a cold simulator build to a trusted peer on stdout")
    roles.add_argument("--receive-objects", dest="pair", action="store_const", const="receive",
                       help="Read matching compiler outputs on stdin during a cold simulator build")
    p.add_argument("--repair", action="store_true", help="Set aside the local cache and rebuild from source")
    p.add_argument("--json", action="store_true", help="Write a machine-readable build receipt")
    p.add_argument("--version", action="version", version="Rapid 0.1-dev")
    p.add_argument("actions", nargs="*", metavar="build|plan")
    args = p.parse_intermixed_args(argv)
    actions = [a for a in args.actions if a not in SETTINGS]
    if actions not in ([], ["build"], ["plan"]):
        p.error("Unsupported action or build setting: " + " ".join(actions))
    if not 1 <= args.jobs <= 64:
        p.error("Choose 1 to 64 compile jobs")
    if args.sdk and args.destination and SCOPES[args.sdk] != DESTINATIONS[args.destination]:
        p.error("Conflicting SDK and destination")
    args.destination = DESTINATIONS.get(args.destination, SCOPES.get(args.sdk, "simulator"))
    args.plan = actions == ["plan"]
    if args.repair and (args.plan or args.cold):
        p.error("Use --repair for a regular build")
    if args.pair:
        if not args.cold or args.plan or args.destination != "simulator" or args.configuration != "Debug":
            p.error("Paired builds require --cold, Debug, a simulator and the build action")
        if args.config:
            p.error("Paired builds use automatic project discovery")
        if args.pair == "send" and args.json:
            p.error("The sender writes binary data to stdout")
    if not args.project:
        matches = sorted(Path.cwd().glob("*.xcodeproj"))
        if len(matches) != 1:
            p.error("Specify one project with -project")
        args.project = matches[0]
    args.project = args.project.expanduser().resolve(strict=True)
    if args.project.suffix != ".xcodeproj" or not (args.project / "project.pbxproj").is_file():
        p.error("Expected a project with a project.pbxproj")
    root = args.project.parent
    for key in ("config", "packages"):
        item = getattr(args, key)
        if item:
            setattr(args, key, item.expanduser().resolve(strict=True))
    path = (args.derivedDataPath or root / ".build/rapid").expanduser().absolute()
    if path.is_symlink() or ".." in path.parts:
        p.error("Use a dedicated directory without symlinks or parent traversal")
    args.data = path.resolve()
    if (args.data == Path.home() or args.data == root or args.data in root.parents or
            (root in args.data.parents and root / ".build" not in args.data.parents) or
            any(d in args.data.parts for d in (".git", "Vendor", "Snapshots"))):
        p.error("Choose a separate output directory outside the project or within its .build directory")
    if args.packages and (args.data == args.packages or args.data in args.packages.parents
                          or args.packages in args.data.parents):
        p.error("Keep the package mirror separate from the output directory")
    return args


def main(start):
    args = options(sys.argv[1:])
    # Resolve relative flags before changing directories, including on sandbox re-entry.
    if os.environ.get("RAPID_CONFINED") == "1":
        from recent import request, selection
        args.request = request()
        args.selected = selection()
        os.chdir(args.project.parent)
    from isolate import profile
    if os.environ.get("RAPID_CONFINED") != "1":
        args.data.mkdir(parents=True, exist_ok=True, mode=0o700)
        meta = args.data.stat()
        if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
            raise ValueError("Output directory must be writable only by its owner")
        os.environ.update(RAPID_CONFINED="1", RAPID_STARTED=str(start))
        os.execv("/usr/bin/sandbox-exec", ["sandbox-exec", "-p", profile(args.data),
                                           sys.executable, "-ISB", str(Path(__file__).with_name("boot.py").resolve()), *sys.argv[1:]])
    if args.pair and (sys.stdout if args.pair == "send" else sys.stdin).isatty():
        raise ValueError("Use a pipe to connect two trusted builds")
    from native import build, check_profile
    check_profile()
    report = build(args)
    report["total"] = time.monotonic() - float(os.environ.get("RAPID_STARTED", start))
    if args.pair == "send":
        # A receiver can only publish after the entire build and cleanup succeeded.
        sys.stdout.buffer.write(report["seal"])
        sys.stdout.buffer.flush()
        return
    if args.json or args.plan:
        print(json.dumps(report, sort_keys=True))
    else:
        print(report["product"])
        print(f'{report["total"]:.3f}s  {len(report.get("compiled_units", []))} units compiled  '
              f'product cache {report["cache"]}', file=sys.stderr)
