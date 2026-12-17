"""Top-pick ranking (feature): pure ranking maths.

Tests first. The module ranks only NEW BUY signals for a bar date;
paper trading is unchanged. Strength measures, percentiles, filters and
the tie-break chain are pinned here with hand-computed values.
"""
import json
import math
import os
import statistics
import sys
import tempfile
import unittest
from pathlib import Path

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import top_picks as tp
from adaptive_candidates import _atr_wilder as ref_atr_wilder

DATES = pd.bdate_range(end='2026-11-09', periods=30).strftime('%Y-%m-%d')
BAR = '2026-11-09'


def frame(n=30, close=100.0, high=None, low=None, volume=3000000.0,
          last_close=None, last_high=None, last_low=None, **cols):
    """Constant OHLC frame; last bar optionally overridden. Indicator
    columns are passed as kwargs (full-length lists or scalars)."""
    dates = pd.bdate_range(end=BAR, periods=n).strftime('%Y-%m-%d')
    if high is None:
        h = [close + 1.0] * n
    elif isinstance(high, (int, float)):
        h = [float(high)] * n
    else:
        h = list(high)
    if low is None:
        l = [close - 1.0] * n
    elif isinstance(low, (int, float)):
        l = [float(low)] * n
    else:
        l = list(low)
    c = [close] * n
    if last_close is not None:
        c[-1] = last_close
    if last_high is not None:
        h[-1] = last_high
    if last_low is not None:
        l[-1] = last_low
    f = pd.DataFrame({'trade_date': dates, 'open': c, 'high': h,
                      'low': l, 'close': c, 'volume': [volume] * n})
    for k, v in cols.items():
        f[k] = v if isinstance(v, (list, pd.Series)) else [v] * n
    return f


def cand(symbol, strength=1.0, relative63=0.1, volume_ratio=1.0,
         signal_id=None, strategy=1, missing=()):
    return {'strategy': strategy, 'symbol': symbol,
            'signal_id': signal_id or ('sig-' + symbol),
            'bar_date': BAR, 'strength': strength, 'relative63': relative63,
            'volume_ratio': volume_ratio, 'prefilter_volume_ratio': volume_ratio,
            'ref_close': 100.0, 'missing_inputs': list(missing)}


class MeasureTests(unittest.TestCase):
    def test_s1_breakout_over_prior_high_divided_by_atr14(self):
        # TR is 2.0 on every bar except the last (6.0); ATR14 at the last
        # bar is (13*2+6)/14 = 16/7. Prior 20-day high is 101.0.
        f = frame(last_close=105.0, last_high=106.0, last_low=104.0)
        name, value = tp.strength_measure(1, f)
        self.assertEqual(name, 'donchian_breakout_atr')
        self.assertAlmostEqual(value, 4.0 / (16.0 / 7.0), places=9)

    def test_s2_supertrend_gap_uses_prior_bar_final_upper(self):
        f = frame(final_upper=98.0, atr10=1.0)
        name, value = tp.strength_measure(2, f)
        self.assertEqual(name, 'supertrend_gap_atr10')
        self.assertAlmostEqual(value, 2.0, places=9)

    def test_s2_measure_has_spread(self):
        # The wrong formula (close-supertrend)/ATR is almost constant
        # (~3.0); the right one must spread across stocks.
        specs = [(100.0, 98.0, 1.0), (100.0, 95.0, 1.0), (100.0, 99.0, 2.0),
                 (102.0, 98.0, 1.0), (100.0, 97.0, 0.5)]
        values = []
        for close, fu, atr in specs:
            f = frame(close=close, final_upper=fu, atr10=atr)
            _, v = tp.strength_measure(2, f)
            values.append(v)
        lo, hi = np.percentile(values, [5, 95])
        self.assertGreater(hi - lo, 1.0)

    def test_s3_rsi_headroom(self):
        f = frame(rsi14=30.0)
        name, value = tp.strength_measure(3, f)
        self.assertEqual(name, 'rsi_headroom')
        self.assertAlmostEqual(value, 10.0, places=9)

    def test_s4_ema_spread_over_atr14(self):
        f = frame(ema20=105.0, ema50=100.0)
        name, value = tp.strength_measure(4, f)
        self.assertEqual(name, 'ema_spread_atr')
        self.assertAlmostEqual(value, 2.5, places=9)

    def test_s5_bollinger_reversion(self):
        f = frame(bb_lower=95.0, std20=2.5)
        name, value = tp.strength_measure(5, f)
        self.assertEqual(name, 'bollinger_reversion_std')
        self.assertAlmostEqual(value, -2.0, places=9)

    def test_s6_macd_histogram_over_atr14(self):
        f = frame(histogram=1.5)
        name, value = tp.strength_measure(6, f)
        self.assertEqual(name, 'macd_histogram_atr')
        self.assertAlmostEqual(value, 0.75, places=9)

    def test_s7_high_proximity(self):
        f = frame(distance_below_high_pct=12.5)
        name, value = tp.strength_measure(7, f)
        self.assertEqual(name, 'high_proximity')
        self.assertAlmostEqual(value, -12.5, places=9)

    def test_missing_indicator_column_gives_none(self):
        f = frame()
        for s in (2, 3, 4, 5, 6, 7):
            _, value = tp.strength_measure(s, f)
            self.assertIsNone(value)

    def test_zero_divisor_gives_none(self):
        f = frame(bb_lower=95.0, std20=0.0)
        _, value = tp.strength_measure(5, f)
        self.assertIsNone(value)
        f = frame(histogram=1.5)
        # ATR14 is 2.0 here, so S6 is fine; force a zero ATR via flat bars.
        flat = frame(close=100.0, high=100.0, low=100.0, histogram=1.5)
        _, value = tp.strength_measure(6, flat)
        self.assertIsNone(value)


