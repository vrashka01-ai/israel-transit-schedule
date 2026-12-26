"""Black-box checks for service-day-specific trip-origin ambiguity, across all tiles."""
import copy
import tempfile
from pathlib import Path
import unittest

import test_build_gtfs_index as base


class GtfsIndexOriginAmbiguityTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "synthetic.zip"
        self.out = self.root / "out"

    def invoke(self):
        return base.BuildGtfsIndexTest.invoke(self)

    def build(self, overlap=False, different_route=False):
        tables = copy.deepcopy(base.TABLES)
        tables["stops.txt"].append(["S4", "1004", "Test west two", "32.24", "34.99"])
        # The two trips are strictly disjoint in tile membership; no tile can detect the duplicate by itself.
        # Their equal origin departure is after midnight in GTFS service-day time, not their arrival or later stop.
        tables["stop_times.txt"] = [tables["stop_times.txt"][0],
            ["T1", "24:20:00", "24:21:00", "S4", "10", "0", "0"],
            ["T2", "24:35:00", "24:36:00", "S3", "10", "0", "0"],
            ["T1", "24:00:00", "24:00:45", "S1", "2", "0", "0"],
            ["T2", "24:00:30", "24:00:45", "S2", "2", "0", "0"],
        ]
        tables["trips.txt"][2][-1] = "1"
        if overlap:
            # WK has 1,2,4,6,7 December; EX has 5 December plus 2 and 3.
            # December 3 is explicitly removed from WK by the base fixture.
            tables["calendar_dates.txt"].extend([["EX", "20261202", "1"], ["EX", "20261203", "1"]])
        if different_route:
            # Public-facing line number and operator are the same, but route_id differs.
            tables["routes.txt"].append(["R2", "A", "17", "Test different route", "3"])
            tables["trips.txt"][2][0] = "R2"
        base.BuildGtfsIndexTest.write_zip(self.source, tables)
        return base.BuildGtfsIndexTest.build(self)

    def assert_trips(self, manifest, expected_dates):
        for tile, trip_id, origin in ((base.WEST_TILE, "T1", "S1"), (base.EAST_TILE, "T2", "S2")):
            with self.subTest(tile=tile, trip=trip_id):
                trips = base.BuildGtfsIndexTest.part(self, manifest, tile)["trips"]
                self.assertEqual([trip_id], [trip["id"] for trip in trips])
                trip = trips[0]
                self.assertEqual(origin, trip["originStopId"])
                self.assertEqual(24 * 3600 + 45, trip["originDepartureSeconds"])
                self.assertIn("originAmbiguousDates", trip, "Even unambiguous origins must carry an explicit date list")
                self.assertEqual(expected_dates, trip["originAmbiguousDates"])

    def test_cross_tile_duplicate_origin_is_ambiguous_only_on_intersecting_service_dates(self):
        self.assert_trips(self.build(overlap=True), ["2026-12-02"])

    def test_identical_origin_time_on_nonoverlapping_service_dates_is_not_ambiguous(self):
        self.assert_trips(self.build(), [])

    def test_same_operator_and_public_line_but_different_route_id_is_not_ambiguous(self):
        self.assert_trips(self.build(overlap=True, different_route=True), [])


if __name__ == "__main__":
    unittest.main()
