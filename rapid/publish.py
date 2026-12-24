"""Expose an installable clone without allowing edits to poison the cached product."""
from concurrent.futures import ThreadPoolExecutor
import ctypes
import os
from pathlib import Path
import tempfile

from inputs import atomic_json, clone, digest, packed, read_json
from store import contents


def exchange(a, b):
    # The destination is visible throughout the swap, including to a concurrent installer.
    swap = ctypes.CDLL(None, use_errno=True).renamex_np
    swap.argtypes = [ctypes.c_char_p, ctypes.c_char_p, ctypes.c_uint]
    swap.restype = ctypes.c_int
    if swap(os.fsencode(a), os.fsencode(b), 2) != 0:  # RENAME_SWAP
        error = ctypes.get_errno()
        raise OSError(error, os.strerror(error))


def publish(data, source, folder, key, cleanup=None, *, validate=None):
    dest = data / "Build/Products" / folder / source.name
    if dest.resolve() != dest:
        raise ValueError("Refusing to write through a symlink in Build/Products")
    dest.parent.mkdir(parents=True, exist_ok=True)
    marker = data / "Rapid.noindex" / (folder + "-" + source.name + ".json")
    if dest.exists():
        if not marker.is_file() or marker.is_symlink():
            raise ValueError(f"Unmanaged product at {dest}. Choose a separate -derivedDataPath")
        prior = read_json(marker)
    else:
        prior = None
    with tempfile.TemporaryDirectory(dir=dest.parent, prefix=".publish-") as tmp, ThreadPoolExecutor(1) as pool:
        previous = (pool.submit(contents, dest, chunked=prior.get("chunked", False))
                    if prior is not None else None)
        staged = Path(tmp) / source.name
        if validate is None:
            clone(source, staged)
            observed_files = contents(staged)
        else:
            source.rename(staged)
            observed_files = validate(staged)
        seal = digest(packed(observed_files))
        current = {"key": key, "digest": seal, "chunked": True}
        # Cloning and verification may overlap disposal. Commit only on success.
        if cleanup is not None:
            cleanup.result()
        if previous:
            observed = digest(packed(previous.result()))
            if prior["digest"] != observed:
                prior = prior.get("previous")
                if not prior or prior["digest"] != observed:
                    raise ValueError(f"Product changed outside Rapid at {dest}. Choose a separate -derivedDataPath")
            if key == prior["key"] and observed == seal:
                atomic_json(marker, current)
                return dest
            # Recovery accepts exactly the two known images until the swap commits.
            old = {k: prior[k] for k in ("key", "digest", "chunked")}
            atomic_json(marker, dict(current, previous=old))
            exchange(staged, dest)
            atomic_json(marker, current)
        else:
            atomic_json(marker, current)
            staged.rename(dest)
    return dest
