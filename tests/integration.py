"""Compile and invalidate a real package-backed app in a disposable directory."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import plistlib
import shutil
import subprocess
import tempfile
import unittest

ROOT = Path(__file__).resolve().parents[1]


def files(folder):
    return {str(p.relative_to(folder)): (p.stat().st_mode, hashlib.sha256(p.read_bytes()).hexdigest())
            for p in folder.rglob("*") if p.is_file()}


class ProjectTests(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory(prefix="rapid-test-")
        self.addCleanup(sandbox.cleanup)
        self.work = Path(sandbox.name).resolve()
        self.project = self.work / "Counter"
        self.data = self.work / "derived"
        shutil.copytree(ROOT / "Examples/Counter", self.project, ignore=shutil.ignore_patterns("*.xcodeproj", ".build"))
        for name in ("home", "temp"):
            (self.work / name).mkdir()
        self.env = dict(os.environ, HOME=str(self.work / "home"), CFFIXED_USER_HOME=str(self.work / "home"),
                        TMPDIR=str(self.work / "temp") + "/")
        subprocess.run(["xcodegen", "generate"], cwd=self.project, env=self.env,
                       check=True, stdout=subprocess.DEVNULL)
        self.folder = self.project / "Library/Sources/Components"
        self.title = self.folder / "Title.swift"

    def build(self, *, cold=False, expect_failure=False, configured=True, flags=()):
        data = self.data if not cold else Path(tempfile.mkdtemp(dir=self.work))
        command = [ROOT / "bin/rapid", "build", "-project", "Counter.xcodeproj", "-scheme", "Counter",
                   "-derivedDataPath", data, "-jobs", "4", "--json"]
        if configured:
            command.extend(["--config", "rapid.json"])
        command.extend(flags)
        if cold:
            command.append("--cold")
        result = subprocess.run(command, cwd=self.project, env=self.env, capture_output=True, text=True)
        if expect_failure:
            self.assertNotEqual(result.returncode, 0)
            return result.stderr
        self.assertEqual(result.returncode, 0, result.stderr)
        return json.loads(result.stdout)

    def assert_matches_clean(self, report):
        control = self.build(cold=True)
        self.assertTrue(control["cold"])
        self.assertEqual(control["reused"], 0)
        self.assertEqual(control["imports"]["published"], 0)
        self.assertEqual(control["imports"]["offered"], 0)
        self.assertEqual(control["cache"], "miss")
        state = Path(control["product"]).parents[3] / "Rapid.noindex"
        self.assertFalse((state / "entries").exists())
        self.assertFalse(list(state.glob("cold-*")))
        self.assertTrue(json.loads((state / "events.json").read_bytes()))
        self.assertEqual(files(Path(report["product"])), files(Path(control["product"])))

    def test_fresh_consumer_reuses_only_matching_packages(self):
        base = self.build()
        expected = files(Path(base["product"]))
        producer = self.data
        state = producer / "Rapid.noindex/entries"
        before = files(state)
        flags = ("--prebuilt", str(producer))
        self.data = self.work / "consumer"
        fresh = self.build(flags=flags)
        self.assertEqual(fresh["prebuilt"], ["Components", "Model"])
        self.assertTrue(fresh["prebuilt_assets"])
        self.assertEqual(fresh["compiled_units"], ["Counter"])
        self.assertEqual(fresh["reused_links"], [])
        self.assertEqual(fresh["relinked"], ["Counter"])
        self.assertEqual(files(Path(fresh["product"])), expected)

        self.data = self.work / "edited"
        old = self.title.read_bytes()
        stamp = self.title.stat()
        self.title.write_bytes(old.replace(b"Total", b"Count"))
        os.utime(self.title, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        edited = self.build(flags=flags)
        self.assertEqual(edited["prebuilt"], ["Model"])
        self.assertEqual(edited["compiled_units"], ["Components", "Counter"])
        self.assertNotEqual(files(Path(edited["product"])), expected)
        self.assert_matches_clean(edited)
        self.assertEqual(files(state), before)

        self.title.write_bytes(old)
        self.data = self.work / "damaged"
        module = next(path.parent for path in (state / "units/modules").glob("*/receipt.json")
                      if json.loads(path.read_bytes())["module"] == "Components")
        obj = next((module / "files").glob("*.o"))
        meta = obj.stat()
        data = obj.read_bytes()
        obj.write_bytes(bytes([data[0] ^ 1]) + data[1:])
        os.utime(obj, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        self.assertIn("Damaged modules", self.build(flags=flags, expect_failure=True))
        self.assertFalse((self.data / "Build").exists())

    def test_saved_builds_match_and_reject_wrong_inputs(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(canonicalSources=True, sourceEnvironment="COUNTER_ROOT")
        config.write_text(json.dumps(settings))
        mirror = self.work / "mirror"
        (mirror / "checkouts").mkdir(parents=True)
        library = mirror / "artifacts/Lib/Lib.xcframework/Lib"
        library.parent.mkdir(parents=True)
        library.write_bytes(b"original")
        report = self.build(flags=["--export-modules", "--export-product", "--packages", str(mirror)])
        self.assertTrue(report["cold"])
        reference = files(Path(report["product"]))
        relocated = self.work / "copy with spaces"
        shutil.copytree(self.project, relocated)
        kits = {k: Path(report[k + "_kit"]) for k in ("relink", "restore")}
        self.assertFalse(list(kits["relink"].rglob("Counter.app/Counter")))
        self.assertTrue(list(kits["relink"].rglob("*.o")))

        def attempt(method, folder, *, fail=False, occupied=False, overrides=None):
            data = self.work / folder
            command = [ROOT / "bin/rapid", method, kits[method], "-project", "Counter.xcodeproj",
                       "-derivedDataPath", data, "--config=rapid.json", "--packages", mirror, "--json"]
            env = dict(self.env, **(overrides or {}))
            result = subprocess.run(command, cwd=relocated, env=env, capture_output=True, text=True)
            self.assertFalse(list((data / "Rapid.noindex").glob("reuse-*")))
            if fail:
                self.assertNotEqual(result.returncode, 0, result.stdout)
                apps = list(data.rglob("*.app"))
                if occupied:
                    self.assertEqual(len(apps), 1)
                    self.assertEqual(files(apps[0]), reference)
                else:
                    self.assertFalse(apps)
                return result.stderr
            self.assertEqual(result.returncode, 0, result.stderr)
            receipt = json.loads(result.stdout)
            self.assertFalse(receipt["cold"])
            self.assertEqual(receipt["key"], report["key"])
            self.assertEqual(receipt["compiled_units"], [])
            self.assertEqual(receipt["relinked"], ["Counter"] if method == "relink" else [])
            if method == folder == "restore":
                self.assertEqual(receipt.get("verifier"), "native")
            self.assertEqual(files(Path(receipt["product"])), reference)

        for method in kits:
            attempt(method, method)
            attempt(method, method, fail=True, occupied=True)
        attempt("restore", "retry", fail=True, overrides={"XCODE_XCCONFIG_FILE": "unrecorded"})
        stamp = library.stat()
        library.write_bytes(b"modified")
        os.utime(library, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        for method in kits:
            attempt(method, "retry", fail=True)
        library.write_bytes(b"original")
        new_config = relocated / config.name
        new_config.write_bytes(config.read_bytes() + b" ")
        attempt("restore", "retry", fail=True)
        new_config.write_bytes(config.read_bytes())
        title = relocated / self.title.relative_to(self.project)
        previous = title.read_bytes()
        title.write_bytes(previous + b"\n")
        for method in kits:
            self.assertIn("Source inputs changed", attempt(method, "retry", fail=True))
        title.write_bytes(previous)
        added = title.with_name("Extra.swift")
        added.write_text("struct Extra {}")
        attempt("restore", "retry", fail=True)
        added.unlink()
        obj = next(kits["relink"].rglob("*.o"))
        original = self.work / "object.saved"
        obj.rename(original)
        obj.symlink_to(original)
        attempt("relink", "retry", fail=True)
        obj.unlink()
        original.rename(obj)
        obj.write_bytes(b"\0" * obj.stat().st_size)
        self.assertIn("Object or resource inputs changed", attempt("relink", "retry", fail=True))
        attempt("restore", "retry")
        image = next(kits["restore"].rglob("Counter.app/Counter"))
        image.write_bytes(b"\0" * image.stat().st_size)
        self.assertIn("output differs", attempt("restore", "broken", fail=True))
        receipt = kits["restore"] / "recipe.json"
        receipt.write_bytes(receipt.read_bytes() + b"\n")
        self.assertIn("receipt changed", attempt("restore", "broken", fail=True))

    def test_restore_checks_paths_and_relocates_only_metadata(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(canonicalSources=True, sourceEnvironment="COUNTER_ROOT", sourceKey="CheckoutPath")
        settings["inputs"].append("Template.plist")
        config.write_text(json.dumps(settings))
        info = {"CheckoutPath": "original", "Label": "unchanged"}
        (self.project / "Template.plist").write_bytes(plistlib.dumps(info))
        project = self.project / "Counter.xcodeproj/project.pbxproj"
        project.write_text(project.read_text().replace("GENERATE_INFOPLIST_FILE = YES;",
                                                       "INFOPLIST_FILE = Template.plist;"))
        report = self.build(flags=["--export-product"])
        kit = Path(report["restore_kit"])
        relocated = self.work / "new folder"
        shutil.copytree(self.project, relocated)
        common = [ROOT / "bin/rapid", "restore", kit, "-project=Counter.xcodeproj",
                  "--config", "rapid.json", "--json"]

        def run(path, *extra):
            return subprocess.run([*common, "-derivedDataPath=" + str(path), *extra], cwd=relocated,
                                  env=self.env, capture_output=True, text=True)

        for path in [kit / "other", relocated / "other", self.work / "temp/../other"]:
            self.assertNotEqual(run(path).returncode, 0)
            self.assertFalse(path.exists())
        output = self.work / "output"
        for flag in ["-configuration=Release", "-scheme=Other", "--cold", "-sdk=iphoneos", "--unknown"]:
            self.assertNotEqual(run(output, flag).returncode, 0, flag)
            self.assertFalse(list(output.rglob("*.app")))
        fresh = self.work / "fresh"
        result = run(fresh, "-scheme=Counter", "-configuration", "Debug")
        self.assertEqual(result.returncode, 0, result.stderr)
        receipt = json.loads(result.stdout)
        self.assertEqual(receipt.get("verifier"), "native")
        original = Path(report["product"])
        data = plistlib.loads((original / "Info.plist").read_bytes())
        self.assertEqual(data["CheckoutPath"], str(self.project))
        data["CheckoutPath"] = str(relocated)
        expected = files(original)
        content = plistlib.dumps(data, fmt=plistlib.FMT_BINARY)
        expected["Info.plist"] = (expected["Info.plist"][0], hashlib.sha256(content).hexdigest())
        self.assertEqual(files(Path(receipt["product"])), expected)
        previous = self.work / "existing"
        previous.mkdir()
        fallback = run(previous)
        self.assertEqual(fallback.returncode, 0, fallback.stderr)
        self.assertEqual(files(Path(json.loads(fallback.stdout)["product"])), expected)
        marker = "Rapid.noindex/Debug-iphonesimulator-Counter.app.json"
        self.assertEqual(json.loads((previous / marker).read_bytes()), json.loads((fresh / marker).read_bytes()))

    def test_split_build_matches_and_rejects_changed_sources(self):
        expected = self.build(cold=True, configured=False)
        cmd = [ROOT / "bin/rapid", "build", "--cold", "-project", "Counter.xcodeproj",
               "-scheme", "Counter", "-jobs", "4", "-derivedDataPath"]
        remote = self.work / "remote"
        local = self.work / "local"
        run = dict(cwd=self.project, env=self.env, capture_output=True, timeout=90)
        send = subprocess.run([*cmd, remote, "--send-objects"], **run)
        self.assertEqual(send.returncode, 0, send.stderr)
        self.assertFalse(list(remote.rglob("*.app")))
        self.assertFalse(list(remote.rglob("cold-*")))

        def collect(data):
            return subprocess.run([*cmd, local, "--receive-objects", "--json"], input=data, **run)

        result = collect(send.stdout)
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertTrue(report["pair"]["groups"])
        self.assertEqual(report["pair"]["bytes"], len(send.stdout))
        product = Path(report["product"])
        baseline = files(Path(expected["product"]))
        self.assertEqual(files(product), baseline)

        for packet in (send.stdout[:-1], send.stdout + b"x"):
            self.assertNotEqual(collect(packet).returncode, 0)
            self.assertEqual(files(product), baseline)
        self.title.write_text(self.title.read_text() + "\n// A different source revision\n")
        rejected = collect(send.stdout)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn(b"Different build inputs", rejected.stderr)
        self.assertEqual(files(product), baseline)
        self.assertFalse(list(local.rglob("cold-*")))

    def test_object_bytes_match_across_fresh_output_directories(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["incremental"] = []
        config.write_text(json.dumps(settings))

        def compile_fresh(name):
            self.data = self.work / name
            result = self.build()
            self.assertEqual(result["reused"], 0)
            root = self.data / "Rapid.noindex/entries/units/modules"
            objects = {}
            for receipt in root.glob("*/receipt.json"):
                entry = json.loads(receipt.read_bytes())
                for path in (receipt.parent / "files").glob("*.o"):
                    key = entry["module"], path.name
                    self.assertNotIn(key, objects)
                    objects[key] = hashlib.sha256(path.read_bytes()).hexdigest()
            self.assertGreaterEqual(sum(k == "Components" for k, _ in objects), 3)
            self.assertTrue(any(k == "Model" for k, _ in objects))
            return objects, files(Path(result["product"]))

        self.assertEqual(compile_fresh("first"), compile_fresh("other folder"))

    def test_constant_file_reuses_only_unchanged_objects(self):
        config = self.project / "rapid.json"
        doc = json.loads(config.read_bytes())
        doc["incremental"] = []
        metrics = self.folder / "Metrics.swift"
        normal = json.dumps(doc)
        doc["constantFiles"] = {"Components": str(metrics.relative_to(self.project))}
        config.write_text(json.dumps(doc))
        first = self.build()
        self.assertEqual(first["constant_files"]["Components"], "prepared")
        original = files(Path(first["product"]))
        stamp = metrics.stat()
        metrics.write_text(metrics.read_text().replace("12", "18"))
        os.utime(metrics, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        changed = self.build()
        self.assertEqual(changed["constant_files"]["Components"], "reused siblings")
        self.assertEqual(changed["compiled_units"], ["Components"])
        self.assertNotEqual(original["Counter"], files(Path(changed["product"]))["Counter"])
        events = json.loads((self.data / "Rapid.noindex/events.json").read_bytes())
        work = [row["job"] for row in events if row["job"].startswith("Components.")]
        self.assertEqual(work, ["Components.constants"])
        # The control uses the original, unprojected compiler path.
        config.write_text(normal)
        self.assert_matches_clean(changed)
        config.write_text(json.dumps(doc))
        self.title.write_text('func title() -> String { "New label" }\n')
        sibling = self.build()
        self.assertEqual(sibling["constant_files"]["Components"], "prepared")
        self.assert_matches_clean(sibling)
        metrics.write_text(metrics.read_text().replace("18", "20 + 1"))
        general = self.build()
        self.assertEqual(general["constant_files"], {})
        self.assert_matches_clean(general)

    def test_constant_file_and_incremental_batches_use_distinct_objects(self):
        config = self.project / "rapid.json"
        metrics = self.folder / "Metrics.swift"
        settings = json.loads(config.read_bytes())
        settings["incrementalBatches"] = {"Components": 2}
        plain = metrics.read_text()
        original = self.title.read_text()
        for virtual in (False, True):
            with self.subTest(virtual=virtual):
                self.data = self.work / f"derived-{virtual}"
                metrics.write_text(plain)
                self.title.write_text(original)
                settings["canonicalSources"] = virtual
                if virtual:
                    settings["sourceEnvironment"] = "COUNTER_ROOT"
                normal = json.dumps(settings)
                projected = json.dumps(dict(settings, constantFiles={
                    "Components": str(metrics.relative_to(self.project))
                }))
                config.write_text(projected)
                first = self.build()
                self.assertEqual(first["incremental"]["Components"]["compiled"], 3)
                self.assertEqual(first["constant_files"]["Components"], "prepared")
                self.title.write_text(original.replace("Total", "Count"))
                edited = self.build()
                self.assertLess(edited["incremental"]["Components"]["compiled"], 3)
                previous = files(Path(edited["product"]))
                config.write_text(normal)
                self.assert_matches_clean(edited)

                config.write_text(projected)
                stamp = metrics.stat()
                metrics.write_text(plain.replace("12", "18"))
                os.utime(metrics, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
                literal = self.build()
                self.assertEqual(literal["constant_files"]["Components"], "reused siblings")
                self.assertNotIn("Components", literal["incremental"])
                self.assertNotEqual(previous["Counter"], files(Path(literal["product"]))["Counter"])
                config.write_text(normal)
                self.assert_matches_clean(literal)

                config.write_text(projected)
                self.title.write_text(original.replace("Total", "Items"))
                after = self.build()
                self.assertEqual(after["incremental"]["Components"]["compiled"], 3)
                config.write_text(normal)
                self.assert_matches_clean(after)

    def test_catalog_edit_preserves_code_and_checks_the_full_archive(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        catalog = self.folder / "Artwork.xcassets"
        settings["resourceOnlyCatalog"] = str(catalog.relative_to(self.project))
        config.write_text(json.dumps(settings))
        manifest = self.project / "Library/Package.swift"
        manifest.write_text(manifest.read_text().replace(
            "swiftSettings:", 'resources: [.process("Artwork.xcassets")], swiftSettings:'))
        item = catalog / "Pin.imageset"
        item.mkdir(parents=True)
        info = dict(info=dict(version=1, author="test"))
        (catalog / "Contents.json").write_text(json.dumps(info))
        (item / "Contents.json").write_text(json.dumps(dict(info, images=[dict(filename="Pin.svg", idiom="universal")])))
        art = item / "Pin.svg"
        svg = '<svg xmlns="http://www.w3.org/2000/svg" width="20" height="20"><rect width="8" height="16"/></svg>'
        art.write_text(svg)
        initial = self.build()
        app = Path(initial["product"])
        values = files(app)
        self.assertIsNone(initial["updated_catalog"])
        before = art.stat()
        art.write_text(svg.replace('width="8"', 'width="9"'))
        os.utime(art, ns=(before.st_atime_ns, before.st_mtime_ns))
        refreshed = self.build()
        self.assertEqual(refreshed["updated_catalog"], "Components")
        self.assertTrue(refreshed["reused_product"])
        self.assertEqual(refreshed["compiled_units"], [])
        self.assertEqual(refreshed["relinked"], [])
        self.assertEqual(refreshed["reused_links"], ["Counter"])
        after = files(app)
        self.assertEqual(set(after), set(values))
        self.assertEqual([k for k in after if values[k] != after[k]], ["Library_Components.bundle/Assets.car"])
        self.assert_matches_clean(refreshed)
        self.title.write_text('func title() -> String { "Edited" }')
        edited = self.build()
        self.assertEqual(edited["updated_catalog"], "Components")
        self.assertFalse(edited.get("reused_product"))
        self.assertIn("Components", edited["compiled_units"])
        self.assertEqual(edited["relinked"], ["Counter"])
        self.assert_matches_clean(edited)
        cache = self.data / "Rapid.noindex/entries/units/catalogs"
        archive, = cache.glob("*/files/Assets.car")
        good = archive.read_bytes()
        archive.write_bytes(good[:-1])
        expected = files(app)
        self.title.write_text('func title() -> String { "Another edit" }')
        self.assertIn("Damaged catalogs", self.build(expect_failure=True))
        self.assertEqual(files(app), expected)
        archive.write_bytes(good)
        item.rename(item.with_name("Flag.imageset"))
        renamed = self.build()
        self.assertIsNone(renamed["updated_catalog"])
        self.assertIn("Components", renamed["compiled_units"])
        self.assert_matches_clean(renamed)

    def test_edits_keep_matching_the_clean_product(self):
        first = self.build()
        self.assertEqual(self.build()["cache"], "local")
        old = files(Path(first["product"]))
        for label in ("Count", "Tally"):
            meta = self.title.stat()
            self.title.write_text('func title() -> String {\n    "' + label + '"\n}\n')
            self.assertEqual(self.title.stat().st_size, meta.st_size)
            os.utime(self.title, ns=(meta.st_atime_ns, meta.st_mtime_ns))
            edited = self.build()
            self.assertEqual(edited["incremental"]["Components"]["compiled"], 1, edited)
            self.assertTrue(edited["asset_hit"])
            self.assertEqual(edited["imports"]["offered"], first["imports"]["published"])
            self.assertEqual(edited["relinked"], ["Counter"])
            self.assertEqual(edited["compiled_units"], ["Components"])
            current = files(Path(edited["product"]))
            self.assertNotEqual(current["Counter"], old["Counter"])
            old = current
            self.assert_matches_clean(edited)
            self.assertEqual(self.build()["cache"], "local")
        # An existing caller now relies on a new default argument.
        self.title.write_text('func title(_ value: String = "Totals") -> String { value }\n')
        updated = self.build()
        self.assertIn("Components", updated["compiled_units"])
        self.assert_matches_clean(updated)
        self.title.rename(self.folder / "Heading.swift")
        renamed = self.build()
        self.assertEqual(renamed["cache"], "miss")
        self.assert_matches_clean(renamed)

    def test_virtual_sources_keep_incremental_file_literals_stable(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(canonicalSources=True, sourceEnvironment="COUNTER_ROOT")
        settings["batches"]["Components"] = 3

        def executable(report):
            binary = (Path(report["product"]) / "Counter").read_bytes()
            self.assertIn(b"/^src/Sources/Components/Title.swift", binary)
            self.assertNotIn(os.fsencode(self.project), binary)
            return binary

        for early in (False, True):
            with self.subTest(early=early):
                settings["earlyPrimary"] = early
                config.write_text(json.dumps(settings))
                self.title.write_text('func title() -> String { #filePath + "1" }\n')
                before = executable(self.build())
                self.title.write_text('func title() -> String { #filePath + "2" }\n')
                edited = self.build()
                self.assertNotEqual(before, executable(edited))
                job = edited["incremental"]["Components"]
                self.assertEqual(job["compiled"], 1)
                self.assertEqual(job["early"], early)
                self.assert_matches_clean(edited)

    def test_early_link_does_not_suppress_client_rebuilds(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["earlyLink"] = True
        config.write_text(json.dumps(settings))
        self.assertEqual(self.build()["early_links"], [])
        self.title.write_text('func title() -> String { "Second" }\n')
        edited = self.build()
        self.assert_matches_clean(edited)
        self.title.write_text('func title() -> String { "Third" }\npublic let newValue = 12\n')
        changed = self.build()
        self.assertIn("Counter", changed["compiled_units"])
        self.assertEqual(changed["early_links"], [])
        self.assert_matches_clean(changed)

    def test_proposed_object_requires_confirmed_compiler_bytes(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(earlyLink=True, earlyPrimary=True, predictObjects=["Components"])
        config.write_text(json.dumps(settings))
        first = 'func title() -> String { "Headline for this view" }\n'
        self.title.write_text(first)
        self.assertEqual(self.build()["early_links"], [])
        self.title.write_text(first.replace("Headline", "Title"))
        edited = self.build()
        self.assertEqual(edited["incremental"]["Components"]["compiled"], 1)
        events = json.loads((self.data / "Rapid.noindex/events.json").read_bytes())
        self.assertIn("Counter.proposal", [e["job"] for e in events])
        self.assertIn("Counter", edited["early_links"])
        self.assert_matches_clean(edited)

        # A literal edit can also change a source-location expression on the
        # same line. A link built from the literal change alone is incorrect.
        line = first.rstrip() + "; func marker() -> Int { #column }\n"
        self.title.write_text(line)
        self.build()
        self.title.write_text(line.replace("Headline", "Title"))
        changed = self.build()
        events = json.loads((self.data / "Rapid.noindex/events.json").read_bytes())
        self.assertIn("Counter.proposal", [e["job"] for e in events])
        self.assertIn("Counter.link", [e["job"] for e in events])
        self.assertNotIn("Counter", changed["early_links"])
        self.assert_matches_clean(changed)

        baseline = files(Path(changed["product"]))
        self.title.write_text('func title() -> String { "Broken" \n')
        self.build(expect_failure=True)
        self.assertEqual(files(Path(changed["product"])), baseline)
        self.title.write_text('func title() -> String { String(84) }\n')
        normal = self.build()
        self.assert_matches_clean(normal)

    def test_early_primary_keeps_dependency_scheduling_and_recovers(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["earlyPrimary"] = True
        settings["batches"]["Components"] = 3
        config.write_text(json.dumps(settings))
        first = self.build()
        self.assertFalse(first["incremental"]["Components"]["early"])
        self.title.write_text('func title() -> String { "Revised" }\n')
        edited = self.build()
        self.assertTrue(edited["incremental"]["Components"]["early"], edited)
        self.assertEqual(edited["incremental"]["Components"]["compiled"], 1)
        self.assert_matches_clean(edited)
        product = Path(edited["product"])
        before = files(product)
        self.title.write_text("func title() -> String {")
        self.assertIn("diagnostics", self.build(expect_failure=True))
        self.assertEqual(files(product), before)
        self.assertFalse((self.data / "Rapid.noindex/entries/txn-active").exists())

        self.title.write_text('func title(_ n: Int = 7) -> String { "Value \\(n)" }\n')
        updated = self.build()
        self.assertTrue(updated["incremental"]["Components"]["early"], updated)
        self.assertGreater(updated["incremental"]["Components"]["compiled"], 1)
        self.assert_matches_clean(updated)

        self.title.write_text('func title() -> String { "Multiple" }\n')
        other = next(p for p in self.folder.glob("*.swift") if "enum Metrics" in p.read_text())
        other.write_text(other.read_text().replace("= 12", "= 18"))
        multiple = self.build()
        self.assertFalse(multiple["incremental"]["Components"]["early"])
        self.assert_matches_clean(multiple)

    def test_early_primary_opaque_change_matches_clean_app(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["earlyPrimary"] = True
        settings["batches"]["Components"] = 3
        config.write_text(json.dumps(settings))
        self.title.write_text('func title() -> String { label().description }\n')
        helper = self.folder / "Label.swift"
        helper.write_text('func label() -> some CustomStringConvertible { 42 }\n')
        initial = self.build()
        before = files(Path(initial["product"]))
        helper.write_text('func label() -> some CustomStringConvertible { "A longer label here" }\n')
        edited = self.build()
        self.assertTrue(edited["incremental"]["Components"]["early"], edited)
        self.assertNotEqual(before["Counter"], files(Path(edited["product"]))["Counter"])
        self.assert_matches_clean(edited)

    def test_partitioned_interface_matches_an_independent_build(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(incrementalBatches={"Components": 2}, canonicalSources=True,
                        sourceEnvironment="COUNTER_ROOT")
        config.write_text(json.dumps(settings))
        helper = self.folder / "Label.swift"
        helper.write_text("func label() -> some CustomStringConvertible { 42 }\n")
        self.title.write_text("func title() -> String { label().description }\n")
        single = files(Path(self.build(cold=True)["product"]))
        settings["interfaceParts"] = {"Components": 3}
        config.write_text(json.dumps(settings))
        first = self.build()
        self.assertEqual(single, files(Path(first["product"])))
        events = json.loads((self.data / "Rapid.noindex/events.json").read_bytes())
        phases = {e["job"]: e for e in events if e["job"].startswith("Components.")}
        merged = phases["Components.merge"]["start"]
        for part in range(3):
            job = phases[f"Components.part{part}"]
            self.assertLessEqual(job["start"] + job["seconds"], merged)
        helper.write_text('func label() -> some CustomStringConvertible { "changed" }\n')
        edited = self.build()
        self.assertNotEqual(single["Counter"], files(Path(edited["product"]))["Counter"])
        self.assert_matches_clean(edited)
        # An invalid edit cannot replace the prior product or poison the next merge.
        before = files(Path(edited["product"]))
        helper.write_text("func label() -> MissingType { 0 }\n")
        self.build(expect_failure=True)
        self.assertEqual(before, files(Path(edited["product"])))
        helper.write_text("func label() -> some CustomStringConvertible { 93 }\n")
        recovered = self.build()
        self.assert_matches_clean(recovered)
        del settings["interfaceParts"]
        config.write_text(json.dumps(settings))
        self.assert_matches_clean(recovered)

    def test_partitioned_interface_invalidates_default_argument_clients(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["interfaceParts"] = {"Components": 2}
        config.write_text(json.dumps(settings))
        option = self.folder / "Size.swift"
        option.write_text("public func size(_ value: Double = 11) -> Double { value }\n")
        entry = self.project / "App/Entry.swift"
        entry.write_text(entry.read_text().replace("CounterView()", "CounterView().padding(size())"))
        first = self.build()
        before = files(Path(first["product"]))
        option.write_text("public func size(_ value: Double = 17) -> Double { value }\n")
        edited = self.build()
        self.assertIn("Counter", edited["compiled_units"])
        self.assertNotEqual(before["Counter"], files(Path(edited["product"]))["Counter"])
        self.assert_matches_clean(edited)

    def test_rebuild_same_batch_on_opaque_changes_and_check_clean_output(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings.update(incrementalBatches={"Components": 2}, canonicalSources=True,
                        sourceEnvironment="COUNTER_ROOT", earlyPrimary=True)
        config.write_text(json.dumps(settings))
        # Keep caller and callee in the same size class, between the two other inputs.
        pad = "// " + " " * 100 + "\n"
        self.title.write_text(pad + 'func title() -> String { label().description }\n')
        helper = self.folder / "Label.swift"
        helper.write_text(pad + 'func label() -> some CustomStringConvertible { 42 }\n')
        initial = self.build()
        self.assertEqual(initial["incremental"]["Components"]["compiled"], 4)
        before = files(Path(initial["product"]))
        stamps = helper.stat()
        helper.write_text(pad + 'func label() -> some CustomStringConvertible { "a new label" }\n')
        os.utime(helper, ns=(stamps.st_atime_ns, stamps.st_mtime_ns))
        edited = self.build()
        self.assertEqual(edited["incremental"]["Components"]["compiled"], 2)
        self.assertFalse(edited["incremental"]["Components"]["early"])
        after = files(Path(edited["product"]))
        self.assertNotEqual(before["Counter"], after["Counter"])
        self.assert_matches_clean(edited)
        helper.write_text(pad + 'func label() -> some CustomStringConvertible { \n')
        self.assertIn("diagnostics", self.build(expect_failure=True))
        self.assertEqual(files(Path(edited["product"])), after)
        helper.write_text(pad + 'func label() -> some CustomStringConvertible { 21 }\n')
        repaired = self.build()
        self.assertEqual(repaired["incremental"]["Components"]["compiled"], 2)
        self.assert_matches_clean(repaired)

    def test_batch_dependency_change_and_multiple_edits_match_clean_output(self):
        config = self.project / "rapid.json"
        settings = json.loads(config.read_bytes())
        settings["incrementalBatches"] = {"Components": 2}
        config.write_text(json.dumps(settings))
        # The caller is in a different batch. A signature change dirties both groups.
        pad = "// " + " " * 100 + "\n"
        self.title.write_text(pad + 'func title() -> String { "Before" }\n')
        self.build()
        self.title.write_text(pad + 'func title(_ n: Int = 3) -> String { "Version \\(n)" }\n')
        updated = self.build()
        self.assertGreaterEqual(updated["incremental"]["Components"]["compiled"], 3)
        self.assert_matches_clean(updated)
        self.title.write_text(pad + 'func title() -> String { "Multiple" }\n')
        other = self.folder / "Metrics.swift"
        other.write_text(other.read_text().replace("= 12", "= 19"))
        self.assert_matches_clean(self.build())

    def test_package_changes_cannot_hit_even_with_restored_mtime(self):
        mirror = self.work / "mirror"
        checkout = mirror / "checkouts/Lib"
        binary = mirror / "artifacts/Lib/Lib.xcframework/Lib"
        checkout.mkdir(parents=True)
        binary.parent.mkdir(parents=True)
        (checkout / ".gitignore").write_text("generated.h\n")
        inputs = [checkout / "File.swift", checkout / "generated.h", binary]
        for path in inputs:
            path.write_bytes(b"before")
        flags = ["--packages=" + str(mirror), "--config=rapid.json"]
        first = self.build(flags=flags)
        repeated = self.build(flags=flags)
        self.assertEqual(repeated["cache"], "local")
        self.assertEqual(repeated["build_service"], "unused")
        for path in inputs:
            stamp = path.stat()
            path.write_bytes(b"marked")
            os.utime(path, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
            edited = self.build(flags=flags)
            self.assertEqual(edited["cache"], "miss", str(path))
            self.assertNotEqual(edited["key"], first["key"])
            self.assertIn("Components", edited["compiled_units"])
            first = edited
        # Moving bytes between paths without writing them must invalidate a direct hit.
        renamed = binary.with_name("Renamed")
        binary.rename(renamed)
        moved = self.build(flags=flags)
        self.assertEqual(moved["cache"], "miss")
        self.assertNotEqual(moved["key"], first["key"])
        self.assertEqual(self.build(flags=flags)["build_service"], "unused")
        renamed.unlink()
        deleted = self.build(flags=flags)
        self.assertEqual(deleted["cache"], "miss")
        self.assertNotEqual(deleted["key"], moved["key"])
        (self.project / "rapid.json").write_text("{}")
        self.build(flags=flags, expect_failure=True)

    def test_failed_build_leaves_published_app_alone(self):
        product = Path(self.build()["product"])
        expected = files(product)
        self.title.write_text("func title(\n")
        for cold in (False, True):
            error = self.build(cold=cold, expect_failure=True)
            self.assertIn("diagnostics", error)
            log = Path(error.strip().split(", see ")[-1])
            self.assertTrue(log.is_relative_to(self.work))
            self.assertIn("error:", log.read_text())
            if cold:
                self.assertEqual(log.parent.parent.name, "Rapid.noindex")
                self.assertFalse(list(log.parent.parent.glob("cold-*")))
        self.assertEqual(files(product), expected)
        self.assertFalse((self.data / "Rapid.noindex/entries/txn-active").exists())
        self.title.write_text('func title() -> String { "Repaired" }\n')
        edited = self.build()
        self.assertEqual(edited["incremental"]["Components"]["compiled"], 1)
        self.assert_matches_clean(edited)

    def test_repair_cache_without_trusting_or_overwriting_modified_products(self):
        first = self.build()
        app = Path(first["product"])
        expected = files(app)
        root = self.data / "Rapid.noindex/entries"
        relative = Path("app/products") / first["key"] / "Counter.app/Counter"
        (root / relative).write_bytes(b"damaged")
        self.assertIn("Damaged", self.build(expect_failure=True))
        self.assertEqual(files(app), expected)
        result = self.build(flags=["--repair"])
        old = Path(result["quarantine"]) / "entries" / relative
        self.assertEqual(old.read_bytes(), b"damaged")
        self.assertEqual(files(app), expected)
        self.assertEqual(result["reused"], 0)
        self.assertEqual(self.build()["cache"], "local")
        (app / "Counter").write_bytes(b"user edit")
        self.assertIn("changed outside", self.build(flags=["--repair"], expect_failure=True))
        self.assertEqual((app / "Counter").read_bytes(), b"user edit")

    def test_single_group_has_one_frontend_and_checked_outputs(self):
        settings = self.project / "rapid.json"
        config = json.loads(settings.read_bytes())
        config["incremental"] = []
        config["batches"]["Components"] = 1
        settings.write_text(json.dumps(config))
        first = self.build()
        events = self.data / "Rapid.noindex/entries/events.json"

        def compiles():
            return [e["job"] for e in json.loads(events.read_bytes())
                    if e["job"].startswith("Components.")]

        self.assertEqual(compiles(), ["Components.0"])
        initial = files(Path(first["product"]))
        self.title.write_text('func title() -> String { "Changed" }\n')
        updated = self.build()
        self.assertEqual(compiles(), ["Components.0"])
        self.assertNotEqual(initial["Counter"], files(Path(updated["product"]))["Counter"])
        self.assert_matches_clean(updated)
        self.assertEqual(self.build()["cache"], "local")
        self.title.write_text('func title(_ n: Int = 7) -> String { "Changed \\(n)" }\n')
        changed_api = self.build()
        self.assertEqual(compiles(), ["Components.0"])
        self.assert_matches_clean(changed_api)

    def test_recent_requires_every_source_byte_and_member(self):
        self.build()
        cache = self.data / "Rapid.noindex"
        request = json.loads((cache / "recent.json").read_bytes())["request"]

        def matches():
            process = subprocess.run([ROOT / ".build/recent", request["driver"], *request["args"]],
                                     cwd=self.project, env=self.env, capture_output=True)
            if process.returncode:
                return False
            self.assertEqual(json.loads(process.stdout)["cache"], "local")
            return True

        original = self.title.read_bytes()
        stamp = self.title.stat()
        self.assertTrue(matches())
        self.title.write_bytes(b"!" + original[1:])
        os.utime(self.title, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        self.assertFalse(matches())
        # Even a receipt timestamp in the future cannot hide a content change.
        receipt = cache / "recent.json"
        meta = receipt.stat()
        os.utime(receipt, ns=(meta.st_atime_ns, meta.st_mtime_ns + 60_000_000_000))
        self.assertFalse(matches())
        os.utime(receipt, ns=(meta.st_atime_ns, meta.st_mtime_ns))
        self.title.write_bytes(original)
        self.assertTrue(matches())
        extra = self.folder / "Extra.swift"
        extra.write_bytes(original)
        self.assertFalse(matches())
        extra.unlink()
        outside = self.work / "Elsewhere.swift"
        self.title.rename(outside)
        self.assertFalse(matches())
        self.title.symlink_to(outside)
        self.assertFalse(matches())
        self.title.unlink()
        outside.rename(self.title)
        ignored = self.folder / ".build"
        ignored.mkdir()
        (ignored / "Scratch.swift").write_bytes(b"")
        self.assertTrue(matches())

    def test_transitive_local_package_is_a_checked_input(self):
        package = self.project / "Shared/Names"
        source = package / "Sources/Names/Title.swift"
        source.parent.mkdir(parents=True)
        source.write_text('public func label() -> String { "Total" }\n')
        (package / "Package.swift").write_text("""// swift-tools-version: 6.2
