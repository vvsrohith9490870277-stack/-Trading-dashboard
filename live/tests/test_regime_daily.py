"""WP-52.6a live CLI: regime_daily on a local SQLite fixture only.

No Turso, no network. Synthetic rising index + rising universe = bull.
Truncation: bars after D must not change the result for D.
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))

import regime_daily as rd


def make_db(path, n_days=320, growth=0.001, extra_days=0):
    days = []
    d = date(2025, 1, 1)
    while len(days) < n_days + extra_days:
        if d.weekday() < 5:
            days.append(d.isoformat())
        d += timedelta(days=1)
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE index_ohlcv(trade_date TEXT, symbol TEXT,'
                 ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    conn.execute('CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT,'
                 ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    px = 20000.0
    for i, day in enumerate(days):
        # Deterministic wiggle so vol is non-zero but stable.
        px *= (1 + growth + (0.002 if i % 2 else -0.002))
        conn.execute('INSERT INTO index_ohlcv VALUES(?,?,?,?,?,?,?)',
                     (day, 'NIFTY50-INDEX', px, px, px, px, 0))
        for s in range(20):
            spx = 100.0 * (1 + growth) ** i * (1 + s * 0.001)
            conn.execute('INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?)',
                         (day, f'SYM{s:02d}-EQ', spx, spx, spx, spx, 1000))
    conn.commit()
    conn.close()
    return days


class RegimeDailyTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db = str(Path(self.tmp.name) / 'market.sqlite')

    def tearDown(self):
        self.tmp.cleanup()

    def run_cli(self, day, *extra):
        out = subprocess.run(
            [sys.executable, str(HERE / 'regime_daily.py'),
             '--market-sqlite', self.db, '--date', day, *extra],
            capture_output=True, text=True, timeout=60)
        lines = [ln for ln in out.stdout.strip().splitlines() if ln.strip()]
        self.assertEqual(len(lines), 1, out.stdout + out.stderr)
        return out.returncode, json.loads(lines[0])

    def test_cli_json_shape_bull_dry_run_writes_nothing(self):
        days = make_db(self.db)
        code, row = self.run_cli(days[-1], '--dry-run')
        self.assertEqual(code, 0)
        self.assertEqual(row['status'], 'ok')
        self.assertEqual(row['trade_date'], days[-1])
        self.assertEqual(row['regime_raw'], 'bull')
        self.assertEqual(row['regime'], 'bull')
        self.assertTrue(row['policy_version'])
        for key in ('index_close', 'sma50', 'sma200', 'sma200_slope_20',
                    'breadth_above_sma50', 'breadth_above_sma200',
                    'vol_20_ann', 'vol_1y_median_ann'):
            self.assertIn(key, row['inputs'])
        conn = sqlite3.connect(self.db)
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('market_regime_daily', tables)

    def test_write_local_row_and_ddl_if_not_exists(self):
        days = make_db(self.db)
        code, row = self.run_cli(days[-1])  # no --dry-run: local write only
        self.assertEqual((code, row['status']), (0, 'ok'))
        conn = sqlite3.connect(self.db)
        rows = conn.execute('SELECT trade_date, regime_raw, regime,'
                            ' policy_version FROM market_regime_daily').fetchall()
        self.assertEqual(rows, [(days[-1], 'bull', 'bull',
                                 row['policy_version'])])
        # Second run: DDL IF NOT EXISTS + replace, still one row.
        self.run_cli(days[-1])
        self.assertEqual(conn.execute(
            'SELECT COUNT(*) FROM market_regime_daily').fetchone()[0], 1)
        self.assertIn('CREATE TABLE IF NOT EXISTS market_regime_daily',
                      rd.MARKET_REGIME_DDL)

    def test_no_future_bars_truncation(self):
        days = make_db(self.db, extra_days=30)
        target = days[319]
        _, with_future = self.run_cli(target, '--dry-run')
        conn = sqlite3.connect(self.db)
        conn.execute('DELETE FROM index_ohlcv WHERE trade_date>?', (target,))
        conn.execute('DELETE FROM daily_ohlcv WHERE trade_date>?', (target,))
        conn.commit()
        _, truncated = self.run_cli(target, '--dry-run')
        self.assertEqual(with_future, truncated)

    def test_insufficient_history_skipped_not_guessed(self):
        days = make_db(self.db, n_days=60)
        code, row = self.run_cli(days[-1], '--dry-run')
        self.assertEqual(code, 0)
        self.assertEqual(row['status'], 'skipped')
        self.assertEqual(row['regime'], 'unclassified')

    def test_missing_file_failed_json(self):
        self.db = str(Path(self.tmp.name) / 'nope.sqlite')
        code, row = self.run_cli('2026-12-17', '--dry-run')
        self.assertEqual(code, 1)
        self.assertEqual(row['status'], 'failed')
        self.assertEqual(row['regime'], 'unclassified')


if __name__ == '__main__':
    unittest.main()
