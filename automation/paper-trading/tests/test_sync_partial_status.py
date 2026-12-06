"""Task 4 (sync-partial brief): the 4 Dec 0/692 replay, at every layer.

One end-to-end unit test (fake Fyers, temp store, small universe) in
the shape of 4 Dec: the evening sync_history child exits 0, every
symbol that needed the target bar fetched 0 candles, and the stop
reason is market_data_budget_exhausted_reserve. On origin/main this
ends as 'ok' in the job tables; after the fix every layer is
'partial'. The engine runs for real (fake API) against the same temp
SQLite file the supervisor reads, so the paper_runs row is genuinely
written by the engine, not seeded.
"""
import json
import tempfile
import unittest
import uuid
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pandas as pd

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine as e
import render_app as ra
import render_full_schedule as rfs
import render_jobs as rj
import render_schedule as rsch
import render_state as rs
from test_render_full_schedule import _SupervisorMixin, _config

IST = ZoneInfo('Asia/Kolkata')
# Wednesday 2026-11-11 is a trading day (session 09:15-15:30).
DAY = datetime(2026, 11, 11, tzinfo=IST)
T = datetime(2026, 11, 11, 17, 31, tzinfo=IST)


def _at(hour, minute=0):
    return datetime(2026, 11, 11, hour, minute, tzinfo=IST)


def bar(ts, o=10, h=11, l=9, c=10, v=100):
    return [ts, o, h, l, c, v]


class FourDecReplayTests(_SupervisorMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        # db.mjs only accepts test databases under tests/test_*.sqlite.
        self.path = Path(e.ROOT) / 'tests' / (
            'test_sync_partial_' + uuid.uuid4().hex + '.sqlite')
        self.store = rs.SqliteStore(self.path)
        rs.migrate(self.store)
        # The engine writes to the same temp file (paper_v2 namespace),
        # so the supervisor reads the paper_runs row the engine wrote.
        self.prev_now = e.now
        e.now = lambda: T
        self.prev_ns = e.NS
        e.NS = 'paper_v2'
        self.db = e.DB(str(self.path))
        e.init(self.db)
        self.db.batch([('CREATE TABLE IF NOT EXISTS daily_ohlcv(symbol TEXT,trade_date TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,turnover REAL,source TEXT,loaded_at TEXT)',())])
        self.db.batch([(
            'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,'
            'close,volume,turnover,source,loaded_at)'
            ' VALUES(?,?,?,?,?,?,?,?,?,?)',
            ('2026-11-09', sym, 10, 11, 9, 10, 100, 1000, 'FIX',
             T.isoformat())) for sym in ('AAA-EQ', 'BBB-EQ', 'CCC-EQ')])
        self._old_universe = e.universe
        e.universe = lambda: ['AAA-EQ', 'BBB-EQ', 'CCC-EQ']
        self._old_repair = e.hr.repair
        e.hr.repair = lambda *a, **k: {'status': 'complete', 'requests': 0}

    def tearDown(self):
        e.universe = self._old_universe
        e.hr.repair = self._old_repair
        e.NS = self.prev_ns
        e.now = self.prev_now
        try:
            self.db.close_helper()
        except Exception:
            pass
        self.store.close()
        self.tmp.cleanup()
        self.path.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def test_4_dec_zero_of_n_replay_is_partial_at_every_layer(self):
        # --- the engine child: 0/N on the budget reserve, exit 0 ---
        class Reserve:
            def history(_, sym, start, target):
                raise RuntimeError(
                    'market_data_budget_exhausted_reserve')

            def budget_snapshot(_):
                return {'requests': 0}

        report = e.sync_history(self.db, Reserve())
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['sync']['candidate_candles'], 0)
        self.assertEqual(report['sync']['missing_before'], 3)
        self.assertEqual(report['sync']['deferred'], 3)
        self.assertEqual(report['sync']['stopped'],
                         'market_data_budget_exhausted_reserve')

        # --- the supervisor runs the (exited-0) child ---
        sup = self._sup(self.store)
        # Seed scan and eod done, so the evening tick is about the sync.
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-11',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 0,
                              'stdout_tail': json.dumps(report) + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'sync_history',
                               'command': 'sync-history', 'time': '17:30'},
                              now=_at(17, 31))
        finally:
            ra.run_job_streaming = orig

        # 1. paper_runs (kind='sync-history') is 'partial'.
        runs = self.store.execute(
            "SELECT status FROM paper_runs WHERE namespace='paper_v2'"
            " AND kind='sync-history' ORDER BY id DESC LIMIT 1")
        self.assertEqual([r['status'] for r in runs], ['partial'])
        # 2. paper_job_runs is 'partial'.
        paper = self.store.execute(
            "SELECT status, exit_code FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'"
            " AND session_day='2026-11-11'")
        self.assertEqual([(r['status'], r['exit_code']) for r in paper],
                         [('partial', 0)])
        # 3. render_job_runs is 'partial'.
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'sync_history', '2026-11-11'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('partial',
                           'market_data_budget_exhausted_reserve')])
        # 4. completed_jobs_today does not include sync_history.
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'sync_history', '2026-11-11'))
        self.assertNotIn('sync_history', rfs.completed_jobs_today(
            self.store, 'paper_v2', '2026-11-11'))
        # 5. /health.schedule shows 'partial' with the stop reason.
        state = rfs.schedule_state(
            self.store, 'paper_v2', '2026-11-11',
            rsch.load_schedule(mode='live'), _config(), now=_at(17, 31))
        sync_state = state['jobs']['sync_history']
        self.assertEqual(sync_state['last_status'], 'partial')
        self.assertEqual(sync_state['last_error_code'],
                         'market_data_budget_exhausted_reserve')
        # The deferred count is visible in the job detail (result_json).
        detail = self.store.execute(
            "SELECT result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")[0]
        self.assertIn('"deferred": 3', detail['result_json'])
        # 6 + 7. At 17:46 adaptive_eod is not due, and the one
        # bounded sync retry IS due (attempt 1, 15 minutes after the
        # 17:31 start). Rewind the attempt start to the fixture time
        # first: run_job records the real wall-clock start.
        rows = self.store.execute(
            "SELECT result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")
        data = json.loads(rows[0]['result_json'])
        data['starts'] = [int(_at(17, 31).timestamp())]
        self.store.execute(
            "UPDATE paper_job_runs SET result_json=?"
            " WHERE namespace='paper_v2' AND job='sync_history'",
            (json.dumps(data),))
        sched = rsch.load_schedule(mode='live')
        state = sup._job_state(_at(17, 46), force=True)
        due = sup._pick_due_jobs(sched, _at(17, 46), state)
        names = [j['name'] for j in due]
        self.assertNotIn('adaptive_eod', names)
        self.assertEqual(names.count('sync_history'), 1)


