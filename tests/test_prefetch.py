"""SDK imports can overlap package evaluation only in a new compiler workspace."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from native_packages import MANIFEST_WORKERS
from native_tools import Tools
from prefetch import framework_probes, prefetch
from schedule import warm_sdk
from sdk_cache import ImportStore
from workspace import transaction


class PrefetchTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.state = Path(tmp.name).resolve()
        self.lock = self.state / "Example.xcodeproj/project.xcworkspace/xcshareddata/swiftpm/Package.resolved"
        self.lock.parent.mkdir(parents=True)
        self.lock.write_text('{"pins":[{}]}')
        common = {"IPHONEOS_DEPLOYMENT_TARGET": "17.1", "SWIFT_VERSION": "6.0"}
        app = SimpleNamespace(settings=dict(common, SWIFT_TREAT_WARNINGS_AS_ERRORS="YES"), extension=False)
        child = SimpleNamespace(settings=common, extension=True)
        self.project = SimpleNamespace(dir=self.state / "Example.xcodeproj", packages={"local"},
                                       entries={"Main": app, "Share": child, "Send": child})
        self.runs = []
        self.tool = SimpleNamespace(state=self.state, release=False, destination="simulator",
                                    run=lambda name, flags, log: self.runs.append((name, flags)),
                                    sdk_modules=lambda path: path.write_text("[]"),
                                    swift=lambda name, v, empty, sdk, pcm: ["-c", "{sources}", v, empty, sdk, pcm])

    def test_work_really_overlaps_and_uses_ordinary_cache(self):
        running = threading.Event()
        release = threading.Event()

        def record(name, flags, log):
            running.set()
            self.assertTrue(release.wait(10))
            self.runs.append((name.split(".")[1], flags))

        self.tool.run = record
        with transaction(self.state) as work:
            with prefetch(self.tool, self.project, work, MANIFEST_WORKERS + 3):
                self.assertTrue(running.wait(10))
                release.set()
            self.assertTrue(self.tool.prefetched)
            self.assertEqual(len(self.runs), 3)
            for kind, flags in self.runs:
                self.assertIn(work / "pcm", flags)
                self.assertIn("-typecheck", flags)
                self.assertEqual(flags[2], "17.1")
                self.assertEqual(flags[flags.index("-swift-version") + 1], "6")
                self.assertEqual("-DSWIFT_PACKAGE" in flags, kind == "package")
                self.assertEqual("-application-extension" in flags, kind == "extension")
                self.assertEqual("-warnings-as-errors" in flags, kind != "extension")
            store = ImportStore(self.state, ["fixture"])
            self.assertEqual(store.open(work / "pcm", populate=False, prefetched=True), [])
            self.assertEqual(store.offered, 0)
            self.assertEqual(store.cache, work / "pcm")

    def test_existing_state_and_small_pools_do_not_warm(self):
        with transaction(self.state) as work:
            for jobs in (1, MANIFEST_WORKERS, MANIFEST_WORKERS + 2):
                with prefetch(self.tool, self.project, work, jobs):
                    pass
            for directory in ("imports", "manifests"):
                (self.state / directory).mkdir()
                with prefetch(self.tool, self.project, work, 18):
                    pass
                (self.state / directory).rmdir()
            self.lock.unlink()
            with prefetch(self.tool, self.project, work, 18):
                pass
            self.assertFalse(self.tool.prefetched)
            self.assertFalse(self.runs)
            self.assertFalse((work / "pcm").exists())

    def test_probe_failure_discards_the_transaction(self):
        def fail(*args):
            raise ValueError("Missing framework")

        self.tool.run = fail
        with self.assertRaisesRegex(ValueError, "Missing framework"):
            with transaction(self.state) as work, prefetch(self.tool, self.project, work, 18):
                pass
        self.assertFalse(work.exists())
        self.assertFalse(self.tool.prefetched)

    def test_retire_only_private_import_clones_and_keep_statistics(self):
        def store():
            return ImportStore(self.state, ["fixture"])

        with transaction(self.state) as work:
            writer = store()
            writer.open(work / "pcm", populate=True)
            module = writer.cache / "context/Widget.pcm"
            module.parent.mkdir()
            module.write_bytes(b"compiled")
            writer.retire_clone()
            self.assertEqual(writer.finish()["published"], 1)
        with transaction(self.state) as work:
            reader = store()
            self.assertEqual(reader.open(work / "pcm", populate=False), [])
            self.assertEqual(module.read_bytes(), b"compiled")
            module.with_name("Extra.pcm").write_bytes(b"generated")
            reader.retire_clone()
            reader.retire_clone()
            self.assertFalse(reader.cache.exists())
            self.assertEqual(reader.finish()["offered"], 1)
            self.assertEqual(reader.finish()["generated_pcm"], 1)
            self.assertEqual(reader.finish()["published"], 0)
            self.assertEqual(list(reader.validate()["files"]), ["context/Widget.pcm"])
        with transaction(self.state) as work:
            overlay = store()
            self.assertIn("-vfsoverlay", overlay.open(work / "alternate", populate=False))
            overlay.retire_clone()
            self.assertTrue(overlay.cache.is_dir())
            self.assertEqual(overlay.finish()["generated_pcm"], 0)

    def test_refuse_aliases_and_late_cache_hits(self):
        store = ImportStore(self.state, ["fixture"])
        pcm = self.state / "pcm"
        pcm.symlink_to(self.state)
        with self.assertRaises(ValueError):
            store.open(pcm, populate=False, prefetched=True)
        pcm.unlink()
        pcm.mkdir()
        store.source.mkdir()
        with self.assertRaises(ValueError):
            store.open(pcm, populate=False, prefetched=True)


class FrameworkTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name).resolve()
        self.module = self.root / "Metrics.framework/Modules/Metrics.swiftmodule"
        self.module.mkdir(parents=True)
        self.file = self.module / "arm64-vendor-ios-simulator.swiftinterface"
        self.file.touch()
        self.compiler = SimpleNamespace(
            tool=SimpleNamespace(release=False, destination="simulator"),
            graph=SimpleNamespace(packages=SimpleNamespace(packages=self.root / "mirror")),
            nodes={"Metrics": SimpleNamespace(language="binary", framework=lambda _: self.module.parents[1]),
                   "Data": SimpleNamespace(language="swift")},
            modules={key: SimpleNamespace(dependencies=["Data", "Metrics"]) for key in ("Main", "Widgets")},
            build=SimpleNamespace(args=SimpleNamespace(jobs=8), units=SimpleNamespace(hits=set(), imports=None)))

    def test_only_textual_frameworks_and_only_one_consumer(self):
        self.assertEqual(framework_probes(self.compiler), {"Main": ["Metrics"]})
        self.file.rename(self.file.with_suffix(".swiftmodule"))
        self.assertFalse(framework_probes(self.compiler))

    def test_does_not_compete_with_cached_modules_or_small_builds(self):
        c = self.compiler
        for key, value, owner in (
            ("release", True, c.tool), ("destination", "device", c.tool), ("jobs", 2, c.build.args),
            ("hits", {"Data"}, c.build.units), ("imports", SimpleNamespace(offered=4), c.build.units)
        ):
            with patch.object(owner, key, value):
                self.assertFalse(framework_probes(c))

    def test_consumer_command_is_unchanged_and_only_probe_errors_are_optional(self):
        c = self.compiler
        (self.root / "Main").mkdir()
        c.root = self.root
        c.commands = {"Main": ["swift-frontend", "-c", "{sources}", "-module-name", "Main", "-swift-version", "6"]}
        original = list(c.commands["Main"])
        c.tool = Tools.__new__(Tools)
        c.tool.events, c.tool.start, c.tool.diagnostics = [], 0, self.root / "diagnostics"
        failed = SimpleNamespace(returncode=1, stdout=b"", stderr=b"unavailable")
        with patch("native_tools.subprocess.run", return_value=failed) as execute:
            warm_sdk(c, "Main", ["Metrics"])
            invocation = execute.call_args[0][0]
            self.assertIn("-typecheck", invocation)
            self.assertIn("ImportProbe", invocation)
            self.assertEqual(invocation[-2:], ["-swift-version", "6"])
            self.assertEqual((self.root / "Main/Imports.swift").read_text(), "import Metrics\n")
            self.assertEqual(c.commands["Main"], original)
            self.assertEqual(c.tool.events[0]["exit"], 1)
            with self.assertRaisesRegex(ValueError, "Failed Main.0"):
                c.tool.run("Main.0", original, self.root / "real.log")
            failed.returncode = -9
            with self.assertRaisesRegex(ValueError, "Failed Main.imports"):
                warm_sdk(c, "Main", ["Metrics"])


if __name__ == "__main__":
    unittest.main()
