"""SM-W54-2 tests: TV-parity pessimistic engine + metrics/windows."""
import unittest
from dataclasses import replace
from datetime import date, timedelta

from research.backtest_lab.config import BacktestConfig
from research.backtest_lab.engine import (
    BarPoint, SignalIntent, compute_charges, run_backtest,
    sma_trend_strategy)
from research.backtest_lab.metrics import (
    all_window_metrics, monthly_equity, sharpe_ratio, summary_hash,
    window_metrics)
from research.backtest_lab.windows import in_window, window_start

ISIN = 'INE000A01001'
ZERO = BacktestConfig(charges_model='zero', slippage_bps=0.0,
                      initial_capital=100000.0, ticket_cap_inr=100000.0,
                      risk_per_trade_inr=1000.0)


def bp(day, open_=100.0, high=101.0, low=99.0, close=100.0,
       volume=1000, adj_factor=1.0, series='EQ', isin=ISIN,
       symbol='ACME', quarantined=False):
    return BarPoint(
        trade_date=day, isin=isin, symbol=symbol, series=series,
        adj_open=open_ * adj_factor, adj_high=high * adj_factor,
        adj_low=low * adj_factor, adj_close=close * adj_factor,
        raw_open=open_, raw_high=high, raw_low=low, raw_close=close,
        volume=volume, quarantined=quarantined)


def one_shot(signal_day, stop=90.0, target=110.0, trigger=100.0,
             isin=ISIN):
    def strategy(day, history, busy):
        if day == signal_day and isin not in busy:
            return [SignalIntent(isin, trigger, stop, target)]
        return []
    return strategy


class EngineTests(unittest.TestCase):
    def test_signal_t_fills_t_plus_1_open(self):
        bars = [bp('2020-01-01', close=100),
                bp('2020-01-02', open_=101, high=102, low=100.5,
                   close=101),
                bp('2020-01-03', open_=111, high=112, low=110,
                   close=111)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              ZERO)
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.entry_date, '2020-01-02')
        self.assertEqual(trade.entry_price, 101.0)
        self.assertEqual(trade.exit_reason, 'gap_target')
        self.assertEqual(trade.qty, 90)  # floor(1000/(101-90))

    def test_look_ahead_mutating_future_never_changes_signal(self):
        def make(future_close):
            bars = []
            day = date(2020, 1, 1)
            price = 100.0
            for i in range(80):
                price *= 1.01 if i > 55 else 1.0
                close = future_close if i == 79 else price
                bars.append(bp((day + timedelta(days=i)).isoformat(),
                               open_=close, high=close * 1.01,
                               low=close * 0.99, close=close))
            return bars
        config = replace(ZERO, sma_fast=5, sma_slow=10)
        base = run_backtest({ISIN: make(200.0)},
                            sma_trend_strategy(config), config)
        mutated = run_backtest({ISIN: make(20.0)},
                               sma_trend_strategy(config), config)
        # Entries before the mutated final bar are identical.
        def entries(result):
            return [(t.entry_date, t.entry_price, t.qty)
                    for t in result.trades + result.open_trades]
        self.assertEqual(entries(base), entries(mutated))
        self.assertGreaterEqual(base.counters['signals'], 1)

    def test_same_bar_stop_before_target(self):
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=100, high=100.5, low=99.5,
                   close=100),
                bp('2020-01-03', open_=100, high=115, low=85,
                   close=100)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              ZERO)
        self.assertEqual(result.trades[0].exit_reason, 'stop')
        self.assertEqual(result.trades[0].exit_price, 90.0)
        self.assertLess(result.trades[0].net_pnl, 0)

    def test_gap_through_stop_fills_at_open(self):
        config = replace(ZERO, slippage_bps=10.0)
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=100, high=100.5, low=99.5,
                   close=100),
                bp('2020-01-03', open_=80, high=82, low=78, close=80)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              config)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'gap_stop')
        self.assertAlmostEqual(trade.exit_price, 80 * 0.999)

    def test_entry_gap_skip(self):
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=102, high=103, low=101,
                   close=102)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              ZERO)
        self.assertEqual(result.counters['skipped_gap'], 1)
        self.assertEqual(result.counters['entries'], 0)

    def test_zero_volume_and_be_deferral(self):
        bars = [bp('2020-01-01'),
                bp('2020-01-02', volume=0),
                bp('2020-01-03', series='BE'),
                bp('2020-01-06', open_=100, high=100.5, low=99.5,
                   close=100),
                bp('2020-01-07', open_=111, high=112, low=110,
                   close=111)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              ZERO)
        self.assertEqual(result.trades[0].entry_date, '2020-01-06')
        self.assertEqual(result.counters['entry_deferrals'], 2)
        self.assertEqual(result.counters['blocked_series'], 1)

    def test_raw_vs_adjusted_split_pnl(self):
        # Signal in adjusted terms (post-split scale).  Fill bar raw
        # price is 200 with factor 0.5, so raw stop = 180, qty sized
        # on raw risk; exit raw 220 = adjusted 110 target.
        bars = [bp('2020-01-01', close=100),
                bp('2020-01-02', open_=200, high=202, low=198,
                   close=200, adj_factor=0.5),
                bp('2020-01-03', open_=220, high=222, low=218,
                   close=220, adj_factor=0.5)]
        result = run_backtest({ISIN: bars}, one_shot('2020-01-01'),
                              ZERO)
        trade = result.trades[0]
        self.assertEqual(trade.entry_price, 200.0)
        self.assertEqual(trade.qty, 50)  # 1000/(200-180)
        self.assertEqual(trade.exit_price, 220.0)
        self.assertEqual(trade.gross_pnl, 1000.0)
        self.assertEqual(trade.r_multiple, 1.0)

    def test_delisting_haircut_after_carry(self):
        other = 'INE000B01002'
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=100, high=100.5, low=99.5,
                   close=100)]
        clock = [bp('2020-01-%02d' % d, isin=other, symbol='CLK')
                 for d in range(1, 28)]
        config = replace(ZERO, max_carry_sessions=3)
        result = run_backtest({ISIN: bars, other: clock},
                              one_shot('2020-01-01'), config)
        self.assertEqual(result.counters['delisting_exits'], 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'delisting_haircut')
        self.assertAlmostEqual(trade.exit_price, 80.0)

    def test_charges_groww_preset(self):
        preset = BacktestConfig().charge_preset()
        buy = compute_charges(preset, 'BUY', 10000.0)
        sell = compute_charges(preset, 'SELL', 10000.0)
        self.assertGreater(buy, 0)
        self.assertGreater(sell, buy)  # DP on sell
        with self.assertRaises(ValueError):
            compute_charges(preset, 'HOLD', 100.0)

    def test_summary_hash_deterministic_input_order(self):
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=100, high=100.5, low=99.5,
                   close=100),
                bp('2020-01-03', open_=111, high=112, low=110,
                   close=111)]
        first = run_backtest({ISIN: bars}, one_shot('2020-01-01'), ZERO)
        second = run_backtest({ISIN: list(reversed(bars))},
                              one_shot('2020-01-01'), ZERO)
        self.assertEqual(first.summary_hash(), second.summary_hash())
        self.assertEqual(len(first.summary_hash()), 64)


