"""End-to-end framing checks and scheduling tests without a simulator."""
from concurrent.futures import Future, ThreadPoolExecutor
from contextlib import contextmanager
import io
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
import zlib

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from pairing import argument, consume, produce, select, tool_identity
from pair_stream import HEADER, LENGTH, LIMIT, MAGIC, Reader, checksum, fingerprint, packet, unpack
from schedule import Job, schedule
from store import exclusive


@contextmanager
def feed(data):
    with tempfile.TemporaryFile() as f:
        f.write(data)
        f.seek(0)
        yield Reader(f.fileno())


class TransferTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.dir = Path(temp.name)
        self.before = [self.dir / f"in{i}" for i in range(2)]
        self.after = [self.dir / f"out{i}" for i in range(2)]
        for i, source in enumerate(self.before):
            source.write_bytes(bytes([i + 1]) * 17)
        self.contract = fingerprint(["inputs"])
        self.head = MAGIC + self.contract
        self.end = fingerprint(["verified"])

    def test_out_of_order_groups_and_local_paths(self):
        stream = self.head + packet(self.contract, 1, self.before[1:]) + packet(self.contract, 0, self.before[:1]) + self.end
        order = []
        with feed(stream) as reader:
            seal = reader.receive(self.contract, [lambda: self.after[:1], lambda: self.after[1:]], order.append)
            self.assertEqual(reader.size, len(stream))
        self.assertEqual(seal, self.end)
        self.assertEqual(order, [1, 0])
        self.assertEqual([f.read_bytes() for f in self.after], [f.read_bytes() for f in self.before])

    def test_duplicate_or_invalid_group_never_unlocks_a_second_job(self):
        for index in [0, 2]:
            stream = self.head + packet(self.contract, 0, self.before) + packet(self.contract, index, self.before) + self.end
            order = []
            with feed(stream) as reader, self.assertRaisesRegex(ValueError, "repeated"):
                reader.receive(fingerprint(["inputs"]), [lambda: self.after] * 2, order.append)
            self.assertEqual(order, [0])
            for path in self.after:
                path.unlink()

    def test_groups_from_another_build_are_rejected_before_use(self):
        wrong = packet(fingerprint(["different inputs"]), 0, self.before)
        with feed(self.head + wrong + self.end) as reader, self.assertRaisesRegex(ValueError, "Damaged"):
            reader.receive(self.contract, [lambda: self.after], self.fail)
        self.assertFalse(any(path.exists() for path in self.after))

    def test_untrusted_length_fields_and_wrong_checksums(self):
        original = packet(self.contract, 0, self.before)
        index, size, length, code = HEADER.unpack_from(original)
        encoded = original[HEADER.size:]
        raw = zlib.decompress(encoded)
        trailing = encoded + zlib.compress(raw)
        cases = [
            HEADER.pack(0, LIMIT + 1, length, code),
            HEADER.pack(0, size, LIMIT + 1, code),
            HEADER.pack(0, 0, length, code),
            HEADER.pack(0, size, length, checksum(self.contract, 1, raw)) + encoded,
            HEADER.pack(0, size - 1, length, code) + encoded,
            HEADER.pack(index, size, len(trailing), code) + trailing,
            HEADER.pack(0, size, length, code) + bytes(length),
            original[:-1],
        ]
        for data in cases:
            with feed(self.head + data) as reader, self.assertRaises(ValueError):
                reader.receive(fingerprint(["inputs"]), [lambda: self.after], self.fail)
            self.assertFalse(any(p.exists() for p in self.after))

    def test_validate_all_sizes_before_first_write(self):
        for data in [b"", LENGTH.pack(1) + b"x" + LENGTH.pack(99), LENGTH.pack(1) + b"x" + LENGTH.pack(0)]:
            with self.assertRaises(ValueError):
                unpack(data, self.after)
            self.assertFalse(any(p.exists() for p in self.after))
        self.after[0].symlink_to(self.before[0])
        with self.assertRaises(FileExistsError):
            unpack(LENGTH.pack(1) + b"x", self.after[:1])
        self.assertEqual(self.before[0].read_bytes(), bytes([1]) * 17)

    def test_wrong_inputs_and_cancellation(self):
        with feed(self.head) as reader, self.assertRaisesRegex(ValueError, "Different"):
            reader.receive(fingerprint("wrong"), [], self.fail)
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        reader = Reader(r, timeout=.02)
        with self.assertRaisesRegex(ValueError, "No progress"):
            reader.take(1)
        reader.stop.set()
        with self.assertRaisesRegex(ValueError, "Cancelled"):
            reader.take(1)

    def test_abort_reader_when_local_compilation_fails(self):
        r, w = os.pipe()
        self.addCleanup(os.close, r)
        self.addCleanup(os.close, w)
        reader = Reader(r, timeout=5)
        key = ("object", "Kit", 0)
        def fail():
            raise ValueError("compiler stopped")
        jobs = {key: Job((), self.fail, outputs=lambda: self.after),
                ("object", "App", 0): Job((), fail)}
        with self.assertRaisesRegex(ValueError, "compiler stopped"):
            consume(None, jobs, 1, [key], self.contract, reader)
        self.assertTrue(reader.stop.is_set())

    def test_interleaved_sender_and_receiver(self):
        jobs, seen = {}, []
        required = ("local", "Kit")
        jobs[required] = Job((), lambda: seen.append(required))
        keys = [("object", "Kit", i) for i in range(2)]
        for index, key in enumerate(keys):
            jobs[key] = Job((required,), lambda k=key: seen.append(k), outputs=lambda i=index: [self.before[i]])
        stream = io.BytesIO()
        produce(jobs, 2, keys, set(jobs), fingerprint(["inputs"]), stream)
        self.assertEqual(seen[0], required)
        self.assertEqual(set(seen), set(jobs))
        tasks = {keys[i]: Job((), self.fail, outputs=lambda i=i: [self.after[i]]) for i in range(2)}
        build = SimpleNamespace(sources={}, tasks={})
        with feed(stream.getvalue() + fingerprint({})) as reader:
            result = consume(SimpleNamespace(build=build), tasks, 1, keys, fingerprint(["inputs"]), reader)
        self.assertEqual(result["groups"], 2)
        self.assertEqual(self.before[0].read_bytes(), self.after[0].read_bytes())

    def test_content_identity_and_local_prefixes(self):
        path = self.before[0]
        meta = path.stat()
        info = [0, 1, meta.st_mode, meta.st_size, 2, 3]
        first = dict(tool_identity({str(path): info}))
        self.assertEqual(first, dict(tool_identity({str(path): [7, 9, *info[2:4], 10, 11]})))
        path.write_bytes(b"z" * meta.st_size)
        self.assertNotEqual(first, dict(tool_identity({str(path): info})))
        self.assertEqual(argument("-I/tmp/job/files", "/tmp/job"), ["-I", "files"])
        self.assertEqual(argument("-I/tmp/job2/files", "/tmp/job"), "-I/tmp/job2/files")

    def test_lock_does_not_wait_on_a_paired_build(self):
        lock = self.dir / "lock"
        with exclusive(lock), self.assertRaisesRegex(ValueError, "in use"):
            with exclusive(lock, wait=False):
                self.fail()


