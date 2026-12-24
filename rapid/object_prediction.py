"""Suggest a linker input for one edited Swift file.

A suggestion is disposable. Only the compiler's final object bytes can
authorize its use. This reader supports a narrow relocatable object layout.
"""
from __future__ import annotations

from dataclasses import dataclass
import re
import struct

from inputs import digest

MAX_OBJECT = 8 << 20
MAX_SOURCE = 256 << 10


def require(condition):
    if not condition:
        raise ValueError("Unsupported object layout")


def align(n, power):
    require(0 <= power <= 14)
    return (n + (1 << power) - 1) & -(1 << power)


@dataclass(frozen=True)
class Section:
    position: int
    name: bytes
    address: int
    size: int
    offset: int
    alignment: int
    relocations: int
    count: int


@dataclass
class Symbol:
    name: bytes
    kind: int
    section: int
    flags: int
    value: int


class MachObject:
    """Read a little-endian arm64 MH_OBJECT with one segment and no indirect symbols."""

    def get(self, form, at):
        return struct.unpack_from("<" + form, self.data, at)

    def put(self, form, at, *values):
        struct.pack_into("<" + form, self.data, at, *values)

    def __init__(self, data):
        require(len(data) <= MAX_OBJECT)
        self.data = bytearray(data)
        require(self.get("4I", 0) == (0xFEEDFACF, 0x100000C, 0, 1))
        count, extent = self.get("2I", 16)
        commands = {}
        p = 32
        for _ in range(count):
            command, size = self.get("II", p)
            require(8 <= size <= len(data) - p and (command == 45 or command not in commands))
            commands[command] = (p, size)
            p += size
        require(p == 32 + extent and commands.keys() <= {2, 11, 25, 45, 50})
        self.segment, size = commands[25]
        self.symtab, sym_size = commands[2]
        self.dynamic, dyn_size = commands[11]
        require((sym_size, dyn_size) == (24, 80))
        self.start, nsyms, strings, length = self.get("4I", self.symtab + 8)
        self.first, nundef = self.get("2I", self.dynamic + 24)
        require(0 < nsyms <= 65536 and nsyms == self.first + nundef)
        require(strings == self.start + 16 * nsyms and strings + length == len(data))
        require(not any(self.get("12I", self.dynamic + 32)))
        self.sections = {}
        nsects, = self.get("I", self.segment + 64)
        require(0 < nsects < 256 and size == 72 + 80 * nsects)
        total = 0
        for index in range(1, nsects + 1):
            pos = self.segment + 72 + (index - 1) * 80
            label, = self.get("16s", pos)
            s = Section(pos, label.rstrip(b"\0"), *self.get("QQIIII", pos + 32))
            require(s.offset == 0 or (p <= s.offset and s.offset + s.size <= self.start))
            require(not s.count or p <= s.relocations <= self.start - 8 * s.count)
            total += s.count
            self.sections[index] = s
        require(total * 8 <= self.start)

        self.symbols = []
        seen = set()
        work = 0
        for i, kind, section, flags, value in struct.iter_unpack("<IBBHQ", data[self.start:strings]):
            require(i < length and i not in seen and section <= nsects)
            seen.add(i)
            begin = strings + i
            stop = data.index(0, begin, begin + 8192)
            work += stop - begin
            require(work <= length)
            self.symbols.append(Symbol(data[begin:stop], kind, section, flags, value))
        require(self.pack() == data[self.start:])

    def pack(self):
        # Suffix order in the compiler's string table. Reject string sharing.
        order = sorted((s.name for s in self.symbols), key=lambda n: n[::-1], reverse=True)
        strings = bytearray(b"\0")
        offsets = {}
        for name in order:
            require(name and name not in offsets)
            offsets[name] = len(strings)
            strings.extend(name)
            strings.append(0)
        strings.extend(bytes(-len(strings) % 8))
        rows = b"".join(struct.pack("<IBBHQ", offsets[s.name], s.kind, s.section, s.flags, s.value)
                        for s in self.symbols)
        n = len(self.symbols)
        self.put("4I", self.symtab + 8, self.start, n, self.start + len(rows), len(strings))
        self.put("I", self.dynamic + 28, n - self.first)
        return rows + strings

    def result(self):
        self.data[self.start:] = self.pack()
        return bytes(self.data)

    def redirect(self, old, new):
        """A member reference now uses an already imported symbol."""
        names = {s.name: i for i, s in enumerate(self.symbols) if i >= self.first}
        before = str(len(old)).encode() + old
        after = str(len(new)).encode() + new
        source, = [name for name in names if name.count(before) == 1]
        i, j = names[source], names[source.replace(before, after)]
        left, right = self.symbols[i], self.symbols[j]
        require(i != j and left.section == right.section == left.value == right.value == 0)
        require((left.kind, left.flags) == (right.kind, right.flags))
        for s in self.sections.values():
            for pos in range(s.relocations + 4, s.relocations + 8 * s.count, 8):
                word, = self.get("I", pos)
                if not word & (1 << 27):
                    continue
                index = word & 0xFFFFFF
                require(index < len(self.symbols))
                target = j if index == i else index
                self.put("I", pos, (word & ~0xFFFFFF) | (target - (target > i)))
        del self.symbols[i]
        return self.result()

    def replace_section(self, index, payload, alignment):
        base, extent, offset, length = self.get("4Q", self.segment + 24)
        require(base == 0 and offset + length <= self.start)
        positions = {}
        old, new = 0, 0
        # File-backed sections precede zero-fill sections in virtual memory.
        for zero_fill in (False, True):
            for i, s in self.sections.items():
                if (s.offset == 0) != zero_fill:
                    continue
                require(align(old, s.alignment) == s.address)
                require(not s.offset or s.offset == offset + s.address)
                old = s.address + s.size
                size, power = (len(payload), alignment) if index == i else (s.size, s.alignment)
                address = align(new, power)
                positions[i] = address, size, power
                new = address + size
            if not zero_fill:
                require(old == length and new <= MAX_OBJECT)
                disk_size = new
        require(old == extent)
        end = offset + length
        new_end = offset + disk_size
        shift = align(new_end, 2) - align(end, 2)
        require(align(new_end, 3) - align(end, 3) == shift and align(end, 2) <= self.start)
        contents = bytearray(align(new_end, 2) - offset)
        for i, s in self.sections.items():
            address, size, power = positions[i]
            if s.offset:
                piece = payload if i == index else self.data[s.offset:s.offset + s.size]
                contents[address:address + size] = piece
            self.put("QQII", s.position + 32, address, size, offset + address if s.offset else 0, power)
            if s.relocations:
                require(s.relocations >= align(end, 2))
                self.put("I", s.position + 56, s.relocations + shift)
        for s in self.symbols:
            if s.section:
                s.value += positions[s.section][0] - self.sections[s.section].address
        self.put("Q", self.segment + 32, new)
        self.put("Q", self.segment + 48, disk_size)
        self.data[offset:align(end, 2)] = contents
        self.start += shift
        return self.result()

    @staticmethod
    def tag(word):
        return b"l_.str." + str(len(word)).encode() + b"." + word

    def literal(self, old, new):
        """Repack simple ASCII strings and the matching immediate lengths."""
        symbol, = [i for i, s in enumerate(self.symbols) if s.name == self.tag(old)]
        index, = [i for i, s in self.sections.items() if s.name == b"__cstring"]
        section = self.sections[index]
        require(self.symbols[symbol].section == index and section.alignment in (0, 4))
        words = sorted((s.value, i) for i, s in enumerate(self.symbols) if s.section == index)
        before, after = bytearray(), bytearray()
        max_length = 0
        stop = section.offset + section.size
        for value, i in words:
            row = self.symbols[i]
            if value == section.address and row.name.startswith(b"ltmp"):
                continue
            begin = section.offset + value - section.address
            require(section.offset <= begin < stop)
            require(begin <= section.offset + len(before) + 15)
            word = bytes(self.data[begin:self.data.index(0, begin, stop)])
            require(i != symbol or word == old)
            if len(word) > 15:
                before.extend(bytes(-len(before) % 16))
            require(begin == section.offset + len(before))
            before.extend(word + b"\0")
            word = new if i == symbol else word
            if len(word) > 15:
                after.extend(bytes(-len(after) % 16))
            row.value = section.address + len(after)
            after.extend(word + b"\0")
            max_length = max(max_length, len(word))
        require(before == self.data[section.offset:stop])
        self.symbols[symbol].name = self.tag(new)
        code, = [s for s in self.sections.values() if s.name == b"__text"]
        updated = 0
        for p in range(code.relocations, code.relocations + 8 * code.count, 8):
            delta, word = self.get("iI", p)
            # An external PAGEOFF12 followed by a move of the string length.
            if word >> 28 != 4 or word & 0xFFFFFF != symbol or not word & (1 << 27):
                continue
            require(0 <= delta <= code.size - 8 and not delta % 4)
            pos = code.offset + delta + 4
            move, = self.get("I", pos)
            require(move & 0x7FFFFFE0 == (0x52800000 | (len(old) << 5)))
            self.put("I", pos, move + ((len(new) - len(old)) << 5))
            updated += 1
        require(updated)
        return self.replace_section(index, after, 4 if max_length > 15 else 0)

    def integer_sites(self):
        """Index unique arm64 MOVZ/MOVK pairs writing one 32-bit register."""
        code, = [s for s in self.sections.values() if s.name == b"__text"]
        require(code.offset and code.size % 4 == 0)
        words = memoryview(self.data)[code.offset:code.offset + code.size].cast("I")
        sites = {}
        for i in range(len(words) - 1):
            low, high = words[i], words[i + 1]
            # The lower half must be initialized before replacing the upper half.
            if (low & 0xFFE00000 == 0x52800000 and high & 0xFFE00000 == 0x72A00000
                    and low & 31 == high & 31 and low & 31 != 31):
                value = (low >> 5 & 0xFFFF) | (high >> 5 & 0xFFFF) << 16
                sites[value] = None if value in sites else code.offset + 4 * i
                require(len(sites) <= 2048)
        return sites

    def integer(self, offset, value):
        for i in (0, 1):
            pos = offset + 4 * i
            word, = self.get("I", pos)
            half = (value >> (16 * i)) & 0xFFFF
            self.put("I", pos, (word & ~0x1FFFE0) | half << 5)
        return bytes(self.data)

    def hints(self):
        strings, members = set(), set()
        for i, s in enumerate(self.symbols):
            string = re.fullmatch(rb'l_\.str\.\d+\.([ -~]{1,120})', s.name)
            if string:
                strings.add(string[1])
            if i >= self.first:
                for length, name in re.findall(rb'(?=(\d{1,2})([A-Za-z_]{2,48}\d{1,6}))', s.name):
                    if int(length) == len(name):
                        members.add(name)
        require(len(strings) + len(members) <= 2048)
        return sorted(strings), sorted(members)


