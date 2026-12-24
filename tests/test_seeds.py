"""A speculative private copy cannot advance a seed on an incomplete build."""
from concurrent.futures import Future
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from incremental import read, stage_seed
from native_units import Units
from store import tree
from workspace import transaction


class SeedTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.target = self.root / "incremental" / ("a" * 64)
        self.versions = {"a.swift": "1", "b.swift": "2"}
        with transaction(self.root) as work:
            self.prepare(work, b"one").publish()
        self.previous = tree(self.target)

    def prepare(self, work, content):
        module = work / "Lib"
        module.mkdir()
        (module / "1.o").write_bytes(content)
        (module / "2.o").write_bytes(b"other")
        (module / "groups.json").write_bytes(b"[]")
        (module / "1.swiftdeps").write_bytes(b"deps")
        (module / "driver.log").write_bytes(b"log")
        (module / "module.log").write_bytes(b"independent")
        return stage_seed(module, self.target, self.versions)

    def test_commit_and_restore(self):
        with transaction(self.root) as work:
            pending = self.prepare(work, b"two")
            self.assertEqual(tree(self.target), self.previous)
            pending.publish()
            self.assertEqual(tree(pending.staged), self.previous)
        self.assertFalse(pending.staged.exists())
        with transaction(self.root) as work:
            changed = read(self.target, self.target.name, work, dict(self.versions, **{"b.swift": "3"}),
                           {"b.swift": {"object": "out/2.o"}})
            self.assertEqual(changed, "b.swift")
            self.assertEqual({v.name for v in work.iterdir()}, {"1.o", "1.swiftdeps", "groups.json"})
            self.assertEqual((work / "1.o").read_bytes(), b"two")

    def test_abort_during_client_validation(self):
        with self.assertRaisesRegex(ValueError, "inputs changed"), transaction(self.root) as work:
            pending = Future()
            pending.set_result(self.prepare(work, b"two"))
            inputs = Mock()
            inputs.unchanged.side_effect = ValueError("inputs changed")
            units = Units.__new__(Units)
            units.seeds = {"Lib": pending}
            units.products = inputs
            units.checked_clients = {}
            units.publish(None)
        self.assertEqual(tree(self.target), self.previous)
        self.assertFalse((self.root / "txn-active").exists())

    def test_clone_disposal_failure_cannot_publish_a_seed(self):
        with self.assertRaisesRegex(OSError, "private cache"), transaction(self.root) as work:
            seed = Future()
            seed.set_result(self.prepare(work, b"two"))
            pending = Future()
            pending.set_exception(OSError("private cache was busy"))
            units = Units.__new__(Units)
            units.seeds = {"Lib": seed}
            units.retirement = pending
            units.products = Mock()
            units.checked_clients = {}
            units.publish(None)
        units.products.unchanged.assert_called_once_with()
        self.assertEqual(tree(self.target), self.previous)
        self.assertFalse((self.root / "txn-active").exists())

    def test_failed_copy_discards_other_pending_seeds(self):
        with self.assertRaisesRegex(OSError, "copy failed"), transaction(self.root) as work:
            ok, error = Future(), Future()
            ok.set_result(self.prepare(work, b"two"))
            error.set_exception(OSError("copy failed"))
            Units.publish(SimpleNamespace(seeds={"Lib": ok, "Util": error}), None)
        self.assertEqual(tree(self.target), self.previous)

    def test_refuse_linked_object(self):
        with self.assertRaisesRegex(ValueError, "Invalid compiler output"), transaction(self.root) as work:
            (work / "1.o").symlink_to(self.target / "files" / "1.o")
            stage_seed(work, self.target, self.versions)
        self.assertEqual(tree(self.target), self.previous)
