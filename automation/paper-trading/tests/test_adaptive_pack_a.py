"""WP-52.8 A1-A8 replay-only pack tests (provisional G1 params).

Fixture-only: no Turso, no Fyers, no network, no real DB. The guarded
ALTER / positions DDL is exercised on in-memory SQLite only and must not
be wired into the live shadow init path.
"""
import json
import math
import sqlite3
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
LIVE = ROOT.parents[1] / 'live'
for p in (str(ROOT), str(LIVE)):
    if p not in sys.path:
        sys.path.insert(0, p)

import pandas as pd

import adaptive_candidates as ac


def _days(n):
    out, d = [], date(2023, 1, 2)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _bars(closes, volumes=None, opens=None, half_range=0.002, symbol='AAA-EQ'):
    days = _days(len(closes))
    rows = []
    for i, c in enumerate(closes):
        o = opens[i] if opens is not None and opens[i] is not None else (
            closes[i - 1] if i else c)
        hr = half_range[i] if isinstance(half_range, (list, tuple)) else half_range
        rows.append({'symbol': symbol, 'trade_date': days[i],
                     'open': round(float(o), 2),
                     'high': round(max(o, c) * (1 + hr), 2),
                     'low': round(min(o, c) * (1 - hr), 2),
                     'close': round(float(c), 2),
                     'volume': int(volumes[i]) if volumes else 300000})
    return pd.DataFrame(rows)


def _grow(start, rate, n):
    out, px = [], start
    for _ in range(n):
        px *= (1 + rate)
        out.append(px)
    return out


def _fixture(strategy, mode='exit'):
    """(frame, trigger_window) per A strategy. mode='exit' appends a rise
    then a fall (indicator exit); mode='stop' crashes right after the
    trigger (protective stop)."""
    vol = None
    opens = None
    half = 0.002
    if strategy == 201:      # volume-confirmed 55d breakout
        closes = [100.0] * 260
        trigger = [103.0]
        vol = [300000] * 260 + [1200000]
        window = (260, 260)
    elif strategy == 202:    # pullback to rising SMA50, cross SMA20
        closes = _grow(100.0, 0.0015, 260)
        px = closes[-1]
        dip = []
        for _ in range(10):
            px *= 0.996
            dip.append(px)
        closes += dip
        trigger = []
        for _ in range(8):
            px *= 1.005
            trigger.append(px)
        window = (270, 277)
    elif strategy == 203:    # oversold bounce in a range (%R cross -80)
        closes = [100.0] * 260
        px = closes[-1]
        dip = []
        for _ in range(6):
            px *= 0.988
            dip.append(px)
        closes += dip
        trigger = [px * 1.025, px * 1.04]
        window = (266, 267)
    elif strategy == 204:    # 63d relative-strength breakout
        closes = [100.0] * 260
        trigger = _grow(100.0, 0.005, 40)
        window = (260, 299)
    elif strategy == 205:    # NR7 contraction then breakout
        closes = [100.0] * 260
        trigger = [102.0]
        half = [0.002] * 253 + [0.0005] * 7 + [0.002]
        window = (260, 260)
    elif strategy == 206:    # defensive low-vol trend cross SMA50
        closes = [100.0] * 260
        trigger = _grow(100.0, 0.004, 10)
        window = (260, 269)
    elif strategy == 207:    # gap-and-go momentum
        closes = _grow(100.0, 0.001, 260)
        px = closes[-1]
        trigger = [px * 1.045]
        opens = [None] * 260 + [px * 1.03]
        vol = [300000] * 260 + [1200000]
        window = (260, 260)
    elif strategy == 208:    # balanced multi-factor score
        closes = [100.0] * 260
        trigger = _grow(100.0, 0.005, 15)
        vol = [300000] * 260 + [400000] * 15
        window = (260, 274)
    else:
        raise AssertionError(strategy)
    closes = closes + trigger
    n_trig_end = len(closes)
    if mode == 'stop':
        closes = closes + [closes[-1] * 0.82]
    else:
        closes = closes + _grow(closes[-1], 0.006, 12)
        closes = closes + _grow(closes[-1], -0.009, 25)
    if vol is not None:
        vol = vol + [300000] * (len(closes) - len(vol))
    if opens is not None:
        opens = opens + [None] * (len(closes) - len(opens))
    if isinstance(half, list):
        half = half + [0.002] * (len(closes) - len(half))
    return _bars(closes, volumes=vol, opens=opens, half_range=half), window, n_trig_end


