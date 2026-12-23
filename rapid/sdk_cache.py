"""Checked SDK and external import caches. Consumer processes write only to their private caches."""
from __future__ import annotations

from contextlib import nullcontext
from pathlib import Path
import shutil
import tempfile
import time

from inputs import atomic_json, clone, digest, packed, read_json, scope
from store import checked_dir, exclusive, tree, verify_trees


def supported(name):
    path = Path(name)
    return (not path.is_absolute() and ".." not in path.parts and
            ((len(path.parts) == 2 and path.suffix == ".pcm") or
             (len(path.parts) == 1 and path.suffix == ".swiftmodule")))


class ImportStore:
    def __init__(self, directory, context, shared=None):
        self.key = digest(packed([3, "sdk", scope(), context]))
        self.root = checked_dir(directory) / "imports"
        self.root.mkdir(exist_ok=True)
        self.local = self.root / self.key
        self.source = self.local
        if shared and not (self.local.exists() or self.local.is_symlink()):
            remote = shared.resolve() / "imports" / self.key
            if remote.exists() or remote.is_symlink():
                self.source = remote
        self.cache = None
        self.offered = 0
        self.write = False
        self.setup = 0

    def validate(self):
        if any(p.is_symlink() for p in (self.source.parent, self.source, self.source / "receipt.json")):
            raise ValueError("Invalid SDK cache entry")
        receipt = read_json(self.source / "receipt.json")
        data = self.source / "files"
        if (data.is_symlink() or receipt["key"] != self.key or not receipt["files"]
                or receipt["digest"] != digest(packed([self.key, receipt["origin"], receipt["files"]]))
                or not all(map(supported, receipt["files"])) or not verify_trees({data: receipt["files"]})):
            raise ValueError("Damaged SDK cache entry")
        return receipt

    def open(self, cache, *, populate, reuse=True, prefetched=False):
        start = time.monotonic()
        self.cache = cache
        self.in_place = False
        self._retired = None
        flags = []
        if prefetched:
            if cache.is_symlink() or not cache.is_dir() or self.source.exists() or self.source.is_symlink():
                raise ValueError("Unexpected compiler import state")
            self.write = populate
        elif reuse and (self.source.exists() or self.source.is_symlink()):
            receipt = self.validate()
            self.offered = len(receipt["files"])
            inputs = self.source / "files"
            if cache == Path(receipt["origin"]):
                # Each transaction owns its files. A volume clone preserves the
                # absolute import paths and timestamps recorded by the compiler.
                clone(inputs, cache)
                self.restored_pcm = sum(k.endswith(".pcm") for k in receipt["files"])
                self.in_place = True
                self.setup = time.monotonic() - start
                return flags
            cache.mkdir()
            for item in inputs.glob("*.swiftmodule"):
                clone(item, cache / item.name)
            # An implicit module names its imports by their original absolute paths. The
            # initial import and every transitive lookup must agree on the same spelling.
            origin = Path(receipt["origin"])
            if not origin.is_absolute() or ".." in origin.parts or origin == origin.parent:
                raise ValueError("Invalid SDK cache origin")
            overlay = cache.parent / "sdk-overlay.json"
            redirects = [{"type": "file", "name": str(origin / path), "external-contents": str(inputs / path)}
                         for path in receipt["files"] if path.endswith(".pcm")]
            atomic_json(overlay, {"version": 0, "use-external-names": False, "roots": redirects})
            flags = ["-vfsoverlay", str(overlay), "-Xcc", "-fprebuilt-implicit-modules",
                     "-Xcc", "-fprebuilt-module-path=" + str(origin)]
        else:
            cache.mkdir()
            self.write = populate
        self.setup = time.monotonic() - start
        return flags

    def retire_clone(self):
        """Discard only a transaction's private import clone after the last compile."""
        if self.cache is None or not self.in_place or self.write or self._retired is not None:
            return
        stats = self.finish()
        shutil.rmtree(self.cache)
        self._retired = stats

    def finish(self):
        if self.cache is None:
            return {"used": False}
        if self._retired is not None:
            return self._retired
        start = time.monotonic()
        built = list(self.cache.glob("*/*.pcm"))
        published = 0
        with exclusive(self.root / "lock") if self.write else nullcontext():
            if self.write and not self.local.exists() and built:
                with tempfile.TemporaryDirectory(dir=self.root, prefix="packing-") as temp:
                    stage = Path(temp) / "entry"
                    dest = stage / "files"
                    dest.mkdir(parents=True)
                    for item in [*built, *self.cache.glob("*.swiftmodule")]:
                        relative = item.relative_to(self.cache)
                        if item.is_symlink() or item.parent.is_symlink() or not supported(relative):
                            raise ValueError("Unexpected generated cache path")
                        to = dest / relative
                        to.parent.mkdir(exist_ok=True)
                        clone(item, to)
                    contents = tree(dest, parallel=True)
                    origin = str(self.cache)
                    checksum = digest(packed([self.key, origin, contents]))
                    atomic_json(stage / "receipt.json", dict(key=self.key, files=contents, origin=origin, digest=checksum))
                    stage.rename(self.local)
                    published = len(contents)
        return dict(used=True, key=self.key, offered=self.offered, generated_pcm=len(built) - (self.restored_pcm if self.in_place else 0),
                    published=published, setup=self.setup, save=time.monotonic()-start)
