"""Both launch paths must confine the driver and its child processes."""
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

SOURCES = Path(__file__).resolve().parents[1] / "rapid"
sys.path.insert(0, str(SOURCES))
import isolate


class ConfinementTests(unittest.TestCase):
    def test_enter_and_child(self):
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp).resolve()
            state = base / "state"
            state.mkdir(mode=0o700)
            policy = isolate.profile(state)
            check = """
import subprocess, sys
from pathlib import Path
sys.path.insert(0, sys.argv[1])
if sys.argv[2] == 'direct':
    from isolate import apply_profile
    if not apply_profile(sys.argv[3]):
        sys.exit(77)
from isolate import check_profile
check_profile()
state = Path(sys.argv[4])
(state / 'ok').write_bytes(b'ok')
try:
    (state.parent / 'outside').write_bytes(b'bad')
except PermissionError:
    pass
else:
    sys.exit(1)
subprocess.run([sys.executable, '-ISB', '-c',
    "import sys; sys.path.insert(0, sys.argv[1]); from isolate import check_profile; check_profile()",
    sys.argv[1]], check=True)
"""
            for mode in ("external", "direct"):
                with self.subTest(mode=mode):
                    prefix = ["/usr/bin/sandbox-exec", "-p", policy] if mode == "external" else []
                    result = subprocess.run([*prefix, sys.executable, "-ISB", "-c", check, SOURCES, mode,
                                             policy, state], cwd=base, capture_output=True, text=True)
                    if mode == "direct" and result.returncode == 77:
                        self.skipTest("In-process sandbox is unavailable on this host")
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertFalse((base / "outside").exists())
                    self.assertEqual((state / "ok").read_bytes(), b"ok")
                    (state / "ok").unlink()

    def test_missing_library_uses_same_profile(self):
        with tempfile.TemporaryDirectory() as temp, patch.dict(os.environ, RAPID_CONFINED=""):
            path = Path(temp).resolve()
            with patch.object(isolate.ctypes, "CDLL", side_effect=OSError()), patch.object(os, "execv") as launch:
                isolate.enter(path, 0)
                launch.assert_called_once()
                binary, args = launch.call_args.args
                self.assertEqual(binary, "/usr/bin/sandbox-exec")
                self.assertEqual(args[:5], ["sandbox-exec", "-p", isolate.profile(path), sys.executable, "-ISB"])
                self.assertEqual(args[5], str(SOURCES / "boot.py"))
                self.assertEqual(args[6:], sys.argv[1:])

    def test_rejected_profile_stops_startup(self):
        with patch.object(isolate.ctypes, "CDLL") as lib:
            lib.return_value.sandbox_init.return_value = -1
            with self.assertRaisesRegex(ValueError, "build sandbox"):
                isolate.apply_profile("invalid")
