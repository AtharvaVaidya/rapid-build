"""Keep both build paths sensitive to tool replacements and plugin membership."""
import os
from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from inputs import plugin_paths, tool_files


class InstallationTests(unittest.TestCase):
    def test_same_length_replacement_and_plugin_membership(self):
        with tempfile.TemporaryDirectory() as temp:
            dev = Path(temp)
            tools = dev / "Toolchains/XcodeDefault.xctoolchain/usr"
            programs = [tools / "bin" / tool for tool in
                        ("swiftc", "swift-frontend", "swift-package", "clang", "clang++", "ld", "lipo", "strip")]
            programs += [dev / "usr/bin/actool", tools / "lib/swift/host/libSwiftInProcPluginServer.dylib"]
            for file in programs:
                file.parent.mkdir(parents=True, exist_ok=True)
                file.write_bytes(b"before")
            previous = tool_files(dev)
            plugin = plugin_paths(dev)[0] / "Module.dylib"
            plugin.parent.mkdir(parents=True)
            plugin.write_bytes(b"before")
            current = tool_files(dev)
            self.assertNotEqual(previous, current)
            for path in [*programs, plugin]:
                old = path.stat()
                replacement = path.with_suffix(".next")
                replacement.write_bytes(b"update")
                os.utime(replacement, ns=(old.st_atime_ns, old.st_mtime_ns))
                replacement.replace(path)
                changed = tool_files(dev)
                self.assertNotEqual(current[str(path)], changed[str(path)])
                current = changed
            plugin.unlink()
            self.assertNotEqual(current, tool_files(dev))
            programs[0].unlink()
            with self.assertRaises(FileNotFoundError):
                tool_files(dev)
