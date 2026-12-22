"""The package shortcut must agree with the full content verifier after each edit."""
import mmap
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "rapid"))

from native_cache import mirror_stamp
from native_packages import Manifests


class PackageTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = Path(sandbox.name).resolve()
        self.state = self.root / "state"
        self.state.mkdir()
        self.mirror = self.root / "mirror"
        repo = self.mirror / "checkouts/Package"
        repo.mkdir(parents=True)
        (repo / ".gitignore").write_text("generated.h\n")
        self.file = repo / "generated.h"
        self.file.write_bytes(b"original")
        self.image = self.mirror / "artifacts/library/Library.xcframework/arm64/Library"
        self.image.parent.mkdir(parents=True)
        self.image.write_bytes(b"a" * (2**20 + 16))
        self.link = repo / "alias.h"
        self.link.symlink_to(self.file.name)

    def verify(self):
        actual, _ = mirror_stamp(self.mirror, self.state)
        expected = subprocess.check_output([ROOT / ".build/recent", "--mirror", self.mirror], text=True).strip()
        self.assertEqual(actual, expected)
        return actual

    def test_checked_pin_reuses_only_the_verified_package_tree(self):
        repo = self.file.parent
        manifest = repo / "Package.swift"
        manifest.write_text("// package input\n")
        src = repo / "Value.swift"
        src.write_text("let value = 13\n")
        env = dict(os.environ, HOME=str(self.root), GIT_CONFIG_NOSYSTEM="1",
                   GIT_CONFIG_GLOBAL=os.devnull, GIT_TERMINAL_PROMPT="0")

        def version(*args):
            return subprocess.check_output(["git", "-c", "user.name=Fixture", "-c", "user.email=local@invalid",
                                            "-c", "core.hooksPath=/dev/null", *args],
                                           cwd=repo, env=env, text=True).strip()

        version("init", "-q")
        version("add", ".")
        version("commit", "-qm", "Record fixture")
        revision = version("rev-parse", "HEAD")
        tool = SimpleNamespace(info={"build": "fixture", "tools": {}}, bin=self.root,
                               manifest=lambda *_: {"packageKind": {"root": [str(repo)]}, "dependencies": []})
        reader = Manifests(tool, self.state, self.mirror)
        package = ("package", (repo, revision))

        def evaluate():
            tool.mirror = self.verify()
            return reader.evaluate(package)[2]

        self.assertTrue(evaluate())
        with patch("native_packages.git", side_effect=AssertionError("repeated checkout inspection")):
            self.assertFalse(evaluate())
        self.image.write_bytes(b"replacement")
        self.assertTrue(evaluate())
        self.file.write_bytes(b"edited header")
        self.assertTrue(evaluate())
        self.assertFalse(evaluate())
        src.write_text("let value = 9999\n")
        with self.assertRaisesRegex(ValueError, "pinned revision"):
            evaluate()
        tool.mirror = None
        with self.assertRaisesRegex(ValueError, "pinned revision"):
            reader.evaluate(package)

    def test_parallel_walk_checks_every_subtree_in_order(self):
        # Span several directory buffers, with more children than one batch.
        paths = []
        for i in range(260):
            directory = self.file.parent / f"subtree-{i:03}" / "sources"
            directory.mkdir(parents=True)
            leaf = directory / "value"
            leaf.write_bytes(i.to_bytes(2, "big"))
            paths.append(leaf)
        initial = mirror_stamp(self.mirror, self.state)
        for _ in range(3):
            self.assertEqual(mirror_stamp(self.mirror, self.state), initial)
        previous = initial
        for i in (0, 63, 64, 128, 259):
            item = paths[i]
            stamp = item.stat()
            item.write_bytes(b"!!")
            os.utime(item, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            current = mirror_stamp(self.mirror, self.state)
            self.assertNotEqual(current[0], previous[0])
            if previous[1] is not None and current[1] is not None:
                self.assertNotEqual(current[1], previous[1])
            self.assertEqual(current[0], self.verify())
            previous = current
        nested = paths[-1].parent / "escape"
        nested.symlink_to(self.state)
        with self.assertRaises(ValueError):
            mirror_stamp(self.mirror, self.state)

    def test_nested_packages_stay_stable_and_track_deep_changes(self):
        branches = []
        for i in range(36):
            folder = self.file.parent / str(i) / ("nested/" * (1 + i % 12))
            folder.mkdir(parents=True)
            leaf = folder / "header.h"
            leaf.write_bytes(b"left")
            branches.append(leaf)

        initial = mirror_stamp(self.mirror, self.state)
        for _ in range(4):
            self.assertEqual(mirror_stamp(self.mirror, self.state), initial)
        leaf = branches[-1]
        stamp = leaf.stat()
        leaf.write_bytes(b"next")
        os.utime(leaf, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        after = mirror_stamp(self.mirror, self.state)
        self.assertNotEqual(initial[0], after[0])
        self.assertEqual(after[0], self.verify())
        if initial[1] is not None:
            self.assertIsNotNone(after[1])
            self.assertNotEqual(initial[1], after[1])
        leaf.unlink()
        leaf.symlink_to(self.state)
        with self.assertRaises(ValueError):
            mirror_stamp(self.mirror, self.state)

    def test_ignored_file_and_binary_in_place(self):
        original = self.verify()
        self.assertEqual(self.verify(), original)
        for item in self.file, self.image:
            st = item.stat()
            with item.open("r+b") as stream:
                stream.seek(-1, os.SEEK_END)
                stream.write(b"!")
                stream.flush()
                os.utime(item, ns=(st.st_atime_ns, st.st_mtime_ns))
                current = self.verify()
            self.assertNotEqual(original, current)
            original = current

    def test_writable_mapping_and_atomic_replacement(self):
        before = self.verify()
        with self.image.open("r+b") as stream, mmap.mmap(stream.fileno(), 0, access=mmap.ACCESS_WRITE) as data:
            data[2**20] = 19
            changed = self.verify()
            self.assertNotEqual(changed, before)
            data[2**20] = 71
            self.assertNotEqual(changed, self.verify())
        before = self.verify()
        other = self.file.with_name("new")
        other.write_bytes(b"modified")
        st = self.file.stat()
        os.utime(other, ns=(st.st_atime_ns, st.st_mtime_ns))
        os.replace(other, self.file)
        self.assertNotEqual(self.verify(), before)

    def test_membership_mode_and_link_target(self):
        before = self.verify()
        self.image.chmod(self.image.stat().st_mode ^ 0o100)
        changed = self.verify()
        self.assertNotEqual(before, changed)
        self.link.unlink()
        self.link.symlink_to(".gitignore")
        before = self.verify()
        self.assertNotEqual(before, changed)
        self.image.rename(self.image.parent / "other")
        self.assertNotEqual(before, self.verify())
        self.link.unlink()
        self.link.symlink_to(self.state)
        with self.assertRaisesRegex(ValueError, "Package inputs"):
            mirror_stamp(self.mirror, self.state)

    def test_corrupt_generation_record_forces_content_read(self):
        before = self.verify()
        (self.state / "mirror.json").write_bytes(b"{")
        self.assertEqual(self.verify(), before)
        self.file.write_bytes(b"modified")
        self.assertNotEqual(self.verify(), before)