def integer_hint(obj, source, prior_digest):
    """Try small edits to a single 8-digit hex literal, such as a color."""
    sites = obj.integer_sites()
    budget = 32 << 20
    comparisons = 65536
    for match in re.finditer(rb"\b0x([A-Fa-f0-9]{8})\b", source):
        value = int(match[1], 16)
        start, end = match.span(1)
        for old, offset in sites.items():
            comparisons -= 1
            if comparisons < 0:
                return None
            if offset is None or old == value:
                continue
            if sum(bool((old ^ value) >> bit & 255) for bit in (0, 8, 16, 24)) > 2:
                continue
            for spelling in ("%08X", "%08x"):
                budget -= len(source)
                if budget < 0:
                    return None
                token = (spelling % old).encode()
                if digest(source[:start] + token + source[end:]) == prior_digest:
                    return obj.integer(offset, value)
    return None


def suggest(current, prior_digest, data):
    """Recover a possible previous token without saving a copy of the source."""
    if not 0 < len(current) <= MAX_SOURCE:
        return None
    try:
        obj = MachObject(data)
        if b"0x" in current:
            result = integer_hint(obj, current, prior_digest)
            if result is not None:
                return result
        strings, members = obj.hints()
        # Bound the work on generated files or files full of string literals.
        budget = 32 << 20
        tokens = rb'"([^"\\\r\n]{1,120})"|\.([A-Za-z_]{2,48}\d{1,6})\b'
        for match in re.finditer(tokens, current):
            is_string = match[1] is not None
            start, end = match.span(1 if is_string else 2)
            token = current[start:end]
            if is_string:
                if token in strings or not all(32 <= c < 127 for c in token):
                    continue
                possible = strings
            else:
                if token not in members:
                    continue
                possible = members
            for old in possible:
                if old == token:
                    continue
                budget -= len(current)
                if budget < 0:
                    return None
                if digest(current[:start] + old + current[end:]) == prior_digest:
                    return obj.literal(old, token) if is_string else obj.redirect(old, token)
    except (ValueError, KeyError, struct.error, OverflowError):
        return None
    return None