class RegistryTests(unittest.TestCase):
    def test_a_pack_live_shadow_and_ids_unique(self):
        self.assertEqual(sorted(ac.CANDIDATE_STRATEGIES),
                         list(range(101, 110)) + list(range(201, 209)))
        all_ids = ac.all_strategy_ids()
        self.assertEqual(len(all_ids), 24)
        self.assertEqual(len(set(all_ids)), 24)
        self.assertEqual(set(all_ids),
                         set(range(1, 8)) | set(range(101, 110))
                         | set(range(201, 209)))
        # All 17 live shadow + live paper from Mon 2027-01-04.
        for s in list(range(101, 110)) + list(range(201, 209)):
            self.assertEqual(ac.CANDIDATE_STRATEGIES[s]['status'],
                             'shadow')

    def test_registry_summary_shape(self):
        summary = ac.registry_summary()
        self.assertEqual(sorted(summary), sorted(ac.CANDIDATE_STRATEGIES))
        json.dumps(summary)  # JSON-safe, no callables
        for s, row in summary.items():
            for key in ('id', 'name', 'family', 'regime_fit', 'status'):
                self.assertIn(key, row, (s, key))
            self.assertEqual(row['id'], s)
            self.assertEqual(sorted(row['regime_fit']),
                             ['bear', 'bull', 'choppy', 'pullback'])
            self.assertTrue(all(v in ('best', 'partial', 'not')
                                for v in row['regime_fit'].values()))
        families = [summary[s]['family'] for s in range(201, 209)]
        self.assertEqual(len(set(families)), 8)

    def test_live_shadow_default_includes_all_17(self):
        import candidate_shadow as cs
        all17 = list(range(101, 110)) + list(range(201, 209))
        self.assertEqual(cs.default_strategies(), all17)
        self.assertEqual(ac.live_shadow_strategies(), all17)
        self.assertEqual(ac.replay_only_strategies(), [])
        self.assertEqual(cs.parse_strategies('201,202'), [201, 202])
        self.assertEqual(cs.parse_strategies(' 202, 201,202 '), [201, 202])
        with self.assertRaises(ValueError):
            cs.parse_strategies('999')
        with self.assertRaises(ValueError):
            cs.parse_strategies('abc')


class APackSignalTests(unittest.TestCase):
    def test_entry_and_indicator_exit_fixture_per_a(self):
        for s in range(201, 209):
            with self.subTest(strategy=s):
                df, window, _ = _fixture(s, 'exit')
                out = ac.candidate_signals(s, df)
                entries = [i for i, v in enumerate(out['entry_condition']) if v]
                exits = [i for i, v in enumerate(out['exit_condition']) if v]
                self.assertTrue(entries, f'{s}: no entry')
                self.assertTrue(window[0] <= entries[0] <= window[1],
                                f'{s}: first entry {entries[0]} not in {window}')
                self.assertTrue([i for i in exits if i > entries[0]],
                                f'{s}: no exit after entry')
                self.assertIn('stop_level', out.columns)
                self.assertIn('exit_reason', out.columns)

    def test_protective_stop_fixture_per_a(self):
        for s in range(201, 209):
            with self.subTest(strategy=s):
                df, window, trig_end = _fixture(s, 'stop')
                out = ac.candidate_signals(s, df)
                entries = [i for i, v in enumerate(out['entry_condition']) if v]
                self.assertTrue(entries, f'{s}: no entry')
                crash = len(df) - 1
                # The crash bar itself must be an exit for the stop reason
                # when the position opened in the trigger window is held.
                self.assertTrue(bool(out['exit_condition'].iloc[crash]),
                                f'{s}: crash bar is not an exit')
                self.assertEqual(str(out['exit_reason'].iloc[crash]), 'stop',
                                 f'{s}: crash exit reason')
                stop = float(out['stop_level'].iloc[crash])
                self.assertLess(float(df['close'].iloc[crash]), stop)


