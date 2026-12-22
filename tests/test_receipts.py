"""Batch validation must check the same directory membership, modes and bytes as a full read."""
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "rapid"))

from inputs import atomic_json
from native_units import Units
from store import BLOCK, tree, verify_trees


class ReceiptTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.folders = []
        self.receipts = {}
        self.keys = {"One": "a" * 64, "Two": "b" * 64}
        for name, key in self.keys.items():
            folder = self.root / "modules" / key / "files"
            folder.mkdir(parents=True)
            (folder / "0.o").write_bytes(name.encode() + b"a" * (2 * BLOCK))
            (folder / "interface.swiftmodule").write_bytes(b"")
            self.folders.append(folder)
            self.receipts[folder] = tree(folder)
            atomic_json(folder.parent / "receipt.json", dict(key=key, kind="modules", module=name,
                                                             files=self.receipts[folder]))
        self.units = Units.__new__(Units)
        self.units.keys = {**self.keys, "New": "c" * 64}
        self.units.readers = [self.root]
        self.units.args = SimpleNamespace(rebuild=False)

    def test_mixed_hits_and_misses(self):
        self.assertTrue(verify_trees({}))
        with patch("native_units.verify_trees", wraps=verify_trees) as check:
            records, _ = self.units.prepare_modules()
            check.assert_called_once_with(self.receipts)
        self.assertEqual(set(records), set(self.keys))
        self.assertEqual(records["Two"][0], self.folders[1])
        self.units.args.rebuild = True
        self.assertEqual(self.units.prepare_modules()[0], {})

    def test_changed_object_rejects_entire_batch_even_with_old_mtime(self):
        obj = self.folders[1] / "0.o"
        before = obj.stat()
        with obj.open("r+b") as stream:
            stream.seek(BLOCK + 1)
            stream.write(b"x")
        os.utime(obj, ns=(before.st_atime_ns, before.st_mtime_ns))
        self.assertFalse(verify_trees(self.receipts))
        with self.assertRaisesRegex(ValueError, "Damaged modules"):
            self.units.prepare_modules()

    def test_files_cannot_cross_directories(self):
        one, two = (p / "0.o" for p in self.folders)
        a, b = one.read_bytes(), two.read_bytes()
        one.write_bytes(b)
        two.write_bytes(a)
        self.assertFalse(verify_trees(self.receipts))

    def test_modes_membership_and_links(self):
        item = self.folders[0] / "interface.swiftmodule"
        original = item.stat().st_mode & 0o7777
        item.chmod(original ^ 0o100)
        self.assertFalse(verify_trees(self.receipts))
        item.chmod(original)
        extra = item.with_name(".untracked")
        extra.touch()
        self.assertFalse(verify_trees(self.receipts))
        extra.unlink()
        self.assertTrue(verify_trees(self.receipts))
        item.unlink()
        self.assertFalse(verify_trees(self.receipts))
        item.symlink_to(self.folders[1] / item.name)
        self.assertFalse(verify_trees(self.receipts))
        item.unlink()
        item.mkdir()
        self.assertFalse(verify_trees(self.receipts))

    def test_missing_and_invalid_receipts_stop_before_restore(self):
        file = self.folders[1].parent / "receipt.json"
        file.unlink()
        with self.assertRaises(FileNotFoundError):
            self.units.prepare_modules()
        atomic_json(file, dict(key=self.keys["One"], kind="modules", files={}))
        with self.assertRaisesRegex(ValueError, "Invalid modules"):
            self.units.prepare_modules()
