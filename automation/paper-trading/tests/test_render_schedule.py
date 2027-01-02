"""Tests for Task 5: IST scheduler with catch-up (render_schedule / render_jobs)."""
import sys
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import render_full_schedule as rfs
import render_jobs as rj
import render_schedule as rsch
import render_state as rs

IST = ZoneInfo('Asia/Kolkata')
UTC = timezone.utc

# Friday 2026-11-20 (trial day) is a trading day; Sunday 2026-11-22 is not.
FRI = datetime(2026, 11, 20, 8, 15, tzinfo=IST)
SUN = datetime(2026, 11, 22, 8, 15, tzinfo=IST)


class ScheduleTests(unittest.TestCase):
    def test_all_slots_in_schedule(self):
        sched = rsch.load_schedule()
        by_name = {j['name']: j for j in sched['jobs']}
        self.assertEqual(by_name['preflight']['time'], '08:15')
        self.assertEqual(by_name['scan']['time'], '08:45')
        # WP-3: morning scan repairs missing bars; 09:10 finalise.
        self.assertEqual(by_name['scan'].get('args'), ['--sync'])
        self.assertEqual(by_name['scan_finalise']['time'], '09:10')
        self.assertEqual(by_name['scan_finalise']['command'],
                         'scan-finalise')
        self.assertEqual(by_name['eod']['time'], '16:10')
        self.assertEqual(by_name['support']['time'], '16:45')
        self.assertEqual(by_name['adaptive_eod']['time'], '17:45')
        self.assertEqual(by_name['adaptive_eod']['command'], 'adaptive-eod')
        self.assertEqual(by_name['sync_history']['time'], '17:30')
        self.assertEqual(by_name['revalue']['time'], '18:00')
        self.assertEqual(by_name['audit_export']['time'], '18:20')
        times = by_name['record_outages']['times']
        self.assertEqual(times[0], '08:00')
        self.assertEqual(times[-1], '19:00')
        self.assertEqual(len(times), 23)  # every 30 min, 08:00-19:00
        # exit_selftest is disabled by default; the adaptive job is the
        # 17:45 live-only job (named adaptive_eod, not 'adaptive').
        names = {j['name'] for j in sched['jobs']}
        self.assertNotIn('exit_selftest', names)
        self.assertNotIn('adaptive', names)
        self.assertIn('adaptive_eod', names)

    def test_adaptive_eod_per_job_limits_only(self):
        # Per-job limits (optimised sim, measured 244 s full job, daily
        # tree peak ~401 MB): adaptive_eod carries timeout_s=1200 and
        # rss_cap_mb=407 (= 512 MB container less the ~105 MB
        # supervisor). No other live job carries per-job limits -- they
        # keep the defaults (timeout 1800 s, cap from
        # RENDER_JOB_RSS_CAP_MB, default 350 MB).
        sched = rsch.load_schedule()
        by_name = {j['name']: j for j in sched['jobs']}
        self.assertEqual(by_name['adaptive_eod']['timeout_s'], 1200)
        self.assertEqual(by_name['adaptive_eod']['rss_cap_mb'], 407)
        # N6: realmoney_report carries its own 5-minute timeout only.
        self.assertEqual(by_name['realmoney_report']['timeout_s'], 300)
        for name, job in by_name.items():
            if name not in ('adaptive_eod', 'realmoney_report'):
                self.assertNotIn('timeout_s', job, name)
            if name != 'adaptive_eod':
                self.assertNotIn('rss_cap_mb', job, name)

    def test_times_are_ist(self):
        # 08:15 IST is 02:45 UTC. The same instant given in UTC must agree.
        # At 08:15 both preflight (08:15) and record_outages (08:00 slot,
        # 15 min into its catch-up window) are due.
        sched = rsch.load_schedule()
        due_ist = [j['name'] for j in rsch.due_jobs(sched, FRI)]
        due_utc = [j['name'] for j in rsch.due_jobs(
            sched, datetime(2026, 11, 20, 2, 45, tzinfo=UTC))]
        self.assertEqual(due_ist, ['preflight', 'record_outages'])
        self.assertEqual(due_utc, due_ist)

    def test_catch_up_after_restart_20_min(self):
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 9, 5, tzinfo=IST)  # scan due 08:45
        self.assertEqual([j['name'] for j in rsch.due_jobs(sched, now)],
                         ['scan', 'record_outages'])

    def test_catch_up_after_restart_40_min(self):
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 9, 25, tzinfo=IST)  # scan 40 min late
        names = [j['name'] for j in rsch.due_jobs(sched, now)]
        self.assertNotIn('scan', names)  # past the 30 min catch-up window
        self.assertIn('record_outages', names)  # 09:00 slot, 25 min late

    def test_no_missed_slot_runs_twice(self):
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 9, 5, tzinfo=IST)
        last = {'scan': datetime(2026, 11, 20, 8, 50, tzinfo=IST),
                'record_outages': datetime(2026, 11, 20, 9, 0, tzinfo=IST)}
        self.assertEqual(rsch.due_jobs(sched, now, last_run=last), [])

    def test_no_job_when_market_closed(self):
        sched = rsch.load_schedule()
        self.assertEqual(rsch.due_jobs(sched, SUN), [])
        self.assertFalse(rsch.is_trading_day(SUN.date()))
        self.assertTrue(rsch.is_trading_day(FRI.date()))

    def test_adaptive_eod_due_at_1745(self):
        sched = rsch.load_schedule()
        # 17:45 slot: sync_history (17:30, inside its 30 min catch-up
        # window) is listed before adaptive_eod, so when both are due
        # after a restart the sync runs first (Grok review of PR #25:
        # adaptive needs the sync's data). The 17:30 record_outages
        # slot is due too; support (16:45) is past its window by then.
        now = datetime(2026, 11, 20, 17, 45, tzinfo=IST)
        self.assertEqual([j['name'] for j in rsch.due_jobs(sched, now)],
                         ['sync_history', 'adaptive_archive', 'adaptive_eod',
                          'record_outages'])
        # 18:05: still inside the 30 min catch-up window (sync_history
        # is past its window by then); revalue (18:00) is due.
        now = datetime(2026, 11, 20, 18, 5, tzinfo=IST)
        self.assertEqual([j['name'] for j in rsch.due_jobs(sched, now)],
                         ['adaptive_eod', 'revalue', 'record_outages'])
        # 18:20: past the catch-up window; the 18:00 record_outages slot
        # is due instead.
        now = datetime(2026, 11, 20, 18, 20, tzinfo=IST)
        names = [j['name'] for j in rsch.due_jobs(sched, now)]
        self.assertNotIn('adaptive_eod', names)
        self.assertIn('record_outages', names)

    def test_sync_history_listed_before_adaptive_eod(self):
        # Grok review of PR #25: adaptive_eod (17:45) needs the history
        # sync's data, so sync_history (17:30) is listed first in the
        # schedule (live and trial lists alike) — when both are due,
        # the supervisor takes the first due job, so the sync runs
        # before the adaptive job. Reverting the order fails this test.
        import json
        raw = json.loads((Path(__file__).resolve().parent.parent
                          / 'render_schedule.json').read_text())
        for jobs in (raw['jobs'], raw['modes']['trial']['jobs']):
            names = [j['name'] for j in jobs]
            self.assertLess(names.index('sync_history'),
                            names.index('adaptive_eod'))
        for mode in ('live', 'trial'):
            names = [j['name'] for j in
                     rsch.load_schedule(mode=mode)['jobs']]
            if 'sync_history' in names and 'adaptive_eod' in names:
                self.assertLess(names.index('sync_history'),
                                names.index('adaptive_eod'))

    def test_trial_note_names_adaptive_eod_time(self):
        # Grok review of PR #25: the trial note said the adaptive job
        # runs at (17:00) — stale since PR #25 moved it to 17:45. The
        # note must name the live job's real time.
        import json
        raw = json.loads((Path(__file__).resolve().parent.parent
                          / 'render_schedule.json').read_text())
        live = {j['name']: j for j in raw['jobs']}
        note = raw['modes']['trial']['note']
        self.assertIn('(%s)' % live['adaptive_eod']['time'], note)
        self.assertNotIn('(17:00)', note)

    def test_adaptive_eod_not_due_after_run(self):
        # Idempotency: a job that already ran for its slot is never due
        # again that day (same run-once rule as every other job).
        sched = rsch.load_schedule()
        now = datetime(2026, 11, 20, 17, 50, tzinfo=IST)
        last = {'adaptive_eod': datetime(2026, 11, 20, 17, 47, tzinfo=IST),
                'support': datetime(2026, 11, 20, 16, 50, tzinfo=IST),
                'sync_history': datetime(2026, 11, 20, 17, 32, tzinfo=IST),
                'adaptive_archive': datetime(2026, 11, 20, 17, 37,
                                             tzinfo=IST),
                'record_outages': datetime(2026, 11, 20, 17, 30, tzinfo=IST)}
        self.assertEqual(rsch.due_jobs(sched, now, last_run=last), [])

    def test_adaptive_eod_disabled_in_trial(self):
        # Live-only job: the trial never runs the adaptive EOD (its
        # namespace handling in trial mode is untested).
        sched = rsch.load_schedule(mode='trial')
        names = {j['name'] for j in sched['jobs']}
        self.assertNotIn('adaptive_eod', names)

    def test_trial_schedule(self):
        sched = rsch.load_schedule(mode='trial')
        names = {j['name'] for j in sched['jobs']}
        self.assertIn('scan', names)
        self.assertIn('record_outages', names)
        self.assertNotIn('exit_selftest', names)
        self.assertNotIn('adaptive', names)
        self.assertNotIn('adaptive_eod', names)
        # The trial never calls Fyers: no preflight (reference refresh) and
        # no sync_history (history is seeded by trial-init) in trial mode.
        self.assertNotIn('preflight', names)
        self.assertNotIn('sync_history', names)
        by_name = {j['name']: j for j in sched['jobs']}
        self.assertEqual(by_name['scan']['time'], '08:45')

    def test_disabled_jobs_env_switch(self):
        import os
        os.environ['RENDER_DISABLED_JOBS'] = 'scan, eod ,support'
        try:
            for mode in ('live', 'trial'):
                names = {j['name'] for j in rsch.load_schedule(mode=mode)['jobs']}
                self.assertNotIn('scan', names)
                self.assertNotIn('eod', names)
                self.assertNotIn('support', names)
                self.assertIn('record_outages', names)
        finally:
            del os.environ['RENDER_DISABLED_JOBS']
        names = {j['name'] for j in rsch.load_schedule(mode='trial')['jobs']}
        self.assertIn('scan', names)


class JobRunTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'jobs.sqlite'
        self.store = rs.SqliteStore(self.path)
        rs.migrate(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_run_job_records_ok(self):
        out = rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20',
                         owner_id='render:h:1:1',
                         runner=lambda name: {'status': 'ok', 'fills': 0})
        self.assertEqual(out, {'status': 'ok', 'fills': 0})
        rows = self.store.execute(
            "SELECT * FROM paper_job_runs WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['job'], 'scan')
        self.assertEqual(rows[0]['status'], 'ok')
        self.assertEqual(rows[0]['attempt'], 1)

    def test_run_job_records_failed_for_nonzero_exit(self):
        # The masked failure: a child that exited nonzero (the engine
        # adaptive-eod command with a missing runner) used to be
        # recorded 'ok' with exit_code 0. It must be 'failed' with
        # the real exit code, so the day is not counted as done and
        # a later catch-up can re-run it.
        out = rj.run_job(self.store, 'paper_v2', 'adaptive_eod',
                         '2026-11-20', owner_id='render:h:1:1',
                         runner=lambda name: {'exit_code': 1,
                                              'stdout_tail': '',
                                              'stderr_tail': ''})
        self.assertEqual(out['exit_code'], 1)
        rows = self.store.execute(
            "SELECT status, exit_code FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='adaptive_eod'")
        self.assertEqual(rows[0]['status'], 'failed')
        self.assertEqual(rows[0]['exit_code'], 1)
        self.assertEqual(rj.last_run_times(self.store, 'paper_v2'), {})

    def test_run_job_records_partial_for_sync_history_report(self):
        # P5-01 (sync-partial brief Task 2): a sync_history child
        # that exits 0 with report_status 'partial' is recorded
        # 'partial', not 'ok' — so the day is not counted as done,
        # last_run_times does not include it, and a later
        # record_job_start is allowed (one bounded retry).
        report = {'status': 'partial', 'deferred': 3,
                  'stopped': 'market_data_budget_exhausted_reserve',
                  'candidate_candles': 0, 'missing_before': 3}
        out = rj.run_job(self.store, 'paper_v2', 'sync_history',
                         '2026-11-20', owner_id='render:h:1:1',
                         runner=lambda name: {'exit_code': 0,
                                              'report_status': 'partial',
                                              'report': report})
        self.assertEqual(out['exit_code'], 0)
        rows = self.store.execute(
            "SELECT status, exit_code, result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")
        self.assertEqual(rows[0]['status'], 'partial')
        self.assertEqual(rows[0]['exit_code'], 0)
        self.assertIn('market_data_budget_exhausted_reserve',
                      rows[0]['result_json'])
        self.assertEqual(rj.last_run_times(self.store, 'paper_v2'), {})
        # A later start is allowed: 'partial' is not 'ok'.
        self.assertTrue(rfs.record_job_start(
            self.store, 'paper_v2', 'sync_history', '2026-11-20'))

    def test_run_job_records_partial_for_scan_partial_report(self):
        # WP-3/JM-2 supersedes the old exemption: a partial scan is
        # recorded 'partial', never 'ok'/done, so bounded retries and
        # the 09:10 finalise can still run.
        out = rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20',
                         owner_id='render:h:1:1',
                         runner=lambda name: {'exit_code': 0,
                                              'report_status': 'partial',
                                              'report': {'status': 'partial'}})
        self.assertEqual(out['exit_code'], 0)
        rows = self.store.execute(
            "SELECT status FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='scan'")
        self.assertEqual(rows[0]['status'], 'partial')

    def test_run_job_records_error(self):
        def boom(name):
            raise RuntimeError('engine exploded')
        with self.assertRaises(RuntimeError):
            rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20',
                       owner_id='render:h:1:1', runner=boom)
        rows = self.store.execute(
            "SELECT * FROM paper_job_runs WHERE namespace='paper_v2'")
        self.assertEqual(rows[0]['status'], 'error')
        self.assertIn('engine exploded', rows[0]['result_json'])

    def test_run_job_second_attempt_increments(self):
        kw = dict(owner_id='render:h:1:1',
                  runner=lambda name: {'status': 'ok'})
        rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20', **kw)
        rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20', **kw)
        rows = self.store.execute(
            "SELECT attempt, status FROM paper_job_runs"
            " WHERE namespace='paper_v2'")
        # one row per (namespace, job, session_day); the re-run bumps attempt
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['attempt'], 2)
        self.assertEqual(rows[0]['status'], 'ok')
        # Turso read budget: last_run_times is day-bounded (default: since
        # yesterday by the wall clock); bound it to the fixture's day.
        last = rj.last_run_times(self.store, 'paper_v2', since_day='2026-11-19')
        self.assertIn('scan', last)

    def test_last_run_times_makes_job_not_due_in_window(self):
        # Regression: finished_at is stored in UTC; last_run_times used to
        # parse it as IST (5.5 h behind), so due_jobs() reported the job
        # due again and the supervisor re-ran it every tick for 30 min.
        rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20',
                   'owner', lambda job: {'status': 'ok'})
        # Pretend the run finished at the 08:45 IST slot (03:15 UTC).
        self.store.execute(
            "UPDATE paper_job_runs SET finished_at='2026-11-20T03:15:00'"
            " WHERE namespace='paper_v2' AND job='scan'")
        sched = rsch.load_schedule()
        # Turso read budget: last_run_times is day-bounded (default: since
        # yesterday by the wall clock); bound it to the fixture's day.
        last = rj.last_run_times(self.store, 'paper_v2', since_day='2026-11-19')
        from datetime import datetime
        from zoneinfo import ZoneInfo
        ist = ZoneInfo('Asia/Kolkata')
        # 5 minutes after the 08:45 scan slot, still inside the 30-min
        # catch-up window: the job must NOT be due again.
        now = datetime(2026, 11, 20, 8, 50, tzinfo=ist)
        self.assertNotIn(
            'scan', [j['name'] for j in rsch.due_jobs(sched, now,
                                                      last_run=last)])


