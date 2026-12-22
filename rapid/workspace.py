"""One disposable work directory per build and a stable path for compiler records."""
from contextlib import contextmanager
from pathlib import Path
import shutil
import tempfile

from inputs import atomic_json, read_json


def identity(directory):
    stat = directory.lstat()
    return [stat.st_dev, stat.st_ino, stat.st_birthtime]


def discard(work, owner):
    if work.exists() or work.is_symlink():
        if (work.is_symlink() or not work.is_dir() or owner.is_symlink()
                or not owner.is_file() or read_json(owner) != identity(work)):
            raise ValueError(f"Unmanaged work directory at {work}. Use a dedicated -derivedDataPath")
        shutil.rmtree(work)
    owner.unlink(missing_ok=True)


def local_cache(root, repair=False):
    """Only disposable cache entries move. The publication record and lock stay put."""
    entries = root / "entries"
    if entries.is_symlink() or (entries.exists() and not entries.is_dir()):
        raise ValueError("Invalid cache entries directory")
    saved = None
    if entries.exists() and repair:
        saved = Path(tempfile.mkdtemp(prefix="quarantine-", dir=root))
        entries.rename(saved / "entries")
    entries.mkdir(exist_ok=True, mode=0o700)
    return entries, saved


@contextmanager
def transaction(state, defer=None):
    # Called only under the exclusive build lock. Publish the ownership record
    # first, so a process killed at any later step leaves a recoverable directory.
    work = state / "txn-active"
    owner = state / "workspace.json"
    discard(work, owner)
    with tempfile.TemporaryDirectory(dir=state, prefix="prepare-") as stage:
        fresh = Path(stage) / "work"
        fresh.mkdir(mode=0o700)
        atomic_json(owner, identity(fresh))
        fresh.rename(work)
    try:
        yield work
    except BaseException:
        discard(work, owner)
        raise
    else:
        if defer is None:
            discard(work, owner)
        else:
            defer(discard, work, owner)
