"""The accelerated inventory must produce the same keys as the portable reader."""
import os
from pathlib import Path
from subprocess import CompletedProcess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from inputs import IGNORED, digest, inventory_roots, portable_inventory, source_digests


class SourceInventory(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.sources = self.root / "Sources"
        self.sources.mkdir()

    def test_portable_equivalence(self):
        for ignored in IGNORED:
            folder = self.sources / ignored
            folder.mkdir()
            (folder / "extra").write_bytes(b"ignored")
        child = self.sources / "cafe\u0301"
        child.mkdir()
        (child / "line\nbreak").write_bytes(b"")
        (self.sources / ".hidden").write_bytes(b"\x00\xff")
        (self.root / "single").write_bytes(b"top")
        roots = ["Sources", "single", "Sources/.hidden"]
        expected = portable_inventory(roots, self.root)
        self.assertEqual(len(expected), 3)
        self.assertEqual(source_digests(self.root, roots), expected)

    def test_same_timestamp_and_size(self):
        f = self.sources / "file"
        f.write_bytes(b"1111")
        st = f.stat()
        initial = source_digests(self.root, ["Sources"])
        f.write_bytes(b"2222")
        os.utime(f, ns=(st.st_atime_ns, st.st_mtime_ns))
        self.assertEqual(f.stat().st_mtime_ns, st.st_mtime_ns)
        changed = source_digests(self.root, ["Sources"])
        self.assertNotEqual(initial, changed)
        self.assertEqual(changed, {"Sources/file": digest(b"2222")})

    def test_empty_then_large_file_fallback(self):
        self.assertEqual(source_digests(self.root, ["Sources"]), {})
        f = self.sources / "large"
        with f.open("wb") as stream:
            stream.truncate(8388609)
        self.assertIsNone(source_digests(self.root, ["Sources"]))
        self.assertEqual(inventory_roots(iter([Path("Sources")]), self.root),
                         portable_inventory(["Sources"], self.root))

    def test_symlinks_are_rejected(self):
        (self.sources / "link").symlink_to(self.root)
        self.assertIsNone(source_digests(self.root, ["Sources"]))
        with self.assertRaisesRegex(ValueError, "symlink"):
            inventory_roots(["Sources"], self.root)

    def test_truncated_or_conflicting_rows_are_rejected(self):
        one, two = b"a" * 64 + b"path\0", b"b" * 64 + b"path\0"
        for data in (b"", b"1\0", b"1\0bad\0", b"1\0" + one[:-1], b"2\0" + one, b"2\0" + one + two):
            result = CompletedProcess([], 0, data)
            with patch("inputs.subprocess.run", return_value=result), self.assertRaises(ValueError):
                inventory_roots(["Sources"], self.root)