class PairPlanTests(unittest.TestCase):
    def test_incoming_groups_do_not_take_up_local_slots(self):
        remote = ("interface", "Kit")
        local = ("object", "Other", 0)
        child = ("object", "App", 0)
        pending = Future()
        complete = []
        def release():
            complete.append(local)
            pending.set_result(None)
        jobs = {remote: Job((), self.fail, weight=1000), local: Job((), release),
                child: Job((remote,), lambda: complete.append(child))}
        with ThreadPoolExecutor(1) as pool:
            result = pool.submit(schedule, jobs, 1, {remote: pending})
            try:
                result.result(timeout=3)
            finally:
                if not pending.done():
                    pending.cancel()
        self.assertEqual(complete, [local, child])

    def test_plan_is_order_independent_and_keeps_the_entry_local(self):
        base = ("interface", "Core")
        lib = ("interface", "Kit")
        jobs = {base: Job((), self.fail, outputs=list), lib: Job((base,), self.fail, outputs=list)}
        for i in range(6):
            jobs["object", "Kit", i] = Job((base,), self.fail, 4 * i + 1, list)
        for i in range(2):
            jobs["object", "Entry", i] = Job((lib,), self.fail, 55, list)
        closure = {"Core": [], "Kit": ["Core"], "Entry": ["Core", "Kit"]}
        work = select(jobs, {"Core", "Kit"}, closure)
        self.assertEqual(work, select(dict(reversed(list(jobs.items()))), {"Kit", "Core"}, closure))
        selected, needed = work
        self.assertIn(base, selected)
        self.assertNotIn(lib, selected)
        self.assertTrue(any(k[0] == "object" for k in selected))
        self.assertTrue(all(k[1] != "Entry" for k in needed))

    def test_small_project_and_no_candidates(self):
        key = ("interface", "Core")
        jobs = {key: Job((), self.fail, outputs=list)}
        self.assertEqual(select(jobs, {"Core"}, {"Core": []}), ([key], {key}))
        with self.assertRaisesRegex(ValueError, "independent"):
            select(jobs, set(), {})