class AtrTests(unittest.TestCase):
    def test_atr14_matches_adaptive_candidates_atr_wilder(self):
        rng = np.random.default_rng(7)
        close = 100.0 + np.cumsum(rng.normal(0, 1.5, 60))
        high = close + np.abs(rng.normal(0.5, 0.5, 60))
        low = close - np.abs(rng.normal(0.5, 0.5, 60))
        h = pd.Series(high)
        l = pd.Series(low)
        c = pd.Series(close)
        got = tp.atr_wilder(h, l, c, period=14)
        want = ref_atr_wilder(h, l, c, period=14)
        self.assertEqual(len(got), len(want))
        for a, b in zip(got, want):
            if pd.isna(b):
                self.assertTrue(pd.isna(a))
            else:
                self.assertAlmostEqual(a, b, places=9)

    def test_atr14_seed_is_mean_of_first_14_true_ranges(self):
        # Constant TR of 2.0: ATR14 is exactly 2.0 from index 14 on.
        f = frame(n=30)
        atr = tp.atr_wilder(f['high'], f['low'], f['close'], period=14)
        self.assertTrue(pd.isna(atr.iloc[13]))
        self.assertAlmostEqual(atr.iloc[14], 2.0, places=9)
        self.assertAlmostEqual(atr.iloc[-1], 2.0, places=9)


class NoLookaheadTests(unittest.TestCase):
    def test_no_lookahead(self):
        f = frame(rsi14=30.0)
        gate = {'status': 'PASS', 'relative63': 0.12, 'volume_ratio': 1.3}
        before = tp.compute_inputs(3, f, gate, BAR)
        # Append five bars after bar_date and change one of them.
        extra = pd.DataFrame({
            'trade_date': ['2026-11-10', '2026-11-11', '2026-11-12',
                           '2026-11-13', '2026-11-16'],
            'open': [200.0] * 5, 'high': [210.0] * 5, 'low': [190.0] * 5,
            'close': [205.0] * 5, 'volume': [9000000.0] * 5,
            'rsi14': [5.0] * 5})
        after = tp.compute_inputs(3, pd.concat([f, extra], ignore_index=True),
                                  gate, BAR)
        self.assertEqual(before, after)


