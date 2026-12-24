"""Local integrity and concurrency regression tests. These never touch a simulator."""
import concurrent.futures
import hashlib
import json
import os
from pathlib import Path
import stat
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "rapid"))

from inputs import atomic_json
from publish import exchange, publish
from workspace import transaction, identity
from store import BLOCK, contents, tree


class StoreTests(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name).resolve()
        self.bundle = self.root / "Example.app"
        self.bundle.mkdir()
        self.program = self.bundle / "Example"
        self.program.write_bytes(b"a" * BLOCK + b"b" * BLOCK + b"tail")
        self.program.chmod(0o755)
        (self.bundle / "Info.plist").write_bytes(b"metadata")
        self.data = self.root / "state"
        (self.data / "Rapid.noindex").mkdir(parents=True)

    def test_blocks_are_ordered_and_complete(self):
        record = contents(self.bundle)
        mode, value = record["Example"]
        self.assertEqual(mode, 0o755)
        self.assertEqual(value["size"], 2 * BLOCK + 4)
        chunks = [b"a" * BLOCK, b"b" * BLOCK, b"tail"]
        self.assertEqual(value["blocks"], [hashlib.sha256(b).hexdigest() for b in chunks])
        stamp = self.program.stat()
        for offset in (0, BLOCK - 1, BLOCK, BLOCK * 2, stamp.st_size - 1):
            data = bytearray(b"".join(chunks))
            data[offset] ^= 1
            self.program.write_bytes(data)
            os.utime(self.program, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            self.assertNotEqual(contents(self.bundle), record)
        self.program.write_bytes(b"".join(chunks[:2]))
        self.assertNotEqual(contents(self.bundle), record)
        self.program.write_bytes(chunks[1] + chunks[0] + chunks[2])
        self.assertNotEqual(contents(self.bundle), record)

    def test_small_file_contract_and_mode(self):
        for length in (0, 1, BLOCK // 2 - 1, BLOCK // 2, BLOCK):
            self.program.write_bytes(b"x" * length)
            self.assertEqual(contents(self.bundle), tree(self.bundle))
        previous = contents(self.bundle)
        self.program.chmod(0o644)
        self.assertNotEqual(previous, contents(self.bundle))

    def test_reject_nested_links(self):
        link = self.bundle / "nested"
        link.symlink_to(self.root)
        with self.assertRaises(ValueError):
            contents(self.bundle)
        link.unlink()
        link.symlink_to(self.program)
        with self.assertRaises(ValueError):
            contents(self.bundle)

    def test_publish_independent_copy_and_refuse_modified_destination(self):
        dest = publish(self.data, self.bundle, "debug", "first")
        self.assertEqual(contents(dest), contents(self.bundle))
        original = self.program.read_bytes()
        self.program.write_bytes(b"second")
        self.assertEqual((dest / "Example").read_bytes(), original)
        self.assertEqual(dest, publish(self.data, self.bundle, "debug", "second"))
        (dest / "Example").write_bytes(b"edited outside")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            publish(self.data, self.bundle, "debug", "third")
        self.assertEqual((dest / "Example").read_bytes(), b"edited outside")

    def test_prepared_receipt_must_match_staged_bytes_and_mode(self):
        expected = contents(self.bundle)
        marker = self.data / "Rapid.noindex/debug-Example.app.json"
        self.program.chmod(0o644)
        with self.assertRaisesRegex(ValueError, "Prepared app changed"):
            publish(self.data, self.bundle, "debug", "first", expected=expected)
        self.assertFalse(marker.exists())
        self.program.chmod(0o755)
        dest = publish(self.data, self.bundle, "debug", "first", expected=expected)
        first = marker.read_bytes()
        with self.program.open("r+b") as binary:
            binary.seek(BLOCK + 1)
            binary.write(b"!")
        with self.assertRaisesRegex(ValueError, "Prepared app changed"):
            publish(self.data, self.bundle, "debug", "next", expected=expected)
        self.assertEqual(first, marker.read_bytes())
        self.assertEqual(contents(dest), expected)
        self.assertFalse(list(dest.parent.glob(".publish-*")))

    def test_refuse_preexisting_directory_and_symlink(self):
        dest = self.data / "Build/Products/debug/Example.app"
        dest.mkdir(parents=True)
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            publish(self.data, self.bundle, "debug", "first")
        dest.rmdir()
        dest.symlink_to(self.bundle)
        with self.assertRaisesRegex(ValueError, "symlink"):
            publish(self.data, self.bundle, "debug", "first")

    def test_concurrent_atomic_receipts(self):
        path = self.root / "receipt.json"
        sentinel = self.root / "untouched"
        sentinel.write_bytes(b"original")
        path.symlink_to(sentinel)
        documents = [{"n": i, "payload": "z" * 8192} for i in range(48)]
        with concurrent.futures.ThreadPoolExecutor(6) as pool:
            list(pool.map(lambda value: atomic_json(path, value), documents))
        self.assertEqual(sentinel.read_bytes(), b"original")
        self.assertFalse(path.is_symlink())
        self.assertIn(json.loads(path.read_bytes()), documents)
        self.assertEqual(stat.S_IMODE(path.stat().st_mode), 0o600)
        self.assertFalse(list(self.root.glob(".receipt.json-*")))


    def test_interrupted_publish_accepts_old_or_new_image_only(self):
        dest = publish(self.data, self.bundle, "debug", "first")
        for after in (False, True):
            self.program.write_bytes(b"updated-" + bytes([after]))
            def interrupt(a, b):
                if after:
                    exchange(a, b)
                raise InterruptedError()
            with patch("publish.exchange", interrupt), self.assertRaises(InterruptedError):
                publish(self.data, self.bundle, "debug", "second")
            self.assertEqual(dest, publish(self.data, self.bundle, "debug", "second"))
            self.assertEqual(contents(dest), contents(self.bundle))
        (dest / "Example").write_bytes(b"external")
        with self.assertRaisesRegex(ValueError, "changed outside"):
            publish(self.data, self.bundle, "debug", "third")

    def test_disposal_only_deferred_on_success(self):
        state = self.data / "Rapid.noindex"
        pending = []
        with transaction(state, lambda f, *args: pending.append((f, args))) as work:
            (work / "intermediate").touch()
        self.assertTrue(work.is_dir())
        self.assertEqual(len(pending), 1)
        action, args = pending.pop()
        action(*args)
        self.assertFalse(work.exists())
        with self.assertRaises(InterruptedError):
            with transaction(state, lambda *args: pending.append(args)):
                raise InterruptedError()
        self.assertFalse(work.exists())
        self.assertFalse(pending)

    def test_cleanup_failure_blocks_first_publish_exchange_and_noop(self):
        failure = concurrent.futures.Future()
        failure.set_exception(OSError("disposal failed"))
        marker = self.data / "Rapid.noindex/debug-Example.app.json"
        with self.assertRaisesRegex(OSError, "disposal failed"):
            publish(self.data, self.bundle, "debug", "first", failure)
        self.assertFalse(marker.exists())
        self.assertFalse((self.data / "Build/Products/debug/Example.app").exists())
        dest = publish(self.data, self.bundle, "debug", "first")
        record, before = marker.read_bytes(), contents(dest)
        for key in ("first", "second"):
            if key == "second":
                self.program.write_bytes(b"replacement")
            with self.assertRaisesRegex(OSError, "disposal failed"):
                publish(self.data, self.bundle, "debug", key, failure)
            self.assertEqual(marker.read_bytes(), record)
            self.assertEqual(contents(dest), before)
            self.assertFalse(list(dest.parent.glob(".publish-*")))

    def test_interrupted_workspace_is_reclaimed_only_if_owned(self):
        state = self.data / "Rapid.noindex"
        active = state / "txn-active"
        active.mkdir()
        old = active / "partial.o"
        old.write_bytes(b"old")
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            with transaction(state):
                self.fail("entered unowned workspace")
        self.assertTrue(old.is_file())
        atomic_json(state / "workspace.json", identity(active))
        with self.assertRaises(InterruptedError):
            with transaction(state) as root:
                self.assertEqual(root, active)
                self.assertFalse(old.exists())
                raise InterruptedError()
        self.assertFalse(active.exists())
        with transaction(state) as root:
            self.assertEqual(root, active)

    def test_workspace_replacement_does_not_follow_links(self):
        state = self.data / "Rapid.noindex"
        active = state / "txn-active"
        active.symlink_to(self.bundle)
        atomic_json(state / "workspace.json", identity(active))
        with self.assertRaisesRegex(ValueError, "Unmanaged"):
            with transaction(state):
                self.fail("entered linked workspace")
        self.assertTrue(self.program.is_file())
