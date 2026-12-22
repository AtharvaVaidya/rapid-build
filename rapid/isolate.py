"""Build process confinement."""
from pathlib import Path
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
