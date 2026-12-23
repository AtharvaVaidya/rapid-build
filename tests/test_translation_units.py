"""A native batch must behave like independent compiler invocations."""
from pathlib import Path
import os
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from batches import translation_units
from native_compile import Compiler


class NativeBatchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.calls = []
        self.compiler = Compiler.__new__(Compiler)
        self.compiler.tool = SimpleNamespace(run=self.run_compiler)
        self.compiler.objects = {"Library": {}}
        self.compiler.c_flags = lambda name, ext: ["/usr/bin/xcrun", "clang", "-O0", "-fno-modules"]
        env = patch.dict(os.environ)
        env.start()
        self.addCleanup(env.stop)
        for key in ("CPATH", "C_INCLUDE_PATH", "CPLUS_INCLUDE_PATH", "OBJC_INCLUDE_PATH", "OBJCPLUS_INCLUDE_PATH"):
            os.environ.pop(key, None)

    def run_compiler(self, name, command, log, cwd=None):
        self.calls.append((name, command, cwd))
        subprocess.run(command, cwd=cwd, capture_output=True, check=True)

    def build(self, paths, name, width):
        directory = self.root / name
        directory.mkdir()
        outputs = {str(p): directory / f"{i}.o" for i, p in enumerate(paths)}
        self.compiler.objects["Library"] = outputs
        for group in translation_units(outputs, width):
            self.compiler.c_compile("Library", group)
        self.assertEqual(set(directory.iterdir()), set(outputs.values()))
        return [p.read_bytes() for p in outputs.values()]

    def sources(self):
        folder = self.root / "Sources with spaces"
        folder.mkdir()
        (folder / "local.h").write_text("#define VALUE 7\n")
        one, two = folder / "a.c", folder / "b.c"
        one.write_text('#include "local.h"\n#define FIRST\nstatic int local = VALUE;\n'
                       'const char *a = __FILE__;\nint f(void) {return local + __COUNTER__;}\n')
        two.write_text('#ifdef FIRST\n#error unexpected define\n#endif\nstatic int local = 3;\n'
                       'const char *b = __BASE_FILE__;\nint g(void) {return local + __COUNTER__;}\n')
        return one, two

    def test_group_boundaries_and_collisions(self):
        items = ["/s/x.c", "/s/y.c", "/s/z.c", "/s/Z.c", "/s/Z.m", "/t/a.m",
                 "/t/b.mm", "/t/c.mm", "/t/d.cpp", "/t/e.cc", "/t/f.S", "/t/g.S"]
        groups = list(translation_units(items, 2))
        self.assertEqual([len(g) for g in groups], [2, 1, 1, 1, 1, 2, 1, 1, 1, 1])
        self.assertEqual([f for group in groups for f in group], items)
        self.assertEqual(len(list(translation_units(["/a/é.c", "/a/e\u0301.c"], 12))), 2)
        self.assertEqual(list(translation_units([], 2)), [])

    def test_identical_objects_and_paths(self):
        files = self.sources()
        reference = self.build(files, "individual", 1)
        self.assertEqual(reference, self.build(files, "grouped", 12))
        self.assertEqual(len(self.calls), 3)
        self.assertIn("-fintegrated-cc1", self.calls[-1][1])
        for file, data in zip(files, reference):
            self.assertIn(os.fsencode(file), data)

    def test_inherited_search_paths_preserve_the_working_directory(self):
        files = self.sources()
        for i, value in enumerate((".", "inc", "", ":/a", "/a:", "/a::/b", "/b:local/include")):
            with self.subTest(value=value):
                self.calls.clear()
                os.environ["CPATH"] = value
                self.build(files, f"relative-{i}", 12)
                self.assertEqual([cwd for _, _, cwd in self.calls], [None, None])

    def test_absolute_include_paths_keep_grouped_builds(self):
        files = self.sources()
        directory = self.root / "includes with spaces"
        directory.mkdir()
        (directory / "external.h").write_text("#define SECOND 19\n")
        files[1].write_text('#include <external.h>\nint g(void) { return SECOND; }\n')
        os.environ["CPATH"] = os.pathsep.join(map(str, [self.root, directory]))
        reference = self.build(files, "absolute-one", 1)
        self.calls.clear()
        self.assertEqual(reference, self.build(files, "absolute-batch", 12))
        self.assertEqual(len(self.calls), 1)
        self.assertIn("-fintegrated-cc1", self.calls[0][1])
        os.environ["C_INCLUDE_PATH"] = "relative"
        self.calls.clear()
        self.assertEqual(reference, self.build(files, "mixed", 12))
        self.assertEqual([cwd for _, _, cwd in self.calls], [None, None])

    def test_diagnostics_and_partial_outputs(self):
        files = self.sources()
        files[1].write_text("#error bad input\n")
        with self.assertRaises(subprocess.CalledProcessError) as failure:
            self.build(files, "broken", 12)
        self.assertIn(b"bad input", failure.exception.stderr)
        self.assertIn(os.fsencode(files[1]), failure.exception.stderr)
        self.assertFalse(any((self.root / "broken").glob("*.o")))

    def test_missing_or_extra_objects_are_rejected_before_publishing(self):
        files = self.sources()
        for case in ("extra", "missing", "link"):
            def simulate(name, command, log, cwd):
                (cwd / "a.o").write_bytes(b"a")
                if case == "extra":
                    (cwd / "b.o").write_bytes(b"b")
                    (cwd / "other.o").touch()
                if case == "link":
                    (cwd / "b.o").symlink_to(files[1])

            self.compiler.tool = SimpleNamespace(run=simulate)
            with self.assertRaisesRegex(ValueError, "Unexpected compiler outputs"):
                self.build(files, case, 12)
            self.assertFalse(any((self.root / case).glob("*.o")))
