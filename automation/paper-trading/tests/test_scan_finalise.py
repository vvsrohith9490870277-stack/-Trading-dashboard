"""WP-3 signal backbone tests (JM-2/JM-3/JM-10/SM-16).

Partial scan is never recorded done, bounded retry, 09:10 finalise
stamps FINAL and records missing symbols, watermarks held for
missing/UNAVAILABLE symbols, morning repair inside the 40-request
budget, manual scan after a manual recovery sync, top-pick failure
ERROR audit row, /health schedule freshness stamp.
Local SQLite only; no Turso, no network.
"""
import json
import sys
import tempfile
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
import manual_trigger as mt
import render_app as ra
import render_jobs as rj
import render_schedule as rsch
import render_state as rs
import test_engine as fixtures
import top_picks as tp
from test_top_picks_scan import frame_for, bench, make_indicator, make_gate

IST = ZoneInfo('Asia/Kolkata')
WED_0850 = fixtures.T.replace(day=11, hour=8, minute=50)
WED_0915 = fixtures.T.replace(day=11, hour=9, minute=15)


class EngineScanFinaliseTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def watermark(self, strategy, symbol, bar_date='2026-11-08'):
        self.db.batch([('INSERT INTO paper_watermarks VALUES(?,?,?,?)',
                        (e.NS, strategy, symbol, bar_date))])

    def wm(self, strategy, symbol):
        rows = self.db.query(
            'SELECT bar_date FROM paper_watermarks '
            'WHERE namespace=? AND strategy=? AND symbol=?',
            (e.NS, strategy, symbol))
        return rows[0]['bar_date'] if rows else None

    def run_scan(self, frame, clock=WED_0850, gate=None,
                 bootstrap=False):
        end = str(frame['trade_date'].max())
        with patch.object(e, 'now', return_value=clock), \
                patch.object(e, 'universe',
                             return_value=sorted(set(frame['symbol']))), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark', return_value=bench(end)), \
                patch.object(e.pf, 'evaluate',
                             side_effect=gate or make_gate()), \
                patch.object(e, 'indicator',
                             side_effect=make_indicator(1)):
            return e.scan(self.db, None, bootstrap=bootstrap)

    def test_minority_missing_watermark_held_late_bar_queues(self):
        # 1 of 4 symbols missing the target bar (minority): the old
        # code moved its watermark anyway and the late signal was
        # silently dropped. Now held; when the bar arrives the BUY
        # queues on the next scan.
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ'):
            self.watermark(1, sym)
        frame1 = pd.concat([
            frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ'], end='2026-11-09'),
            frame_for(['DDD-EQ'], end='2026-11-06')], ignore_index=True)
        r1 = self.run_scan(frame1)
        self.assertIn('DDD-EQ', r1['unavailable_current_symbols'])
        self.assertEqual(self.wm(1, 'DDD-EQ'), '2026-11-08')
        self.assertEqual(self.wm(1, 'AAA-EQ'), '2026-11-09')
        frame2 = frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ'],
                           end='2026-11-09')
        r2 = self.run_scan(frame2)
        self.assertGreaterEqual(r2['signals_queued'], 1)
        buys = self.db.query(
            "SELECT symbol FROM paper_signals WHERE namespace=? "
            "AND side='BUY' AND status='pending' AND symbol='DDD-EQ'",
            (e.NS,))
        self.assertEqual(len(buys), 1)

    def test_unavailable_gate_watermark_held(self):
        for sym in ('AAA-EQ', 'BBB-EQ'):
            self.watermark(1, sym)

        def gate(g, benchmark, target):
            sym = str(g['symbol'].iloc[0]) if len(g) else None
            if sym == 'BBB-EQ':
                return {'status': 'UNAVAILABLE',
                        'reasons': ['incomplete_latest_200_session_'
                                    'stock_history']}
            return {'status': 'PASS', 'relative63': 0.12,
                    'volume_ratio': 1.3}

        frame = frame_for(['AAA-EQ', 'BBB-EQ'], end='2026-11-09')
        self.run_scan(frame, gate=gate)
        self.assertEqual(self.wm(1, 'BBB-EQ'), '2026-11-08')
        self.assertEqual(self.wm(1, 'AAA-EQ'), '2026-11-09')

    def test_bootstrap_writes_all_watermarks_normal_scan_holds(self):
        # WP-3 rework: bootstrap / trial init writes a watermark for
        # every symbol (PASS, UNAVAILABLE gate, and missing target
        # bar alike), exactly as on main; a normal scan afterwards
        # still holds the UNAVAILABLE and missing symbols.
        def gate(g, benchmark, target):
            sym = str(g['symbol'].iloc[0]) if len(g) else None
            if sym == 'BBB-EQ':
                return {'status': 'UNAVAILABLE',
                        'reasons': ['incomplete_latest_200_session_'
                                    'stock_history']}
            return {'status': 'PASS', 'relative63': 0.12,
                    'volume_ratio': 1.3}

        frame = pd.concat([
            frame_for(['AAA-EQ', 'BBB-EQ'], end='2026-11-09'),
            frame_for(['CCC-EQ'], end='2026-11-06')], ignore_index=True)
        self.run_scan(frame, gate=gate, bootstrap=True)
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ'):
            for strategy in range(1, 8):
                self.assertEqual(self.wm(strategy, sym), '2026-11-09',
                                 (strategy, sym))
        # Normal scan: rewind strategy 1 and prove the hold still
        # applies to the UNAVAILABLE and missing symbols only.
        self.db.batch([(
            'UPDATE paper_watermarks SET bar_date=? WHERE namespace=? '
            'AND strategy=1 AND symbol=?', ('2026-11-08', e.NS, sym))
            for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ')])
        self.run_scan(frame, gate=gate)
        self.assertEqual(self.wm(1, 'AAA-EQ'), '2026-11-09')
        self.assertEqual(self.wm(1, 'BBB-EQ'), '2026-11-08')
        self.assertEqual(self.wm(1, 'CCC-EQ'), '2026-11-08')

    def test_finalise_stamps_final_and_records_missing(self):
        for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ'):
            self.watermark(1, sym)
        frame = pd.concat([
            frame_for(['AAA-EQ', 'BBB-EQ', 'CCC-EQ'], end='2026-11-09'),
            frame_for(['DDD-EQ'], end='2026-11-06')], ignore_index=True)
        with patch.object(e, 'now', return_value=WED_0915), \
                patch.object(e, 'universe',
                             return_value=sorted(set(frame['symbol']))), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark',
                             return_value=bench('2026-11-09')), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator',
                             side_effect=make_indicator(1)), \
                patch.object(e, 'sync',
                             return_value={'requests': 3}), \
                patch.object(e.hr, 'repair',
                             return_value={'status': 'ok'}), \
                patch.object(e.rf, 'refresh',
                             return_value={'status': 'ok'}):
            out = e.scan_finalise(self.db, None)
        self.assertEqual(out['status'], 'partial')
        self.assertEqual(out['missing_symbols'], ['DDD-EQ'])
        self.assertTrue(out['all_final'])
        self.assertEqual(out['final_strategies'], list(range(1, 8)))
        rows = self.db.query(
            "SELECT status FROM paper_runs WHERE namespace=? "
            "AND kind='scan-finalise'", (e.NS,))
        self.assertEqual(rows[-1]['status'], 'partial')
        events = self.db.query(
            "SELECT severity FROM paper_events WHERE namespace=? "
            "AND event_type='scan_finalise_incomplete'", (e.NS,))
        self.assertEqual(len(events), 1)
        self.assertEqual(events[0]['severity'], 'WARN')

    def test_top_pick_failure_writes_error_audit_row(self):
        self.watermark(1, 'AAA-EQ')
        frame = frame_for(['AAA-EQ'], end='2026-11-09')
        with patch.object(tp, 'rank_candidates',
                          side_effect=RuntimeError('boom')):
            r = self.run_scan(frame, clock=WED_0915)
        self.assertEqual(r['signals_queued'], 1)
        events = self.db.query(
            "SELECT severity FROM paper_events WHERE namespace=? "
            "AND event_type='top_pick_write_failed'", (e.NS,))
        self.assertTrue(events)
        self.assertEqual(events[-1]['severity'], 'ERROR')

    def test_morning_repair_shares_40_request_budget(self):
        # 5 symbols missing yesterday's bar: sync is capped at 40 and
        # history repair only gets what sync did not spend.
        syms = ['AAA-EQ', 'BBB-EQ', 'CCC-EQ', 'DDD-EQ', 'EEE-EQ']
        for sym in syms:
            self.watermark(1, sym)
        frame = frame_for(syms, end='2026-11-09')
        seen = {}

        def fake_sync(db, api, target, symbols, max_requests=None):
            seen['max_requests'] = max_requests
            return {'requests': 5, 'deferred': 0}

        def fake_repair(eng, db, api, target, budget=20, **kw):
            seen['repair_budget'] = budget
            return {'status': 'ok'}

        with patch.object(e, 'now', return_value=WED_0850), \
                patch.object(e, 'universe', return_value=syms), \
                patch.object(e, 'read_history', return_value=frame), \
                patch.object(e.pf, 'benchmark',
                             return_value=bench('2026-11-09')), \
                patch.object(e.pf, 'evaluate', side_effect=make_gate()), \
                patch.object(e, 'indicator',
                             side_effect=make_indicator(1)), \
                patch.object(e, 'sync', side_effect=fake_sync), \
                patch.object(e.hr, 'repair', side_effect=fake_repair), \
                patch.object(e.rf, 'refresh',
                             return_value={'status': 'ok'}):
            e.scan(self.db, None, do_sync=True)
        self.assertEqual(seen['max_requests'], 40)
        self.assertEqual(seen['repair_budget'], 35)


class JobRecordingTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'jobs.sqlite')
        rs.migrate(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_partial_scan_and_finalise_not_recorded_done(self):
        for job in ('scan', 'scan_finalise'):
            rj.run_job(self.store, 'paper_v2', job, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda name: {'exit_code': 0,
                                            'report_status': 'partial',
                                            'report': {'status': 'partial'}})
            rows = self.store.execute(
                'SELECT status FROM paper_job_runs WHERE namespace=? '
                'AND job=?', ('paper_v2', job))
            self.assertEqual(rows[0]['status'], 'partial', job)
        self.assertEqual(rj.last_run_times(
            self.store, 'paper_v2', since_day='2026-11-19'), {})

    def test_schedule_finalise_0910_and_scan_sync_arg(self):
        sched = rsch.load_schedule()
        by_name = {j['name']: j for j in sched['jobs']}
        self.assertEqual(by_name['scan']['time'], '08:45')
        self.assertEqual(by_name['scan'].get('args'), ['--sync'])
        self.assertEqual(by_name['scan_finalise']['time'], '09:10')
        self.assertEqual(by_name['scan_finalise']['command'],
                         'scan-finalise')
        names = [j['name'] for j in sched['jobs']]
        self.assertLess(names.index('scan'),
                        names.index('scan_finalise'))
        trial = {j['name']: j
                 for j in rsch.load_schedule(mode='trial')['jobs']}
        # Trial never calls Fyers: no --sync anywhere in trial.
        self.assertNotIn('args', trial['scan'])
        self.assertEqual(trial['scan_finalise']['command'], 'scan')


class SupervisorPickTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'jobs.sqlite')
        rs.migrate(self.store)
        self.sup = ra.Supervisor.__new__(ra.Supervisor)
        self.sup.store = self.store
        self.sup.namespace = 'paper_v2'
        self.sup.mode = 'live'
        self.sup.config = json.loads(
            (HERE.parent / 'config.json').read_text())
        self.sup.breakers = {}
        self.sup._job_state_cache = None

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed(self, job, status, attempt, day='2026-11-20'):
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace, job, session_day,'
            ' attempt, status, owner_id, claimed_unix,'
            ' lease_until_unix, started_at, result_json)'
            ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('paper_v2', job, day, attempt, status, 'render:h:1:1',
             0, 90, '2026-11-20T03:15:00', '{"starts": []}'))

    def test_finalise_preferred_at_0910_and_once_only(self):
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 9, 10, tzinfo=IST)
        state = {'completed': set(), 'last': {}}
        due = self.sup._pick_due_jobs(sched, now, state)
        self.assertEqual([j['name'] for j in due], ['scan_finalise'])
        # Already ran once today (partial): never offered again.
        self._seed('scan_finalise', 'partial', 1)
        due = self.sup._pick_due_jobs(sched, now, state)
        self.assertNotIn('scan_finalise', [j['name'] for j in due])

    def test_partial_scan_attempt_cap(self):
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 9, 5, tzinfo=IST)
        state = {'completed': set(), 'last': {}}
        self._seed('scan', 'partial', 3)
        due = self.sup._pick_due_jobs(sched, now, state)
        self.assertNotIn('scan', [j['name'] for j in due])


class ManualRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'm.sqlite')
        rs.migrate(self.store)
        mt.ensure_audit_table(self.store)
        self.sup = ra.Supervisor.__new__(ra.Supervisor)
        self.sup.store = self.store
        self.sup.namespace = 'paper_v2'
        self.sup.mode = 'live'
        self.sup.config = json.loads(
            (HERE.parent / 'config.json').read_text())
        self.sup.lease_held = True

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _seed_ok(self, job, day):
        rj.run_job(self.store, 'paper_v2', job, day,
                   owner_id='render:h:1:1',
                   runner=lambda name: {'exit_code': 0})

    def test_manual_sync_morning_then_manual_scan(self):
        # Thu 2026-11-19 sync did not finish ok; Fri 08:40 manual
        # recovery sync is allowed, then Fri 09:00 manual scan is
        # allowed (dependency met by today's recovery sync).
        fri_0840 = datetime(2026, 11, 20, 8, 40, tzinfo=IST)
        d = mt.decide(self.sup, 'sync_history', now=fri_0840)
        self.assertTrue(d['ok'], d)
        self._seed_ok('sync_history', '2026-11-20')
        fri_0900 = datetime(2026, 11, 20, 9, 0, tzinfo=IST)
        d = mt.decide(self.sup, 'scan', now=fri_0900)
        self.assertTrue(d['ok'], d)

    def test_manual_sync_refused_when_prev_day_ok(self):
        self._seed_ok('sync_history', '2026-11-19')
        fri_0840 = datetime(2026, 11, 20, 8, 40, tzinfo=IST)
        d = mt.decide(self.sup, 'sync_history', now=fri_0840)
        self.assertFalse(d['ok'], d)


class HealthFreshnessTests(unittest.TestCase):
    def test_schedule_carries_updated_at_and_age(self):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.mode = 'live'
        sup.namespace = 'paper_v2'
        sup.config = json.loads((HERE.parent / 'config.json').read_text())
        sup.worker = None
        sup.store_error = None
        sup.stopping = False
        sup.lease_held = True
        sup.owner_id = 'test'
        sup.started_at = 0
        sup.last_tick_at = None
        sup.last_lease_renew_at = None
        sup.last_flag = 'render'
        sup.breakers = {}
        import time
        sup._health_cache = {
            'ok': True, 'refreshed_at': time.time() - 5,
            'error': None,
            'fields': {'schedule': {'jobs': []}},
            'reasons': {}}
        snap = sup.snapshot('render')
        schedule = snap.get('schedule') or {}
        self.assertIn('updated_at', schedule)
        self.assertIsNotNone(schedule['updated_at'])
        self.assertLessEqual(schedule['age_s'], 60)


if __name__ == '__main__':
    unittest.main()