class Truncation17Tests(unittest.TestCase):
    def test_truncation_all_17_adaptive(self):
        # One universe for the cross-sectional candidates; every adaptive
        # strategy's past signals must survive removing future bars.
        frames = {}
        for k, sym in enumerate(('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ')):
            closes = []
            px = 100.0 + 50 * k
            for i in range(360):
                px *= (1 + 0.0012 + 0.004 * math.sin(i / 11.0 + k))
                closes.append(px)
            frames[sym] = _bars(closes, symbol=sym)
        universe = pd.concat(frames.values(), ignore_index=True)
        sector_map = {sym: f'Sector{k % 2}' for k, sym in enumerate(frames)}
        cut = 320
        cut_date = frames['AAA-EQ']['trade_date'].iloc[cut - 1]
        trunc_uni = universe[universe['trade_date'] <= cut_date]
        for s in sorted(ac.CANDIDATE_STRATEGIES):
            with self.subTest(strategy=s):
                df = frames['AAA-EQ']
                full = ac.candidate_signals(s, df, universe=universe,
                                            sector_map=sector_map)
                trunc = ac.candidate_signals(s, df.iloc[:cut],
                                             universe=trunc_uni,
                                             sector_map=sector_map)
                for col in ('entry_condition', 'exit_condition'):
                    self.assertTrue(
                        (full[col].iloc[:cut].to_numpy()
                         == trunc[col].to_numpy()).all(),
                        f'{s}: {col} changes when future bars are removed')


class ShadowDdlCodeOnlyTests(unittest.TestCase):
    def test_guarded_alter_and_positions_ddl_in_memory_only(self):
        import candidate_shadow as cs
        conn = sqlite3.connect(':memory:')

        class DB:
            def batch(self, stm):
                with conn:
                    for sql, args in stm:
                        conn.execute(sql, args)

            def query(self, sql, args=()):
                conn.row_factory = sqlite3.Row
                return [dict(r) for r in conn.execute(sql, args).fetchall()]

        db = DB()
        cs.init(db)
        cols = {r['name'] for r in db.query(
            'PRAGMA table_info(adaptive_candidate_trades)')}
        # Code-only: live init must not apply the new DDL.
        self.assertFalse(cols & set(cs.TRADE_EXTRA_COLUMNS))
        tables = {r['name'] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('adaptive_candidate_positions', tables)
        # Explicit apply (in-memory here) is guarded / idempotent.
        cs.apply_candidate_trade_columns(db)
        cs.apply_candidate_trade_columns(db)
        cols = {r['name'] for r in db.query(
            'PRAGMA table_info(adaptive_candidate_trades)')}
        self.assertTrue(set(cs.TRADE_EXTRA_COLUMNS) <= cols)
        self.assertEqual(set(cs.TRADE_EXTRA_COLUMNS),
                         {'exit_reason', 'gross_pnl_paise', 'charges_paise',
                          'regime_at_entry', 'source'})
        cs.apply_candidate_positions_ddl(db)
        cs.apply_candidate_positions_ddl(db)
        tables = {r['name'] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('adaptive_candidate_positions', tables)


class ShadowStrategiesOnlyListedTests(unittest.TestCase):
    def test_run_shadow_strategies_201_202_only_listed(self):
        import candidate_shadow as cs
        sys.path.insert(0, str(ROOT / 'tests'))
        try:
            from adaptive_fixtures import fresh_db, make_market, seed_pit
        finally:
            sys.path.pop(0)
        days, df, idx = make_market(n_days=300, seed=7, volume=300000)
        db = fresh_db(ROOT)
        seed_pit(db, 'adaptive_v1', days, sorted(df.symbol.unique()),
                 series='EQ')
        out = cs.run_shadow(db, 'adaptive_v1', df, idx, days[:270],
                            days[270:], strategies=[201, 202])
        self.assertEqual(set(out), {201, 202})
        daily = db.query('SELECT DISTINCT strategy FROM '
                         'adaptive_candidate_daily')
        self.assertEqual({r['strategy'] for r in daily}, {201, 202})


if __name__ == '__main__':
    unittest.main()
