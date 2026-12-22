"""Only a checked, explicitly typed stored value can leave a primary's reuse key."""
import json
from pathlib import Path
import subprocess
import sys
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from constants import checker, project


def inspect(data):
    response = subprocess.run([checker()], input=data, capture_output=True, check=True)
    return project(data, json.loads(response.stdout))


class ConstantsTests(unittest.TestCase):
    def test_compiler_receives_real_values_and_only_the_values_may_change(self):
        raw = b"""import CoreGraphics
// \xc2\xb0
public extension CGFloat {
    nonisolated static let gap: CGFloat = 12
    nonisolated static let margin: CGFloat = 40
}
public enum Sizes { public static let count: Double = 1 }
"""
        model, signature = inspect(raw)
        self.assertIn(b"CGFloat { 12 }", model)
        self.assertIn(b"Double { 1 }", model)
        updated, same = inspect(raw.replace(b"12", b"15").replace(b"40", b"64"))
        self.assertEqual(signature, same)
        self.assertNotEqual(model, updated)
        self.assertIn(b"CGFloat { 64 }", updated)
        self.assertIn(b"CGFloat { 15 }", updated)
        for old, new in ((b"gap", b"row"), (b"12", b"120"), (b"Double", b"CGFloat"),
                         (b"//", b"//  "), (b"Sizes", b"Scale")):
            self.assertNotEqual(signature, inspect(raw.replace(old, new))[1])

    def test_unsupported_syntax_falls_back_to_the_compiler(self):
        for field in (
            "static let gap = 12", "static var gap: Double = 12", "let gap: Double = 12",
            "static let gap: Double = 4 + 8", "static let gap: Double = 1.5",
            "static let gap: Double = 1_000", "static let gap: Double = 0xf",
            "static let gap: Double = ", "static let gap: Double = .random(in: 1...3)",
            "static let gap: Double = 12, top: Double = 13", "static let gap: Int = 12",
            "@MainActor static let gap: Double = 12", "static let _rapidValue_0: Double = 12",
            "#if DEBUG\nstatic let gap: Double = 12\n#endif",
        ):
            with self.subTest(field=field):
                self.assertIsNone(inspect(f"enum A {{\n{field}\n}}\n".encode()))
        self.assertIsNone(inspect(b"enum A<T> { static let gap: Double = 12 }"))
        self.assertIsNone(inspect(b"\xff"))

    def test_invalid_ranges_are_errors(self):
        good = {"start": 1, "end": 3, "type": "Double"}
        for edits in [{"start": True}, {"end": 4}, {"start": -1}, {"end": 1}, {"type": "Text"}]:
            with self.assertRaises(ValueError):
                project(b"x42", [dict(good, **edits)])
        with self.assertRaises(ValueError):
            project(b"x42", [good, good])
