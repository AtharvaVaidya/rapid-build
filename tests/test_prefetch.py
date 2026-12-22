"""SDK imports can overlap package evaluation only in a new compiler workspace."""
from pathlib import Path
import sys
import tempfile
import threading
from types import SimpleNamespace
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from native_packages import MANIFEST_WORKERS
from prefetch import prefetch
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


if __name__ == "__main__":
    unittest.main()
