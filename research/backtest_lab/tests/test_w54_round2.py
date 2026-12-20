"""W54 round-2 rework tests.

Task 1: frozen S1-S7 exits are signal_exit at next session open,
never stop/target/time_exit.  Task 2: gross_profit/gross_loss sort
by gross P&L.  Task 3: broker matrix publishing.  Offline only.
"""
import importlib.util
import math
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import rebuild_adjusted
from research.backtest_lab.bhavcopy_parsers import Bar
from research.backtest_lab.config import DEFAULT_CONFIG
from research.backtest_lab.engine import BarPoint, Trade, run_backtest
from research.backtest_lab.metrics import window_metrics
from research.backtest_lab.publisher import SqliteStore
from research.backtest_lab.real_strategies import (
    _conditions, real_strategy)

_spec = importlib.util.spec_from_file_location(
    'run_backtest_lab', ROOT / 'scripts' / 'run_backtest_lab.py')
lab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lab)


def make_bars(isin, slope, amp, period, days=900):
    bars = []
    day = date(2018, 1, 1)
    i = 0
    while len(bars) < days:
        if day.weekday() < 5:
            price = 100.0 + i * slope \
                + amp * math.sin(i / period * 2 * math.pi)
            bars.append(BarPoint(
                day.isoformat(), isin, 'ACME', 'EQ',
                price, price * 1.005, price * 0.995, price,
                price, price * 1.005, price * 0.995, price, 10000))
            i += 1
        day += timedelta(days=1)
    return bars


class SignalExitTests(unittest.TestCase):
    def setUp(self):
        # Two patterns: together every S1-S7 entry condition fires.
        self.bars_by_isin = {
            'INE000A01001': make_bars('INE000A01001', 0.05, 10.0, 60),
            'INE000B01002': make_bars('INE000B01002', 0.10, 5.0, 30),
        }
        self.slip = DEFAULT_CONFIG.slippage_bps / 10000.0

    def test_s1_to_s7_signal_exits_next_open(self):
        for sid in range(1, 8):
            with self.subTest(strategy=sid):
                result = run_backtest(
                    self.bars_by_isin,
                    real_strategy(sid, self.bars_by_isin))
                self.assertTrue(result.trades,
                                'S%d produced no trades' % sid)
                reasons = {t.exit_reason for t in result.trades}
                self.assertEqual(reasons, {'signal_exit'})
                for trade in result.trades:
                    bars = self.bars_by_isin[trade.isin]
                    idx = {b.trade_date: i
                           for i, b in enumerate(bars)}
                    exit_i = idx[trade.exit_date]
                    entry_i = idx[trade.entry_date]
                    # Fill is exactly exit-bar raw open minus slip.
                    self.assertAlmostEqual(
                        trade.exit_price,
                        bars[exit_i].raw_open * (1.0 - self.slip))
                    # Exit condition fired on the prior session,
                    # at/after entry, and not earlier while held.
                    _entry, exit_flags = _conditions(sid, bars)
                    self.assertTrue(exit_flags[exit_i - 1])
                    self.assertGreaterEqual(exit_i - 1, entry_i)
                    self.assertFalse(
                        any(exit_flags[entry_i:exit_i - 1]),
                        'earlier exit condition was skipped')


class GrossSortingTests(unittest.TestCase):
    def test_gross_win_net_loss_counts_in_gross_profit(self):
        def trade(net, gross, charges):
            return Trade(
                isin='INE000A01001', symbol='ACME',
                entry_date='2025-01-02', entry_price=100.0, qty=10,
                exit_date='2025-06-02', exit_price=101.0,
                exit_reason='signal_exit', gross_pnl=gross,
                charges=charges, net_pnl=net, bars_held=5)
        trades = [trade(-5.0, 10.0, 15.0),    # gross win, net loss
                  trade(-30.0, -20.0, 10.0),  # gross loss
                  trade(90.0, 100.0, 10.0)]   # gross + net win
        equity = [('2025-01-31', 500000.0, 500000.0),
                  ('2025-06-30', 500055.0, 500055.0)]
        row = window_metrics(trades, equity, '2025-06-30', 'ALL')
        self.assertEqual(row['gross_profit'], 110.0)
        self.assertEqual(row['gross_loss'], -20.0)
        self.assertEqual(row['profit_factor'], 5.5)
        # win_pct stays net-based: 1 of 3.
        self.assertAlmostEqual(row['win_pct'], 100.0 / 3.0)


class BrokerMatrixTests(unittest.TestCase):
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

    def test_two_brokers_coexist_distinct_runs(self):
        results = lab.run_matrix(
            self.conn, self.store, ['1'], ['groww', 'upstox'],
            publish=True, log=self.logs.append)
        self.assertEqual(len(results), 2)
        rows = self.store.query(
            'SELECT run_id, charges_model FROM backtest_runs '
            'ORDER BY charges_model')
        self.assertEqual([r['charges_model'] for r in rows],
                         ['groww', 'upstox'])
        self.assertNotEqual(rows[0]['run_id'], rows[1]['run_id'])
        for row in rows:
            windows = self.store.query(
                'SELECT COUNT(*) AS n FROM backtest_windows '
                'WHERE run_id = ?', (row['run_id'],))
            self.assertEqual(windows[0]['n'], 6)
        # Idempotent rerun: same run_ids, still 2 runs.
        lab.run_matrix(self.conn, self.store, ['1'],
                       ['groww', 'upstox'], publish=True,
                       log=self.logs.append)
        n = self.store.query(
            'SELECT COUNT(*) AS n FROM backtest_runs')[0]['n']
        self.assertEqual(n, 2)


if __name__ == '__main__':
    unittest.main()
