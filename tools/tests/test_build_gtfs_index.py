"""Black-box contract tests using a wholly synthetic GTFS feed (stdlib only)."""
import csv
import gzip
import hashlib
import io
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
import zipfile


ROOT = Path(__file__).resolve().parents[2]
BUILDER = ROOT / "tools" / "build_gtfs_index.py"
GENERATED = "2026-12-01T00:00:00Z"
FIRST_DAY = "2026-12-01"
LAST_DAY = "2026-12-07"
WEST_TILE = "128_139"
EAST_TILE = "129_140"


# All stops, routes, agencies and trips are invented; coordinates exercise an exact tile boundary.
TABLES = {
    "agency.txt": [
        ["agency_id", "agency_name", "agency_url", "agency_timezone"],
        ["A", "Synthetic Transit", "https://example.invalid/", "Asia/Jerusalem"],
    ],
    "stops.txt": [
        ["stop_id", "stop_code", "stop_name", "stop_lat", "stop_lon"],
        ["S1", "1001", "Test west", "32.2499", "34.9999"],
        ["S2", "1002", "Test boundary", "32.25", "35.00"],
        ["S3", "1001", "Test east", "32.26", "35.01"],
    ],
    "routes.txt": [
        ["route_id", "agency_id", "route_short_name", "route_long_name", "route_type"],
        ["R1", "A", "17", "Test cross-tile", "3"],
    ],
    "trips.txt": [
        ["route_id", "service_id", "trip_id", "trip_headsign", "direction_id"],
        ["R1", "WK", "T1", "Test east", "1"],
        ["R1", "EX", "T2", "Test boundary", "0"],
    ],
    "stop_times.txt": [
        ["trip_id", "arrival_time", "departure_time", "stop_id", "stop_sequence", "pickup_type", "drop_off_type"],
        ["T1", "23:59:00", "24:00:00", "S1", "1", "0", "1"],
        ["T1", "24:17:30", "24:18:00", "S2", "2", "2", "0"],
        ["T1", "25:04:00", "25:05:00", "S3", "3", "1", "3"],
        ["T2", "08:00:00", "08:00:00", "S1", "1", "0", "0"],
        ["T2", "08:15:00", "08:15:00", "S2", "2", "0", "0"],
    ],
    "calendar.txt": [
        ["service_id", "monday", "tuesday", "wednesday", "thursday", "friday", "saturday", "sunday", "start_date", "end_date"],
        ["WK", "1", "1", "1", "1", "1", "0", "0", "20261201", "20261207"],
    ],
    "calendar_dates.txt": [
        ["service_id", "date", "exception_type"],
        ["WK", "20261203", "2"],
        ["WK", "20261206", "1"],
        ["EX", "20261205", "1"],
    ],
}


class BuildGtfsIndexTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmp.cleanup)
        self.root = Path(self.tmp.name)
        self.source = self.root / "synthetic.zip"
        self.out = self.root / "out"
        self.write_zip(self.source, TABLES)

    @staticmethod
    def write_zip(path, tables):
        with zipfile.ZipFile(path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            for name, rows in tables.items():
                buf = io.StringIO(newline="")
                csv.writer(buf).writerows(rows)
                archive.writestr(name, buf.getvalue())

    def invoke(self, source=None):
        return subprocess.run(
            [sys.executable, str(BUILDER), str(source or self.source), str(self.out),
             "--generated-at", GENERATED],
            cwd=ROOT, capture_output=True, text=True, timeout=60,
        )

    def build(self):
        result = self.invoke()
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        return json.loads((self.out / "manifest.json").read_text(encoding="utf-8"))

    def part(self, manifest, tile):
        metadata = next(p for p in manifest["parts"] if p["tileId"] == tile)
        return json.loads(gzip.decompress((self.out / metadata["file"]).read_bytes()))

    def snapshot(self):
        # Compare bytes as well as the set of files; a failed run must not corrupt the previous valid index.
        return {str(p.relative_to(self.out)): p.read_bytes()
                for p in self.out.rglob("*") if p.is_file()}

    def test_manifest_tile_boundaries_and_shared_stop_codes(self):
        manifest = self.build()
        self.assertEqual(1, manifest["schemaVersion"])
        self.assertEqual(GENERATED, manifest["generatedAt"])
        self.assertEqual(FIRST_DAY, manifest["validFrom"])
        self.assertEqual(LAST_DAY, manifest["validThrough"])
        self.assertCountEqual([WEST_TILE, EAST_TILE], [p["tileId"] for p in manifest["parts"]])
        self.assertCountEqual([WEST_TILE, EAST_TILE], manifest["stopTiles"]["1001"])
        self.assertEqual([EAST_TILE], manifest["stopTiles"]["1002"])

    def test_part_files_integrity_and_header(self):
        manifest = self.build()
        for item in manifest["parts"]:
            with self.subTest(tile=item["tileId"]):
                self.assertEqual(f"tile_{item['tileId']}.json.gz", item["file"])
                data = (self.out / item["file"]).read_bytes()
                self.assertEqual(len(data), item["sizeBytes"])
                self.assertEqual(hashlib.sha256(data).hexdigest(), item["sha256"])
                part = json.loads(gzip.decompress(data))
                self.assertEqual(item["tileId"], part["tileId"])
                for field in ("schemaVersion", "generatedAt", "validFrom", "validThrough"):
                    self.assertEqual(manifest[field], part[field])

    def test_calendar_weekdays_and_add_remove_exceptions(self):
        manifest = self.build()
        expected = ["2026-12-01", "2026-12-02", "2026-12-04", "2026-12-06", "2026-12-07"]
        for tile in (WEST_TILE, EAST_TILE):
            with self.subTest(tile=tile):
                services = self.part(manifest, tile)["services"]
                self.assertCountEqual(expected, services["WK"])
                self.assertEqual(["2026-12-05"], services["EX"])

    def test_cross_tile_trip_references_and_stop_fields(self):
        manifest = self.build()
        for tile, local_stops in ((WEST_TILE, ["S1"]), (EAST_TILE, ["S2", "S3"])):
            with self.subTest(tile=tile):
                part = self.part(manifest, tile)
                stops = {s["id"]: s for s in part["stops"]}
                trips = {t["id"]: t for t in part["trips"]}
                routes = {r["id"]: r for r in part["routes"]}
                trip = trips["T1"]
                self.assertEqual("R1", trip["routeId"])
                self.assertEqual("WK", trip["serviceId"])
                self.assertEqual(1, trip["directionId"])
                self.assertEqual("Test east", trip["headsign"])
                self.assertEqual("17", routes["R1"]["line"])
                self.assertEqual("Test cross-tile", routes["R1"]["name"])
                self.assertIn("agency", routes["R1"])
                self.assertIn(routes["R1"]["agency"], ("A", "Synthetic Transit"))
                for stop_id in local_stops:
                    expected = next(row for row in TABLES["stops.txt"][1:] if row[0] == stop_id)
                    stop = stops[stop_id]
                    self.assertEqual(expected[1], stop["code"])
                    self.assertEqual(expected[2], stop["name"])
                    self.assertAlmostEqual(float(expected[3]), stop["lat"])
                    self.assertAlmostEqual(float(expected[4]), stop["lon"])
                    self.assertTrue(any(t["tripId"] == trip["id"] and t["stopId"] == stop_id
                                        for t in part["stopTimes"]))

    def test_service_day_times_after_midnight_and_boarding_rules(self):
        manifest = self.build()
        cases = [
            (WEST_TILE, "S1", 23*3600 + 59*60, 24*3600, 1, 0, 1),
            (EAST_TILE, "S2", 24*3600 + 17*60 + 30, 24*3600 + 18*60, 2, 2, 0),
            (EAST_TILE, "S3", 25*3600 + 4*60, 25*3600 + 5*60, 3, 1, 3),
        ]
        fields = ("arrivalSeconds", "departureSeconds", "sequence", "pickupType", "dropOffType")
        for tile, stop, *expected in cases:
            with self.subTest(stop=stop):
                part = self.part(manifest, tile)
                match = [t for t in part["stopTimes"] if t["tripId"] == "T1" and t["stopId"] == stop]
                self.assertEqual(1, len(match))
                self.assertEqual(expected, [match[0][f] for f in fields])

    def test_missing_required_table_preserves_previous_valid_output(self):
        self.build()
        before = self.snapshot()
        malformed = self.root / "missing-table.zip"
        tables = {name: rows for name, rows in TABLES.items() if name != "stop_times.txt"}
        self.write_zip(malformed, tables)
        self.assertNotEqual(0, self.invoke(malformed).returncode)
        self.assertEqual(before, self.snapshot())

    def test_invalid_gtfs_time_preserves_previous_valid_output(self):
        self.build()
        before = self.snapshot()
        malformed = self.root / "invalid-time.zip"
        tables = dict(TABLES)
        rows = [row[:] for row in TABLES["stop_times.txt"]]
        rows[1][1] = "24:73:00"
        tables["stop_times.txt"] = rows
        self.write_zip(malformed, tables)
        self.assertNotEqual(0, self.invoke(malformed).returncode)
        self.assertEqual(before, self.snapshot())

    def test_nonexistent_zip_preserves_previous_valid_output(self):
        self.build()
        before = self.snapshot()
        self.assertNotEqual(0, self.invoke(self.root / "absent.zip").returncode)
        self.assertEqual(before, self.snapshot())


if __name__ == "__main__":
    unittest.main()
