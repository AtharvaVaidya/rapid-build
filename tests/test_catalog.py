"""Resource-only edits must preserve the exact compiler and embedding inputs."""
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace as Record
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "rapid"))

from catalog import Catalog, baseline, images, inventory, owner, refresh
from inputs import atomic_json
from native_assets import Resources


class CatalogTests(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name).resolve()
        self.catalog = "Kit/Images.xcassets"
        self.node = Record(resources=[(self.root / "Kit", "process")], name="Icons", package="kit",
                           language="swift", excludes=set(), bundle="Kit_Icons")
        self.graph = Record(project=Record(entries={"App": Record(resources=[], path=Path("."))}),
                            targets={"Icons": self.node}, packages=Record(pins={}), entry={"App": ["Icons"]})
        self.build = Record(root=self.root / "work", graph=self.graph,
                            tool=Record(release=False, destination="simulator"))
        self.image = self.catalog + "/Dot.imageset/Dot.svg"
        self.units = Record(build=self.build, local=self.root, products=Record(files={self.image: "a" * 64}),
                            args=Record(cold=False, pair=None, rebuild=False), asset_key="1" * 64)
        scope = patch("catalog.ROOT", self.root)
        scope.start()
        self.addCleanup(scope.stop)

    def test_only_existing_image_bytes_can_change(self):
        for suffix in ("Dot.imageset/Contents.json", "Dot.imageset/data.swift", "Dot.dataset/x.png",
                       "other.svg", "Contents.json"):
            self.units.products.files[self.catalog + "/" + suffix] = "b" * 64
        self.assertEqual(images(self.units.products.files, self.catalog), {self.image: "a" * 64})
        for text in ("Kit", ".", "", "../Other.xcassets", "/tmp/Other.xcassets", "Kit//Other.xcassets"):
            with self.subTest(text=text), self.assertRaises(ValueError):
                inventory(self.units, text)

    def test_skip_copies_and_multiple_consumers(self):
        self.assertIs(owner(self.graph, self.catalog), self.node)
        self.assertIsNone(owner(self.graph, "Kit/en.lproj/Images.xcassets"))
        self.graph.project.entries["App"].resources = [self.root / "Kit"]
        self.assertIsNone(owner(self.graph, self.catalog))
        self.graph.project.entries["App"].resources = []
        self.graph.targets["Also"] = self.node
        self.assertIsNone(owner(self.graph, self.catalog))
        del self.graph.targets["Also"]
        self.node.resources = [(self.root / self.catalog, "copy")]
        self.assertIsNone(owner(self.graph, self.catalog))

    def test_damaged_or_unrelated_hint_cannot_select_an_archive(self):
        with patch.dict("catalog.CONFIG", resourceOnlyCatalog=self.catalog):
            pointer = self.root / "catalog.json"
            hint = baseline("2" * 64, {self.image: "b" * 64})
            atomic_json(pointer, hint)
            self.assertIsNone(Catalog(self.units, lambda *_: ("3" * 64,)).base)
            hint["files"][self.image] = "c" * 64
            atomic_json(pointer, hint)
            with self.assertRaisesRegex(ValueError, "receipt"):
                Catalog(self.units, None)
            pointer.unlink()
            pointer.symlink_to("missing.json")
            with self.assertRaisesRegex(ValueError, "pointer"):
                Catalog(self.units, None)

    def test_reference_must_have_the_original_archive_in_every_consumer(self):
        package = Path("Kit_Icons.bundle/Assets.car")
        original = self.root / "base/products" / package
        original.parent.mkdir(parents=True)
        original.write_bytes(b"baseline")
        app = self.root / "Test.app"
        plugin = Path("PlugIns/Widget.appex")
        self.graph.project.entries["Widget"] = Record(path=plugin)
        self.graph.entry["Widget"] = ["Icons"]
        c = Catalog.__new__(Catalog)
        c.base, c.units, c.module = (self.root / "base", {}), self.units, "Icons"
        c.archive = self.root / "updated"
        c.archive.write_bytes(b"replacement")
        for path in (app / package, app / plugin / package):
            path.parent.mkdir(parents=True)
            path.write_bytes(b"baseline")
        (app / plugin / package).write_bytes(b"unrelated")
        with self.assertRaisesRegex(ValueError, "Unexpected catalog"):
            c.install(app)
        for path in (app / package, app / plugin / package):
            path.write_bytes(b"baseline")
        c.install(app)
        self.assertEqual((app / package).read_bytes(), b"replacement")
        self.assertEqual((app / plugin / package).read_bytes(), b"replacement")
        self.assertEqual(original.read_bytes(), b"baseline")
        self.graph.entry = {"App": [], "Widget": []}
        with self.assertRaisesRegex(ValueError, "No catalog consumers"):
            c.install(app)

    def test_declines_changed_generated_code_and_other_resources(self):
        symbols = "GeneratedAssetSymbols.swift"
        old = self.root / "before"
        source = old / "sources/Icons" / symbols
        source.parent.mkdir(parents=True)
        source.write_bytes(b"original")
        folder = old / "products/Kit_Icons.bundle"
        folder.mkdir(parents=True)
        (folder / "Assets.car").write_bytes(b"old")
        (folder / "font").write_bytes(b"font")
        for i, (body, font, good) in enumerate([(b"extra name", b"font", False),
                                                (b"original", b"replacement", False),
                                                (b"original", b"font", True)]):
            self.build.root = self.root / str(i)

            def package(tools, node, pool):
                dest = tools.products / folder.name
                dest.mkdir()
                (dest / "font").write_bytes(font)
                (dest / "Assets.car").write_bytes(b"new")
                path = tools.root / node.name / symbols
                path.parent.mkdir(parents=True)
                path.write_bytes(body)
                return [path], []

            with patch.object(Resources, "package", package):
                result = refresh(self.build, self.node, old, [symbols])
            if good:
                self.assertEqual(result.read_bytes(), b"new")
            else:
                self.assertIsNone(result)
