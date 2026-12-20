"""W55 polish tests: S7 trailing-stop parity (offline, synthetic).

Frozen S7 rule: H = entry fill, active stop = 0.90*H immediately;
after each completed close H = max(H, close), next-session stop
0.90*H; no intraday/high update, no retroactive current-close
stop.  Priority: trail_gap (open) > queued SMA50 signal_exit
(open) > trail_touch (low).
"""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from research.backtest_lab.config import DEFAULT_CONFIG
from research.backtest_lab.engine import (
    BarPoint, SignalIntent, run_backtest)
from research.backtest_lab.real_strategies import (
    real_strategy, s7_trailing_stop_pct)

ISIN = 'INE000A01001'
SLIP = DEFAULT_CONFIG.slippage_bps / 10000.0


def bar(day, open_, high, low, close):
    return BarPoint(day, ISIN, 'ACME', 'EQ',
                    open_, high, low, close,
                    open_, high, low, close, 10000)


def run(bars, exit_dates=(), trailing=0.10):
    def strategy(day, history, busy):
        if day == bars[0].trade_date and ISIN not in busy:
            return [SignalIntent(
                isin=ISIN, trigger_adj=bars[0].adj_close,
                stop_adj=None, target_adj=None,
                trailing_stop_pct=trailing)]
        return []
    strategy.exit_dates_by_isin = {ISIN: set(exit_dates)}
    return run_backtest({ISIN: bars}, strategy)


class TrailingStopTests(unittest.TestCase):
    def test_trail_touch_after_high_water_rises(self):
        bars = [
            bar('2026-01-01', 100, 101, 99, 100),    # signal
            bar('2026-01-02', 100, 111, 99, 110),    # entry, H=110
            bar('2026-01-05', 105, 106, 98.5, 104),  # low < 99 stop
            bar('2026-01-06', 104, 105, 103, 104),
        ]
        result = run(bars)
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'trail_touch')
        self.assertEqual(trade.exit_date, '2026-01-05')
        self.assertAlmostEqual(trade.exit_price, 99.0 * (1 - SLIP))

    def test_trail_gap_beats_queued_signal_exit(self):
        bars = [
            bar('2026-01-01', 100, 101, 99, 100),
            bar('2026-01-02', 100, 121, 99, 120),    # H=120, stop 108
            bar('2026-01-05', 118, 119, 110, 115),   # SMA exit fires
            bar('2026-01-06', 107, 109, 106, 108),   # open <= 108
        ]
        result = run(bars, exit_dates=('2026-01-05',))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'trail_gap')
        self.assertAlmostEqual(trade.exit_price, 107.0 * (1 - SLIP))

    def test_signal_exit_when_trail_not_touched(self):
        bars = [
            bar('2026-01-01', 100, 101, 99, 100),
            bar('2026-01-02', 100, 106, 99, 105),    # H=105, stop 94.5
            bar('2026-01-05', 104, 105, 100, 102),   # SMA exit fires
            bar('2026-01-06', 101, 103, 100, 102),   # signal fill
        ]
        result = run(bars, exit_dates=('2026-01-05',))
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'signal_exit')
        self.assertEqual(trade.exit_date, '2026-01-06')
        self.assertAlmostEqual(trade.exit_price, 101.0 * (1 - SLIP))

    def test_no_intraday_high_update(self):
        bars = [
            bar('2026-01-01', 100, 101, 99, 100),
            # High 200 must NOT raise H; close 101 -> stop 90.9.
            bar('2026-01-02', 100, 200, 99, 101),
            bar('2026-01-05', 100, 102, 95, 100),
            bar('2026-01-06', 100, 102, 99, 101),
        ]
        result = run(bars)
        self.assertEqual(result.trades, [])
        self.assertEqual(len(result.open_trades), 1)

    def test_entry_day_trail_touch(self):
        bars = [
            bar('2026-01-01', 100, 101, 99, 100),
            bar('2026-01-02', 100, 101, 89, 95),  # low < 0.9*entry
            bar('2026-01-05', 95, 96, 94, 95),
        ]
        result = run(bars)
        self.assertEqual(len(result.trades), 1)
        trade = result.trades[0]
        self.assertEqual(trade.exit_reason, 'trail_touch')
        self.assertEqual(trade.exit_date, trade.entry_date)
        entry = 100.0 * (1 + SLIP)
        self.assertAlmostEqual(
            trade.exit_price, 0.9 * entry * (1 - SLIP))

    def test_invalid_trailing_pct_fails_closed(self):
        bars = [bar('2026-01-01', 100, 101, 99, 100),
                bar('2026-01-02', 100, 101, 99, 100)]
        with self.assertRaises(ValueError):
            run(bars, trailing=1.5)


class RealStrategyTrailingTests(unittest.TestCase):
    def test_s7_pct_read_from_frozen_config(self):
        self.assertAlmostEqual(s7_trailing_stop_pct(), 0.10)

    def test_s7_intent_trails_s6_does_not(self):
        from datetime import date, timedelta
        bars = []
        day = date(2024, 1, 1)
        for i in range(300):
            price = 100.0 + i * 0.5
            bars.append(bar(day.isoformat(), price, price * 1.005,
                            price * 0.995, price))
            day += timedelta(days=1)
        last = bars[-1].trade_date
        strategy = real_strategy(7, {ISIN: bars})
        intents = strategy(last, None, set())
        self.assertTrue(intents, 'S7 entry should fire')
        self.assertAlmostEqual(intents[0].trailing_stop_pct, 0.10)
        self.assertIsNone(intents[0].stop_adj)
        self.assertIsNone(intents[0].target_adj)
        strategy6 = real_strategy(6, {ISIN: bars})
        for intent in strategy6(last, None, set()):
            self.assertIsNone(intent.trailing_stop_pct)

if __name__ == '__main__':
    unittest.main()