class PercentileTests(unittest.TestCase):
    def test_percentile_average_rank_ties(self):
        self.assertEqual(tp.percentile_ranks([10.0, 20.0, 20.0, 30.0]),
                         [0.0, 50.0, 50.0, 100.0])

    def test_percentile_single_value_is_100(self):
        self.assertEqual(tp.percentile_ranks([7.0]), [100.0])

    def test_percentile_none_gets_zero(self):
        self.assertEqual(tp.percentile_ranks([1.0, None, 3.0]),
                         [0.0, 0.0, 100.0])

    def test_two_candidates_percentiles(self):
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=0.1, volume_ratio=1.0),
             cand('BBB', strength=3.0, relative63=0.2, volume_ratio=2.0)],
            {'strength': 50, 'relative63': 30, 'volume': 20})
        self.assertEqual(ranked[0]['symbol'], 'BBB')
        self.assertAlmostEqual(ranked[0]['score'], 100.0)
        self.assertEqual(ranked[1]['symbol'], 'AAA')
        self.assertAlmostEqual(ranked[1]['score'], 0.0)

    def test_unopposed_single_candidate(self):
        ranked = tp.rank_candidates([cand('AAA')], {'strength': 50, 'relative63': 30, 'volume': 20})
        self.assertEqual(len(ranked), 1)
        self.assertAlmostEqual(ranked[0]['score'], 100.0)
        rows = tp.rows_for_strategy(1, BAR, ranked, signals_n=1, missing_n=0,
                                    excluded=[], limit_inr=15000.0,
                                    ranking_version='top_pick_v1',
                                    state='PROVISIONAL', created_at='2026-11-09T10:00:00+05:30')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['unopposed'], 1)
        self.assertEqual(rows[0]['label'], 'TOP_PICK')

    def test_no_signal_row(self):
        rows = tp.rows_for_strategy(1, BAR, [], signals_n=0, missing_n=0,
                                    excluded=[], limit_inr=15000.0,
                                    ranking_version='top_pick_v1',
                                    state='FINAL', created_at='2026-11-09T10:00:00+05:30',
                                    finalized_at='2026-11-09T10:00:00+05:30')
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['rank'], 1)
        self.assertEqual(row['label'], 'NO_SIGNAL')
        self.assertIsNone(row['symbol'])
        self.assertIsNone(row['score'])
        self.assertEqual(row['state'], 'FINAL')

    def test_tie_break_chain(self):
        w = {'strength': 50, 'relative63': 30, 'volume': 20}
        # (1) higher score first.
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=0.1, volume_ratio=1.0),
             cand('BBB', strength=3.0, relative63=0.2, volume_ratio=2.0)], w)
        self.assertEqual([r['symbol'] for r in ranked], ['BBB', 'AAA'])
        # (2) equal score, higher strength percentile first.
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=0.2, volume_ratio=2.0),
             cand('BBB', strength=2.0, relative63=0.1, volume_ratio=1.0)], w)
        self.assertAlmostEqual(ranked[0]['score'], ranked[1]['score'])
        self.assertEqual(ranked[0]['symbol'], 'BBB')
        # (3) equal score and strength percentile, higher raw volume first.
        cands = [
            cand('AAA', strength=1.0, relative63=0.5, volume_ratio=1.0),
            cand('BBB', strength=1.0, relative63=0.3, volume_ratio=1.4),
            cand('CCC', strength=1.0, relative63=0.4, volume_ratio=1.1),
            cand('DDD', strength=1.0, relative63=0.2, volume_ratio=1.2),
            cand('EEE', strength=1.0, relative63=0.1, volume_ratio=1.5),
        ]
        ranked = tp.rank_candidates(cands, w)
        self.assertAlmostEqual(ranked[0]['score'], ranked[1]['score'])
        self.assertEqual(ranked[0]['symbol'], 'BBB')
        self.assertEqual(ranked[1]['symbol'], 'AAA')
        # (4) everything equal, symbol alphabetical.
        ranked = tp.rank_candidates(
            [cand('ZZZ', strength=1.0, relative63=0.1, volume_ratio=1.0),
             cand('AAA', strength=1.0, relative63=0.1, volume_ratio=1.0)], w)
        self.assertEqual([r['symbol'] for r in ranked], ['AAA', 'ZZZ'])

    def test_nan_input_gets_zero_percentile_and_is_recorded(self):
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=None, volume_ratio=float('nan'),
                  missing=('relative63', 'volume_ratio')),
             cand('BBB', strength=2.0, relative63=0.2, volume_ratio=2.0)],
            {'strength': 50, 'relative63': 30, 'volume': 20})
        aaa = [r for r in ranked if r['symbol'] == 'AAA'][0]
        self.assertEqual(aaa['pct_relative63'], 0.0)
        self.assertEqual(aaa['pct_volume'], 0.0)
        self.assertIn('relative63', aaa['missing_inputs'])
        self.assertIn('volume_ratio', aaa['missing_inputs'])

    def test_weights_from_policy(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'policy.json'
            p.write_text(json.dumps({
                'version': 'top_pick_v1', 'real_money_limit_inr': 15000,
                'weights': {'strength': 60, 'relative63': 20, 'volume': 20},
                'candidates_kept': 3, 'final_stamp_time_ist': '09:10'}))
            policy = tp.load_policy(p)
            self.assertEqual(policy['weights'], {'strength': 60, 'relative63': 20, 'volume': 20})
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=0.2, volume_ratio=1.0),
             cand('BBB', strength=2.0, relative63=0.1, volume_ratio=1.0)],
            {'strength': 60, 'relative63': 20, 'volume': 20})
        # With 60/20/20: AAA = 0 + 20 + 10 = 30; BBB = 60 + 0 + 10 = 70.
        self.assertAlmostEqual(ranked[0]['score'], 70.0)
        self.assertAlmostEqual(ranked[1]['score'], 30.0)


