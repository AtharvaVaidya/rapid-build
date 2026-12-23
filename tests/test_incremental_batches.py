"""Exercise the actual compiler requests and execute a changed opaque result."""
import json
import os
from pathlib import Path
from types import SimpleNamespace
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from incremental import configured, driver_options
from incremental_batches import ordered_inputs, request, run
from project import CONFIG


class BatchPlanTests(unittest.TestCase):
    def test_options_are_explicit(self):
        compiler = SimpleNamespace(tool=SimpleNamespace(release=False, destination="simulator"),
                                   modules={"App": None}, primary_modules=set())
        for value in [[], 1, {"Unknown": 2}, {"App": True}, {"App": 0}, {"App": 65}]:
            with self.subTest(value=value), patch.dict(CONFIG, incremental=["App"], incrementalBatches=value):
                with self.assertRaises(ValueError):
                    configured(compiler)
        with patch.dict(CONFIG, incremental=["App"], incrementalBatches={"App": 2}):
            self.assertEqual(configured(compiler), {"App"})
            compiler.tool.destination = "device"
            self.assertEqual(configured(compiler), set())

    def test_large_sources_separate_and_small_edits_keep_order(self):
        with tempfile.TemporaryDirectory() as root:
            paths = ["A.swift", "B.swift", "C.swift", "D.swift", "E.swift", "F.swift"]
            for path, size in zip(paths, (110, 13000, 24000, 89, 110, 910)):
                (Path(root) / path).write_bytes(b"x" * size)
            order = ordered_inputs(paths, Path(root), 2)
            self.assertEqual(sorted(order), paths)
            self.assertNotEqual(order.index("B.swift") // 3, order.index("C.swift") // 3)
            (Path(root) / paths[0]).write_bytes(b"z" * 111)
            self.assertEqual(ordered_inputs(paths, Path(root), 2), order)
            self.assertEqual(ordered_inputs(paths, Path(root), 1), paths)

    def test_reject_incomplete_or_reordered_jobs(self):
        def observed(args):
            return request(b"\0".join(os.fsencode(s) for s in args) + b"\0", list(plan), plan)
        plan = {"A.swift": {"object": "a.o", "swift-dependencies": "a.swiftdeps"},
                "B.swift": {"object": "b.o", "swift-dependencies": "b.swiftdeps"}}
        args = ["/compiler", "-frontend", "-c", "-primary-file", "A.swift", "B.swift",
                "-emit-reference-dependencies-path", "a.swiftdeps", "-o", "a.o"]
        self.assertEqual(observed(args)["sources"], ["A.swift"])
        for invalid in (args[:-1], args[:-2], args[:-1] + ["b.o"], args + ["-o", "a.o"],
                        args[:4] + ["B.swift", "A.swift"] + args[6:], args + ["-primary-file", "B.swift"],
                        args[:7] + ["b.swiftdeps"] + args[8:], args[:3] + ["@files"] + args[6:]):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                observed(invalid)

    def test_caller_tracks_opaque_result_across_same_size_and_timestamp_edits(self):
        with tempfile.TemporaryDirectory() as tmp:
            self.exercise(Path(tmp).resolve())

    def exercise(self, root):
        folder = root / "output"
        folder.mkdir()
        toolchain = Path(subprocess.check_output(["xcrun", "--sdk", "macosx", "--find", "swiftc"],
                                                 text=True).strip()).parent
        env = dict(os.environ, SWIFT_DRIVER_SWIFT_FRONTEND_EXEC=str(toolchain / "swift-frontend"),
                   HOME=str(root), CFFIXED_USER_HOME=str(root), TMPDIR=str(root) + "/")

        def execute(*args):
            result = subprocess.run(args, cwd=root, env=env, capture_output=True, timeout=45)
            self.assertEqual(result.returncode, 0, result.stderr.decode(errors="replace")[-1024:])
            return result

        calls = []

        def compile_job(label, cmd, log, cwd):
            calls.append(label)
            log.write_bytes(execute(*cmd).stderr)

        order = ["A.swift", "B.swift", "Main.swift", "Other.swift"]
        mapping = {s: {"object": "output/" + s + ".o",
                       "swift-dependencies": "output/" + s + ".swiftdeps"} for s in order}
        (folder / "map.json").write_text(json.dumps({"": {"swift-dependencies": "output/priors.swiftdeps"},
                                                      **mapping}))
        (root / "A.swift").write_text("func use() -> some CustomStringConvertible { make() }\n"
                                      "func show() { print(use().description) }\n")
        (root / "Main.swift").write_text("@main struct App { static func main() { show() } }\n")
        (root / "Other.swift").write_text("func other() -> String { \"unrelated\" }\n")
        cmd = [toolchain / "swiftc", *driver_options(2), "-module-name", "Sample", "-module-cache-path", "pcm",
               "-output-file-map", "output/map.json"]
        for i, (expr, expected) in enumerate([("42", "42"), ('"a new string result"', "a new string result"),
                                               ("17", "17"), ('"verified"', "verified")]):
            source = root / "B.swift"
            source.write_text("func make() -> some CustomStringConvertible { " + expr.ljust(30) + " }\n")
            os.utime(source, ns=(1000000000, 1000000000))
            if i:
                (folder / "B.swift.o").unlink()
            calls.clear()
            # A change to the frontend recipe must cause a complete rebuild even if
            # the driver happens to request exactly the original primary files.
            if i == 3:
                previous = json.loads((folder / "groups.json").read_bytes())
                previous[0]["request"] = "0" * 64
                (folder / "groups.json").write_text(json.dumps(previous))
            written = run(SimpleNamespace(run=compile_job), cmd, "Sample", folder, root, mapping, order, 2,
                          "B.swift" if i else None, False)
            if i == 3:
                self.assertEqual(calls, ["Sample.batch", "Sample.complete"])
                self.assertEqual(written, 6)
            else:
                self.assertEqual(calls, ["Sample.batch"] if i else ["Sample.complete"])
                self.assertEqual(written, 2 if i else 4)
            execute(toolchain / "swiftc", *(r["object"] for r in mapping.values()), "-o", "Sample")
            self.assertEqual(execute(root / "Sample").stdout.decode().strip(), expected)
            actual = [(root / m["object"]).read_bytes() for m in mapping.values()]
            run(SimpleNamespace(run=compile_job), cmd, "Sample", folder, root, mapping, order, 2, None, False)
            self.assertEqual(actual, [(root / m["object"]).read_bytes() for m in mapping.values()])
