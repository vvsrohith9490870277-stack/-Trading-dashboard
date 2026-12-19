"""Task 3 tests: engine hook for top-pick ranking (best-effort, after
the live batch). Same fixtures style as tests/test_sector_cap.py.

The fake indicator adds the strategy's indicator columns with fixed
values, so the ranking inputs are computable. Frames use volume
3,000,000 (close 100 -> traded value 30 crore, above the 20-crore ADV
floor) unless a test says otherwise.
"""
import json
import unittest
import sys
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pandas as pd

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine as e
import top_picks as tp
import test_engine as fixtures

MON_16 = fixtures.T.replace(hour=16)          # 2026-11-09 16:00 IST
# Wednesday 2026-11-11: the target is Monday 2026-11-09 (a normal session).
# Monday 08:50 cannot be used: its target is the Muhurat session
# 2026-11-08, on which the frozen indicator forces entry_condition False.
WED_0850 = fixtures.T.replace(day=11, hour=8, minute=50)
WED_0915 = fixtures.T.replace(day=11, hour=9, minute=15)
WED_0920 = fixtures.T.replace(day=11, hour=9, minute=20)

IND_COLS = {'atr10': 1.0, 'final_upper': 98.0, 'rsi14': 30.0,
            'ema20': 105.0, 'ema50': 100.0, 'bb_lower': 95.0,
            'std20': 2.5, 'histogram': 1.5,
            'distance_below_high_pct': 12.5}


def frame_for(symbols, end='2026-11-09', close=100.0, volume=3000000.0,
              closes=None, volumes=None, last_closes=None):
    dates = pd.bdate_range(end=end, periods=300).strftime('%Y-%m-%d')
    if dates[-1] != end:
        # A non-business-day end (e.g. the Muhurat session) is appended.
        dates = list(dates) + [end]
    frames = []
    for sym in symbols:
        c = (closes or {}).get(sym, close)
        v = (volumes or {}).get(sym, volume)
        f = pd.DataFrame({'trade_date': dates, 'open': c, 'high': c + 1.0,
                          'low': c - 1.0, 'close': c, 'volume': v})
        if last_closes and sym in last_closes:
            # Move only the last bar's close: S1 strength is
            # (last close - prior 20-day high) / ATR14, so the strength
            # order follows the last-close order. The whole last bar
            # moves (open too) so the row stays OHLC-consistent.
            lc = float(last_closes[sym])
            f.loc[f.index[-1], 'open'] = lc
            f.loc[f.index[-1], 'close'] = lc
            f.loc[f.index[-1], 'high'] = lc + 1.0
            f.loc[f.index[-1], 'low'] = lc - 1.0
        f['symbol'] = sym
        frames.append(f)
    return pd.concat(frames, ignore_index=True)


def bench(end='2026-11-09'):
    dates = pd.bdate_range(end=end, periods=300).strftime('%Y-%m-%d')
    return pd.DataFrame({'trade_date': dates, 'open': 100., 'high': 101.,
                         'low': 99., 'close': 100., 'volume': 100.})


def make_indicator(target_strategy, indicators=None, exit_condition=False,
                   entry_symbols=None):
    def indicator(i, g):
        sym = str(g['symbol'].iloc[0])
        enters = (i == target_strategy) and (
            entry_symbols is None or sym in entry_symbols)
        f = g.assign(entry_condition=enters, exit_condition=exit_condition)
        cols = dict(IND_COLS)
        if indicators and sym in indicators:
            cols.update(indicators[sym])
        for k, v in cols.items():
            f[k] = v
        return f
    return indicator


def make_gate(relative63=None):
    def evaluate(g, benchmark, target):
        sym = None
        if len(g) and 'symbol' in g.columns:
            sym = str(g['symbol'].iloc[0])
        return {'status': 'PASS',
                'relative63': (relative63 or {}).get(sym, 0.12),
                'volume_ratio': 1.3}
    return evaluate


class TopPickScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def insert_position(self, strategy, symbol, qty=500, entry_price=100.0):
        self.db.batch([('INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at,pending_exit) VALUES(?,?,?,?,?,?,?,?,?,?,0)',
                        (e.NS, strategy, symbol, qty, entry_price, '2026-11-06T09:15:00+05:30', entry_price, entry_price, '2026-11-06T09:15:00+05:30', '2026-11-06T09:15:00+05:30'))])

    def watermark(self, strategy, symbol, bar_date='2026-11-06'):
        self.db.batch([('INSERT INTO paper_watermarks VALUES(?,?,?,?)',
                        (e.NS, strategy, symbol, bar_date))])

    def run_scan(self, frame, target_strategy=1, clock=MON_16,
                 indicators=None, relative63=None, exit_condition=False,
                 entry_symbols=None):
        # The benchmark must end on the frame's last bar: at 08:50 the
        # target is the previous session, so a later benchmark would make
        # the input filter treat every frame as stale.
        end = str(frame['trade_date'].max())
        with patch.object(e, 'now', return_value=clock), \
                patch.object(e, 'universe', return_value=sorted(set(frame['symbol']))), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark', return_value=bench(end)), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate(relative63)), \
                patch.object(e, 'indicator', side_effect=make_indicator(
                    target_strategy, indicators, exit_condition,
                    entry_symbols)):
            return e.scan(self.db, None)

    def pick_rows(self, bar_date='2026-11-09'):
        return self.db.query(
            "SELECT * FROM paper_top_picks WHERE namespace=? AND bar_date=? "
            "ORDER BY strategy, rank", (e.NS, bar_date))

    def live_buys(self, symbol=None):
        q = ("SELECT * FROM paper_signals WHERE namespace=? AND side='BUY' "
             "AND status='pending'")
        args = [e.NS]
        if symbol is not None:
            q += ' AND symbol=?'
            args.append(symbol)
        return self.db.query(q, tuple(args))

    def test_scan_writes_provisional_rows_for_new_buy_signals_only(self):
        # 08:50 Wednesday: target is Monday 2026-11-09; DDD has no Monday
        # bar so the scan is incomplete -> PROVISIONAL. AAA gets a new
        # BUY; BBB is held (entry rule met, no new signal); CCC has no
        # entry.
        self.watermark(1, 'AAA-EQ', '2026-11-08')
        self.watermark(1, 'BBB-EQ', '2026-11-08')
        self.watermark(1, 'CCC-EQ', '2026-11-08')
        self.watermark(1, 'DDD-EQ', '2026-11-08')
        self.insert_position(1, 'BBB-EQ')
        frame = frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ'], end='2026-11-09')
        ddd = frame_for(['DDD-EQ'], end='2026-11-06')
        frame = pd.concat([frame, ddd], ignore_index=True)
        r = self.run_scan(frame, target_strategy=1, clock=WED_0850,
                          entry_symbols={'AAA-EQ'})
        self.assertEqual(r['signals_queued'], 1)
        self.assertEqual(len(self.live_buys('AAA-EQ')), 1)
        self.assertEqual(self.live_buys('BBB-EQ'), [])
        rows = self.pick_rows('2026-11-09')
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['strategy'], 1)
        self.assertEqual(row['rank'], 1)
        self.assertEqual(row['label'], 'TOP_PICK')
        self.assertEqual(row['symbol'], 'AAA-EQ')
        self.assertEqual(row['state'], 'PROVISIONAL')
        self.assertEqual(row['unopposed'], 1)
        self.assertEqual(row['candidates_n'], 1)
        self.assertEqual(row['signals_n'], 1)
        self.assertEqual(row['missing_n'], 1)
        self.assertIsNone(row['finalized_at'])
        self.assertEqual(row['limit_inr_used'], 15000.0)
        self.assertEqual(row['shares_at_limit'], 150)

    def test_scan_reads_history_once_for_top_picks(self):
        # WP-52.3: pass A, pass B and the top-pick ranking all serve
        # from the fetch-once snapshot, so read_history runs once
        # (the snapshot build for this small universe), not once per
        # chunk per pass. Picks are unchanged.
        import os
        import tempfile
        self.watermark(1, 'AAA-EQ', '2026-11-08')
        self.watermark(1, 'BBB-EQ', '2026-11-08')
        frame = frame_for(['AAA-EQ', 'BBB-EQ'], end='2026-11-09')
        calls = {'n': 0}

        def counting_read(db, symbols, target):
            calls['n'] += 1
            return frame

        with tempfile.TemporaryDirectory() as snap_dir, \
                patch.dict(os.environ,
                           {'PAPER_BAR_SNAPSHOT_DIR': snap_dir}), \
                patch.object(e, 'now', return_value=WED_0850), \
                patch.object(e, 'universe',
                             return_value=['AAA-EQ', 'BBB-EQ']), \
                patch.object(e, 'read_history', side_effect=counting_read), \
                patch.object(e.pf, 'benchmark',
                             return_value=bench('2026-11-09')), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator', side_effect=make_indicator(
                    1, entry_symbols={'AAA-EQ'})):
            r = e.scan(self.db, None)
        self.assertEqual(calls['n'], 1)
        self.assertEqual(r['signals_queued'], 1)
        rows = self.pick_rows('2026-11-09')
        # Complete scan stamps FINAL for all 7 strategies; only
        # strategy 1 has a pick.
        self.assertEqual([row['symbol'] for row in rows if row['symbol']],
                         ['AAA-EQ'])

    def test_rerun_adds_late_signal_and_reranks_while_provisional(self):
        # Run 1 (08:50 Tue): AAA has the Monday bar; DDD/EEE/FFF do not,
        # and 3 of 4 symbols missing is a majority, so watermarks do not
        # move. Run 2 (08:50 Tue): DDD/EEE/FFF now have Monday bars ->
        # new BUYs -> merged with AAA's provisional candidate and
        # re-ranked.
        for sym in ('AAA-EQ', 'DDD-EQ', 'EEE-EQ', 'FFF-EQ'):
            self.watermark(1, sym, '2026-11-08')
        frame1 = pd.concat([
            frame_for(['AAA-EQ'], end='2026-11-09'),
            frame_for(['DDD-EQ', 'EEE-EQ', 'FFF-EQ'], end='2026-11-06')],
            ignore_index=True)
        rel = {'AAA-EQ': 0.30, 'DDD-EQ': 0.10, 'EEE-EQ': 0.20, 'FFF-EQ': 0.05}
        r1 = self.run_scan(frame1, target_strategy=1, clock=WED_0850,
                           relative63=rel)
        self.assertEqual(r1['signals_queued'], 1)
        rows1 = self.pick_rows('2026-11-09')
        self.assertEqual(len(rows1), 1)
        self.assertEqual(rows1[0]['symbol'], 'AAA-EQ')
        self.assertEqual(rows1[0]['state'], 'PROVISIONAL')
        frame2 = frame_for(['AAA-EQ', 'DDD-EQ', 'EEE-EQ', 'FFF-EQ'],
                           end='2026-11-09')
        r2 = self.run_scan(frame2, target_strategy=1, clock=WED_0850,
                           relative63=rel)
        self.assertEqual(r2['signals_queued'], 3)
        rows2 = self.pick_rows('2026-11-09')
        # Run 2 completed the data (no symbol missing the bar), so it
        # stamps FINAL in the same run: strategy 1 keeps its top 3 of 4
        # candidates, and the other six strategies get NO_SIGNAL rows.
        self.assertEqual(len(rows2), 9)
        s1 = [r for r in rows2 if r['strategy'] == 1]
        self.assertEqual(len(s1), 3)
        self.assertEqual(s1[0]['state'], 'FINAL')
        self.assertEqual(s1[0]['candidates_n'], 4)
        self.assertEqual(s1[0]['signals_n'], 4)
        symbols = [r['symbol'] for r in s1]
        self.assertEqual(symbols, ['AAA-EQ', 'EEE-EQ', 'DDD-EQ'])
        self.assertEqual([r['rank'] for r in s1], [1, 2, 3])

    def test_two_provisional_scans_with_more_than_three_candidates_match_full_ranking(self):
        # M1 acceptance test. Scan 1 (08:50 Tue): AAA/BBB/CCC/DDD have
        # Monday bars, EEE/FFF do not -> 4 candidates, PROVISIONAL.
        # Scan 2 (08:50 Tue, still before 09:10): EEE now has its Monday
        # bar, FFF still missing -> still PROVISIONAL. The stored top 3
        # of scan 1 must not lose DDD: the merged ranking must equal one
        # full ranking of all five candidates.
        rel = {'AAA-EQ': 0.30, 'BBB-EQ': 0.20, 'CCC-EQ': 0.10,
               'DDD-EQ': 0.05, 'EEE-EQ': 0.01}
        last = {'AAA-EQ': 105.0, 'BBB-EQ': 104.0, 'CCC-EQ': 103.0,
                'DDD-EQ': 102.0, 'EEE-EQ': 106.0}
        rows2 = self._run_two_provisional_scans(rel, last)
        s1 = [r for r in rows2 if r['strategy'] == 1]
        self.assertEqual(len(s1), 3)
        self.assertEqual(s1[0]['state'], 'PROVISIONAL')
        self.assertEqual(s1[0]['missing_n'], 4)
        # Expected: one full ranking of the union of all five raw inputs,
        # computed the same way the scan computes them.
        inputs = []
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ', 'EEE-EQ'):
            f = frame_for([sym], end='2026-11-09', last_closes=last)
            gate = {'status': 'PASS', 'relative63': rel[sym],
                    'volume_ratio': 1.3}
            inp = tp.compute_inputs(1, f, gate, '2026-11-09')
            self.assertIsNone(tp.apply_filters(
                inp, f, 200000000, 50000, lookback=20,
                excluded_sessions=frozenset()), sym)
            # The scan adds symbol/signal_id around the computed inputs.
            inputs.append({'symbol': sym, 'signal_id': 'sig-' + sym,
                           **inp})
        ranked = tp.rank_candidates(
            inputs, {'strength': 50, 'relative63': 30, 'volume': 20})
        expected = tp.rows_for_strategy(
            1, '2026-11-09', ranked, signals_n=5, missing_n=4,
            excluded=[], limit_inr=15000.0, ranking_version='top_pick_v1',
            state='PROVISIONAL', created_at='2026-11-11T08:50:00+05:30')
        self.assertEqual(s1[0]['symbol'], expected[0]['symbol'])
        self.assertAlmostEqual(s1[0]['score'], expected[0]['score'])
        self.assertEqual(s1[0]['candidates_n'], 5)
        self.assertEqual(s1[0]['signals_n'], 5)
        self.assertEqual([r['symbol'] for r in s1],
                         [r['symbol'] for r in expected])
        self.assertEqual([r['score'] for r in s1],
                         [r['score'] for r in expected])

    def test_missing_stored_list_falls_back_to_rank_rows(self):
        # Back-compat: a rank-1 row written before the full list was
        # stored (no 'candidates' key) still re-ranks from the stored
        # top-3 rows, and does not crash. The merged set is then the
        # top 3 of scan 1 plus scan 2's new candidate.
        rel = {'AAA-EQ': 0.30, 'BBB-EQ': 0.20, 'CCC-EQ': 0.10,
               'DDD-EQ': 0.05, 'EEE-EQ': 0.01}
        last = {'AAA-EQ': 105.0, 'BBB-EQ': 104.0, 'CCC-EQ': 103.0,
                'DDD-EQ': 102.0, 'EEE-EQ': 106.0}
        rows2 = self._run_two_provisional_scans(rel, last,
                                                strip_stored_list=True)
        s1 = [r for r in rows2 if r['strategy'] == 1]
        self.assertEqual(len(s1), 3)
        self.assertEqual(s1[0]['state'], 'PROVISIONAL')
        # Expected: one full ranking of the stored top 3 plus EEE.
        inputs = []
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'EEE-EQ'):
            f = frame_for([sym], end='2026-11-09', last_closes=last)
            gate = {'status': 'PASS', 'relative63': rel[sym],
                    'volume_ratio': 1.3}
            # The scan adds symbol/signal_id around the computed inputs.
            inputs.append({'symbol': sym, 'signal_id': 'sig-' + sym,
                           **tp.compute_inputs(1, f, gate, '2026-11-09')})
        ranked = tp.rank_candidates(
            inputs, {'strength': 50, 'relative63': 30, 'volume': 20})
        expected = tp.rows_for_strategy(
            1, '2026-11-09', ranked, signals_n=4, missing_n=4,
            excluded=[], limit_inr=15000.0, ranking_version='top_pick_v1',
            state='PROVISIONAL', created_at='2026-11-11T08:50:00+05:30')
        self.assertEqual(s1[0]['symbol'], expected[0]['symbol'])
        self.assertAlmostEqual(s1[0]['score'], expected[0]['score'])
        self.assertEqual(s1[0]['candidates_n'], 4)
        self.assertEqual(s1[0]['signals_n'], 4)

    def _run_two_provisional_scans(self, rel, last, strip_stored_list=False):
        """Scan 1 with 4 candidates (EEE/FFF/GGG missing), then scan 2 with
        EEE added (FFF/GGG still missing); both PROVISIONAL. Scan 1 is
        majority-missing (3 missing of 7), so watermarks do not move and
        scan 2 can still queue EEE's BUY. Returns the strategy-1 pick
        rows after scan 2."""
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ', 'EEE-EQ',
                    'FFF-EQ', 'GGG-EQ', 'HHH-EQ', 'III-EQ'):
            self.watermark(1, sym, '2026-11-08')
        frame1 = pd.concat([
            frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ'],
                      end='2026-11-09', last_closes=last),
            frame_for(['EEE-EQ', 'FFF-EQ', 'GGG-EQ', 'HHH-EQ', 'III-EQ'],
                      end='2026-11-06')], ignore_index=True)
        r1 = self.run_scan(frame1, target_strategy=1, clock=WED_0850,
                           relative63=rel)
        self.assertEqual(r1['signals_queued'], 4)
        rows1 = self.pick_rows('2026-11-09')
        self.assertEqual(len(rows1), 3)
        self.assertEqual(rows1[0]['state'], 'PROVISIONAL')
        self.assertEqual(rows1[0]['candidates_n'], 4)
        if strip_stored_list:
            comp = json.loads(rows1[0]['components_json'])
            comp.pop('candidates', None)
            self.db.batch([(
                "UPDATE paper_top_picks SET components_json=? WHERE "
                "namespace=? AND bar_date=? AND strategy=? AND rank=1",
                (json.dumps(comp), e.NS, '2026-11-09', 1))])
        frame2 = pd.concat([
            frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ', 'EEE-EQ'],
                      end='2026-11-09', last_closes=last),
            frame_for(['FFF-EQ', 'GGG-EQ', 'HHH-EQ', 'III-EQ'],
                      end='2026-11-06')], ignore_index=True)
        r2 = self.run_scan(frame2, target_strategy=1, clock=WED_0850,
                           relative63=rel)
        self.assertEqual(r2['signals_queued'], 1)
        return self.pick_rows('2026-11-09')

    def test_final_stamp_on_complete_scan(self):
        self.watermark(1, 'AAA-EQ')
        r = self.run_scan(frame_for(['AAA-EQ']), target_strategy=1)
        self.assertEqual(r['signals_queued'], 1)
        rows = self.pick_rows('2026-11-09')
        # 1 TOP_PICK + 6 NO_SIGNAL rows, all FINAL on a complete scan.
        self.assertEqual(len(rows), 7)
        s1 = [x for x in rows if x['strategy'] == 1][0]
        self.assertEqual(s1['state'], 'FINAL')
        self.assertEqual(s1['symbol'], 'AAA-EQ')
        self.assertIsNotNone(s1['finalized_at'])
        self.assertEqual(s1['missing_n'], 0)

    def test_final_stamp_at_or_after_0910(self):
        # 08:50 Tue with a majority missing -> PROVISIONAL; 09:15 Tue
        # with the same missing symbols -> FINAL by the clock, same
        # target bar (Monday 2026-11-09).
        for sym in ('AAA-EQ', 'DDD-EQ', 'EEE-EQ', 'FFF-EQ'):
            self.watermark(1, sym, '2026-11-08')
        frame1 = pd.concat([
            frame_for(['AAA-EQ'], end='2026-11-09'),
            frame_for(['DDD-EQ', 'EEE-EQ', 'FFF-EQ'], end='2026-11-06')],
            ignore_index=True)
        self.run_scan(frame1, target_strategy=1, clock=WED_0850)
        rows1 = self.pick_rows('2026-11-09')
        self.assertEqual(rows1[0]['state'], 'PROVISIONAL')
        self.run_scan(frame1, target_strategy=1, clock=WED_0915)
        rows2 = self.pick_rows('2026-11-09')
        self.assertEqual(rows2[0]['state'], 'FINAL')
        self.assertIsNotNone(rows2[0]['finalized_at'])

    def test_final_rows_immutable_and_late_signal_not_ranked_and_logged(self):
        # Scan 1 at 09:15 Tue stamps FINAL by the clock with a majority
        # missing. Scan 2 at 09:20 Tue brings DDD's Monday bar: its BUY
        # is queued live but is not ranked, and the pick row is unchanged.
        for sym in ('AAA-EQ', 'DDD-EQ', 'EEE-EQ', 'FFF-EQ'):
            self.watermark(1, sym, '2026-11-08')
        frame1 = pd.concat([
            frame_for(['AAA-EQ'], end='2026-11-09'),
            frame_for(['DDD-EQ', 'EEE-EQ', 'FFF-EQ'], end='2026-11-06')],
            ignore_index=True)
        seen = []

        def recorder(kind, **data):
            seen.append((kind, data))

        with patch.object(e, 'log', side_effect=recorder):
            self.run_scan(frame1, target_strategy=1, clock=WED_0915)
            before = self.pick_rows('2026-11-09')
            self.assertEqual(before[0]['state'], 'FINAL')
            frame2 = frame_for(['AAA-EQ', 'DDD-EQ', 'EEE-EQ', 'FFF-EQ'],
                               end='2026-11-09')
            r2 = self.run_scan(frame2, target_strategy=1, clock=WED_0920)
        self.assertEqual(r2['signals_queued'], 3)
        self.assertEqual(len(self.live_buys('DDD-EQ')), 1)
        after = self.pick_rows('2026-11-09')
        self.assertEqual(len(after), len(before))
        self.assertEqual(after[0]['symbol'], 'AAA-EQ')
        self.assertEqual(after[0]['score'], before[0]['score'])
        self.assertEqual(after[0]['components_json'],
                         before[0]['components_json'])
        late = [d for k, d in seen
                if k == 'top_pick_late_signal_after_final']
        self.assertEqual(len(late), 3)
        self.assertEqual({d['symbol'] for d in late},
                         {'DDD-EQ', 'EEE-EQ', 'FFF-EQ'})

    def test_no_signal_row_written_at_final_for_empty_strategy(self):
        self.watermark(1, 'AAA-EQ')
        self.run_scan(frame_for(['AAA-EQ']), target_strategy=1)
        rows = self.pick_rows('2026-11-09')
        self.assertEqual(len(rows), 7)
        by_strategy = {r['strategy']: r for r in rows}
        self.assertEqual(by_strategy[1]['label'], 'TOP_PICK')
        for strategy in range(2, 8):
            row = by_strategy[strategy]
            self.assertEqual(row['label'], 'NO_SIGNAL')
            self.assertEqual(row['rank'], 1)
            self.assertEqual(row['state'], 'FINAL')
            self.assertIsNone(row['symbol'])
            self.assertIsNone(row['score'])
            self.assertEqual(row['candidates_n'], 0)

    def test_excluded_candidate_recorded_with_reason(self):
        # AAA passes; BBB's volume is too small for the ADV floor, so it
        # is excluded with adv_below_floor and listed on the rank-1 row.
        self.watermark(1, 'AAA-EQ')
        self.watermark(1, 'BBB-EQ')
        frame = frame_for(['AAA-EQ', 'BBB-EQ'], volumes={'BBB-EQ': 100.0})
        r = self.run_scan(frame, target_strategy=1)
        self.assertEqual(r['signals_queued'], 2)
        rows = self.pick_rows('2026-11-09')
        top = [x for x in rows if x['strategy'] == 1 and x['rank'] == 1][0]
        self.assertEqual(top['symbol'], 'AAA-EQ')
        self.assertEqual(top['candidates_n'], 1)
        self.assertEqual(top['signals_n'], 2)
        excluded = json.loads(top['excluded_json'])
        self.assertEqual(excluded, [{'symbol': 'BBB-EQ',
                                     'reason': 'adv_below_floor'}])

    def test_ranking_failure_never_blocks_scan(self):
        # Patch the ranker to raise: the scan must queue the same BUY and
        # SELL signals, the same watermarks and the same report, and log
        # the failure; no pick rows are written.
        self.watermark(1, 'AAA-EQ')
        self.watermark(2, 'AAA-EQ')
        frame = frame_for(['AAA-EQ'])
        seen = []

        def recorder(kind, **data):
            seen.append((kind, data))

        with patch.object(e, 'log', side_effect=recorder):
            r_ok = self.run_scan(frame, target_strategy=1)
        signals_ok = self.db.query(
            "SELECT strategy,symbol,side,status FROM paper_signals "
            "WHERE namespace=? ORDER BY strategy,symbol,side", (e.NS,))
        wm_ok = self.db.query(
            "SELECT strategy,symbol,bar_date FROM paper_watermarks "
            "WHERE namespace=? ORDER BY strategy,symbol", (e.NS,))
        batch_ok = self.db.query(
            "SELECT report_json FROM paper_scan_batches WHERE namespace=? "
            "AND bar_date='2026-11-09'", (e.NS,))
        # Fresh namespace, same fixture, ranker raising.
        e.NS = 'test_' + __import__('uuid').uuid4().hex
        self.watermark(1, 'AAA-EQ')
        self.watermark(2, 'AAA-EQ')
        with patch.object(e, 'log', side_effect=recorder), \
                patch.object(tp, 'rank_candidates',
                             side_effect=RuntimeError('boom')):
            r_bad = self.run_scan(frame, target_strategy=1)
        signals_bad = self.db.query(
            "SELECT strategy,symbol,side,status FROM paper_signals "
            "WHERE namespace=? ORDER BY strategy,symbol,side", (e.NS,))
        wm_bad = self.db.query(
            "SELECT strategy,symbol,bar_date FROM paper_watermarks "
            "WHERE namespace=? ORDER BY strategy,symbol", (e.NS,))
        batch_bad = self.db.query(
            "SELECT report_json FROM paper_scan_batches WHERE namespace=? "
            "AND bar_date='2026-11-09'", (e.NS,))
        self.assertEqual(r_bad['signals_queued'], r_ok['signals_queued'])
        self.assertEqual(signals_bad, signals_ok)
        self.assertEqual(wm_bad, wm_ok)
        self.assertEqual(batch_bad[0]['report_json'],
                         batch_ok[0]['report_json'])
        self.assertTrue(any(k == 'top_pick_write_failed' for k, _ in seen))
        self.assertEqual(self.pick_rows('2026-11-09'), [])

    def test_missing_table_scan_still_queues_live_buys(self):
        # The table is missing on a DB whose deploy never ran init; the
        # scan must recreate it (tp.ensure) and the live BUY still queues.
        self.watermark(1, 'AAA-EQ')
        self.db.batch([('DROP TABLE paper_top_picks', ())])
        self.db._top_picks_table_ensured = False
        r = self.run_scan(frame_for(['AAA-EQ']), target_strategy=1)
        self.assertEqual(r['signals_queued'], 1)
        self.assertEqual(len(self.live_buys('AAA-EQ')), 1)
        rows = self.pick_rows('2026-11-09')
        s1 = [x for x in rows if x['strategy'] == 1]
        self.assertEqual(len(s1), 1)
        self.assertEqual(s1[0]['symbol'], 'AAA-EQ')

    def test_paper_signals_identical_with_and_without_feature(self):
        # Same fixture, two namespaces: hook on vs the write step stubbed
        # out. paper_signals, paper_watermarks and the scan-batch report
        # must be identical.
        self.watermark(1, 'AAA-EQ')
        self.watermark(1, 'BBB-EQ')
        frame = frame_for(['AAA-EQ', 'BBB-EQ'])
        r_on = self.run_scan(frame, target_strategy=1)
        signals_on = self.db.query(
            "SELECT strategy,symbol,side,status,reason FROM paper_signals "
            "WHERE namespace=? ORDER BY strategy,symbol,side", (e.NS,))
        wm_on = self.db.query(
            "SELECT strategy,symbol,bar_date FROM paper_watermarks "
            "WHERE namespace=? ORDER BY strategy,symbol", (e.NS,))
        batch_on = self.db.query(
            "SELECT report_json FROM paper_scan_batches WHERE namespace=? "
            "AND bar_date='2026-11-09'", (e.NS,))
        e.NS = 'test_' + __import__('uuid').uuid4().hex
        self.watermark(1, 'AAA-EQ')
        self.watermark(1, 'BBB-EQ')
        with patch.object(e, '_top_pick_write',
                          return_value={'written': 0, 'final': 0,
                                        'late': 0}):
            r_off = self.run_scan(frame, target_strategy=1)
        signals_off = self.db.query(
            "SELECT strategy,symbol,side,status,reason FROM paper_signals "
            "WHERE namespace=? ORDER BY strategy,symbol,side", (e.NS,))
        wm_off = self.db.query(
            "SELECT strategy,symbol,bar_date FROM paper_watermarks "
            "WHERE namespace=? ORDER BY strategy,symbol", (e.NS,))
        batch_off = self.db.query(
            "SELECT report_json FROM paper_scan_batches WHERE namespace=? "
            "AND bar_date='2026-11-09'", (e.NS,))
        self.assertEqual(r_off, r_on)
        self.assertEqual(signals_off, signals_on)
        self.assertEqual(wm_off, wm_on)
        self.assertEqual(batch_off[0]['report_json'],
                         batch_on[0]['report_json'])
        self.assertEqual(self.pick_rows('2026-11-09'), [])

    def test_bootstrap_and_snapshot_only_write_no_picks(self):
        self.watermark(1, 'AAA-EQ')
        frame = frame_for(['AAA-EQ'])
        with patch.object(e, 'now', return_value=MON_16), \
                patch.object(e, 'universe', return_value=['AAA-EQ']), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark', return_value=bench()), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator', side_effect=make_indicator(1)):
            e.scan(self.db, None, bootstrap=True)
        self.assertEqual(self.pick_rows('2026-11-09'), [])
        e.NS = 'test_' + __import__('uuid').uuid4().hex
        self.watermark(1, 'AAA-EQ')
        with patch.object(e, 'now', return_value=MON_16), \
                patch.object(e, 'universe', return_value=['AAA-EQ']), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark', return_value=bench()), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator', side_effect=make_indicator(1)):
            e.scan(self.db, None, snapshot_only=True)
        self.assertEqual(self.pick_rows('2026-11-09'), [])


if __name__ == '__main__':
    unittest.main()