class FilterTests(unittest.TestCase):
    def test_adv_filter_matches_db_mjs_rule(self):
        # Median of close*volume over the last 20 sessions; floor 2e8.
        f = frame(volume=3000000.0)  # 100 * 3,000,000 = 3e8 >= floor
        got = tp.adv_check(f, 200000000, lookback=20)
        self.assertTrue(got['ok'])
        self.assertIsNone(got['reason'])
        self.assertAlmostEqual(got['median_inr'], 300000000.0)
        self.assertEqual(got['sessions'], 20)
        f2 = frame(volume=1000000.0)  # 1e8 < floor
        got2 = tp.adv_check(f2, 200000000, lookback=20)
        self.assertFalse(got2['ok'])
        self.assertEqual(got2['reason'], 'adv_below_floor')
        # Even lookback: median is the mean of the two middle values.
        vols = [1000000.0] * 10 + [3000000.0] * 10 + [2000000.0] * 10
        f3 = frame(n=30, volume=2000000.0)
        f3['volume'] = vols
        got3 = tp.adv_check(f3, 200000000, lookback=20)
        # Last 20 volumes: ten 3e6 then ten 2e6 -> traded 3e8 (x10), 2e8 (x10);
        # median = (2e8 + 3e8) / 2 = 2.5e8.
        self.assertAlmostEqual(got3['median_inr'], 250000000.0)

    def test_adv_history_short(self):
        f = frame(n=10, volume=3000000.0)
        got = tp.adv_check(f, 200000000, lookback=20)
        self.assertFalse(got['ok'])
        self.assertEqual(got['reason'], 'adv_history_short')
        self.assertEqual(got['sessions'], 10)

    def test_adv_skips_excluded_sessions(self):
        dates = pd.bdate_range(end=BAR, periods=30).strftime('%Y-%m-%d')
        excluded = frozenset([dates[-1]])
        f = frame(volume=3000000.0)
        got = tp.adv_check(f, 200000000, lookback=20, excluded_sessions=excluded)
        # Last bar excluded: median over the 20 sessions before it.
        self.assertTrue(got['ok'])
        self.assertEqual(got['sessions'], 20)

    def test_zero_paper_shares_excluded(self):
        inputs = {'strategy': 1, 'symbol': 'RICH-EQ', 'signal_id': 's1',
                  'bar_date': BAR, 'strength': 1.0, 'relative63': 0.1,
                  'volume_ratio': 1.0, 'prefilter_volume_ratio': 1.0,
                  'ref_close': 60000.0, 'missing_inputs': []}
        f = frame(volume=3000000.0)
        reason = tp.apply_filters(inputs, f, 200000000, 50000)
        self.assertEqual(reason, 'zero_paper_shares')
        inputs['ref_close'] = 100.0
        self.assertIsNone(tp.apply_filters(inputs, f, 200000000, 50000))

    def test_adv_filter_before_zero_shares(self):
        # A candidate failing both is reported as adv_below_floor.
        inputs = {'strategy': 1, 'symbol': 'RICH-EQ', 'signal_id': 's1',
                  'bar_date': BAR, 'strength': 1.0, 'relative63': 0.1,
                  'volume_ratio': 1.0, 'prefilter_volume_ratio': 1.0,
                  'ref_close': 60000.0, 'missing_inputs': []}
        f = frame(volume=1000.0)
        self.assertEqual(tp.apply_filters(inputs, f, 200000000, 50000),
                         'adv_below_floor')


