"""Refuse incomplete files, ambiguous edits and nonidentical linker inputs."""
from pathlib import Path
import os
import random
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from inputs import digest
from object_link import matches, selected
from object_prediction import MAX_OBJECT, MAX_SOURCE, suggest
from project import CONFIG


class PredictionTests(unittest.TestCase):
    def test_broken_and_unsupported_inputs(self):
        raw = b'func message() -> String { "Old" }'
        new = raw.replace(b"Old", b"New")
        prior = digest(raw)
        head = bytes.fromhex("cffaedfe 0c000001 00000000 01000000")
        generator = random.Random(47)
        for size in (0, 1, 8, 12, 16, 17, 32, 100, 2000):
            for sample in (head[:size], bytes(size), head + generator.randbytes(size)):
                self.assertIsNone(suggest(new, prior, sample))
        with patch("object_prediction.MachObject", side_effect=AssertionError):
            self.assertIsNone(suggest(b"a" * (MAX_SOURCE + 1), prior, b""))
        self.assertIsNone(suggest(new, prior, bytes(MAX_OBJECT + 1)))

    def test_only_one_reconstructed_change(self):
        with patch("object_prediction.MachObject") as reader:
            obj = reader.return_value
            obj.hints.return_value = [b"Old"], [b"value1", b"value2"]
            obj.literal.return_value = b"string"
            obj.redirect.return_value = b"member"
            lookup = digest(b'"Old" .value1')
            self.assertEqual(suggest(b'"New" .value1', lookup, b""), b"string")
            obj.literal.assert_called_once_with(b"Old", b"New")
            self.assertEqual(suggest(b'"Old" .value2', lookup, b""), b"member")
            obj.redirect.assert_called_once_with(b"value1", b"value2")
            for text in (b'"Old" .value1', b'"New" .value2', b'"" .value1',
                         b'"\xff" .value1', b'"New" .value1 ', b' .value2'):
                self.assertIsNone(suggest(text, lookup, b""))

    def test_unique_integer_matches_a_real_compiler_object(self):
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / "Swatch.swift"
            output = source.with_suffix(".o")

            def build(literal):
                source.write_text(f"public func shade() -> UInt32 {{ 0x{literal} }}\n")
                subprocess.run(["xcrun", "swiftc", "-parse-as-library", "-emit-object", "-Xfrontend",
                                "-disable-incremental-llvm-codegen", "-module-name", "Swatch", source,
                                "-o", output], check=True)
                return source.read_bytes(), output.read_bytes()

            old, data = build("AE15429F")
            current, actual = build("AE18529F")
            proposed = suggest(current, digest(old), data)
            self.assertNotEqual(actual, data)
            self.assertEqual(proposed, actual)
            self.assertIsNone(suggest(current + b" ", digest(old), data))
            self.assertIsNone(suggest(old, digest(old), data))

    def test_compare_entire_ordered_sequence(self):
        with tempfile.TemporaryDirectory() as name:
            root = Path(name)
            a, b, c, d = [root / letter for letter in "abcd"]
            a.write_bytes(b"first")
            b.write_bytes(b"x" * (1 << 20) + b"b")
            c.write_bytes(a.read_bytes())
            d.write_bytes(b.read_bytes())
            self.assertTrue(matches((a, b), (c, d)))
            self.assertFalse(matches((a, b), (d, c)))
            self.assertFalse(matches((a, b), (c,)))
            stamp = d.stat().st_mtime_ns
            with d.open("r+b") as output:
                output.seek(-1, 2)
                output.write(b"c")
            os.utime(d, ns=(stamp, stamp))
            self.assertFalse(matches((a, b), (c, d)))
            d.unlink()
            self.assertFalse(matches((a, b), (c, d)))
            d.symlink_to(b)
            self.assertFalse(matches((a, b), (c, d)))
            d.unlink()
            os.link(b, d)
            self.assertFalse(matches((a, b), (c, d)))

    def test_module_must_be_incremental(self):
        for value in (True, "Lib", [123], ["Unknown"]):
            with patch.dict(CONFIG, predictObjects=value, incremental=["Lib"]), self.assertRaises(ValueError):
                selected()
        with patch.dict(CONFIG, predictObjects=["Lib"], incremental=["Lib", "Other"]):
            self.assertEqual(selected(), {"Lib"})
