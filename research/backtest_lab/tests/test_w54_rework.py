"""W54 rework tests: contract alignment, math fixes, schema guard,
real lab runner publishing.  Offline temp SQLite only."""
import importlib.util
import json
import math
import os
import sqlite3
import sys
import tempfile
import unittest
from unittest import mock
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import rebuild_adjusted
from research.backtest_lab.bhavcopy_parsers import Bar
from research.backtest_lab.config import CHARGE_PRESETS, BacktestConfig
from research.backtest_lab.engine import Trade
from research.backtest_lab.metrics import (
    benchmark_by_month_scaled, regime_by_date_from_index,
    window_metrics)
from research.backtest_lab.publisher import SqliteStore

_spec = importlib.util.spec_from_file_location(
    'run_backtest_lab', ROOT / 'scripts' / 'run_backtest_lab.py')
lab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lab)
_spec2 = importlib.util.spec_from_file_location(
    'morning_signal_backtest',
    ROOT / 'scripts' / 'morning_signal_backtest.py')
morning = importlib.util.module_from_spec(_spec2)
_spec2.loader.exec_module(morning)


def trade(exit_date, net, gross=None, charges=10.0, r=None):
    return Trade(isin='INE000A01001', symbol='ACME',
                 entry_date='2025-01-02', entry_price=100.0, qty=10,
                 exit_date=exit_date, exit_price=110.0,
                 exit_reason='target',
                 gross_pnl=net + charges if gross is None else gross,
                 charges=charges, net_pnl=net, r_multiple=r,
                 bars_held=5)


class ContractTests(unittest.TestCase):
    def test_charges_model_keys_exact(self):
        self.assertEqual(
            set(CHARGE_PRESETS),
            {'groww', 'upstox', 'fyers', 'angel', 'zerodha', 'none'})
        for key in CHARGE_PRESETS:
            BacktestConfig(charges_model=key)  # must not raise

    def test_regime_yearly_shapes_and_gross_profit(self):
        trades = [trade('2025-06-02', 90.0, gross=100.0),
                  trade('2025-07-02', -60.0, gross=-50.0),
                  trade('2026-01-05', 40.0, gross=50.0)]
        equity = [('2025-01-31', 500000.0, 500000.0),
                  ('2026-01-31', 500070.0, 500070.0)]
        row = window_metrics(
            trades, equity, '2026-01-31', 'ALL',
            regime_by_date={'2025-06-02': 'bull',
                            '2025-07-02': 'BEAR'})
        regime = json.loads(row['regime_json'])
        self.assertEqual(set(regime),
                         {'BULL', 'PULLBACK', 'CHOPPY', 'BEAR'})
        self.assertEqual(regime['BULL'],
                         {'trades': 1, 'win_pct': 100.0,
                          'net_pnl': 90.0})
        self.assertEqual(regime['CHOPPY']['win_pct'], None)
        self.assertNotIn('UNKNOWN', regime)
        yearly = json.loads(row['yearly_json'])
        self.assertAlmostEqual(yearly['2025'], 100.0 * 30.0 / 500000)
        self.assertAlmostEqual(yearly['2026'], 100.0 * 40.0 / 500000)
        # Gross (pre-charge), not net: wins gross 150, losses -50.
        self.assertEqual(row['gross_profit'], 150.0)
        self.assertEqual(row['gross_loss'], -50.0)
        self.assertEqual(row['profit_factor'], 3.0)

    def test_benchmark_scaled_and_regime_from_index(self):
        bars = []
        day = date(2023, 1, 2)
        i = 0
        while len(bars) < 300:
            if day.weekday() < 5:
                bars.append((day.isoformat(), 10000.0 + i * 10.0))
                i += 1
            day += timedelta(days=1)
        scaled = benchmark_by_month_scaled(bars, 500000.0)
        first = scaled[sorted(scaled)[0]]
        self.assertAlmostEqual(first, 500000.0, delta=15000.0)  # month-end
        self.assertGreater(scaled[sorted(scaled)[-1]], 500000.0)
        regimes = regime_by_date_from_index(bars)
        self.assertTrue(regimes)
        self.assertEqual(set(regimes.values()), {'BULL'})

    def test_avg_r_denominator_non_null_only(self):
        closed = [trade('2025-06-02', 10.0, r=2.0),
                  trade('2025-06-03', 10.0, r=None),
                  trade('2025-06-04', 10.0, r=1.0)]
        self.assertEqual(morning._avg_r(closed), 1.5)
        self.assertIsNone(morning._avg_r(
            [trade('2025-06-02', 10.0, r=None)]))

    def test_schema_has_manual_journal_and_backtest_tables(self):
        conn = sqlite3.connect(':memory:')
        schema = (ROOT / 'automation' / 'paper-trading'
                  / 'schema.sql').read_text()
        conn.executescript(schema)
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in ('manual_trade_journal', 'backtest_runs',
                      'backtest_windows', 'backtest_equity_monthly',
                      'signal_backtest_snapshots'):
            self.assertIn(table, names)


class LabRunnerTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')
        bars = []
        day = date(2023, 1, 2)
        i = 0
        while len(bars) < 500:
            if day.weekday() < 5:
                price = 100.0 + 25.0 * math.sin(i / 22.0) + i * 0.02
                bars.append(Bar(day.isoformat(), 'ACME', 'EQ',
                                'INE000A01001', price, price * 1.01,
                                price * 0.99, price, price, 10000,
                                price * 10000))
                warehouse.upsert_index_bar(
                    self.conn, 'NIFTY50', day.isoformat(),
                    10000.0 + i * 10.0)
                i += 1
            day += timedelta(days=1)
        warehouse.upsert_bars(self.conn, bars)
        rebuild_adjusted(self.conn, isin='INE000A01001')
        self.store = SqliteStore()
        self.logs = []

    def tearDown(self):
        self.conn.close()

    def test_dry_run_publishes_nothing(self):
        out = lab.run_lab(self.conn, self.store, '1', publish=False,
                          log=self.logs.append)
        self.assertEqual(out['status'], 'dry_run')
        self.assertEqual(out['run']['strategy_id'], '1')
        self.assertEqual(out['run']['charges_model'], 'groww')
        self.assertEqual(len(out['windows']), 6)

    def test_publish_populates_summary_tables_idempotently(self):
        out = lab.run_lab(self.conn, self.store, '1', publish=True,
                          log=self.logs.append)
        self.assertEqual(out['status'], 'published')
        for table in ('backtest_runs', 'backtest_windows',
                      'backtest_equity_monthly'):
            n = self.store.query(
                'SELECT COUNT(*) AS n FROM %s' % table)[0]['n']
            self.assertGreater(n, 0, table)
        bench = self.store.query(
            'SELECT benchmark FROM backtest_equity_monthly '
            'WHERE benchmark IS NOT NULL LIMIT 1')
        self.assertTrue(bench)
        self.assertGreater(bench[0]['benchmark'], 100000.0)
        again = lab.run_lab(self.conn, self.store, '1', publish=True,
                            log=self.logs.append)
        self.assertEqual(again['run']['run_id'], out['run']['run_id'])
        n = self.store.query(
            'SELECT COUNT(*) AS n FROM backtest_runs')[0]['n']
        self.assertEqual(n, 1)

    def test_b22_publish_db_without_publish_refused(self):
        # A staging refresh must never look successful while
        # silently dry-running and publishing nothing.
        with tempfile.TemporaryDirectory() as tmp:
            staging = os.path.join(tmp, 'staging.sqlite')
            with mock.patch.dict(
                    os.environ, {'TURSO_DATABASE_URL': ''}):
                code = lab.main(
                    ['--strategy', '1', '--publish-db', staging],
                    conn=self.conn, log=self.logs.append)
            self.assertEqual(code, 2)
            self.assertFalse(os.path.exists(staging))
            self.assertTrue(any(
                '--publish-db requires --publish' in m
                for m in self.logs))

    def test_b22_dry_run_publish_conflict_refused(self):
        with mock.patch.dict(
                os.environ, {'TURSO_DATABASE_URL': ''}):
            code = lab.main(
                ['--strategy', '1', '--dry-run', '--publish'],
                conn=self.conn, log=self.logs.append)
        self.assertEqual(code, 2)
        self.assertTrue(any('conflict' in m for m in self.logs))

    def test_b22_missing_warehouse_refused_not_created(self):
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, 'absent', 'warehouse.sqlite')
            with mock.patch.dict(
                    os.environ, {'TURSO_DATABASE_URL': ''}):
                code = lab.main(
                    ['--strategy', '1', '--local-db', missing],
                    log=self.logs.append)
            self.assertEqual(code, 2)
            self.assertFalse(os.path.exists(missing))
            self.assertTrue(any(
                'local warehouse not found' in m
                for m in self.logs))


if __name__ == '__main__':
    unittest.main()
