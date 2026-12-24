"""Read-only path for repeating the same successful invocation. Any mismatch returns to planning."""
import os
import sys

HERE = os.path.dirname(os.path.realpath(__file__))
CWD = os.getcwd()
DEVELOPER = os.environ.get("DEVELOPER_DIR", "")
IGNORED = {".git", ".build", ".swiftpm", "xcuserdata", ".DS_Store"}


def selection():
    if DEVELOPER:
        return os.path.realpath(DEVELOPER)
    import subprocess
    return subprocess.check_output(["/usr/bin/xcode-select", "-p"], text=True).strip()


def sha(path):
    import hashlib
    with open(path, "rb") as f:
        h = hashlib.sha256()
        while chunk := f.read(1024 * 1024):
            h.update(chunk)
    return h.hexdigest()


def request():
    argv = sys.argv[1:]
    def option(key, default=None, *aliases):
        result = default
        for i, arg in enumerate(argv):
            name, sep, value = arg.partition("=")
            if name in (key, *aliases):
                result = os.path.realpath(os.path.expanduser(value if sep else argv[i + 1]))
        return result
    project = option("-project")
    if not project:
        candidates = [os.path.join(CWD, p) for p in os.listdir(CWD) if p.endswith(".xcodeproj")]
        if len(candidates) != 1:
            return None
        project = os.path.realpath(candidates[0])
    root = os.path.dirname(project)
    data = option("-derivedDataPath", os.path.join(root, ".build/rapid"))
    return dict(directory=CWD, args=argv, project=project, root=root, data=data,
                config=option("--config"), packages=option("--packages", None, "-clonedSourcePackagesDirPath"),
                developer=DEVELOPER, driver=HERE)


def driver():
    files = [os.path.join(HERE, p) for p in os.listdir(HERE) if p.endswith(".py")]
    files.append(os.path.realpath(os.path.join(HERE, "../bin/rapid")))
    folder = os.path.realpath(os.path.join(HERE, "../Sources"))
    files.extend(os.path.join(folder, src) for src in os.listdir(folder) if src.endswith((".swift", ".c", ".h")))
    return {path: sha(path) for path in files}


def tool_inputs(compiler):
    from pathlib import Path
    from project import CONFIG
    dev = Path(compiler["developer"])
    sdk = Path(compiler["sdk"])
    pinned = [dev.parent / "version.plist", sdk / "SDKSettings.plist",
              sdk / "System/Library/CoreServices/SystemVersion.plist",
              Path("/System/Library/CoreServices/SystemVersion.plist")]
    if CONFIG.get("constantFiles"):
        from constants import checker
        pinned.append(checker())
    if (CONFIG.get("earlyPrimary") or CONFIG.get("incrementalBatches")
            or (CONFIG.get("canonicalSources") and CONFIG.get("incremental"))):
        from early_primary import helper
        pinned.append(helper())
    return pinned


def write_receipt(args, compiler, files, report):
    from inputs import atomic_json, read_json
    from project import CONFIG, TARGETS
    from pathlib import Path
    req = args.request
    if not (Path(HERE).parent / ".build/recent").is_file():
        return
    if (not req or req["data"] != str(args.data) or req["project"] != str(args.project)
            or req["config"] != (str(args.config) if args.config else None)
            or req["packages"] != compiler["packages"]):
        return
    cache = args.data / "Rapid.noindex"
    source = Path(report["product"])
    pinned = tool_inputs(compiler)
    if args.config:
        pinned.append(args.config)
    product = args.products.store.products / report["key"] / source.name
    receipt = product.parent / "receipt.json"
    pinned.extend([receipt, cache / (source.parent.name + "-" + source.name + ".json")])
    roots = CONFIG["inputs"] + TARGETS[args.target]["inputs"]
    hit = {k: report[k] for k in ("product", "key", "target", "entries", "source_count",
                                  "destination", "configuration")}
    proof = dict(request=req, roots=roots, files=files, product=str(product), driver=driver(),
                 tools=compiler["tools"], selected=args.selected, mirror=compiler["mirror"],
                 pinned={str(p): sha(p) for p in pinned}, report=hit,
                 generation=args.products.generation, contents=read_json(receipt)["files"])
    if args.config and (sha(args.config) != proof["pinned"][str(args.config)] or read_json(args.config) != CONFIG):
        raise ValueError("Configuration changed during the build")
    last = cache / "recent.json"
    atomic_json(last, proof)
    atomic_json(cache / "recent.sha256", sha(last))
