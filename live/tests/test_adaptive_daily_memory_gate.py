"""2026-12-22 adaptive_eod memory fix tests.

Root cause: adaptive_daily loaded the full stock frame plus an
unused SELECT * over paper_price_bands BEFORE the freshness/PIT
gate, so a BLOCKED day (archive stale since 2024-11-12) still paid
the full frame cost and the tree was memory-killed (634 MB vs the
407 MB cap) before recording its verdict.

These tests pin: (1) market_metadata answers the gate inputs from
bounded SQL, (2) market_frames no longer touches paper_price_bands
(the fixture DB has no such table -- the old code raised), and
(3) a blocked verdict is reachable from metadata alone.
"""
import sqlite3, sys, tempfile, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import adaptive_daily as ad


def _market_db(path):
    c = sqlite3.connect(path)
    c.execute('CREATE TABLE daily_ohlcv(symbol TEXT, trade_date TEXT,'
              ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    c.execute('CREATE TABLE index_ohlcv(symbol TEXT, trade_date TEXT,'
              ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    c.execute('CREATE TABLE paper_corporate_actions(symbol TEXT,'
              ' ex_date TEXT, kind TEXT, ratio_num REAL, ratio_den REAL,'
              ' cash_paise INTEGER, source TEXT, recorded_at TEXT)')
    # Deliberately NO paper_price_bands table.
    bench = ad.pf.POLICY['benchmark_db_symbol']
    for d in ('2026-12-21', '2026-12-22'):
        c.execute('INSERT INTO index_ohlcv VALUES(?,?,?,?,?,?,?)',
                  (bench, d, 1, 1, 1, 100.0, 1))
        c.execute('INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?)',
                  ('AAA', d, 1, 1, 1, 10.0, 5))
    c.commit(); c.close()


class MemoryGateTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / 'market.sqlite')
        _market_db(self.db)

    def tearDown(self):
        self.tmp.cleanup()

    def test_metadata_answers_gate_inputs_without_frames(self):
        meta = ad.market_metadata('2026-12-22', db_path=self.db)
        self.assertEqual(meta['sessions'], ['2026-12-21', '2026-12-22'])
        self.assertEqual(meta['latest_stock_bar'], '2026-12-22')
        self.assertEqual(meta['latest_index_bar'], '2026-12-22')

    def test_blocked_verdict_from_metadata_alone(self):
        meta = ad.market_metadata('2026-12-22', db_path=self.db)
        gate = ad.evaluate_freshness(
            '2026-12-22', meta['latest_stock_bar'], set(),
            meta['sessions'], '2026-12-21',
            latest_index_bar=meta['latest_index_bar'])
        self.assertEqual(gate['simulation_status'],
                         'BLOCKED_PIT_SERIES_ARCHIVE_P1')

    def test_market_frames_does_not_load_price_bands(self):
        stock, idx, cas = ad.market_frames('2026-12-22', db_path=self.db)
        self.assertEqual(len(stock), 2)
        self.assertEqual(len(idx), 2)
        self.assertEqual(cas, [])

    def test_metadata_empty_snapshot_is_none_not_crash(self):
        meta = ad.market_metadata('2020-01-01', db_path=self.db)
        self.assertEqual(meta['sessions'], [])
        self.assertIsNone(meta['latest_stock_bar'])
        self.assertIsNone(meta['latest_index_bar'])


if __name__ == '__main__':
    unittest.main()
