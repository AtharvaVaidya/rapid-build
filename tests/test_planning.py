"""Interfaces, fingerprints, invalidations and ordering in the build driver."""
from pathlib import Path
import json
from unittest.mock import patch
import sys
import tempfile
import types
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from batches import partition
from native_cache import Products
from native_units import Units
from native_packages import Manifests
from schedule import Job, schedule


def object_with(**values):
    return types.SimpleNamespace(**values)


class PlanningTests(unittest.TestCase):
    def test_membership_and_order_with_expensive_source(self):
        with tempfile.TemporaryDirectory() as tmp:
            inputs = []
            for index in range(27):
                path = Path(tmp) / f"u{index}.swift"
                path.write_bytes(bytes(index + 1))
                inputs.append(str(path))
            jobs = partition(inputs, 6, {inputs[8]: 100})
            self.assertEqual(len(jobs), 6)
            self.assertIn([inputs[8]], jobs)
            self.assertEqual(sorted(x for job in jobs for x in job), sorted(inputs))
            for job in jobs:
                self.assertEqual(job, sorted(job, key=inputs.index))

    def test_order_prefers_chain_including_expensive_work(self):
        results = []
        tasks = {
            "first": Job((), lambda: results.append(1)),
            "second": Job(("first",), lambda: results.append(2), 20),
            "other": Job((), lambda: results.append(3)),
            "last": Job(("second", "other"), lambda: results.append(4)),
        }
        schedule(tasks, 1)
        self.assertEqual(results, [1, 2, 3, 4])

    def test_invalid_or_incomplete_graph_never_runs(self):
        calls = []
        for tasks in ({"a": Job(("unknown",), lambda: calls.append(1))},
                      {"a": Job(("a",), lambda: calls.append(1))}):
            with self.assertRaises(ValueError):
                schedule(tasks, 2)
        self.assertEqual(calls, [])

    def test_action_error_prevents_dependent_work(self):
        def fail():
            raise ValueError("failed compile")
        calls = []
        with self.assertRaisesRegex(ValueError, "failed compile"):
            schedule({"a": Job((), fail), "b": Job(("a",), lambda: calls.append("link"))}, 2)
        self.assertEqual(calls, [])

    def test_import_key_binds_transitive_order_and_compiler_output(self):
        cache = Units.__new__(Units)
        cache.direct = {"Client": "original"}
        cache.keys = {"Base": "first", "Wrapper": "wrapper"}
        cache.exports = {"Wrapper": "wrapper"}
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            module = root / "Base.swiftmodule"
            module.write_bytes(b"interface")
            header = root / "Base-Swift.h"
            header.write_bytes(b"first")
            compiler = object_with(imports=root, modules={"Base"}, headers={"Base"},
                                   maps={"Base": root / "module.modulemap"},
                                   closure={"Client": ["Wrapper", "Base"]})
            def key():
                cache.finish_interface("Base", compiler)
                return cache.import_key("Client", compiler)
            original = key()
            cache.keys["Base"] = "source-only"
            self.assertEqual(key(), original)
            module.write_bytes(b"edited")
            self.assertNotEqual(key(), original)
            module.write_bytes(b"interface")
            header.write_bytes(b"second")
            self.assertNotEqual(key(), original)
            header.write_bytes(b"first")
            compiler.closure["Client"].reverse()
            self.assertNotEqual(key(), original)
            compiler.closure["Client"].reverse()
            cache.direct["Client"] = "changed"
            self.assertNotEqual(key(), original)

    def test_package_discovery_keeps_one_root_and_first_seen_bytes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            base = root / "Shared"
            child = base / "Sub"
            child.mkdir(parents=True)
            source = child / "Source.swift"
            source.write_text("before")
            (base / "Package.swift").write_text("parent")
            config = {"inputs": []}
            products = object_with(files={}, compiler={}, key=None, config=None)
            with patch("native_cache.ROOT", root), patch("native_cache.CONFIG", config):
                for path in (root, base / ".build/Other", root.parent):
                    with self.assertRaises(ValueError):
                        Products.include_local(products, path)
                Products.include_local(products, child)
                before = products.files.copy()
                source.write_text("after")
                Products.include_local(products, base)
                Products.include_local(products, child)
                self.assertEqual(config["inputs"], ["Shared"])
                self.assertIn("Shared/Package.swift", products.files)
                self.assertEqual(products.files["Shared/Sub/Source.swift"], before["Shared/Sub/Source.swift"])
                products.key = "fixed"
                with self.assertRaisesRegex(ValueError, "fixed input set"):
                    Products.include_local(products, root / "Another")

    def test_conflicting_local_and_locked_packages_stop_before_evaluation(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            lock = root / "project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
            lock.parent.mkdir(parents=True)
            lock.write_text(json.dumps({"pins": [{"identity": "local", "state": {"revision": "test"}}]}))
            (root / "checkouts/local").mkdir(parents=True)
            project = object_with(dir=root, packages={"local": root / "Local"}, remote={})
            manifests = Manifests(None, root, root)
            with patch.object(manifests, "evaluate") as evaluate:
                with self.assertRaisesRegex(ValueError, "Conflicting local"):
                    manifests.read(project)
                evaluate.assert_not_called()
