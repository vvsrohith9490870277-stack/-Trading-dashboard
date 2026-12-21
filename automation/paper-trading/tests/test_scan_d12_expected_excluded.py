"""D12 expected-excluded symbols must not make the morning scan partial.

2026-12-21 evidence: the 08:45 scan and 09:10 scan_finalise were
'partial' with missing_symbols HINDWAREAP-EQ,RAYMOND-EQ, so bounded
retries ran past the open. Both are known D12 symbols (HINDWAREAP
excluded, RAYMOND entry-blocked in BE series, effective 2026-12-11)
and neither can take a new entry, so a missing target bar for a
non-held one is expected, not missing data. A held D12 symbol and a
genuinely missing normal symbol must still surface as partial.

Local SQLite only; no Turso, no network (sync/repair are fakes that
only record the symbols they were asked for).
"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from unittest.mock import patch
from zoneinfo import ZoneInfo

import pandas as pd

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine as e
import symbol_series as ss
import test_engine as fixtures
from test_top_picks_scan import frame_for, bench, make_indicator, make_gate

IST = ZoneInfo('Asia/Kolkata')
# Monday 2026-12-21 morning: target completed bar is Fri 2026-12-18.
MON_0845 = datetime(2026, 12, 21, 8, 45, tzinfo=IST)
MON_0915 = datetime(2026, 12, 21, 9, 15, tzinfo=IST)
TARGET = '2026-12-18'
STALE = '2026-12-10'
D12 = ['HINDWAREAP-EQ', 'RAYMOND-EQ']


class ExpectedExcludedHelperTests(unittest.TestCase):
    def test_explicit_overrides_only(self):
        for sym in D12:
            expected, reason = ss.expected_excluded(sym, '2026-12-21')
            self.assertTrue(expected, sym)
            self.assertTrue(reason, sym)
        # Before the effective date, a normal symbol, and malformed
        # input are NOT expected-excluded: they stay missing/partial
        # (fail closed), unlike is_new_entry_blocked's trade guard.
        for sym, day in (('HINDWAREAP-EQ', '2026-12-10'),
                         ('RAYMOND-EQ', '2026-12-10'),
                         ('RELIANCE-EQ', '2026-12-21'),
                         ('', '2026-12-21'),
                         (None, '2026-12-21'),
                         ('HINDWAREAP-EQ', 'not-a-date')):
            expected, _ = ss.expected_excluded(sym, day)
            self.assertFalse(expected, (sym, day))


class ScanD12ExpectedExcludedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def watermark(self, symbol, bar_date='2026-12-17'):
        self.db.batch([('INSERT INTO paper_watermarks VALUES(?,?,?,?)',
                        (e.NS, 1, symbol, bar_date))])

    def hold(self, symbol, strategy=1):
        at = '2026-12-01T10:00:00+05:30'
        self.db.batch([(
            'INSERT INTO paper_positions(namespace,strategy,symbol,qty,'
            'entry_price,entry_at,high_water,mark_price,mark_at,'
            'updated_at,pending_exit) VALUES(?,?,?,?,?,?,?,?,?,?,0)',
            (e.NS, strategy, symbol, 10, 100.0, at, 100.0, 100.0,
             at, at))])

    def batch_status(self):
        rows = self.db.query(
            'SELECT status FROM paper_scan_batches WHERE namespace=? '
            'AND bar_date=?', (e.NS, TARGET))
        return rows[-1]['status'] if rows else None

    def run_scan(self, frame, clock=MON_0845, do_sync=True,
                 exit_condition=False):
        seen = {}

        def fake_sync(db, api, target, symbols, max_requests=None):
            seen['sync_symbols'] = list(symbols)
            return {'requests': 0, 'deferred': 0}

        def fake_repair(eng, db, api, target, budget=20, **kw):
            seen['repair_exclude'] = list(kw.get('exclude_symbols') or [])
            return {'status': 'ok', 'requests': 0}

        with patch.object(e, 'now', return_value=clock), \
                patch.object(e, 'universe',
                             return_value=sorted(set(frame['symbol']))), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark',
                             return_value=bench(TARGET)), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator', side_effect=make_indicator(
                    1, exit_condition=exit_condition)), \
                patch.object(e, 'sync', side_effect=fake_sync), \
                patch.object(e.hr, 'repair', side_effect=fake_repair), \
                patch.object(e.rf, 'refresh',
                             return_value={'status': 'ok'}):
            report = e.scan(self.db, None, do_sync=do_sync)
        return report, seen

    def stale_d12_frame(self, current):
        return pd.concat([
            frame_for(current, end=TARGET),
            frame_for(D12, end=STALE)], ignore_index=True)

    def test_not_held_d12_missing_is_not_partial(self):
        for sym in ('AAA-EQ', 'BBB-EQ') + tuple(D12):
            self.watermark(sym)
        frame = self.stale_d12_frame(['AAA-EQ', 'BBB-EQ'])
        report, seen = self.run_scan(frame)
        self.assertEqual(report['unavailable_current_symbols'], [])
        self.assertEqual(report['expected_excluded_symbols'], D12)
        self.assertEqual(
            [row['symbol'] for row in report['expected_excluded']], D12)
        self.assertTrue(all(row['reason']
                            for row in report['expected_excluded']))
        self.assertEqual(self.batch_status(), 'ok')
        # No history-sync or repair request is wasted on them.
        self.assertEqual(seen['sync_symbols'], ['AAA-EQ', 'BBB-EQ'])
        self.assertEqual(seen['repair_exclude'], D12)
        # No BUY is queued for a D12 symbol either.
        buys = self.db.query(
            "SELECT symbol FROM paper_signals WHERE namespace=? "
            "AND side='BUY' AND status='pending'", (e.NS,))
        self.assertEqual(sorted(r['symbol'] for r in buys),
                         ['AAA-EQ', 'BBB-EQ'])
        # Idempotent re-run: same verdict, no duplicate signals.
        report2, _ = self.run_scan(frame)
        self.assertEqual(report2['unavailable_current_symbols'], [])
        self.assertEqual(report2['expected_excluded_symbols'], D12)
        self.assertEqual(report2['signals_queued'], 0)
        self.assertEqual(self.batch_status(), 'ok')

    def test_held_d12_missing_is_still_partial(self):
        for sym in ('AAA-EQ',) + tuple(D12):
            self.watermark(sym)
        self.hold('RAYMOND-EQ')
        frame = self.stale_d12_frame(['AAA-EQ'])
        report, seen = self.run_scan(frame)
        # Held RAYMOND missing its bar is real risk: still partial.
        # Non-held HINDWAREAP is the only expected exclusion.
        self.assertEqual(report['unavailable_current_symbols'],
                         ['RAYMOND-EQ'])
        self.assertEqual(report['expected_excluded_symbols'],
                         ['HINDWAREAP-EQ'])
        self.assertEqual(self.batch_status(), 'partial')
        self.assertIn('RAYMOND-EQ', seen['sync_symbols'])
        self.assertEqual(seen['repair_exclude'], ['HINDWAREAP-EQ'])

    def test_held_d12_exit_evaluation_remains(self):
        self.watermark('RAYMOND-EQ')
        self.hold('RAYMOND-EQ')
        frame = pd.concat([
            frame_for(['AAA-EQ', 'RAYMOND-EQ'], end=TARGET),
            frame_for(['HINDWAREAP-EQ'], end=STALE)], ignore_index=True)
        report, _ = self.run_scan(frame, exit_condition=True)
        self.assertEqual(report['unavailable_current_symbols'], [])
        self.assertEqual(report['expected_excluded_symbols'],
                         ['HINDWAREAP-EQ'])
        sells = self.db.query(
            "SELECT symbol FROM paper_signals WHERE namespace=? "
            "AND side='SELL' AND status='pending'", (e.NS,))
        self.assertEqual([r['symbol'] for r in sells], ['RAYMOND-EQ'])

    def test_normal_missing_symbol_is_still_partial(self):
        for sym in ('AAA-EQ', 'DDD-EQ') + tuple(D12):
            self.watermark(sym)
        frame = pd.concat([
            frame_for(['AAA-EQ'], end=TARGET),
            frame_for(['DDD-EQ'] + D12, end=STALE)], ignore_index=True)
        report, seen = self.run_scan(frame)
        self.assertEqual(report['unavailable_current_symbols'], ['DDD-EQ'])
        self.assertEqual(report['expected_excluded_symbols'], D12)
        self.assertEqual(self.batch_status(), 'partial')
        self.assertIn('DDD-EQ', seen['sync_symbols'])

    def test_scan_finalise_ok_and_names_expected_excluded(self):
        for sym in ('AAA-EQ', 'BBB-EQ') + tuple(D12):
            self.watermark(sym)
        frame = self.stale_d12_frame(['AAA-EQ', 'BBB-EQ'])
        seen = {}

        def fake_sync(db, api, target, symbols, max_requests=None):
            seen['sync_symbols'] = list(symbols)
            return {'requests': 0, 'deferred': 0}

        def fake_repair(eng, db, api, target, budget=20, **kw):
            seen['repair_exclude'] = list(kw.get('exclude_symbols') or [])
            return {'status': 'ok', 'requests': 0}

        with patch.object(e, 'now', return_value=MON_0915), \
                patch.object(e, 'universe',
                             return_value=sorted(set(frame['symbol']))), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark',
                             return_value=bench(TARGET)), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator',
                             side_effect=make_indicator(1)), \
                patch.object(e, 'sync', side_effect=fake_sync), \
                patch.object(e.hr, 'repair', side_effect=fake_repair), \
                patch.object(e.rf, 'refresh',
                             return_value={'status': 'ok'}):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(out['status'], 'ok')
        self.assertEqual(out['missing_symbols'], [])
        self.assertEqual(out['missing_n'], 0)
        self.assertEqual(out['expected_excluded_symbols'], D12)
        self.assertTrue(out['all_final'])
        self.assertEqual(seen['sync_symbols'], ['AAA-EQ', 'BBB-EQ'])
        self.assertEqual(seen['repair_exclude'], D12)
        events = self.db.query(
            "SELECT severity FROM paper_events WHERE namespace=? "
            "AND event_type='scan_finalise_incomplete'", (e.NS,))
        self.assertEqual(events, [])


if __name__ == '__main__':
    unittest.main()
