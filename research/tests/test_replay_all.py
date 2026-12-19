"""WP-52.8 replay-all tests: 24 strategies, fixture window only.

Archive absent (Q5): the full run stays pending and no real-history
numbers are claimed. A-pack runs in a child process only.
"""
import json
import sys
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

from research import replay_all as ra


class ReplayAllFixtureTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.result = ra.run_fixture_replay()

    def test_24_strategies_both_notionals_both_overlays(self):
        r = self.result
        self.assertEqual(r['status'], 'fixture_only')
        self.assertTrue(r['full_run_pending'])
        self.assertEqual(r['strategy_ids'],
                         list(range(1, 8)) + list(range(101, 110))
                         + list(range(201, 209)))
        self.assertEqual(len(set(r['strategy_ids'])), 24)
        for sid in r['strategy_ids']:
            row = r['by_strategy'][str(sid)]
            for key in ('name', 'family', 'status', 'regime_fit',
                        'fit_vs_measured', 'survival'):
                self.assertIn(key, row, (sid, key))
            for overlay in ('off', 'on'):
                for notional in ('15000', '50000'):
                    stats = row['overlays'][overlay]['notionals'][notional]
                    for key in ('closed_trades', 'net_paise',
                                'net_expectancy_paise', 'win_rate'):
                        self.assertIn(key, stats, (sid, overlay, notional))
            self.assertTrue(row['survival']['propose_only'])
            self.assertIn(row['survival']['verdict'],
                          ('survive', 'watch', 'fail', 'insufficient_data'))
        for sid in range(201, 209):
            self.assertEqual(r['by_strategy'][str(sid)]['status'],
                             'replay_only')

    def test_fit_vs_measured_and_trades_shape(self):
        r = self.result
        total_trades = 0
        for sid in r['strategy_ids']:
            row = r['by_strategy'][str(sid)]
            self.assertTrue(row['fit_vs_measured'])
            for regime, cell in row['fit_vs_measured'].items():
                self.assertIn(cell['fitness'],
                              ('best', 'partial', 'not', 'unclassified'))
                self.assertIn(cell['assessment'],
                              ('consistent', 'contradicted',
                               'insufficient_data', 'not_assessed'))
            for overlay in ('off', 'on'):
                for trade in row['overlays'][overlay]['trades']:
                    total_trades += 1
                    for key in ('symbol', 'sector', 'signal_date',
                                'entry_date', 'entry_price', 'exit_date',
                                'exit_price', 'exit_reason',
                                'regime_at_entry', 'source'):
                        self.assertIn(key, trade)
                    self.assertEqual(trade['source'], 'fixture_replay')
                    for notional in ('15000', '50000'):
                        cost = trade['costs'][notional]
                        if trade['exit_date']:
                            self.assertEqual(
                                cost['net_paise'],
                                cost['gross_pnl_paise']
                                - cost['charges_paise'])
        self.assertGreater(total_trades, 0)

    def test_deterministic_hash_twice(self):
        again = ra.run_fixture_replay()
        self.assertEqual(again['result_sha256'],
                         self.result['result_sha256'])
        self.assertEqual(ra.canonical_json(again),
                         ra.canonical_json(self.result))

    def test_a_pack_child_process_only(self):
        self.assertTrue(self.result['child_process']['a_pack'])
        self.assertGreater(self.result['child_process']['peak_rss_mb'], 0)
        self.assertLessEqual(self.result['child_process']['peak_rss_mb'], 300)

    def test_no_turso_fyers_or_track_a_write_import(self):
        src = (ROOT / 'research' / 'replay_all.py').read_text()
        for marker in ('replay_track_a', 'turso', 'Turso', 'fyers', 'Fyers',
                       'place_order', 'paper_v2'):
            self.assertNotIn(marker, src)

    def test_missing_archive_cli_pending(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            out = Path(t) / 'out.json'
            rc = ra.main(['--market-sqlite', str(Path(t) / 'missing.sqlite'),
                          '--out-json', str(out)])
            self.assertEqual(rc, 2)
            payload = json.loads(out.read_text())
            self.assertEqual(payload['status'], 'archive_missing')
            self.assertTrue(payload['full_run_pending'])

    def test_fixture_cli_writes_json_and_md(self):
        import tempfile
        with tempfile.TemporaryDirectory() as t:
            out_json = Path(t) / 'all.json'
            out_md = Path(t) / 'all.md'
            rc = ra.main(['--fixture', '--out-json', str(out_json),
                          '--out-md', str(out_md)])
            self.assertEqual(rc, 0)
            payload = json.loads(out_json.read_text())
            self.assertEqual(payload['status'], 'fixture_only')
            md = out_md.read_text()
            self.assertIn('fixture', md.lower())
            self.assertIn('propose-only', md.lower())


if __name__ == '__main__':
    unittest.main()
