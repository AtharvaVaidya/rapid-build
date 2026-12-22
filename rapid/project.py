"""Project-specific build details come from a trusted checkout, never the tool installation."""
from pathlib import Path

ROOT = Path.cwd().resolve()
CONFIG = {}
TARGETS = {}


def configure(doc):
    CONFIG.clear()
    CONFIG.update(doc)
    TARGETS.clear()
    TARGETS.update(doc["targets"])
    require_project()


def require_project():
    if not TARGETS:
        raise ValueError("Select an app target")
    if CONFIG.get("canonicalSources") and not CONFIG.get("sourceEnvironment"):
        raise ValueError("Virtual source paths need a configured environment variable for the checkout root")
    for path in [*CONFIG["inputs"], *(p for t in TARGETS.values() for p in t["inputs"])]:
        relative = Path(path)
        if (not relative.parts or relative.is_absolute() or ".." in relative.parts
                or (ROOT / relative).resolve() != ROOT / relative):
            raise ValueError(f"Input path must be inside the checkout: {path}")
    for name, data in TARGETS.items():
        for part in [name, data["product"]]:
            if not part or part in (".", "..") or Path(part).name != part:
                raise ValueError(f"Invalid target name: {part}")
        for file in data.get("links", {}).values():
            if not file or Path(file).is_absolute() or ".." in Path(file).parts:
                raise ValueError(f"Invalid library path: {file}")
