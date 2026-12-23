"""A tentative object is usable only after the driver requests its exact job."""
from __future__ import annotations

import fcntl
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from early_primary import forecast, helper, produce


class PrimaryTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.work = Path(tmp.name).resolve()
        self.tool = "/usr/bin/false"
        self.args = ["-frontend", "-c", "A.swift", "-primary-file", "B.swift",
                     "-emit-reference-dependencies-path", "B.swiftdeps",
                     "-disable-incremental-llvm-codegen", "-o", "B.o"]
        self.claim = self.work / "B.o.claim"
        self.used = self.work / "B.o.used"
        self.job = [self.tool, *self.args]
        self.record = b"".join(os.fsencode(s) + b"\0" for s in self.job) + b"\1"
        self.object = self.work / "B.o"
        self.deps = self.work / "B.swiftdeps"
        self.candidate = self.work / "B.o.provisional"
        self.candidate.write_bytes(b"compiled")
        (self.work / "B.swiftdeps.provisional").write_bytes(b"references")
        self.deps.write_bytes(b"previous")

    def run_job(self, args=None):
        return subprocess.run([helper(), *(self.args if args is None else args)], cwd=self.work,
                              env={"SWIFT_DRIVER_SWIFT_FRONTEND_EXEC": self.tool},
                              capture_output=True, timeout=10)

    def assert_fallback(self, args=None):
        result = self.run_job(args)
        self.assertEqual(result.returncode, 1, result.stderr)
        self.assertFalse(self.used.exists())
        self.assertFalse(self.object.exists())
        self.assertEqual(self.deps.read_bytes(), b"previous")

    def test_ordered_arguments_and_complete_record_are_required(self):
        self.assert_fallback()
        for data in (b"", self.record[:-1], self.record + b"x",
                     self.record.replace(b"A.swift", b"C.swift"),
                     self.record.replace(b"false", b"true")):
            self.claim.write_bytes(data)
            self.assert_fallback()
        self.claim.write_bytes(self.record)
        self.assert_fallback([*self.args, "-D", "EXTRA"])
        self.assert_fallback([*self.args, "-primary-file", "C.swift"])
        self.assert_fallback([*self.args[:2], "B.swift", "-primary-file", "A.swift", *self.args[5:]])
        self.assertEqual(self.run_job().returncode, 0)
        self.assertEqual(self.used.read_bytes(), self.record)
        self.assertFalse(self.claim.exists())
        self.assertEqual(self.object.read_bytes(), b"compiled")
        self.assertEqual(self.deps.read_bytes(), b"references")

    def test_partial_alias_or_missing_output_is_not_consumed(self):
        self.claim.write_bytes(self.record)
        self.candidate.write_bytes(b"")
        self.assert_fallback()
        self.candidate.unlink()
        self.assert_fallback()
        self.candidate.symlink_to(self.deps)
        self.assert_fallback()
        self.candidate.unlink()
        os.link(self.deps, self.candidate)
        self.assert_fallback()

    def test_virtual_sources_require_an_exact_ordered_map(self):
        mapping = self.work / "paths.map"
        table = b"A.swift\0/^src/A.swift\0B.swift\0/^src/B.swift\0"
        mapping.write_bytes(table)
        (self.work / "files.json").write_bytes(b"{}")
        args = [*self.args, "-rapid-source-map=paths.map", "-vfsoverlay", "files.json"]

        def run(command):
            return subprocess.run([helper(), *command], cwd=self.work, capture_output=True,
                                  env={"SWIFT_DRIVER_SWIFT_FRONTEND_EXEC": "/bin/echo"}, timeout=10)

        result = run(args)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.split(), [
            b"-frontend", b"-c", b"/^src/A.swift", b"-primary-file", b"/^src/B.swift",
            *[os.fsencode(s) for s in self.args[5:]], b"-vfsoverlay", b"files.json",
        ])
        for command in (args[:-1], args + args[-3:], args[:2] + ["@inputs"] + args[5:],
                        [*args[:2], "B.swift", "-primary-file", "A.swift", *args[5:]]):
            self.assertEqual(run(command).returncode, 2)
        for invalid in (b"", table[:-1], table + b"extra", table.replace(b"/^src", b"local"),
                        table.replace(b"B.swift", b"C.swift")):
            mapping.write_bytes(invalid)
            self.assertEqual(run(args).returncode, 2)
        mapping.rename(self.work / "other")
        mapping.symlink_to("other")
        self.assertEqual(run(args).returncode, 2)

    def test_no_record_on_error_or_diagnostics(self):
        for code, out, err in [(1, b"", b""), (0, b"unexpected", b""), (0, b"", b"warning")]:
            with patch("early_primary.subprocess.run", return_value=subprocess.CompletedProcess([], code, out, err)):
                produce(self.claim.open("wb"), self.job, self.work)
            self.assertEqual(self.claim.read_bytes(), b"")
        with patch("early_primary.subprocess.run", side_effect=OSError("unavailable")):
            produce(self.claim.open("wb"), self.job, self.work)
        self.assertEqual(self.claim.read_bytes(), b"")

    def test_driver_can_reach_the_job_before_compilation_finishes(self):
        with self.claim.open("xb") as hold:
            fcntl.flock(hold, fcntl.LOCK_EX)
            with subprocess.Popen([helper(), *self.args], cwd=self.work,
                                  env={"SWIFT_DRIVER_SWIFT_FRONTEND_EXEC": self.tool}) as proc:
                try:
                    with self.assertRaises(subprocess.TimeoutExpired):
                        proc.wait(timeout=0.08)
                    hold.write(self.record)
                finally:
                    hold.close()
                self.assertEqual(proc.wait(timeout=10), 0)
        self.assertTrue(self.used.exists())

    def test_future_flags_are_left_to_the_driver(self):
        for arguments in [["-unknown"], ["-sdk"], ["-sdk", "@response"], ["-Xfrontend", "-custom"]]:
            self.assertIsNone(forecast(None, arguments, {}, "B.swift"))