class MetricsTests(unittest.TestCase):
    def _result(self):
        bars = [bp('2020-01-01'),
                bp('2020-01-02', open_=100, high=100.5, low=99.5,
                   close=100),
                bp('2020-01-03', open_=111, high=112, low=110,
                   close=111)]
        return run_backtest({ISIN: bars}, one_shot('2020-01-01'), ZERO)

    def test_gross_loss_zero_profit_factor_none(self):
        result = self._result()
        row = window_metrics(result.trades, result.equity,
                             '2020-01-03', 'ALL', ZERO)
        self.assertEqual(row['gross_loss'], 0)
        self.assertIsNone(row['profit_factor'])
        self.assertEqual(row['closed_trades'], 1)
        self.assertEqual(row['win_pct'], 100.0)

    def test_sharpe_none_under_12_months(self):
        equity = [('2020-%02d-28' % m, 100000.0 * (1 + 0.01 * m),
                   100000.0) for m in range(1, 7)]
        self.assertIsNone(sharpe_ratio(equity, 0.02, ZERO))

    def test_sharpe_present_with_enough_months(self):
        equity = []
        value = 100000.0
        for i in range(30):
            value *= 1.02 if i % 3 else 0.99
            equity.append(('%04d-%02d-28' % (2020 + i // 12,
                                              i % 12 + 1),
                           value, value))
        self.assertIsNotNone(sharpe_ratio(equity, 0.02, ZERO))
        rows = monthly_equity(equity)
        self.assertEqual(len(rows), 30)
        self.assertTrue(all(r['drawdown'] <= 0 for r in rows))

    def test_all_six_windows(self):
        result = self._result()
        rows = all_window_metrics(result.trades, result.equity,
                                  '2020-01-03', ZERO)
        self.assertEqual([r['window'] for r in rows],
                         ['ALL', '1Y', '3Y', '5Y', '8Y', '15Y'])
        self.assertTrue(all(r['closed_trades'] == 1 for r in rows))
        self.assertEqual(str(window_start('2020-02-29', '1Y')),
                         '2019-02-28')
        self.assertTrue(in_window('2019-06-01', '2020-01-03', '1Y'))
        self.assertFalse(in_window('2018-06-01', '2020-01-03', '1Y'))
        with self.assertRaises(ValueError):
            window_start('2020-01-03', '2Y')

    def test_window_slices_by_exit_date(self):
        result = self._result()
        row = window_metrics(result.trades, result.equity,
                             '2025-01-03', '1Y', ZERO)
        self.assertEqual(row['closed_trades'], 0)
        self.assertIsNone(row['win_pct'])

    def test_summary_hash_ignores_host_and_created(self):
        meta = {'strategy_id': 'S1', 'config_hash': 'abc',
                'code_sha': 'deadbeef', 'data_snapshot_date':
                '2026-12-19', 'universe': 'NIFTY500',
                'start_date': '2008-01-01', 'end_date': '2026-12-19',
                'initial_capital': 500000.0,
                'charges_model': 'groww_delivery', 'slippage_bps': 5.0,
                'host_role': 'junior-muse',
                'created_at': '2026-12-20T08:52:00+05:30'}
        rows = [{'window': 'ALL', 'net_pnl': 123.4567891}]
        other = dict(meta, host_role='grok',
                     created_at='2026-12-20T09:02:00+05:30')
        self.assertEqual(summary_hash(meta, rows),
                         summary_hash(other, rows))


if __name__ == '__main__':
    unittest.main()
