"""Transfer a known list of outputs between two trusted builds over a pipe."""
from __future__ import annotations

import hashlib
import os
import select
import struct
import threading
import time
import zlib

from inputs import packed

MAGIC = b"rapid-objects\x02"
HEADER = struct.Struct(">III32s")
LENGTH = struct.Struct(">I")
LIMIT = 128 * 1024 * 1024


def fingerprint(value):
    return hashlib.sha256(packed(value)).digest()


def require(condition, reason):
    if not condition:
        raise ValueError(reason)


class Reader:
    """A blocked read must not prevent the local scheduler from aborting."""

    def __init__(self, fd, timeout=120):
        self.fd = fd
        self.timeout = timeout
        self.stop = threading.Event()
        self.size = 0

    def take(self, size, *, eof=False):
        data = bytearray()
        deadline = time.monotonic() + self.timeout
        while len(data) < size:
            require(not self.stop.is_set(), "Cancelled object stream")
            remaining = deadline - time.monotonic()
            require(remaining > 0, "No progress reading objects")
            if not select.select([self.fd], [], [], min(.25, remaining))[0]:
                continue
            chunk = os.read(self.fd, min(1024 * 1024, size - len(data)))
            if eof:
                require(not chunk, "Trailing object data")
                return
            require(chunk, "Incomplete object stream")
            data.extend(chunk)
            self.size += len(chunk)
            deadline = time.monotonic() + self.timeout
        return data

    def receive(self, contract, outputs, complete):
        require(self.take(len(MAGIC) + 32) == MAGIC + contract, "Different build inputs or toolchains")
        remaining = set(range(len(outputs)))
        while remaining:
            index, size, length, digest = HEADER.unpack(self.take(HEADER.size))
            require(index in remaining, "Unexpected or repeated object group")
            remaining.remove(index)
            require(0 < size <= LIMIT and 0 < length <= LIMIT, "Invalid object group size")
            compressed = self.take(length)
            try:
                decoder = zlib.decompressobj()
                data = decoder.decompress(compressed, size + 1)
            except zlib.error as exc:
                raise ValueError("Invalid compressed objects") from exc
            require(len(data) == size and decoder.eof and not decoder.unused_data
                    and not decoder.unconsumed_tail, "Incomplete or oversized objects")
            require(checksum(contract, index, data) == digest, "Damaged object group")
            # Only the local compiler graph can choose destinations or unlock work.
            unpack(data, outputs[index]())
            complete(index)
        seal = self.take(32)
        self.take(1, eof=True)
        return bytes(seal)


def checksum(contract, index, data):
    result = hashlib.sha256(contract)
    result.update(LENGTH.pack(index))
    result.update(data)
    return result.digest()


def packet(contract, index, paths):
    data = bytearray()
    for path in paths:
        require(not path.is_symlink() and path.is_file(), "Missing compiler output")
        size = path.stat().st_size
        require(0 < size <= LIMIT - len(data) - LENGTH.size, "Object group exceeds transfer limit")
        data.extend(LENGTH.pack(size))
        with path.open("rb") as source:
            payload = source.read(size + 1)
        require(len(payload) == size, "Compiler output changed during transfer")
        data.extend(payload)
    require(data, "Empty object group")
    encoded = zlib.compress(data, 1)
    require(len(encoded) <= LIMIT, "Compressed object group exceeds transfer limit")
    return HEADER.pack(index, len(data), len(encoded), checksum(contract, index, data)) + encoded


def unpack(data, paths):
    view = memoryview(data)
    blocks = []
    for path in paths:
        require(len(view) >= LENGTH.size, "Missing object length")
        size, = LENGTH.unpack_from(view)
        view = view[LENGTH.size:]
        require(0 < size <= len(view), "Missing object bytes")
        blocks.append((path, view[:size]))
        view = view[size:]
    require(not view and blocks, "Object count differs from the local plan")
    for path, block in blocks:
        with path.open("xb") as output:
            output.write(block)
