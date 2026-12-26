"""Independent black-box scenarios for configurable tile sizes and stop catalog."""
import copy
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import test_build_gtfs_index as base


# S1 and S2 share the legacy 0.25-degree tile; the finer grid must separate them.
STOPS = [
    ["S1", "1001", "Test west", "32.01", "34.76"],
    ["S2", "1002", "Test near east", "32.10", "34.80"],
    ["S3", "1001", "Test far east", "32.26", "35.01"],
]
COARSE_TILES = {"S1": "128_139", "S2": "128_139", "S3": "129_140"}
FINE_TILES = {"S1": "512_556", "S2": "513_556", "S3": "516_560"}


class GtfsIndexGranularityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "synthetic.zip"
        self.out = self.root / "out"
        tables = copy.deepcopy(base.TABLES)
        tables["stops.txt"] = [tables["stops.txt"][0]] + STOPS
        base.BuildGtfsIndexTest.write_zip(self.source, tables)

    def invoke(self, *args):
        return subprocess.run(
            [sys.executable, str(base.BUILDER), str(self.source), str(self.out),
             "--generated-at", base.GENERATED, *args],
            cwd=base.ROOT, capture_output=True, text=True, timeout=60,
        )

    def build(self, *args):
        result = self.invoke(*args)
        self.assertEqual(0, result.returncode, result.stderr or result.stdout)
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    def snapshot(self):
        return {str(p.relative_to(self.out)): p.read_bytes()
                for p in self.out.rglob("*") if p.is_file()}

    def assert_catalog(self, manifest, expected_tiles):
        catalog = manifest["stopCatalog"]
        self.assertIsInstance(catalog, list)
        self.assertCountEqual(expected_tiles, [s["id"] for s in catalog])
        rows = {s["id"]: s for s in catalog}
        for stop_id, code, name, lat, lon in STOPS:
            with self.subTest(stop=stop_id):
                stop = rows[stop_id]
                self.assertEqual({"id", "code", "name", "lat", "lon", "tileId"}, set(stop))
                self.assertEqual(code, stop["code"])
                self.assertEqual(name, stop["name"])
                self.assertEqual(float(lat), stop["lat"])
                self.assertEqual(float(lon), stop["lon"])
                self.assertEqual(expected_tiles[stop_id], stop["tileId"])

    def test_default_legacy_grid_is_four(self):
        manifest = self.build()
        self.assertEqual(4, manifest["gridDivisor"])
        self.assertCountEqual(set(COARSE_TILES.values()), [p["tileId"] for p in manifest["parts"]])
        self.assertCountEqual(["128_139", "129_140"], manifest["stopTiles"]["1001"])
        self.assertEqual(["128_139"], manifest["stopTiles"]["1002"])

    def test_finer_grid_partitions_stops_that_shared_legacy_tile(self):
        manifest = self.build("--grid-divisor=16")
        self.assertEqual(16, manifest["gridDivisor"])
        self.assertCountEqual(set(FINE_TILES.values()), [p["tileId"] for p in manifest["parts"]])
        self.assertCountEqual([FINE_TILES["S1"], FINE_TILES["S3"]], manifest["stopTiles"]["1001"])
        self.assertEqual([FINE_TILES["S2"]], manifest["stopTiles"]["1002"])

    def test_catalog_contains_exact_public_metadata_for_every_stop_at_default_grid(self):
        self.assert_catalog(self.build(), COARSE_TILES)

    def test_catalog_tile_ids_track_the_fine_grid(self):
        self.assert_catalog(self.build("--grid-divisor", "16"), FINE_TILES)

    def test_zero_divisor_is_rejected_without_replacing_previous_index(self):
        self.build()
        original = self.snapshot()
        self.assertNotEqual(0, self.invoke("--grid-divisor", "0").returncode)
        self.assertEqual(original, self.snapshot())

    def test_excessive_divisor_is_rejected_without_replacing_previous_index(self):
        self.build()
        original = self.snapshot()
        self.assertNotEqual(0, self.invoke("--grid-divisor", "1000000").returncode)
        self.assertEqual(original, self.snapshot())


if __name__ == "__main__":
    unittest.main()
