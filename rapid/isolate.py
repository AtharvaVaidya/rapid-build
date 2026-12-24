"""Build process confinement."""
import ctypes
import os
from pathlib import Path
import sys
import subprocess


def profile(state):
    writable = str(state.resolve())
    if any(ch in writable for ch in ('"', "\\", "\n", "\r")):
        raise ValueError("Unsupported work directory")
    temporary = Path(subprocess.check_output(["/usr/bin/getconf", "DARWIN_USER_TEMP_DIR"], text=True).strip()).resolve()
    if not str(temporary).startswith("/private/var/folders/") or temporary.name != "T":
        raise ValueError("Unexpected per-user temporary directory")
    return ('(version 1)(allow default)'
            '(deny process-exec (regex #"/(xcodebuild|XCBBuildService|SWBBuildService)$"))'
            '(deny process-exec (literal "/usr/bin/false"))(deny network-outbound)(deny file-write*)'
            f'(allow file-write* (subpath "{writable}") (literal "/dev/null") '
            f'(regex #"^{temporary}/([.]?AppIcon[0-9]+[^/]+[.]png|actool-|[A-F0-9]+-|ibtoold-[0-9]+|Untitled-[a-zA-Z0-9]+[.]uicatalog|TemporaryItems/|[.]TemporaryItems/)"))')


def apply_profile(policy):
    """Install the profile before loading build logic. Missing support requires a fresh process."""
    try:
        initialize = ctypes.CDLL("/usr/lib/libsandbox.1.dylib").sandbox_init
    except (OSError, AttributeError):
        return False
    initialize.argtypes = (ctypes.c_char_p, ctypes.c_uint64, ctypes.POINTER(ctypes.c_char_p))
    initialize.restype = ctypes.c_int
    if initialize(policy.encode("utf-8"), 0, None):
        raise ValueError("Could not enter the build sandbox")
    return True


def check_profile():
    try:
        subprocess.run(["/usr/bin/false"])
    except PermissionError:
        subprocess.run(["/usr/bin/true"], check=True)
        return
    raise ValueError("The build service exclusion profile is inactive")


def enter(data, start):
    data.mkdir(parents=True, exist_ok=True, mode=0o700)
    meta = data.stat()
    if meta.st_uid != os.getuid() or meta.st_mode & 0o022:
        raise ValueError("Output directory must be writable only by its owner")
    if os.environ.get("RAPID_CONFINED") == "1":
        # The build entry point also checks the active restrictions before starting any task.
        return
    policy = profile(data)
    os.environ.update(RAPID_CONFINED="1", RAPID_STARTED=str(start))
    if not apply_profile(policy):
        boot = str(Path(__file__).with_name("boot.py").resolve())
        os.execv("/usr/bin/sandbox-exec", ["sandbox-exec", "-p", policy, sys.executable, "-ISB", boot, *sys.argv[1:]])
