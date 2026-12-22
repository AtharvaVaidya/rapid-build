"""Allocate primary files while preserving the source order within each frontend job."""
from __future__ import annotations

from pathlib import Path
import unicodedata


def partition(sources: list[str], count: int, weights=None):
    count = min(len(sources), max(1, count))
    if count == 1:
        return [sources]
    weights = weights or {}
    sizes = {s: (Path(s).stat().st_size + 1800) * weights.get(s, 1) for s in sources}
    loads = [0] * count
    group = {}
    for path in sorted(sources, key=lambda s: -sizes[s]):
        index = loads.index(min(loads))
        loads[index] += sizes[path]
        group[path] = index
    return [[s for s in sources if group[s] == i] for i in range(count)]


def translation_units(sources, width):
    """Group adjacent inputs with the same flags and distinct implicit object names."""
    batch, names = [], set()
    previous = None
    for source in sources:
        path = Path(source)
        key = path.parent, path.suffix
        stem = unicodedata.normalize("NFD", path.stem).casefold()
        if batch and (key != previous or len(batch) >= width or stem in names
                      or path.suffix not in {".c", ".cc", ".cpp", ".cxx", ".m", ".mm"}):
            yield tuple(batch)
            batch, names = [], set()
        batch.append(source)
        names.add(stem)
        previous = key
    if batch:
        yield tuple(batch)
