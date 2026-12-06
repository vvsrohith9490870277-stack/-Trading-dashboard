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
              closes=None, volumes=None):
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