class MixedEmptyReplayTests(FourDecReplayTests):
    """O-4/Q3 end to end: the mixed empty-on-a-trading-day case flows
    from the engine report to the job tables, and the evening retry
    is still offered. Same shape as the 4 Dec replay above, except
    two symbols get their bar and one gets []."""

    def test_mixed_empty_on_trading_day_is_partial_at_every_layer(self):
        # --- the engine child: 2/3 bars, BBB empty on a trading day ---
        class Mixed:
            def history(_, sym, start, target):
                if sym == 'BBB-EQ':
                    return []
                return [bar(int(datetime(2026, 11, 11, 15, 30,
                                         tzinfo=IST).timestamp()))]

            def budget_snapshot(_):
                return {'requests': 0}

        old_benchmark = e.pf.benchmark
        e.pf.benchmark = lambda *a, **k: pd.DataFrame(
            [{'trade_date': '2026-11-11', 'open': 10, 'high': 11,
              'low': 9, 'close': 10, 'volume': 100}])
        try:
            report = e.sync_history(self.db, Mixed())
        finally:
            e.pf.benchmark = old_benchmark
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(report['sync']['candidate_candles'], 2)
        self.assertEqual(report['sync']['missing_before'], 3)
        self.assertEqual(report['sync']['deferred'], 0)
        self.assertEqual(
            [x['symbol']
             for x in report['sync'].get('empty_trading_days') or []],
            ['BBB-EQ'])

        # --- the supervisor runs the (exited-0) child ---
        sup = self._sup(self.store)
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-11',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 0,
                              'stdout_tail': json.dumps(report) + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'sync_history',
                               'command': 'sync-history', 'time': '17:30'},
                              now=_at(17, 31))
        finally:
            ra.run_job_streaming = orig

        # 1. paper_runs (kind='sync-history') is 'partial'.
        runs = self.store.execute(
            "SELECT status FROM paper_runs WHERE namespace='paper_v2'"
            " AND kind='sync-history' ORDER BY id DESC LIMIT 1")
        self.assertEqual([r['status'] for r in runs], ['partial'])
        # 2. paper_job_runs is 'partial'.
        paper = self.store.execute(
            "SELECT status, exit_code FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'"
            " AND session_day='2026-11-11'")
        self.assertEqual([(r['status'], r['exit_code']) for r in paper],
                         [('partial', 0)])
        # 3. render_job_runs is 'partial' with the partial_sync code
        # (no stop reason: the sync was not stopped, one symbol was
        # simply empty on a trading day).
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'sync_history', '2026-11-11'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('partial', 'partial_sync')])
        # 4. completed_jobs_today does not include sync_history.
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'sync_history', '2026-11-11'))
        self.assertNotIn('sync_history', rfs.completed_jobs_today(
            self.store, 'paper_v2', '2026-11-11'))
        # 5. /health.schedule shows 'partial' with the partial_sync
        # code, and the named symbol is visible in the job detail.
        state = rfs.schedule_state(
            self.store, 'paper_v2', '2026-11-11',
            rsch.load_schedule(mode='live'), _config(), now=_at(17, 31))
        sync_state = state['jobs']['sync_history']
        self.assertEqual(sync_state['last_status'], 'partial')
        self.assertEqual(sync_state['last_error_code'], 'partial_sync')
        detail = self.store.execute(
            "SELECT result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")[0]
        self.assertIn('BBB-EQ', detail['result_json'])
        self.assertIn('empty_candles_on_trading_day',
                      detail['result_json'])
        # 6. The one bounded sync retry IS due at 17:46 (attempt 1,
        # 15 minutes after the 17:31 start); adaptive_eod is not due.
        rows = self.store.execute(
            "SELECT result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")
        data = json.loads(rows[0]['result_json'])
        data['starts'] = [int(_at(17, 31).timestamp())]
        self.store.execute(
            "UPDATE paper_job_runs SET result_json=?"
            " WHERE namespace='paper_v2' AND job='sync_history'",
            (json.dumps(data),))
        sched = rsch.load_schedule(mode='live')
        state = sup._job_state(_at(17, 46), force=True)
        due = sup._pick_due_jobs(sched, _at(17, 46), state)
        names = [j['name'] for j in due]
        self.assertNotIn('adaptive_eod', names)
        self.assertEqual(names.count('sync_history'), 1)


if __name__ == '__main__':
    unittest.main()
