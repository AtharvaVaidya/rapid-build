"""Resolve imports from the installed driver before examining a project."""
import os
import sys
import time

started = time.monotonic()
sys.path.insert(0, os.path.dirname(os.path.realpath(__file__)))

from cli import main
import subprocess

try:
    main(started)
except (OSError, ValueError, RuntimeError, KeyError, TypeError, subprocess.SubprocessError) as exc:
    sys.exit(f"rapid: {exc}")