class LimitTests(unittest.TestCase):
    def test_limit_demotes_too_costly_from_rank1(self):
        # Priced above the limit but below the paper target: stays ranked.
        ranked = tp.rank_candidates(
            [cand('AAA', strength=1.0, relative63=0.1, volume_ratio=1.0)],
            {'strength': 50, 'relative63': 30, 'volume': 20})
        rows = tp.rows_for_strategy(1, BAR, ranked, signals_n=1, missing_n=0,
                                    excluded=[], limit_inr=15000.0,
                                    ranking_version='top_pick_v1',
                                    state='PROVISIONAL', created_at='2026-11-09T10:00:00+05:30')
        # ref_close is 100 here; override the close to test the flag.
        c = dict(ranked[0])
        c['ref_close'] = 20000.0
        rows = tp.rows_for_strategy(1, BAR, [c], signals_n=1, missing_n=0,
                                    excluded=[], limit_inr=15000.0,
                                    ranking_version='top_pick_v1',
                                    state='PROVISIONAL', created_at='2026-11-09T10:00:00+05:30')
        # D4: the only candidate costs more than the limit, so no
        # fillable rank 1 exists: NO_SIGNAL with the skip reason.
        self.assertEqual(rows[0]['label'], 'NO_SIGNAL')
        comp = json.loads(rows[0]['components_json'])
        self.assertEqual(comp['no_signal_reason'],
                         'no_fillable_candidate')
        self.assertEqual(comp['skipped_manual_buy'][0]['reason'],
                         'too_costly')
        self.assertEqual(rows[0]['limit_inr_used'], 15000.0)
        # Same candidate, limit raised: affordable, one share fits.
        rows = tp.rows_for_strategy(1, BAR, [c], signals_n=1, missing_n=0,
                                    excluded=[], limit_inr=20000.0,
                                    ranking_version='top_pick_v1',
                                    state='PROVISIONAL', created_at='2026-11-09T10:00:00+05:30')
        self.assertEqual(rows[0]['not_affordable'], 0)
        self.assertEqual(rows[0]['shares_at_limit'], 1)

    def test_display_values(self):
        self.assertEqual(tp.display_values(100.0, 15000.0), (150, 0))
        self.assertEqual(tp.display_values(20000.0, 15000.0), (0, 1))
        self.assertEqual(tp.display_values(15000.0, 15000.0), (1, 0))
        self.assertEqual(tp.display_values(None, 15000.0), (None, None))
        self.assertEqual(tp.display_values(float('nan'), 15000.0), (None, None))


class ComputeInputsTests(unittest.TestCase):
    def test_compute_inputs_reads_gate_and_frame(self):
        f = frame(rsi14=30.0)
        gate = {'status': 'PASS', 'relative63': 0.12, 'volume_ratio': 1.3}
        out = tp.compute_inputs(3, f, gate, BAR)
        self.assertEqual(out['strength'], 10.0)
        self.assertEqual(out['strength_name'], 'rsi_headroom')
        self.assertEqual(out['relative63'], 0.12)
        self.assertEqual(out['volume_ratio'], 1.0)
        self.assertEqual(out['prefilter_volume_ratio'], 1.3)
        self.assertEqual(out['ref_close'], 100.0)
        self.assertEqual(out['missing_inputs'], [])
        self.assertIsNone(out['excluded_reason'])

    def test_compute_inputs_missing_gate_values_recorded(self):
        f = frame(rsi14=30.0)
        out = tp.compute_inputs(3, f, {'status': 'PASS'}, BAR)
        self.assertIsNone(out['relative63'])
        # The gate's volume_ratio is the prefilter display value, not
        # the signal-day volume ratio, which is computed from the
        # frame (constant volume -> 1.0) and is therefore not missing.
        self.assertIsNone(out['prefilter_volume_ratio'])
        self.assertEqual(out['volume_ratio'], 1.0)
        self.assertIn('relative63', out['missing_inputs'])
        self.assertNotIn('volume_ratio', out['missing_inputs'])

    def test_compute_inputs_strength_unavailable_excluded(self):
        f = frame()  # no rsi14 column for S3
        out = tp.compute_inputs(3, f, {'status': 'PASS'}, BAR)
        self.assertEqual(out['excluded_reason'], 'strength_unavailable')
        self.assertIsNone(out['strength'])


class MergeTests(unittest.TestCase):
    def test_merge_provisional_reranks(self):
        w = {'strength': 50, 'relative63': 30, 'volume': 20}
        existing = [dict(cand('AAA', strength=1.0, relative63=0.1, volume_ratio=1.0))]
        new = [cand('BBB', strength=3.0, relative63=0.2, volume_ratio=2.0)]
        merged = tp.merge_provisional(existing, new, w)
        self.assertEqual([r['symbol'] for r in merged], ['BBB', 'AAA'])
        # A re-run with the same signal id replaces, not duplicates.
        merged2 = tp.merge_provisional(merged, [cand('AAA', strength=5.0, relative63=0.1, volume_ratio=1.0)], w)
        self.assertEqual(len(merged2), 2)
        self.assertEqual(merged2[0]['symbol'], 'AAA')


