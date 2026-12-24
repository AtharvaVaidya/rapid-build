"""A trusted producer may be read concurrently, never modified by a consumer."""
from contextlib import redirect_stderr
import io
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from cli import options
from store import exclusive, prebuilt_entries


class PrebuiltTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.data = self.root / "producer"
        self.cache = self.data / "Rapid.noindex"
        self.entries = self.cache / "entries"
        self.entries.mkdir(parents=True)
        self.lock = self.cache / "build.lock"
        self.lock.touch()
        for d in (self.data, self.cache, self.entries):
            d.chmod(0o700)

    def test_multiple_readers_exclude_producer(self):
        with prebuilt_entries(self.data) as source, prebuilt_entries(self.data) as other:
            self.assertEqual(source, self.entries)
            self.assertEqual(other, source)
            with self.assertRaisesRegex(ValueError, "in use"), exclusive(self.lock, wait=False):
                self.fail()
        with exclusive(self.lock, wait=False):
            with self.assertRaisesRegex(ValueError, "being updated"), prebuilt_entries(self.data):
                self.fail()

    def test_does_not_initialize_missing_producer(self):
        self.lock.unlink()
        with self.assertRaises(FileNotFoundError), prebuilt_entries(self.data):
            self.fail()
        self.assertFalse(self.lock.exists())
        self.lock.symlink_to(self.root / "other")
        with self.assertRaises(OSError), prebuilt_entries(self.data):
            self.fail()
        self.assertFalse(self.lock.exists())

    def test_rejects_writable_state_and_links(self):
        self.entries.chmod(0o770)
        with self.assertRaisesRegex(ValueError, "trusted"), prebuilt_entries(self.data):
            self.fail()
        self.entries.chmod(0o700)
        (self.entries / "units").mkdir()
        for part in ("units/modules", "units/assets", "imports", "manifests"):
            with self.subTest(part=part):
                path = self.entries / part
                path.symlink_to(self.root)
                with self.assertRaisesRegex(ValueError, "link"), prebuilt_entries(self.data):
                    self.fail()
                path.unlink()
        self.entries.rename(self.root / "moved")
        self.entries.symlink_to(self.root / "moved")
        with self.assertRaisesRegex(ValueError, "trusted"), prebuilt_entries(self.data):
            self.fail()

    def test_cannot_overlap_or_claim_a_cold_build(self):
        project = self.root / "App.xcodeproj"
        project.mkdir()
        (project / "project.pbxproj").touch()
        args = ["-project", str(project), "--prebuilt", str(self.data)]
        self.assertEqual(options(args).prebuilt, self.data)
        for extra in (["--cold"], ["--export-modules"], ["plan"], ["restore", str(self.cache)],
                      ["-derivedDataPath", str(self.data)], ["-derivedDataPath", str(self.cache)],
                      ["--packages", str(self.entries)], ["--packages", str(self.root)]):
            with self.subTest(flags=extra), redirect_stderr(io.StringIO()), self.assertRaises(SystemExit):
                options(args + extra)
