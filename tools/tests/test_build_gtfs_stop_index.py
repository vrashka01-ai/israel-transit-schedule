"""Independent CLI tests for stop-only GTFS publication; synthetic local feeds only."""
import copy
import gzip
import hashlib
import json
from pathlib import Path
import random
import subprocess
import sys
import tempfile
import unittest

import test_build_gtfs_index as base

BUILDER = base.ROOT / 'tools' / 'build_gtfs_stop_index.py'


class BuildGtfsStopIndexTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.tiles = self.root / 'tiles'
        self.out = self.root / 'stops'
        self.source = self.root / 'synthetic.zip'

    def tile_index(self, tables=None):
        base.BuildGtfsIndexTest.write_zip(self.source, tables or base.TABLES)
        result = subprocess.run([sys.executable, str(base.BUILDER), str(self.source), str(self.tiles),
                                 '--generated-at', base.GENERATED], cwd=base.ROOT,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)

    def invoke(self, max_bytes=100000):
        return subprocess.run([sys.executable, str(BUILDER), str(self.tiles), str(self.out),
                               '--max-bytes', str(max_bytes)], cwd=base.ROOT,
                              capture_output=True, text=True, timeout=120)

    @staticmethod
    def read(path):
        return json.loads(gzip.decompress(path.read_bytes()))

    def build(self, max_bytes=100000):
        result = self.invoke(max_bytes)
        self.assertEqual(result.returncode, 0, result.stderr or result.stdout)
        root = self.read(self.out / 'manifest.json.gz')
        self.assertEqual(2, root['schemaVersion'])
        self.assertEqual(base.GENERATED, root['generatedAt'])
        self.assertEqual(base.FIRST_DAY, root['validFrom'])
        self.assertEqual(base.LAST_DAY, root['validThrough'])
        self.assertEqual(4, root['gridDivisor'])
        self.assertEqual('Asia/Jerusalem', root['timezone'])
        self.assertNotIn('stopCatalog', root)
        return root

    def descriptor(self, desc, parent=None):
        # Both root-relative and manifest-relative file references are resolvable by callers.
        path = self.out / desc['file']
        if not path.is_file() and parent is not None:
            path = parent / desc['file']
        self.assertTrue(path.resolve().is_relative_to(self.out.resolve()))
        data = path.read_bytes()
        self.assertEqual(len(data), desc['sizeBytes'])
        self.assertEqual(hashlib.sha256(data).hexdigest(), desc['sha256'])
        return path

    def catalogs(self, root):
        out = {}
        for d in root['catalogs']:
            path = self.descriptor(d)
            self.assertEqual(f"catalog/{d['kind']}/{d['key']}.json.gz", d['file'])
            rows = self.read(path)
            self.assertIsInstance(rows, list)
            out[(d['kind'], d['key'])] = rows
        return out

    def stop_manifest(self, catalog_entry):
        p = self.descriptor(catalog_entry['stopManifest'])
        self.assertTrue(p.relative_to(self.out).as_posix().startswith('stops/'))
        self.assertEqual('manifest.json.gz', p.name)
        obj = self.read(p)
        self.assertEqual({k: catalog_entry[k] for k in ('id', 'code', 'name', 'lat', 'lon')}, obj['stop'])
        self.assertEqual(base.GENERATED, obj['generatedAt'])
        self.assertEqual(base.FIRST_DAY, obj['validFrom'])
        self.assertEqual(base.LAST_DAY, obj['validThrough'])
        self.assertEqual('Asia/Jerusalem', obj['timezone'])
        return p, obj

    def assert_part(self, desc, path, manifest):
        part = self.read(self.descriptor(desc, path.parent))
        self.assertEqual(2, part['schemaVersion'])
        self.assertEqual(manifest['stop'], part['stop'])
        self.assertTrue(all(t['stopId'] == part['stop']['id'] for t in part['stopTimes']))
        trips = {t['id']: t for t in part['trips']}
        routes = {r['id']: r for r in part['routes']}
        for t in part['stopTimes']:
            trip = trips[t['tripId']]
            self.assertIn(trip['routeId'], routes)
            self.assertIn(trip['serviceId'], part['services'])
        return part

    def snapshot(self):
        return {str(p.relative_to(self.out)): p.read_bytes() for p in self.out.rglob('*') if p.is_file()}

    def test_root_catalogs_geo_and_code_are_separate_with_complete_stop_metadata(self):
        self.tile_index()
        catalogs = self.catalogs(self.build())
        self.assertEqual({('geo', '128_139'), ('geo', '129_140'), ('code', '100')}, set(catalogs))
        self.assertCountEqual(['S1'], [s['id'] for s in catalogs['geo', '128_139']])
        self.assertCountEqual(['S2', 'S3'], [s['id'] for s in catalogs['geo', '129_140']])
        by_code = {s['id']: s for s in catalogs['code', '100']}
        self.assertEqual({'S1', 'S2', 'S3'}, set(by_code))
        for row in base.TABLES['stops.txt'][1:]:
            stop = by_code[row[0]]
            self.assertEqual({'id','code','name','lat','lon','stopManifest'}, set(stop))
            self.assertEqual((row[1], row[2], float(row[3]), float(row[4])),
                             tuple(stop[k] for k in ('code','name','lat','lon')))
            matches = [s for (kind, _), entries in catalogs.items() if kind == 'geo' for s in entries if s['id'] == row[0]]
            self.assertEqual([stop], matches)

    def test_one_stop_only_with_global_trip_origin_and_post_midnight_seconds(self):
        self.tile_index()
        catalogs = self.catalogs(self.build())
        for stop in catalogs['code', '100']:
            p, manifest = self.stop_manifest(stop)
            self.assertEqual(1, len(manifest['parts']))
            part = self.assert_part(manifest['parts'][0], p, manifest)
            t = next(t for t in part['trips'] if t['id'] == 'T1')
            self.assertEqual('S1', t['originStopId'])
            self.assertEqual(24 * 3600, t['originDepartureSeconds'])
            self.assertIn('originAmbiguousDates', t)
            st = next(t for t in part['stopTimes'] if t['tripId'] == 'T1')
            expected = {'S1': 24*3600, 'S2': 24*3600+18*60, 'S3': 25*3600+5*60}
            self.assertEqual(expected[stop['id']], st['departureSeconds'])
            self.assertCountEqual(['2026-12-01','2026-12-02','2026-12-04','2026-12-06','2026-12-07'], part['services']['WK'])

    def test_all_payloads_and_references_fit_cap_with_exact_checksums(self):
        self.tile_index()
        catalogs = self.catalogs(self.build())
        for stop in catalogs['code', '100']:
            p, manifest = self.stop_manifest(stop)
            for desc in manifest['parts']:
                self.assert_part(desc, p, manifest)
        for path in self.out.rglob('*.gz'):
            self.assertLessEqual(path.stat().st_size, 100000)
            self.read(path)

    def test_busy_stop_splits_by_service_date_and_hour_without_losing_rows(self):
        tables = copy.deepcopy(base.TABLES)
        # Random but deterministic trip identifiers/headsigns prevent unrepresentatively tiny gzip data.
        rng = random.Random(42)
        rows = [tables['stop_times.txt'][0]]
        trips = [tables['trips.txt'][0]]
        expected = set()
        for i in range(96):
            trip = f'T{i}_' + ''.join(rng.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=30))
            headsign = ''.join(rng.choices('abcdefghijklmnopqrstuvwxyz0123456789', k=100))
            hour, minute = 21 + i//24, 2*(i%24)
            t = f'{hour:02d}:{minute:02d}:00'
            trips.append(['R1','WK',trip,headsign,'1'])
            rows.append([trip,t,t,'S1','1','0','0'])
            for day in ('2026-12-01','2026-12-02','2026-12-04','2026-12-06','2026-12-07'):
                expected.add((day, trip, hour*3600+minute*60))
        tables['trips.txt'] = trips
        tables['stop_times.txt'] = rows
        self.tile_index(tables)
        cap = 3000
        root = self.build(cap)
        catalogs = self.catalogs(root)
        stop = next(s for s in catalogs['code', '100'] if s['id'] == 'S1')
        p, manifest = self.stop_manifest(stop)
        self.assertGreater(len(manifest['parts']), 5)
        actual = []
        for desc in manifest['parts']:
            day = desc['serviceDate']
            self.assertIn('fromSeconds', desc)
            self.assertIn('toSeconds', desc)
            part = self.assert_part(desc, p, manifest)
            for row in part['stopTimes']:
                sec = row['departureSeconds']
                self.assertLessEqual(desc['fromSeconds'], sec)
                self.assertLessEqual(sec, desc['toSeconds'])
                self.assertIn(day, part['services']['WK'])
                actual.append((day, row['tripId'], sec))
        self.assertCountEqual(expected, actual)
        for path in self.out.rglob('*.gz'):
            self.assertLessEqual(path.stat().st_size, cap, path.name)

    def test_damaged_source_tile_rejected_and_previous_output_unchanged(self):
        self.tile_index()
        self.build()
        before = self.snapshot()
        path = self.tiles / 'tile_128_139.json.gz'
        path.write_bytes(path.read_bytes()[:-4])
        self.assertNotEqual(0, self.invoke().returncode)
        self.assertEqual(before, self.snapshot())


if __name__ == '__main__':
    unittest.main()