class StoredCandidatesTests(unittest.TestCase):
    """M1: the rank-1 row stores every candidate's raw inputs, not
    only the top 3 rank rows, so a later provisional scan re-ranks the
    full group."""

    def test_rows_for_strategy_stores_all_candidates_on_rank1(self):
        w = {'strength': 50, 'relative63': 30, 'volume': 20}
        cands = [cand('AAA', strength=5.0, relative63=0.30, volume_ratio=1.0),
                 cand('BBB', strength=4.0, relative63=0.20, volume_ratio=1.0),
                 cand('CCC', strength=3.0, relative63=0.10, volume_ratio=1.0),
                 cand('DDD', strength=2.0, relative63=0.05, volume_ratio=1.0),
                 cand('EEE', strength=1.0, relative63=0.01, volume_ratio=1.0)]
        ranked = tp.rank_candidates(cands, w)
        rows = tp.rows_for_strategy(1, BAR, ranked, signals_n=5, missing_n=0,
                                    excluded=[], limit_inr=15000.0,
                                    ranking_version='top_pick_v1',
                                    state='PROVISIONAL', created_at='2026-11-09T10:00:00+05:30')
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]['candidates_n'], 5)
        comp1 = json.loads(rows[0]['components_json'])
        stored = comp1.get('candidates')
        self.assertIsNotNone(stored)
        self.assertEqual(len(stored), 5)
        self.assertEqual({c['symbol'] for c in stored},
                         {'AAA', 'BBB', 'CCC', 'DDD', 'EEE'})
        # Raw inputs only: no percentiles or scores are persisted.
        for c in stored:
            self.assertNotIn('pct_strength', c)
            self.assertNotIn('pct_relative63', c)
            self.assertNotIn('pct_volume', c)
            self.assertNotIn('score', c)
            self.assertIn('signal_id', c)
            self.assertIn('strength', c)
            self.assertIn('relative63', c)
            self.assertIn('volume_ratio', c)
            self.assertIn('ref_close', c)
            self.assertIn('missing_inputs', c)
        # Ranks 2-3 stay display rows without the full list.
        for r in rows[1:]:
            self.assertNotIn('candidates', json.loads(r['components_json']))

    def test_stored_full_candidates_parses_and_rejects_bad_shapes(self):
        good = {'candidates': [
            {'symbol': 'AAA', 'signal_id': 's1', 'strength': 1.0,
             'relative63': 0.1, 'volume_ratio': 1.0,
             'prefilter_volume_ratio': 1.3, 'ref_close': 100.0,
             'missing_inputs': [], 'strength_name': 'donchian_breakout_atr'},
            {'symbol': 'BBB', 'signal_id': 's2', 'strength': None,
             'relative63': None, 'volume_ratio': None,
             'prefilter_volume_ratio': None, 'ref_close': None,
             'missing_inputs': ['strength'], 'strength_name': None}]}
        out = tp.stored_full_candidates(good)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]['symbol'], 'AAA')
        self.assertIsNone(out[1]['strength'])
        self.assertEqual(out[1]['missing_inputs'], ['strength'])
        for bad in ({}, {'candidates': None}, {'candidates': 'nope'},
                    {'candidates': [{'symbol': 'AAA'}]},
                    {'candidates': [{'signal_id': 's1'}]},
                    {'candidates': [42]}):
            self.assertEqual(tp.stored_full_candidates(bad), [])


