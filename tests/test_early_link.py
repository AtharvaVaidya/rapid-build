"""A speculative link cannot select or restore a client module."""
from __future__ import annotations

from pathlib import Path
import subprocess
import sys
import tempfile
import time
from types import SimpleNamespace as Data
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))
from early_link import accept, attach, enabled, remember
from inputs import atomic_json
from project import CONFIG
from store import tree


class LinkTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory(prefix="early link ")
        self.addCleanup(temp.cleanup)
        root = Path(temp.name).resolve()
        enabled_config = patch.dict(CONFIG, earlyLink=True)
        enabled_config.start()
        self.addCleanup(enabled_config.stop)
        key = "a" * 64
        self.directory = root / key
        self.folder = self.directory / "files"
        self.folder.mkdir(parents=True)
        for name in ("0.o", "1.o"):
            (self.folder / name).write_bytes(name.encode())
        atomic_json(self.directory / "receipt.json", dict(key=key, kind="modules", module="App",
                                                         files=tree(self.folder)))
        self.units = Data(local=root, cutoff=True, asset_hit=True, hits={"Util"}, exports={}, restored={"App": key},
                          direct={"App": "v1", "Lib": "v1", "Util": "v1"}, driver_jobs={"Lib": ()},
                          keys={"App": "b" * 64, "Lib": "c" * 64, "Util": "d" * 64},
                          _find=lambda k, kind: root / k)
        args = Data(cold=False, pair=None, shared=None, rebuild=False)
        tool = Data(release=False, destination="simulator", events=[], start=time.monotonic())
        self.build = Data(units=self.units, args=args, tool=tool, app=root / "App.app")
        self.build.app.mkdir()
        self.spec = {"binary": "App", "units": ["App", "Lib", "Util"], "libraries": []}
        self.objects = {"App": {"a": root / "0.o", "b": root / "1.o"},
                        "Lib": {"src": root / "new.o"}, "Util": {"u": root / "hit.o"}}
        self.compiler = Data(root=root, build=self.build, tool=tool, objects=self.objects, products=root,
                             entries=["App"], constants={"Lib": True}, link_spec=lambda name: self.spec,
                             early={}, used_early=set(), package_outputs={})
        remember(self.compiler)
        self.units.direct["Lib"] = "v2"

    def jobs(self):
        jobs = {}
        attach(self.compiler, jobs, {"Lib"})
        return jobs

    def predict(self, status=0, warning=b""):
        jobs = self.jobs()
        link = jobs["prelink", "App"]
        self.assertCountEqual(link.requires, (("object", "Lib", 0), ("constants", "Lib"), ("clients", "Lib")))
        jobs["clients", "Lib"].perform()

        def run(args, **options):
            listing, image = args
            expected = [self.folder / "0.o", self.folder / "1.o", self.compiler.root / "new.o",
                        self.compiler.root / "hit.o"]
            self.assertEqual(listing.read_text().splitlines(), list(map(str, expected)))
            image.write_bytes(b"candidate")
            return subprocess.CompletedProcess(args, status, b"", warning)

        with patch("native_compile.link_command", side_effect=lambda *args: args[-2:]), \
                patch("early_link.subprocess.run", side_effect=run):
            link.perform()
        self.assertNotIn("App", self.units.hits)

    def resolve(self):
        self.objects["App"] = {"a": self.folder / "0.o", "b": self.folder / "1.o"}
        self.units.hits.add("App")

    def test_only_exact_link_inputs_in_order(self):
        self.predict()
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.resolve()
        self.assertFalse(accept(self.compiler, "App", dict(self.spec, libraries=["Other"])))
        self.objects["App"] = dict(reversed(self.objects["App"].items()))
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.resolve()
        self.units.hits.remove("App")
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.resolve()
        self.assertTrue(accept(self.compiler, "App", self.spec))
        self.assertEqual((self.build.app / "App").read_bytes(), b"candidate")
        self.assertEqual(self.compiler.used_early, {"App"})

    def test_different_client_producer_is_rejected(self):
        self.predict()
        self.units.hits.add("App")
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.assertFalse(list(self.build.app.iterdir()))

    def test_warning_retries_real_link(self):
        self.predict(warning=b"warning")
        self.assertFalse(self.compiler.early)

    def test_failure_retries_real_link(self):
        self.predict(status=1)
        self.assertFalse(self.compiler.early)

    def test_damaged_tree_never_reaches_linker(self):
        (self.folder / "0.o").write_bytes(b"bad")
        self.predict()
        self.assertFalse(self.compiler.tool.events)
        self.assertFalse(self.compiler.early)

    def test_unusable_prediction(self):
        self.units.direct["App"] = "v2"
        self.assertFalse(self.jobs())
        self.units.direct["App"] = "v1"
        (self.compiler.root / "link-inputs.json").write_text("{")
        self.assertFalse(self.jobs())
        remember(self.compiler)
        self.units.direct["Lib"] = "v3"
        self.units.exports["Lib"] = "ready"
        self.predict()
        self.assertFalse(self.compiler.tool.events)

    def propose(self, guess=b"aaaa", *, constants=False):
        if not constants:
            self.compiler.constants = {}
        self.units.products = Data(files={})
        path = self.compiler.root / "suggestion.o"
        path.write_bytes(guess)

        def supply(compiler, module, record, snapshot, proposed):
            proposed[module] = (path,)

        def invoke(args, **options):
            listing, image = args
            self.assertIn(str(path), listing.read_text().splitlines())
            image.write_bytes(b"linked")
            return subprocess.CompletedProcess(args, 0, b"", b"")

        with patch.dict(CONFIG, incremental=["Lib"], predictObjects=["Lib"]), \
                patch("object_link.predict", side_effect=supply):
            jobs = self.jobs()
            self.assertIn(("proposal", "App"), jobs["prelink", "App"].requires)
            jobs["clients", "Lib"].perform()
            jobs["suggest", "Lib"].perform()
        with patch("native_compile.link_command", side_effect=lambda *args: args[-2:]), \
                patch("early_link.subprocess.run", side_effect=invoke):
            jobs["proposal", "App"].perform()
            jobs["prelink", "App"].perform()
        self.assertIn("App", self.compiler.early)
        self.resolve()
        return self.compiler.root / "new.o"

    def test_constant_initializer_must_match_the_final_linker_input(self):
        path = self.propose(constants=True)
        actual = path.parent / "literal" / path.name
        actual.parent.mkdir()
        self.compiler.objects["Lib"]["src"] = actual
        actual.write_bytes(b"bbbb")
        self.assertFalse(accept(self.compiler, "App", self.spec))
        actual.write_bytes(b"aaaa")
        self.assertTrue(accept(self.compiler, "App", self.spec))

    def test_mismatch_drops_entire_proposal(self):
        path = self.propose()
        self.assertFalse(accept(self.compiler, "App", self.spec))
        path.write_bytes(b"aaab")
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.assertFalse(list(self.build.app.iterdir()))
        path.write_bytes(b"aaaa")
        self.units.driver_jobs.clear()
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.units.driver_jobs["Lib"] = ()
        self.assertTrue(accept(self.compiler, "App", self.spec))

    def test_correct_object_does_not_authorize_different_clients(self):
        self.propose().write_bytes(b"aaaa")
        self.units.hits.remove("App")
        self.assertFalse(accept(self.compiler, "App", self.spec))
        self.assertFalse(list(self.build.app.iterdir()))

    def test_ineligible_modes(self):
        for obj, field, value in ((self.build.tool, "release", True), (self.build.tool, "destination", "device"),
                                  (self.build.args, "shared", self.compiler.root), (self.build.args, "cold", True),
                                  (self.build.args, "pair", "send"), (self.build.args, "rebuild", True)):
            with patch.object(obj, field, value):
                self.assertFalse(self.jobs())
        with patch.dict(CONFIG, earlyLink="yes"), self.assertRaises(ValueError):
            enabled(self.build)
