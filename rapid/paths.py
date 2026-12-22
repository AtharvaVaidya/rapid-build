"""Provide stable source spelling to the frontend, including runtime file literals."""
from __future__ import annotations

from pathlib import Path

from project import CONFIG, ROOT
from inputs import atomic_json


def source_paths(sources, overlay, *, root=ROOT, packages=None, generated=None):
    """Return a real-to-virtual map and optional overlay for exactly this compilation unit."""
    if not CONFIG.get("canonicalSources"):
        return {}, []
    package = root / CONFIG["package"]
    aliases, entries = {}, []
    for source in sources:
        path = Path(source)
        if generated in path.parents:
            name = "/^generated/" + str(path.relative_to(generated))
        elif packages in path.parents:
            name = "/^packages/" + str(path.relative_to(packages))
        elif root not in path.parents or path.relative_to(root).parts[0] == ".build":
            continue
        elif package in path.parents:
            name = "/^src/" + str(path.relative_to(package))
        else:
            name = "/^wt/" + str(path.relative_to(root))
        if ".." in path.parts or path.suffix != ".swift" or source in aliases:
            raise ValueError("Invalid or repeated source path")
        aliases[source] = name
        entries.append({"type": "file", "name": name, "external-contents": source})
    if not entries:
        return {}, []
    atomic_json(overlay, {"version": 0, "use-external-names": False, "roots": entries})
    return aliases, ["-vfsoverlay", str(overlay)]
