"""Sealed, immutable simulator products. Only publish after validating every input."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import contextlib
import fcntl
import hashlib
import json
import subprocess
import os
from pathlib import Path
import stat

from project import CONFIG
from inputs import ROOT, digest
from project import TARGETS
from records import rebased_metadata


def checked_dir(path):
    resolved = Path(path).expanduser().resolve()
    if resolved == ROOT or (ROOT in resolved.parents and ROOT / ".build" not in resolved.parents):
        raise ValueError("Keep build state in .build/ or a dedicated directory outside the source checkout")
    resolved.mkdir(parents=True, exist_ok=True, mode=0o700)
    return resolved


@contextlib.contextmanager
def exclusive(path, *, wait=True):
    fd = os.open(path, os.O_WRONLY | os.O_NOFOLLOW | os.O_CREAT | os.O_NONBLOCK, 0o600)
    with os.fdopen(fd, "w") as lock:
        meta = os.fstat(lock.fileno())
        if not stat.S_ISREG(meta.st_mode) or meta.st_uid != os.getuid() or meta.st_nlink != 1:
            raise ValueError("Invalid build lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_EX if wait else fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Build directory in use. Give each worker a separate directory") from exc
        yield


@contextlib.contextmanager
def prebuilt_entries(directory):
    """Hold the producer stable until consumers finish linking its checked files."""
    if directory is None:
        yield None
        return
    root = directory / "Rapid.noindex"
    entries = root / "entries"
    for path in (directory, root, entries):
        info = path.lstat()
        if not stat.S_ISDIR(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o022:
            raise ValueError("Use a trusted, private build directory for --prebuilt")
    fd = os.open(root / "build.lock", os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as lock:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_nlink != 1:
            raise ValueError("Invalid producer lock")
        try:
            fcntl.flock(lock, fcntl.LOCK_SH | fcntl.LOCK_NB)
        except BlockingIOError as exc:
            raise ValueError("Prebuilt directory is being updated") from exc
        for part in ("units", "units/modules", "units/assets", "imports", "manifests"):
            if (entries / part).is_symlink():
                raise ValueError("Unexpected link in prebuilt directory")
        yield entries


def stream_hash(path):
    # Sequential reads avoid a page fault per mapped page on a newly cloned bundle.
    result = hashlib.sha256()
    with path.open("rb") as stream:
        while data := stream.read(1024 * 1024):
            result.update(data)
    return result.hexdigest()


BLOCK = 1024 * 1024


def hash_piece(file, size, offset):
    length = min(BLOCK, size - offset)
    fd = os.open(file, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    try:
        meta = os.fstat(fd)
        if not stat.S_ISREG(meta.st_mode) or meta.st_size != size:
            raise ValueError(f"Changed file during verification: {file}")
        chunk = os.pread(fd, length, offset)
        if len(chunk) != length:
            raise ValueError(f"Incomplete read of {file}")
        return digest(chunk)
    finally:
        os.close(fd)


def product_hashes(large, files):
    """Verify each byte. For large files, preserve both the size and the order of the blocks."""
    with ThreadPoolExecutor(10) as workers:
        pending = {}
        for size, key, mode, file in large:
            pending[key] = [workers.submit(hash_piece, file, size, pos) for pos in range(0, size, BLOCK)]
        for size, key, mode, _ in large:
            blocks = [job.result() for job in pending[key]]
            value = blocks[0] if len(blocks) == 1 else {"size": size, "blocks": blocks}
            files[key] = [mode, value]


def tree(bundle, parallel=False, *, chunked=False):
    files = {}
    large = []
    if not bundle.is_dir() or bundle.is_symlink():
        raise ValueError(f"Not an app bundle: {bundle}")
    for folder, dirs, names in os.walk(bundle, onerror=raise_error):
        for name in dirs + names:
            file = Path(folder) / name
            info = file.lstat()
            mode = info.st_mode
            if stat.S_ISDIR(mode):
                continue
            if not stat.S_ISREG(mode):
                raise ValueError(f"Expected regular file in simulator product: {file}")
            key = str(file.relative_to(bundle))
            if info.st_size >= 512 * 1024:
                large.append((info.st_size, key, stat.S_IMODE(mode), file))
            else:
                files[key] = [stat.S_IMODE(mode), digest(file.read_bytes())]
    if large:
        large.sort(reverse=True)
        if chunked:
            product_hashes(large, files)
        elif parallel:
            with ThreadPoolExecutor(5) as workers:
                for (_, key, mode, _), value in zip(large, workers.map(stream_hash, [p for _, _, _, p in large])):
                    files[key] = [mode, value]
        else:
            for _, key, mode, file in large:
                files[key] = [mode, stream_hash(file)]
    return files


def verify_trees(trees):
    """Check regular-file receipts together, retaining each directory boundary."""
    if not trees:
        return True
    helper = Path(__file__).resolve().parents[1] / ".build/recent"
    if not helper.is_file():
        return all(tree(path, parallel=True) == files for path, files in trees.items())
    entries = [{"root": str(path), "files": files, "count": len(files)} for path, files in trees.items()]
    raw = json.dumps(entries, separators=(",", ":")).encode()
    return subprocess.run([helper, "--verify-trees"], input=raw).returncode == 0


def contents(bundle, *, chunked=True):
    helper = Path(__file__).resolve().parents[1] / ".build/recent"
    if chunked and helper.is_file():
        try:
            files = json.loads(subprocess.check_output([helper, "--contents", bundle]))
        except subprocess.CalledProcessError as exc:
            raise ValueError(f"Invalid product contents: {bundle}") from exc
    else:
        files = tree(bundle, parallel=True, chunked=chunked)
    if "Info.plist" not in files or bundle.stem not in files:
        raise ValueError("Incomplete simulator product")
    return files


def raise_error(error):
    raise error


def rebase(bundle):
    info = bundle / "Info.plist"
    changed = rebased_metadata(info.read_bytes(), CONFIG.get("sourceKey"), str(ROOT))
    if changed is not None:
        info.write_bytes(changed)


class Store:
    def __init__(self, directory, target):
        self.root = checked_dir(directory) / target
        self.root.mkdir(exist_ok=True)
        self.products = self.root / "products"
        self.products.mkdir(exist_ok=True)
        self.target = target
        self.app = TARGETS[target]["product"] + ".app"
