"""Canonical build records shared by publication and the standalone restore worker."""
import hashlib
import json
from pathlib import Path
import plistlib
import sys


def digest(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def packed(value) -> bytes:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":")).encode()


def rebased_metadata(raw, key, checkout):
    data = plistlib.loads(raw)
    if key and key in data and data[key] != checkout:
        data[key] = checkout
        return plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
    return None


def publication(key, files):
    return {"key": key, "digest": digest(packed(files)), "chunked": True}


def prepare(kit, checkout, stage, config):
    raw = (kit / "recipe.json").read_bytes()
    if digest(raw) != kit.name:
        raise ValueError("Receipt changed")
    receipt = json.loads(raw)
    if config and json.loads(Path(config).read_bytes()) != receipt["settings"]:
        raise ValueError("Settings changed")
    expected = receipt["expected"]
    key = receipt["settings"].get("sourceKey")
    if key:
        raw = (stage / "app/Info.plist").read_bytes()
        if digest(raw) != expected["Info.plist"][1]:
            raise ValueError("App metadata changed")
        content = rebased_metadata(raw, key, checkout)
        if content is not None:
            with (stage / "info").open("xb") as f:
                f.write(content)
            expected["Info.plist"][1] = digest(content)
    marker = publication(receipt["key"], expected)
    with (stage / "marker").open("xb") as f:
        f.write(packed(marker))


if __name__ == "__main__":
    prepare(Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3]), sys.argv[4])
