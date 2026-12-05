"""Sector cap overlay (Decision 6, Grok Decision 6, approved by VVS).

Shadow only: the cap is evaluated in engine._scan for each BUY signal and a
breach is recorded in paper_sector_cap_skips + an audit event; it never
blocks a live signal, fill or position. Tests pin: a 4th open position in
the same sector/sleeve is skipped with reason sector_cap; a signal that
would push a sector above 25% of deployed capital is skipped with reason
sector_cap; signals under the caps proceed normally; the cap uses the
industry column; a blocked BUY still queues its live signal (shadow only).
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
import sector_cap as sc
import test_engine as fixtures

FIN = 'Financial Services'
CG = 'Capital Goods'
HC = 'Healthcare'


def frame_for(symbols, close=100., spread=1.):
    dates = pd.bdate_range(end='2026-11-09', periods=300).strftime('%Y-%m-%d')
    frames = []
    for sym in symbols:
        f = pd.DataFrame({'trade_date': dates, 'open': close, 'high': close + spread,
                          'low': close - spread, 'close': close, 'volume': 100.})
        f['symbol'] = sym
        frames.append(f)
    return pd.concat(frames, ignore_index=True)


def bench():
    dates = pd.bdate_range(end='2026-11-09', periods=300).strftime('%Y-%m-%d')
    return pd.DataFrame({'trade_date': dates, 'open': 100., 'high': 101.,
                         'low': 99., 'close': 100., 'volume': 100.})


def pos(strategy, symbol, qty, entry_price):
    return {'strategy': strategy, 'symbol': symbol, 'qty': qty, 'entry_price': entry_price}


class SectorCapRuleTests(unittest.TestCase):
    def test_policy_file_matches_module(self):
        rules = json.loads((Path(sc.__file__).parent / 'sector_cap_policy_v1.json').read_text())
        self.assertEqual(rules['version'], sc.VERSION)
        self.assertEqual(rules['version'], 'sector_cap_3_per_sleeve_25pct_2026_12_01_v1')
        self.assertEqual(rules['max_positions_per_sector_per_sleeve'], 3)
        self.assertEqual(rules['max_sector_share_of_deployed_capital'], 0.25)
        self.assertTrue(rules['shadow'])
        self.assertFalse(rules['live'])
        self.assertEqual(sc.MAX_POSITIONS, 3)
        self.assertEqual(sc.MAX_SHARE, 0.25)

    def test_sector_map_uses_industry_column(self):
        m = sc.sector_map()
        self.assertEqual(len(m), 692)
        self.assertEqual(m['RELIANCE-EQ'], 'Oil Gas & Consumable Fuels')
        self.assertEqual(m['360ONE-EQ'], FIN)
        self.assertEqual(m['ABB-EQ'], CG)

    def test_notional_paise(self):
        self.assertEqual(sc.notional_paise(100.0), 5000000)
        self.assertEqual(sc.notional_paise(200.0), 5000000)
        for bad in (None, 0, -5, float('nan'), float('inf'), 'x'):
            self.assertIsNone(sc.notional_paise(bad))
        # A price above the target notional buys zero shares: no notional.
        self.assertIsNone(sc.notional_paise(100000.0))

    def test_book_state_counts_and_deployed(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0), pos(1, 'AUBANK-EQ', 500, 100.0),
                            pos(2, 'ABB-EQ', 1000, 200.0), pos(3, 'NOPE-EQ', 500, 100.0)], m)
        self.assertEqual(st['count'], {(1, FIN): 2, (2, CG): 1})
        self.assertEqual(st['deployed'], {FIN: 10000000, CG: 20000000})
        # The unmapped symbol counts in the total but in no sector.
        self.assertEqual(st['total'], 35000000)

    def test_count_cap_blocks_fourth_position(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0), pos(1, 'AUBANK-EQ', 500, 100.0),
                            pos(1, 'AAVAS-EQ', 500, 100.0),
                            pos(2, 'ABB-EQ', 3250, 100.0), pos(3, 'AARTIDRUGS-EQ', 3250, 100.0)], m)
        r = sc.evaluate(1, 'ABCAPITAL-EQ', 5000000, m, st)
        self.assertTrue(r['blocked'])
        self.assertEqual(r['reason'], 'sector_cap')
        self.assertEqual(r['detail'], 'sector_position_count')
        self.assertEqual(r['sector'], FIN)
        self.assertEqual(r['sector_positions'], 3)

    def test_count_cap_allows_third_position(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0), pos(1, 'AUBANK-EQ', 500, 100.0),
                            pos(2, 'ABB-EQ', 3500, 100.0), pos(3, 'AARTIDRUGS-EQ', 3500, 100.0)], m)
        r = sc.evaluate(1, 'AAVAS-EQ', 5000000, m, st)
        self.assertFalse(r['blocked'])
        self.assertEqual(r['reason'], 'ok')

    def test_share_cap_blocks_over_25pct(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0), pos(2, 'AUBANK-EQ', 500, 100.0),
                            pos(3, 'ABB-EQ', 500, 100.0), pos(4, 'AIAENG-EQ', 500, 100.0),
                            pos(5, 'AARTIDRUGS-EQ', 500, 100.0), pos(6, 'AARTIPHARM-EQ', 500, 100.0),
                            pos(7, 'ABBOTINDIA-EQ', 500, 100.0), pos(1, 'ADVENZYMES-EQ', 500, 100.0)], m)
        # Financial Services 100k of 400k; +50k would make it 150k of 450k = 33%.
        r = sc.evaluate(3, 'ABCAPITAL-EQ', 5000000, m, st)
        self.assertTrue(r['blocked'])
        self.assertEqual(r['reason'], 'sector_cap')
        self.assertEqual(r['detail'], 'sector_capital_share')
        self.assertEqual(r['sector_deployed_paise'], 10000000)
        self.assertEqual(r['total_deployed_paise'], 40000000)

    def test_share_cap_allows_exactly_25pct(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, 'ABB-EQ', 500, 100.0), pos(2, 'AIAENG-EQ', 500, 100.0),
                            pos(3, 'AARTIDRUGS-EQ', 500, 100.0)], m)
        # No Financial Services yet; +50k makes it 50k of 200k = exactly 25%.
        r = sc.evaluate(1, '360ONE-EQ', 5000000, m, st)
        self.assertFalse(r['blocked'])
        self.assertEqual(r['reason'], 'ok')

    def test_empty_book_first_buy_not_blocked(self):
        m = sc.sector_map()
        r = sc.evaluate(1, '360ONE-EQ', 5000000, m, {'count': {}, 'deployed': {}, 'total': 0})
        self.assertFalse(r['blocked'])
        self.assertEqual(r['reason'], 'ok')

    def test_unknown_symbol_never_blocked(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0)], m)
        r = sc.evaluate(1, 'NOPE-EQ', 5000000, m, st)
        self.assertFalse(r['blocked'])
        self.assertEqual(r['reason'], 'not_evaluable')
        self.assertIsNone(r['sector'])

    def test_invalid_notional_never_blocked(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0)], m)
        for bad in (None, 0, -1):
            r = sc.evaluate(1, 'AUBANK-EQ', bad, m, st)
            self.assertFalse(r['blocked'])
            self.assertEqual(r['reason'], 'not_evaluable')

    def test_queued_count_counts_toward_cap(self):
        m = sc.sector_map()
        st = sc.book_state([pos(1, '360ONE-EQ', 500, 100.0), pos(1, 'AUBANK-EQ', 500, 100.0),
                            pos(2, 'ABB-EQ', 3500, 100.0), pos(3, 'AARTIDRUGS-EQ', 3500, 100.0)], m)
        # Two open + one already queued in this scan: the next would be 4th.
        r = sc.evaluate(1, 'AAVAS-EQ', 5000000, m, st, queued_count={(1, FIN): 1}, queued_notional={FIN: 5000000})
        self.assertTrue(r['blocked'])
        self.assertEqual(r['detail'], 'sector_position_count')
        self.assertEqual(r['sector_positions'], 3)


class SectorCapScanTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp
    seed_adv = fixtures.PaperTests.seed_adv
    signal = fixtures.PaperTests.signal
    quote = fixtures.PaperTests.quote

    def insert_position(self, strategy, symbol, qty=500, entry_price=100.0):
        self.db.batch([('INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at,pending_exit) VALUES(?,?,?,?,?,?,?,?,?,?,0)',
                        (e.NS, strategy, symbol, qty, entry_price, '2026-11-06T09:15:00+05:30', entry_price, entry_price, '2026-11-06T09:15:00+05:30', '2026-11-06T09:15:00+05:30'))])

    def watermark(self, strategy, symbol, bar_date='2026-11-06'):
        self.db.batch([('INSERT INTO paper_watermarks VALUES(?,?,?,?)', (e.NS, strategy, symbol, bar_date))])

    def run_scan(self, frame, target_strategy, exit_condition=False):
        def indicator(i, g):
            return g.assign(entry_condition=(i == target_strategy), exit_condition=exit_condition)

        with patch.object(e, 'now', return_value=fixtures.T.replace(hour=16)), patch.object(e, 'universe', return_value=sorted(set(frame['symbol']))), patch.object(e, 'read_history', return_value=frame), patch.object(e.pf, 'benchmark', return_value=bench()), patch.object(e.pf, 'evaluate', return_value={'status': 'PASS'}), patch.object(e, 'indicator', side_effect=indicator):
            return e.scan(self.db, None)

    def skip_rows(self):
        return self.db.query("SELECT * FROM paper_sector_cap_skips WHERE namespace=?", (e.NS,))

    def live_buys(self, symbol=None):
        q = "SELECT * FROM paper_signals WHERE namespace=? AND side='BUY' AND status='pending'"
        args = [e.NS]
        if symbol is not None:
            q += ' AND symbol=?'
            args.append(symbol)
        return self.db.query(q, tuple(args))

    def test_count_cap_skips_fourth_buy_in_scan(self):
        # Sleeve 1 already holds 3 Financial Services positions; the book is
        # 800k so the share cap (23.5% after) does not trigger — only the
        # count cap does. The live BUY is still queued (shadow only).
        for sym in ('360ONE-EQ', 'AUBANK-EQ', 'AAVAS-EQ'):
            self.insert_position(1, sym)
        self.insert_position(2, 'ABB-EQ', qty=3250)
        self.insert_position(3, 'AARTIDRUGS-EQ', qty=3250)
        self.watermark(1, 'ABCAPITAL-EQ')
        r = self.run_scan(frame_for(['ABCAPITAL-EQ']), target_strategy=1)
        self.assertEqual(r['sector_cap_skipped'], 1)
        self.assertEqual(r['signals_queued'], 1)
        rows = self.skip_rows()
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['symbol'], 'ABCAPITAL-EQ')
        self.assertEqual(row['strategy'], 1)
        self.assertEqual(row['sector'], FIN)
        self.assertEqual(row['reason'], 'sector_cap')
        self.assertEqual(row['cap_detail'], 'sector_position_count')
        self.assertEqual(row['sector_positions'], 3)
        self.assertEqual(row['bar_date'], '2026-11-09')
        # The live BUY still queued: the cap is shadow only.
        self.assertEqual(len(self.live_buys('ABCAPITAL-EQ')), 1)
        ev = self.db.query("SELECT data_json FROM paper_events WHERE namespace=? AND event_type='sector_cap_skipped'", (e.NS,))
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]['data_json'])['reason'], 'sector_cap')

    def test_missing_table_scan_still_queues_live_buys(self):
        # Grok's reproduction (review 2026-12-05): paper_sector_cap_skips
        # is missing on Render because the deploy never ran engine.init
        # on the existing DB, and the skip-row insert shared the live
        # batch — so a blocked BUY crashed the whole scan with
        # RuntimeError SQLITE_ERROR and 0 BUYs queued. The scan must
        # recreate the table (sc.ensure) and the live BUY still queues.
        for sym in ('360ONE-EQ', 'AUBANK-EQ', 'AAVAS-EQ'):
            self.insert_position(1, sym)
        self.insert_position(2, 'ABB-EQ', qty=3250)
        self.insert_position(3, 'AARTIDRUGS-EQ', qty=3250)
        self.watermark(1, 'ABCAPITAL-EQ')
        self.db.batch([('DROP TABLE paper_sector_cap_skips', ())])
        # Simulate a fresh process (Render spawns a child per scan): the
        # memoised ensure flag from an earlier scan in this test process
        # must not survive the table being dropped, or ensure() would
        # return early and the table would stay missing.
        self.db._sector_cap_table_ensured = False
        try:
            r = self.run_scan(frame_for(['ABCAPITAL-EQ']), target_strategy=1)
        finally:
            # The scan's ensure() recreates the table; restore it anyway
            # so later tests in this class see a normal DB.
            self.db.batch([(sc.SCHEMA, ())])
        self.assertEqual(r['sector_cap_skipped'], 1)
        self.assertEqual(r['signals_queued'], 1)
        self.assertEqual(len(self.live_buys('ABCAPITAL-EQ')), 1)
        # The table was recreated and the skip row recorded.
        self.assertEqual(len(self.skip_rows()), 1)
        self.assertEqual(self.skip_rows()[0]['cap_detail'], 'sector_position_count')

    def test_skip_write_failure_does_not_block_live_buys(self):
        # Defence in depth: even if the skips table cannot be written at
        # all (ensure disabled here to simulate the failure), a blocked
        # BUY must not crash the scan and the live BUY is still queued.
        # The audit event is still recorded; only the detail row is lost.
        for sym in ('360ONE-EQ', 'AUBANK-EQ', 'AAVAS-EQ'):
            self.insert_position(1, sym)
        self.insert_position(2, 'ABB-EQ', qty=3250)
        self.insert_position(3, 'AARTIDRUGS-EQ', qty=3250)
        self.watermark(1, 'ABCAPITAL-EQ')
        self.db.batch([('DROP TABLE paper_sector_cap_skips', ())])
        try:
            with patch.object(sc, 'ensure', lambda db: None):
                r = self.run_scan(frame_for(['ABCAPITAL-EQ']), target_strategy=1)
        finally:
            self.db.batch([(sc.SCHEMA, ())])
        self.assertEqual(r['sector_cap_skipped'], 1)
        self.assertEqual(r['signals_queued'], 1)
        self.assertEqual(len(self.live_buys('ABCAPITAL-EQ')), 1)
        self.assertEqual(self.skip_rows(), [])
        ev = self.db.query("SELECT data_json FROM paper_events WHERE namespace=? AND event_type='sector_cap_skipped'", (e.NS,))
        self.assertEqual(len(ev), 1)
        self.assertEqual(json.loads(ev[0]['data_json'])['reason'], 'sector_cap')

    def test_share_cap_skips_buy_in_scan(self):
        # Financial Services 100k of a 400k book; a 50k BUY in sleeve 3
        # (no Financial Services there, so the count cap does not trigger)
        # would make it 150k of 450k = 33% > 25%.
        self.insert_position(1, '360ONE-EQ')
        self.insert_position(2, 'AUBANK-EQ')
        for i, sym in enumerate(('ABB-EQ', 'AIAENG-EQ', 'AARTIDRUGS-EQ', 'AARTIPHARM-EQ', 'ABBOTINDIA-EQ', 'ADVENZYMES-EQ')):
            self.insert_position(3 + (i % 5), sym)
        self.watermark(3, 'ABCAPITAL-EQ')
        r = self.run_scan(frame_for(['ABCAPITAL-EQ']), target_strategy=3)
        self.assertEqual(r['sector_cap_skipped'], 1)
        self.assertEqual(r['signals_queued'], 1)
        rows = self.skip_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['cap_detail'], 'sector_capital_share')
        self.assertEqual(rows[0]['sector_deployed_paise'], 10000000)
        self.assertEqual(rows[0]['total_deployed_paise'], 40000000)
        self.assertEqual(rows[0]['new_notional_paise'], 5000000)
        self.assertEqual(len(self.live_buys('ABCAPITAL-EQ')), 1)

    def test_under_caps_proceeds_normally(self):
        # 1 Financial Services position in sleeve 1; a 50k BUY there makes
        # it 2 of 3 by count and 100k of 450k = 22% by share: no skip.
        self.insert_position(1, '360ONE-EQ')
        self.insert_position(2, 'ABB-EQ', qty=3500)
        self.watermark(1, 'AUBANK-EQ')
        r = self.run_scan(frame_for(['AUBANK-EQ']), target_strategy=1)
        self.assertEqual(r['sector_cap_skipped'], 0)
        self.assertEqual(r['signals_queued'], 1)
        self.assertEqual(self.skip_rows(), [])
        self.assertEqual(len(self.live_buys('AUBANK-EQ')), 1)

    def test_in_scan_counting_blocks_second_buy(self):
        # Sleeve 1 holds 2 Financial Services positions; the scan queues two
        # more Financial Services BUYs in sleeve 1. The first makes 3 (ok),
        # the second would make 4 (blocked). Both live BUYs still queue.
        self.insert_position(1, '360ONE-EQ')
        self.insert_position(1, 'AUBANK-EQ')
        self.insert_position(2, 'ABB-EQ', qty=3500)
        self.insert_position(3, 'AARTIDRUGS-EQ', qty=3500)
        self.watermark(1, 'ABCAPITAL-EQ')
        self.watermark(1, 'ANANDRATHI-EQ')
        r = self.run_scan(frame_for(['ABCAPITAL-EQ', 'ANANDRATHI-EQ']), target_strategy=1)
        self.assertEqual(r['sector_cap_skipped'], 1)
        self.assertEqual(r['signals_queued'], 2)
        rows = self.skip_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['symbol'], 'ANANDRATHI-EQ')
        self.assertEqual(rows[0]['cap_detail'], 'sector_position_count')
        self.assertEqual(len(self.live_buys('ABCAPITAL-EQ')), 1)
        self.assertEqual(len(self.live_buys('ANANDRATHI-EQ')), 1)

    def test_sell_never_cap_evaluated(self):
        # A held position whose exit fires queues a SELL and no cap skip.
        self.insert_position(1, 'RELIANCE-EQ')
        self.watermark(1, 'RELIANCE-EQ')
        r = self.run_scan(frame_for(['RELIANCE-EQ']), target_strategy=1, exit_condition=True)
        self.assertEqual(r['sector_cap_skipped'], 0)
        self.assertEqual(self.skip_rows(), [])
        sells = self.db.query("SELECT * FROM paper_signals WHERE namespace=? AND side='SELL' AND status='pending'", (e.NS,))
        self.assertEqual(len(sells), 1)


if __name__ == '__main__':
    unittest.main()
