"""Allocate primary files while preserving the source order within each frontend job."""
from __future__ import annotations

from pathlib import Path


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