class PolicyTests(unittest.TestCase):
    def _policy(self, **over):
        d = {'version': 'top_pick_v1', 'real_money_limit_inr': 15000,
             'weights': {'strength': 50, 'relative63': 30, 'volume': 20},
             'candidates_kept': 3, 'final_stamp_time_ist': '09:10'}
        d.update(over)
        return d

    def test_policy_validation_rejects_bad_weights(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'policy.json'
            p.write_text(json.dumps(self._policy(weights={'strength': 60, 'relative63': 30, 'volume': 20})))
            with self.assertRaises(ValueError):
                tp.load_policy(p)

    def test_policy_validation_rejects_bad_limit(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'policy.json'
            p.write_text(json.dumps(self._policy(real_money_limit_inr=0)))
            with self.assertRaises(ValueError):
                tp.load_policy(p)

    def test_env_override_valid_and_invalid(self):
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / 'policy.json'
            p.write_text(json.dumps(self._policy()))
            old = os.environ.get('TOP_PICK_REAL_MONEY_LIMIT_INR')
            try:
                os.environ['TOP_PICK_REAL_MONEY_LIMIT_INR'] = '20000'
                self.assertEqual(tp.load_policy(p)['real_money_limit_inr'], 20000.0)
                os.environ['TOP_PICK_REAL_MONEY_LIMIT_INR'] = 'not-a-number'
                self.assertEqual(tp.load_policy(p)['real_money_limit_inr'], 15000.0)
                os.environ['TOP_PICK_REAL_MONEY_LIMIT_INR'] = '-5'
                self.assertEqual(tp.load_policy(p)['real_money_limit_inr'], 15000.0)
            finally:
                if old is None:
                    os.environ.pop('TOP_PICK_REAL_MONEY_LIMIT_INR', None)
                else:
                    os.environ['TOP_PICK_REAL_MONEY_LIMIT_INR'] = old


class HygieneTests(unittest.TestCase):
    def test_module_has_no_io_and_no_paper_v1(self):
        src = (Path(tp.__file__).read_text())
        for bad in ('paper_v1', 'tradinghistory-rohithvvs', 'requests',
                    'socket', 'urlopen', 'place_order'):
            self.assertNotIn(bad, src)


if __name__ == '__main__':
    unittest.main()


class ManualBuyFillableTests(unittest.TestCase):
    """WP-4 D4: rank 1 must be fillable by hand."""

    def rows(self, cands, strategy=1):
        ranked = tp.rank_candidates(
            cands, {'strength': 50, 'relative63': 30, 'volume': 20})
        return tp.rows_for_strategy(
            strategy, BAR, ranked, signals_n=len(cands), missing_n=0,
            excluded=[], limit_inr=15000.0,
            ranking_version='top_pick_v1', state='FINAL',
            created_at='2026-11-09T09:10:00+05:30',
            finalized_at='2026-11-09T09:10:00+05:30')

    def test_full_sleeve_promotes_next_fillable(self):
        a = cand('AAA', strength=3.0)
        a['manual_buy_block'] = 'sleeve_full'
        rows = self.rows([a, cand('BBB', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'BBB')
        self.assertEqual(rows[0]['label'], 'TOP_PICK')
        self.assertEqual(rows[1]['symbol'], 'AAA')
        self.assertEqual(rows[1]['label'], 'BACKUP')
        comp = json.loads(rows[1]['components_json'])
        self.assertFalse(comp['manual_buy']['fillable'])
        self.assertIn("paper book won't take this",
                      comp['manual_buy']['flag'])

    def test_20000_share_promotes_next_fillable(self):
        a = cand('AAA', strength=3.0)
        a['ref_close'] = 20000.0
        rows = self.rows([a, cand('BBB', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'BBB')
        comp = json.loads(rows[0]['components_json'])
        self.assertEqual(comp['skipped_manual_buy'][0]['symbol'], 'AAA')
        self.assertEqual(comp['skipped_manual_buy'][0]['reason'],
                         'too_costly')

    def test_isin_capped_promotes_next_fillable(self):
        a = cand('AAA', strength=3.0)
        a['manual_buy_block'] = 'isin_cap'
        rows = self.rows([a, cand('BBB', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'BBB')

    def test_sector_and_paused_blocked(self):
        for block in ('sector_blocked', 'paused'):
            a = cand('AAA', strength=3.0)
            a['manual_buy_block'] = block
            rows = self.rows([a, cand('BBB', strength=1.0)])
            self.assertEqual(rows[0]['symbol'], 'BBB', block)

    def test_none_fillable_no_signal_with_reason(self):
        a = cand('AAA', strength=3.0)
        a['manual_buy_block'] = 'sleeve_full'
        b = cand('BBB', strength=1.0)
        b['ref_close'] = 20000.0
        rows = self.rows([a, b])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['label'], 'NO_SIGNAL')
        comp = json.loads(rows[0]['components_json'])
        self.assertEqual(
            [x['reason'] for x in comp['skipped_manual_buy']],
            ['sleeve_full', 'too_costly'])

    def test_fillable_rank1_stays_rank1(self):
        rows = self.rows([cand('AAA', strength=3.0),
                          cand('BBB', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'AAA')
        comp = json.loads(rows[0]['components_json'])
        self.assertTrue(comp['manual_buy']['fillable'])
        self.assertEqual(comp['skipped_manual_buy'], [])

    def test_indicative_stop_s7_and_s1(self):
        stop = tp.indicative_stop(7, 1000.0, sma50=950.0)
        self.assertEqual(stop['level'], 900.0)
        self.assertIn('50-day average', stop['basis'])
        stop = tp.indicative_stop(1, 1000.0, prior10_low=940.0)
        self.assertEqual(stop['level'], 940.0)
        self.assertIsNone(tp.indicative_stop(3, 1000.0)['level'])


class EnginePickWriteBlockTests(unittest.TestCase):
    """WP-4 rework: the engine write path derives the manual-buy
    block from the paper book (read-only). No manual_buy_block flag
    is put on any candidate in these tests."""

    @classmethod
    def setUpClass(cls):
        import test_engine as fixtures
        cls.fixtures = fixtures
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        cls.fixtures.PaperTests.tearDownClass.__func__(cls)

    def setUp(self):
        self.fixtures.PaperTests.setUp(self)

    def insert_position(self, strategy, symbol, qty=500,
                        entry_price=100.0):
        import engine as e
        self.db.batch([(
            'INSERT INTO paper_positions(namespace,strategy,symbol,'
            'qty,entry_price,entry_at,high_water,mark_price,mark_at,'
            'updated_at,pending_exit) VALUES(?,?,?,?,?,?,?,?,?,?,0)',
            (e.NS, strategy, symbol, qty, entry_price,
             '2026-11-06T09:15:00+05:30', entry_price, entry_price,
             '2026-11-06T09:15:00+05:30',
             '2026-11-06T09:15:00+05:30'))])

    def write_picks(self, cands):
        import engine as e
        for c in cands:
            self.assertNotIn('manual_buy_block', c)
        out = e._top_pick_write(self.db, BAR, cands, [], 0,
                                self.fixtures.T)
        self.assertGreater(out['written'], 0)
        return self.db.query(
            "SELECT * FROM paper_top_picks WHERE namespace=? AND "
            "bar_date=? AND strategy=1 ORDER BY rank", (e.NS, BAR))

    def test_engine_pick_write_demotes_full_sleeve_without_test_flag(
            self):
        # Strategy 1 already holds max_positions_per_sleeve (9)
        # positions: no candidate of that sleeve is fillable, so
        # rank 1 is NO_SIGNAL and both blocked symbols stay visible
        # with the sleeve_full reason.
        for sym in ('RELIANCE-EQ', 'TCS-EQ', 'INFY-EQ', 'WIPRO-EQ',
                    'HCLTECH-EQ', 'TECHM-EQ', '360ONE-EQ', '3MINDIA-EQ',
                    'ABB-EQ'):
            self.insert_position(1, sym)
        rows = self.write_picks([cand('SBIN-EQ', strength=3.0),
                                 cand('ITC-EQ', strength=1.0)])
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['label'], 'NO_SIGNAL')
        comp = json.loads(rows[0]['components_json'])
        self.assertEqual(comp['no_signal_reason'],
                         'no_fillable_candidate')
        self.assertEqual(
            [(x['symbol'], x['reason'])
             for x in comp['skipped_manual_buy']],
            [('SBIN-EQ', 'sleeve_full'), ('ITC-EQ', 'sleeve_full')])

    def test_engine_pick_write_demotes_isin_cap_without_test_flag(
            self):
        # RELIANCE's ISIN is already held by 3 strategies
        # (max_strategies_per_isin): strategy 1's RELIANCE pick
        # drops to backup, TCS is promoted to rank 1.
        for strategy in (2, 3, 4):
            self.insert_position(strategy, 'RELIANCE-EQ')
        rows = self.write_picks([cand('RELIANCE-EQ', strength=3.0),
                                 cand('TCS-EQ', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'TCS-EQ')
        self.assertEqual(rows[0]['label'], 'TOP_PICK')
        self.assertEqual(rows[1]['symbol'], 'RELIANCE-EQ')
        self.assertEqual(rows[1]['label'], 'BACKUP')
        comp = json.loads(rows[1]['components_json'])
        self.assertEqual(comp['manual_buy']['block_reason'],
                         'isin_cap')
        self.assertFalse(comp['manual_buy']['fillable'])

    def test_engine_pick_write_demotes_sector_block_without_test_flag(
            self):
        # Strategy 1 already holds 3 Information Technology
        # positions (sector cap per sleeve): another IT pick is
        # sector-blocked and demoted, RELIANCE is promoted.
        for sym in ('TCS-EQ', 'INFY-EQ', 'WIPRO-EQ'):
            self.insert_position(1, sym)
        rows = self.write_picks([cand('HCLTECH-EQ', strength=3.0),
                                 cand('RELIANCE-EQ', strength=1.0)])
        self.assertEqual(rows[0]['symbol'], 'RELIANCE-EQ')
        self.assertEqual(rows[0]['label'], 'TOP_PICK')
        self.assertEqual(rows[1]['symbol'], 'HCLTECH-EQ')
        self.assertEqual(rows[1]['label'], 'BACKUP')
        comp = json.loads(rows[1]['components_json'])
        self.assertEqual(comp['manual_buy']['block_reason'],
                         'sector_blocked')
        self.assertFalse(comp['manual_buy']['fillable'])
