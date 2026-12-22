"""Resolve system imports while a fresh build evaluates its package graph."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager

from inputs import read_json
from native_packages import MANIFEST_WORKERS


def contexts(project):
    # Match the deployment target, language mode, warning policy and extension
    # setting of each entry. The compiler decides which imports it can reuse.
    jobs = set()
    for entry in project.entries.values():
        settings = entry.settings
        version = settings["IPHONEOS_DEPLOYMENT_TARGET"]
        language = settings["SWIFT_VERSION"].removesuffix(".0")
        strict = settings.get("SWIFT_TREAT_WARNINGS_AS_ERRORS") == "YES"
        jobs.add((version, language, strict, "extension" if entry.extension else "app"))
        if not entry.extension and project.packages:
            jobs.add((version, language, strict, "package"))
    return sorted(jobs)


def resolve(tool, work, item, index):
    version, language, strict, kind = item
    name = f"ImportProbe{index}"
    folder = work / "early-imports"
    source = folder / f"{name}.swift"
    source.write_text("import Foundation\nimport SwiftUI\nimport UIKit\n")
    flags = tool.swift(name, version, folder / "empty", folder / "sdk.json", work / "pcm")
    flags[flags.index("-c")] = "-typecheck"
    flags[flags.index("{sources}")] = str(source)
    flags += ["-swift-version", language]
    if strict:
        flags.append("-warnings-as-errors")
    if kind == "package":
        flags += ["-D", "SWIFT_PACKAGE", "-Xcc", "-DSWIFT_PACKAGE"]
    if kind == "extension":
        flags += ["-application-extension"]
    tool.run("imports." + kind + "." + str(index), flags, source.with_suffix(".log"))


@contextmanager
def prefetch(tool, project, work, jobs):
    tool.prefetched = False
    # Leave enough workers for the manifest reader.
    lock = project.dir / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
    if (not work or tool.destination != "simulator" or tool.release or jobs <= MANIFEST_WORKERS
            or (tool.state / "imports").exists() or (tool.state / "manifests").exists()
            or not lock.is_file() or not read_json(lock)["pins"]):
        yield
        return
    requests = contexts(project)
    if not requests or len(requests) > jobs - MANIFEST_WORKERS:
        yield
        return
    directory = work / "early-imports"
    (directory / "empty").mkdir(parents=True)
    (work / "pcm").mkdir()
    tool.sdk_modules(directory / "sdk.json")
    with ThreadPoolExecutor(len(requests)) as pool:
        pending = [pool.submit(resolve, tool, work, item, i) for i, item in enumerate(requests)]
        yield
        for job in pending:
            job.result()
    tool.prefetched = True
