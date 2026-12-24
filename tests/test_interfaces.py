"""Check the scheduled interface inputs and the order of compiler outputs."""
from pathlib import Path
from types import SimpleNamespace
import sys
import unittest
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from interfaces import emit, merge, widths
from project import CONFIG


class InterfaceTests(unittest.TestCase):
    def setUp(self):
        self.sources = ["C.swift", "A.swift", "B.swift", "D.swift", "E.swift"]
        self.compiler = SimpleNamespace(
            tool=SimpleNamespace(release=False, destination="simulator", run=Mock()),
            build=SimpleNamespace(args=SimpleNamespace(pair=None, jobs=1), tasks={"Views": []},
                                  units=SimpleNamespace(hits=set(), finish_interface=Mock())),
            commands={"Views": ["compiler", "-frontend", "-c", "{sources}", "-sdk", "root"]},
            names={"Views": {"A.swift": "/path/A.swift"}}, constants={}, headers=set(),
            root=Path("out"), imports=Path("imports"), objects={"Views": dict.fromkeys(self.sources)})

    def test_width_is_independent_of_worker_count(self):
        c = self.compiler
        for config in [None, [], {"Views": True}, {"Views": 1}, {"Views": 33}, {"Other": 2}]:
            with self.subTest(config=config), patch.dict(CONFIG, interfaceParts=config):
                with self.assertRaises(ValueError):
                    widths(c, {"Views"})
        with patch.dict(CONFIG, interfaceParts={"Views": 8}):
            self.assertEqual(widths(c, {"Views"}), {"Views": len(self.sources)})
            c.headers.add("Views")
            with self.assertRaises(ValueError):
                widths(c, {"Views"})
            c.tool.destination = "device"
            self.assertFalse(widths(c, set()))

    def test_each_primary_once_and_original_merge_order(self):
        c = self.compiler
        paths = [Path(f"out/Views/{i}.part.swiftmodule") for i in range(len(self.sources))]
        for group in [2, 0, 1]:
            emit(c, "Views", group, 3)
            _, args, _ = c.tool.run.call_args.args
            inputs = [s for s in args if s in self.sources or s == "/path/A.swift"]
            self.assertEqual(inputs, ["C.swift", "/path/A.swift", *self.sources[2:]])
            self.assertEqual([args[i + 1] for i, v in enumerate(args) if v == "-primary-file"], inputs[group::3])
            self.assertEqual([args[i + 1] for i, v in enumerate(args) if v == "-o"], paths[group::3])
            self.assertIn("-experimental-skip-non-inlinable-function-bodies-without-types", args)
        merge(c, "Views")
        _, args, _ = c.tool.run.call_args.args
        self.assertEqual(args[2:3 + len(paths)], ["-merge-modules", *paths])
        self.assertEqual(args[-1], Path("imports/Views.swiftmodule"))
        c.build.units.finish_interface.assert_called_once_with("Views", c)
        self.assertIn("{sources}", c.commands["Views"])

    def test_restored_interface_needs_no_rebuild(self):
        c = self.compiler
        c.constants["Views"] = SimpleNamespace(restored=True)
        emit(c, "Views", 0, 2)
        merge(c, "Views")
        c.tool.run.assert_not_called()
        c.build.units.finish_interface.assert_called_once_with("Views", c)