import PackageDescription
let package = Package(name: "Names", platforms: [.iOS(.v26)],
    products: [.library(name: "Names", targets: ["Names"])],
    targets: [.target(name: "Names")])
""")
        parent = self.project / "Library/Package.swift"
        parent.write_text(parent.read_text().replace(
            "    targets: [", '    dependencies: [.package(path: "../Shared/Names")],\n    targets: ['
        ).replace('dependencies: ["Model"]', 'dependencies: ["Model", "Names"]'))
        self.title.write_text("import Names\nfunc title() -> String { label() }\n")
        self.assertIn("Unlisted compiler input", self.build(expect_failure=True))
        first = self.build(configured=False)
        before = files(Path(first["product"]))
        (package.parent / "Unrelated.swift").write_text("unrelated")
        self.assertEqual(self.build(configured=False)["build_service"], "unused")

        stamp = source.stat()
        source.write_text(source.read_text().replace("Total", "Count"))
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
        edit = self.build(configured=False)
        self.assertNotEqual(first["key"], edit["key"])
        self.assertIn("Names", edit["compiled_units"])
        after = files(Path(edit["product"]))
        self.assertNotEqual(before["Counter"], after["Counter"])
        self.assertEqual(after, files(Path(self.build(configured=False, cold=True)["product"])))
        self.assertEqual(self.build(configured=False)["build_service"], "unused")

    def test_automatic_project_discovery(self):
        first = self.build(configured=False)
        self.assertEqual(first["source_count"], 5)
        self.assertEqual(self.build(configured=False)["build_service"], "unused")
        cache = self.data / "Rapid.noindex"
        proof = cache / "recent.json"
        record = json.loads(proof.read_bytes())
        linker = next(key for key in record["tools"] if key.endswith("/bin/ld"))
        record["tools"][linker][-1] -= 1
        proof.write_text(json.dumps(record))
        (cache / "recent.sha256").write_text(json.dumps(hashlib.sha256(proof.read_bytes()).hexdigest()))
        # The fast verifier rejects a stale tool even if the proof is internally consistent.
        self.assertEqual(self.build(configured=False)["build_service"], "denied")
        self.assertEqual(self.build(configured=False)["build_service"], "unused")


if __name__ == "__main__":
    unittest.main(verbosity=2)
