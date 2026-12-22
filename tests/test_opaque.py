"""Check same-module opaque result changes using an executable on the build host."""
import json
import os
from pathlib import Path
import subprocess
import tempfile

import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from incremental import driver_options


def exercise(work, flags):
    env = dict(os.environ, HOME=str(work), TMPDIR=str(work) + "/", CFFIXED_USER_HOME=str(work))
    def run(*args):
        result = subprocess.run(["xcrun", "--sdk", "macosx", "swiftc", *args], cwd=work, env=env,
                                capture_output=True, text=True)
        if result.returncode:
            raise RuntimeError(result.stderr)
    files = ["A.swift", "B.swift", "Main.swift"]
    (work / files[0]).write_text("public func useHelper() -> some CustomStringConvertible { makeHelper() }\n"
                                 "public func run() { print(useHelper().description) }\n")
    (work / files[2]).write_text("@main struct App { static func main() { run() } }\n")
    out = {"": {"swift-dependencies": "build.swiftdeps"}}
    out.update({f: {"object": f + ".o", "swift-dependencies": f + ".swiftdeps"} for f in files})
    (work / "map.json").write_text(json.dumps(out))
    observations = []
    for body in ["42", '"hello world from string!"']:
        (work / files[1]).write_text("public func makeHelper() -> some CustomStringConvertible { " + body + " }\n")
        run("-module-cache-path", "pcm", "-module-name", "Demo", *flags, "-output-file-map", "map.json", *files)
        run(*[f + ".o" for f in files], "-o", "Demo")
        result = subprocess.run([work / "Demo"], cwd=work, env=env, capture_output=True, text=True, timeout=10)
        observations.append((result.returncode, result.stdout.strip(), (work / "A.swift.o").stat().st_size))
    return observations


class OpaqueResultTests(unittest.TestCase):
    def test_body_change_with_unchanged_opaque_signature(self):
        flags = driver_options(1)
        self.assertIn("-disable-batch-mode", flags)
        self.assertNotIn("-enable-batch-mode", flags)
        with tempfile.TemporaryDirectory() as scratch:
            results = exercise(Path(scratch).resolve(), flags)
        self.assertEqual([result[:2] for result in results], [(0, "42"), (0, "hello world from string!")])
