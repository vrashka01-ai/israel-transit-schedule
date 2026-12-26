"""Independent tests for the publication safety gate; no network or real data."""
import gzip
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

import test_build_gtfs_index as base

VERIFY = base.ROOT / 'tools' / 'verify_pages.py'
STOP_BUILDER = base.ROOT / 'tools' / 'build_gtfs_stop_index.py'
TODAY = '2026-12-04'


class VerifyPagesTest(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.root = Path(tmp.name)
        self.out = self.root / 'public'
        self.tiles = self.root / 'tiles'
        source = self.root / 'synthetic.zip'
        base.BuildGtfsIndexTest.write_zip(source, base.TABLES)
        self.command([base.BUILDER, source, self.tiles, '--generated-at', base.GENERATED])
        self.command([STOP_BUILDER, self.tiles, self.out, '--max-bytes', '100000'])
        self.stats = self.out / 'build-stats.json'
        self.expected = {
            'stops': 3, 'scheduleParts': 3, 'stopTimes': 5,
            'files': len(list(self.out.rglob('*.gz'))),
            'bytes': sum(p.stat().st_size for p in self.out.rglob('*.gz')),
            'validFrom': base.FIRST_DAY, 'validThrough': base.LAST_DAY,
            'generatedAt': base.GENERATED,
        }

    def command(self, args):
        result = subprocess.run([sys.executable, *map(str, args)], cwd=base.ROOT,
                                capture_output=True, text=True, timeout=120)
        self.assertEqual(0, result.returncode, result.stderr or result.stdout)
        return result

    def verify(self, *args, today=TODAY):
        return subprocess.run([sys.executable, str(VERIFY), str(self.out), '--today', today, *map(str,args)],
                              cwd=base.ROOT, capture_output=True, text=True, timeout=120)

    def success(self, *args, today=TODAY):
        result = self.verify(*args, today=today)
        self.assertEqual(0, result.returncode, result.stderr or result.stdout)
        stats = json.loads(self.stats.read_text(encoding='utf-8'))
        for key, value in self.expected.items():
            self.assertEqual(value, stats[key], key)
        return stats

    def failure(self, *args, today=TODAY):
        before = self.stats.read_bytes() if self.stats.exists() else None
        result = self.verify(*args, today=today)
        self.assertNotIn("can't open file", result.stderr, "The validator must actually be invoked")
        self.assertNotEqual(0, result.returncode)
        after = self.stats.read_bytes() if self.stats.exists() else None
        self.assertEqual(before, after, 'Failure must not write or overwrite statistics')

    def prior(self, **overrides):
        path = self.root / 'previous.json'
        path.write_text(json.dumps({**self.expected, **overrides}), encoding='utf-8')
        return path

    def part_file(self):
        manifest_path = next((self.out / 'stops').rglob('manifest.json.gz'))
        obj = json.loads(gzip.decompress(manifest_path.read_bytes()))
        ref = obj['parts'][0]['file']
        path = self.out / ref
        return path if path.is_file() else manifest_path.parent / ref

    def test_valid_bootstrap_requires_explicit_flag_and_writes_exact_stats(self):
        self.assertFalse(self.stats.exists())
        self.success('--bootstrap')

    def test_valid_update_with_previous_stats_accepts_current_dates(self):
        self.success('--previous', self.prior(), today=base.LAST_DAY)

    def test_no_previous_without_bootstrap_is_rejected_and_missing_prior_is_not_ignored(self):
        self.failure()
        self.failure('--previous', self.root / 'nonexistent.json')
        self.assertFalse(self.stats.exists())

    def test_missing_or_corrupted_referenced_part_rejected_without_overwriting_stats(self):
        self.stats.write_bytes(b'{"sentinel":true}')
        part = self.part_file()
        original = part.read_bytes()
        part.unlink()
        self.failure('--bootstrap')
        # Same length but altered bytes: checking only size is insufficient.
        changed = bytearray(original)
        changed[len(changed)//2] ^= 1
        part.write_bytes(changed)
        self.failure('--bootstrap')

    def test_orphan_unreferenced_payload_is_rejected(self):
        orphan = self.out / 'stops' / 'orphan.json.gz'
        orphan.write_bytes(gzip.compress(b'{}'))
        self.failure('--bootstrap')

    def test_empty_root_schedule_rejected_even_when_nothing_is_missing_or_orphaned(self):
        root_path = self.out / 'manifest.json.gz'
        root = json.loads(gzip.decompress(root_path.read_bytes()))
        root['catalogs'] = []
        for path in sorted(self.out.rglob('*'), reverse=True):
            if path.is_file() and path != root_path:
                path.unlink()
        root_path.write_bytes(gzip.compress(json.dumps(root).encode('utf-8')))
        self.failure('--bootstrap')

    def test_expired_and_not_yet_valid_feeds_are_rejected(self):
        for day in ('2026-11-30', '2026-12-08'):
            with self.subTest(day=day):
                self.failure('--bootstrap', today=day)

    def test_large_reduction_in_each_safety_count_rejected_preserving_stats(self):
        self.stats.write_bytes(b'{"sentinel":true}')
        for count in ('stops', 'scheduleParts', 'stopTimes'):
            with self.subTest(count=count):
                self.failure('--previous', self.prior(**{count: self.expected[count] * 2}))


if __name__ == '__main__':
    unittest.main()