class BreakerTests(unittest.TestCase):
    """Task 2 (render-deploy-03): the crash-loop breaker counts job
    starts from paper_job_runs, so it survives a supervisor restart.
    Starts are recorded in the row's result_json 'starts' list (one
    row per (namespace, job, session_day), so no new table)."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.path = Path(self.tmp.name) / 'jobs.sqlite'
        self.store = rs.SqliteStore(self.path)
        rs.migrate(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _run_starts(self, n, job='scan'):
        for _ in range(n):
            rj.run_job(self.store, 'paper_v2', job, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda name: {'status': 'ok'})

    def test_breaker_opens_after_max_starts(self):
        self._run_starts(3)
        self.assertTrue(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30))
        open_b = rj.open_breakers(
            self.store, 'paper_v2', '2026-11-20',
            max_starts=3, window_min=30)
        self.assertIn('scan', open_b)
        self.assertEqual(open_b['scan']['starts'], 3)

    def test_breaker_closed_below_max_starts(self):
        self._run_starts(2)
        self.assertFalse(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30))
        self.assertEqual(rj.open_breakers(
            self.store, 'paper_v2', '2026-11-20',
            max_starts=3, window_min=30), {})

    def test_breaker_window_expiry(self):
        import json as _json
        import time as _time
        now = int(_time.time())
        old = [now - 3600, now - 3500, now - 3400]  # all > 30 min ago
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace, job, session_day,'
            ' attempt, status, owner_id, claimed_unix, lease_until_unix,'
            ' started_at, result_json) VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('paper_v2', 'scan', '2026-11-20', 3, 'ok', 'render:h:1:1',
             now - 3600, now - 3510, '2026-11-20T03:15:00',
             _json.dumps({'starts': old})))
        self.assertFalse(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30, now_unix=now))
        recent = [now - 600, now - 300, now - 60]
        self.store.execute(
            'UPDATE paper_job_runs SET result_json=?'
            ' WHERE namespace=? AND job=? AND session_day=?',
            (_json.dumps({'starts': recent}),
             'paper_v2', 'scan', '2026-11-20'))
        self.assertTrue(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30, now_unix=now))

    def test_breaker_clear(self):
        self._run_starts(3)
        self.assertTrue(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30))
        self.assertTrue(rj.clear_breaker(
            self.store, 'paper_v2', 'scan', '2026-11-20'))
        self.assertFalse(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30))
        self.assertEqual(rj.open_breakers(
            self.store, 'paper_v2', '2026-11-20',
            max_starts=3, window_min=30), {})
        # A cleared breaker lets the job run again (attempt keeps counting).
        rj.run_job(self.store, 'paper_v2', 'scan', '2026-11-20',
                   owner_id='render:h:1:1',
                   runner=lambda name: {'status': 'ok'})
        rows = self.store.execute(
            "SELECT attempt, status FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='scan'")
        self.assertEqual(rows[0]['attempt'], 4)
        self.assertEqual(rows[0]['status'], 'ok')

    def test_breaker_resets_next_ist_day(self):
        # The breaker is keyed by session_day (one row per
        # namespace/job/day), so a new day starts with no starts and
        # the breaker is closed even though yesterday's was open.
        self._run_starts(3)
        self.assertTrue(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-20',
            max_starts=3, window_min=30))
        self.assertFalse(rj.breaker_open(
            self.store, 'paper_v2', 'scan', '2026-11-21',
            max_starts=3, window_min=30))
        self.assertEqual(rj.open_breakers(
            self.store, 'paper_v2', '2026-11-21',
            max_starts=3, window_min=30), {})


class AdaptiveArchiveScheduleTests(unittest.TestCase):
    """WP-A remaining schedule (overnight 16 Dec 2026)."""

    def _by_name(self):
        sched = rsch.load_schedule()
        return {j['name']: j for j in sched['jobs']}

    def test_adaptive_archive_job_is_scheduled_before_adaptive_eod(self):
        by_name = self._by_name()
        self.assertIn('adaptive_archive', by_name)
        archive = by_name['adaptive_archive']
        # After sync_history (evening Bhavcopy path), before adaptive_eod.
        self.assertGreater(archive['time'], by_name['sync_history']['time'])
        self.assertLess(archive['time'], by_name['adaptive_eod']['time'])
        self.assertEqual(archive['time'], '17:35')
        self.assertEqual(by_name['adaptive_eod']['time'], '17:45')

    def test_adaptive_archive_does_not_overlap_db_sync(self):
        by_name = self._by_name()
        self.assertEqual(by_name['db_sync']['time'], '19:00')
        self.assertLess(by_name['adaptive_archive']['time'],
                        by_name['db_sync']['time'])
        # Outside market hours too.
        self.assertGreater(by_name['adaptive_archive']['time'], '15:30')

    def test_adaptive_archive_retries_at_most_twice(self):
        archive = self._by_name()['adaptive_archive']
        self.assertEqual(archive['max_retries'], 2)
        # First attempt + at most 2 retries.
        self.assertTrue(rj.archive_retry_allowed(archive, 0))
        self.assertTrue(rj.archive_retry_allowed(archive, 1))
        self.assertTrue(rj.archive_retry_allowed(archive, 2))
        self.assertFalse(rj.archive_retry_allowed(archive, 3))
        self.assertFalse(rj.archive_retry_allowed(archive, 10))
        # A schedule entry asking for more is still capped at 2.
        greedy = dict(archive, max_retries=99)
        self.assertFalse(rj.archive_retry_allowed(greedy, 3))

    def test_adaptive_archive_live_schedule_writes(self):
        # 2026-12-25: live schedule explicitly flips dry_run off so the
        # 17:35 top-up writes the day's archive rows; dry_run left the
        # archive stale (23-24 Dec missing) and blocked adaptive shadow.
        archive = self._by_name()['adaptive_archive']
        self.assertIs(archive['dry_run'], False)
        argv = rj.archive_topup_argv(archive, 'python3',
                                     'live/archive_topup.py')
        self.assertIn('--live', argv)
        # Trial mode stays disabled (trial_job hides disabled jobs).
        self.assertIsNone(
            rsch.trial_job(name='adaptive_archive'))
        # A missing dry_run flag still defaults to dry-run (fail-closed).
        argv2 = rj.archive_topup_argv({}, 'python3',
                                      'live/archive_topup.py')
        self.assertNotIn('--live', argv2)
        # The pre-WP-B stub writes nothing and says so.
        stub = rj.archive_topup_stub_result()
        self.assertEqual(stub['exit_code'], 0)
        self.assertEqual(stub['report']['written'], 0)
        self.assertIs(stub['report']['dry_run'], True)


if __name__ == '__main__':
    unittest.main()
