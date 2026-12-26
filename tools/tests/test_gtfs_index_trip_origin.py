"""Independent GTFS origin metadata checks, with deliberately unordered stop rows."""
import copy
import tempfile
from pathlib import Path
import unittest

import test_build_gtfs_index as base


class GtfsIndexTripOriginTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "synthetic.zip"
        self.out = self.root / "out"
        tables = copy.deepcopy(base.TABLES)
        # The first listed row is NOT the origin. Compare sequences numerically, not lexically.
        # The true origin is in EAST_TILE; WEST_TILE must get the same metadata even without the origin stop.
        tables["stop_times.txt"] = [tables["stop_times.txt"][0],
            ["T1", "24:12:00", "24:13:00", "S1", "10", "0", "0"],
            ["T2", "08:15:00", "08:15:00", "S2", "2", "0", "0"],
            ["T1", "25:04:00", "25:05:00", "S3", "11", "0", "0"],
            ["T1", "24:00:30", "24:00:45", "S2", "2", "0", "0"],
            ["T2", "08:00:00", "08:00:30", "S1", "1", "0", "0"],
        ]
        base.BuildGtfsIndexTest.write_zip(self.source, tables)

    # Reuse the existing black-box fixture runner, not the production builder's implementation.
    def build(self):
        return base.BuildGtfsIndexTest.build(self)

    def invoke(self):
        return base.BuildGtfsIndexTest.invoke(self)

    def part(self, manifest, tile):
        return base.BuildGtfsIndexTest.part(self, manifest, tile)

    def test_global_origin_uses_minimum_numeric_stop_sequence_and_departure_after_midnight(self):
        manifest = self.build()
        for tile in (base.WEST_TILE, base.EAST_TILE):
            with self.subTest(tile=tile):
                trips = {t["id"]: t for t in self.part(manifest, tile)["trips"]}
                self.assertEqual("S2", trips["T1"]["originStopId"])
                self.assertEqual(24 * 3600 + 45, trips["T1"]["originDepartureSeconds"])

    def test_origin_metadata_is_per_trip_not_shared_with_another_trip_on_same_route(self):
        manifest = self.build()
        for tile in (base.WEST_TILE, base.EAST_TILE):
            with self.subTest(tile=tile):
                trips = {t["id"]: t for t in self.part(manifest, tile)["trips"]}
                self.assertEqual("S1", trips["T2"]["originStopId"])
                self.assertEqual(8 * 3600 + 30, trips["T2"]["originDepartureSeconds"])

    def test_route_operator_identifier_preserved_in_each_intersecting_tile(self):
        manifest = self.build()
        for tile in (base.WEST_TILE, base.EAST_TILE):
            with self.subTest(tile=tile):
                routes = {r["id"]: r for r in self.part(manifest, tile)["routes"]}
                self.assertEqual("A", routes["R1"]["operatorId"])


if __name__ == "__main__":
    unittest.main()
