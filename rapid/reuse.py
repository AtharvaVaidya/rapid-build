"""Opt-in local reuse of one validated simulator build, with or without the final link."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
from pathlib import Path
import subprocess
import tempfile

from inputs import HERE, atomic_bytes, clone, digest, packed, read_json, scope
from project import CONFIG, ROOT, TARGETS, configure
from publish import publish
from recent import driver, sha, tool_inputs
from store import contents, exclusive, rebase, tree, verify_trees


def settings(args):
    return sha(args.config) if args.config else None


def package_path(args):
    return str(args.packages) if args.packages else None


def save_modules(compiler, payload):
    if compiler.package_outputs or compiler.build.units.asset_hit:
        raise ValueError("Expected original object files and a fresh resource template")
    clone(compiler.products, payload / "products")
    specs = {name: compiler.link_spec(name) for name in compiler.entries}
    for spec in specs.values():
        image = compiler.build.template / spec["binary"]
        if image.exists() or image.is_symlink():
            raise ValueError("Resource template already contains an executable")
    modules = {}
    for i, (name, objects) in enumerate(compiler.objects.items()):
        folder = payload / str(i)
        folder.mkdir()
        for index, source in enumerate(objects.values()):
            clone(source, folder / f"{index}.o")
        modules[name] = [i, len(objects)]
    return dict(links=specs, modules=modules, files=tree(payload, parallel=True))


def export(compiler, products):
    """Keep finished executables separate from the kit that rebuilds them."""
    build = compiler.build
    args = build.args
    helper = HERE.parent / ".build/recent"
    if not helper.is_file():
        raise ValueError("Run make before exporting a build")
    if not args.cold or args.pair:
        raise ValueError("Export requires an independent cold build")
    rebase(build.app)
    info = products.compiler
    root = args.data / "Rapid.noindex" / "exports"
    if root.is_symlink():
        raise ValueError("Invalid export directory")
    root.mkdir(mode=0o700, exist_ok=True)
    report = {}
    proof = dict(version=1, project=args.project.name, target=args.target, key=products.key,
                 checkout=scope(), config=settings(args), settings=CONFIG, tools=compiler.tool.info,
                 packages=package_path(args), mirror=info["mirror"], driver=driver(),
                 pinned={str(p): sha(p) for p in [*tool_inputs(info), helper]}, inputs=products.files,
                 roots=CONFIG["inputs"] + TARGETS[args.target]["inputs"],
                 bundle=build.app.name, expected=contents(build.app))
    for kind, requested in (("relink", args.export_modules), ("restore", args.export_product)):
        if not requested:
            continue
        with tempfile.TemporaryDirectory(dir=root, prefix="saving-") as tmp:
            stage = Path(tmp) / "kit"
            payload = stage / "payload"
            payload.mkdir(parents=True)
            if kind == "relink":
                fields = save_modules(compiler, payload)
            else:
                clone(build.app, payload / build.app.name)
                fields = {}
            products.unchanged()
            if settings(args) != proof["config"] or driver() != proof["driver"]:
                raise ValueError("Driver or configuration changed during export")
            recipe = packed(dict(proof, kind=kind, generation=products.generation, **fields))
            atomic_bytes(stage / "recipe.json", recipe)
            dest = root / digest(recipe)
            if dest.exists() or dest.is_symlink():
                previous = dest / "recipe.json"
                if (dest.is_symlink() or previous.is_symlink() or previous.read_bytes() != recipe or
                        (kind == "relink" and not verify_trees({dest / "payload": fields["files"]})) or
                        (kind == "restore" and contents(dest / "payload" / build.app.name) != proof["expected"])):
                    raise ValueError("Damaged previous export. Use a separate output directory")
            else:
                stage.rename(dest)
            report[kind + "_kit"] = str(dest)
    return report


def load(args):
    path = args.kit / "recipe.json"
    if path.is_symlink() or not path.is_file():
        raise ValueError("Missing saved build receipt")
    raw = path.read_bytes()
    if digest(raw) != args.kit.name:
        raise ValueError("Saved build receipt changed")
    recipe = json.loads(raw)
    if (recipe["version"] != 1 or recipe["kind"] != args.reuse or recipe["project"] != args.project.name
            or recipe["packages"] != package_path(args) or recipe["config"] != settings(args)):
        raise ValueError("Choose the original project, package mirror, configuration and saved build type")
    configure(recipe["settings"])
    target = TARGETS[recipe["target"]]
    if ((args.scheme and args.scheme != target["scheme"]) or recipe["bundle"] != target["product"] + ".app"
            or scope() != recipe["checkout"] or (args.config and read_json(args.config) != CONFIG)):
        raise ValueError("Saved build does not cover this checkout or scheme")
    return recipe


def verify(args, app="", info=""):
    helper = HERE.parent / ".build/recent"
    if not helper.is_file():
        raise ValueError("Run make before using a saved build")
    command = [helper, "--verify-export", HERE, args.kit, ROOT, args.config or "", app, info]
    if subprocess.run(command).returncode:
        raise ValueError("Cannot verify the saved build or its inputs. Run a new build")


def link(tool, recipe, payload, app, name):
    from native_compile import link_executable
    spec = recipe["links"][name]
    binary = app / spec["binary"]
    if (binary.resolve() != binary or app not in binary.parents or binary.exists() or binary.is_symlink()
            or not name or Path(name).name != name or name in (".", "..")):
        raise ValueError("Invalid link output")
    paths = []
    for unit in spec["units"]:
        folder, count = recipe["modules"][unit]
        if type(folder) is not int or type(count) is not int or not 0 <= count <= len(recipe["files"]):
            raise ValueError("Invalid object list")
        paths.extend(str(payload / str(folder) / f"{n}.o") + "\n" for n in range(count))
    listing = tool.state / (name + ".list")
    listing.write_text("".join(paths))
    link_executable(tool, name, spec, payload / "products", listing, binary, tool.state / (name + ".log"))


def assemble(args, recipe, state):
    payload = args.kit / "payload"
    if payload.resolve(strict=True) != payload or any(c in str(payload) for c in "\r\n"):
        raise ValueError("Invalid saved build path")
    app = state / recipe["bundle"]
    source = payload / app.name
    if args.reuse == "relink":
        if not recipe["links"]:
            raise ValueError("Missing link plan")
        verify(args)
        source = payload / "products" / app.name
    if source.resolve(strict=True) != source or not source.is_dir():
        raise ValueError("Invalid app path in saved build")
    clone(source, app)
    expected = recipe["expected"]
    info = app / "Info.plist"
    if info.is_symlink() or not info.is_file():
        raise ValueError("Invalid app metadata")
    original = expected["Info.plist"]
    if args.reuse == "relink":
        original = recipe["files"]["products/" + app.name + "/Info.plist"]
    if [info.stat().st_mode & 0o7777, sha(info)] != original:
        raise ValueError("App metadata changed")
    if CONFIG.get("sourceKey"):
        rebase(app)
        expected["Info.plist"] = [original[0], sha(info)]
    if args.reuse == "relink":
        from native_tools import Tools
        tool = Tools(state)
        if tool.info != recipe["tools"]:
            raise ValueError("Selected toolchain changed")
        tool.diagnostics = args.data / "Rapid.noindex" / "diagnostics"
        with ThreadPoolExecutor(6) as pool:
            links = [pool.submit(link, tool, recipe, payload, app, name) for name in recipe["links"]]
            for task in links:
                task.result()
    return app


def consume(args):
    cache = args.data / "Rapid.noindex"
    if cache.is_symlink():
        raise ValueError("Invalid cache directory")
    cache.mkdir(mode=0o700, exist_ok=True)
    with exclusive(cache / "build.lock"), tempfile.TemporaryDirectory(dir=cache, prefix="reuse-") as tmp:
        state = Path(tmp)
        recipe = load(args)
        folder = "Debug-iphonesimulator"
        dest = args.data / "Build/Products" / folder / recipe["bundle"]
        if dest.exists() or dest.is_symlink():
            raise ValueError("Choose a new output directory for a saved build")
        app = assemble(args, recipe, state)

        def validate(staged):
            expected = recipe["expected"]
            verify(args, staged, expected["Info.plist"][1])
            return expected

        product = publish(args.data, app, folder, recipe["key"], validate=validate)
    return dict(product=str(product), key=recipe["key"], target=recipe["target"], compiled_units=[],
                relinked=sorted(recipe.get("links", {})), cache="modules" if args.reuse == "relink" else "product",
                destination="simulator", configuration="Debug", cold=False, build_service="denied")
