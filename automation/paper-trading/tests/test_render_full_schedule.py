"""Tests for the full daily schedule on Render (brief 23 Nov 2026).

The scheduler runs the whole NSE day in-process: pre-flight, scan,
worker, EOD and history sync, with idempotent jobs, catch-up after a
restart, a lease guard and /health.schedule. Tests use a fake clock
(injected `now`), a fake job runner (no engine child is spawned) and
a local SqliteStore — no Fyers, no Turso, no network.
"""
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import audit as al
import render_app as ra
import render_full_schedule as rfs
import render_health as rh
# Turso read budget: RENDER_HEALTH_REFRESH_S is the market-hours interval
# (Monday 30 Nov 2026 10:00 IST); off-hours use RENDER_HEALTH_OFFHOURS_REFRESH_S.
_MARKET_HOURS_NOW = datetime(2026, 11, 30, 10, 0, tzinfo=ZoneInfo('Asia/Kolkata'))
import render_jobs as rj
import render_schedule as rsch
import render_state as rs

IST = ZoneInfo('Asia/Kolkata')
UTC = timezone.utc

# Friday 2026-11-20 is a trading day; Sunday 2026-11-22 is a weekend;
# Tuesday 2026-11-24 is a holiday (config.json).
FRI = datetime(2026, 11, 20, tzinfo=IST)
SUN = datetime(2026, 11, 22, tzinfo=IST)
HOL = datetime(2026, 11, 24, tzinfo=IST)


def _at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=IST)


def _config():
    return json.loads((HERE.parent / 'config.json').read_text())


class ConfigTradingDayTests(unittest.TestCase):
    def test_trading_day_from_config(self):
        cfg = _config()
        self.assertTrue(rfs.is_trading_day_config(FRI.date(), cfg))
        self.assertFalse(rfs.is_trading_day_config(SUN.date(), cfg))
        self.assertFalse(rfs.is_trading_day_config(HOL.date(), cfg))
        # Special session 2026-11-08 (Sunday) still counts.
        self.assertTrue(rfs.is_trading_day_config(
            datetime(2026, 11, 8).date(), cfg))
        # WP-2: 2027-01-04 is inside the renewed calendar range.
        self.assertTrue(rfs.is_trading_day_config(
            datetime(2027, 1, 4).date(), cfg))
        # Outside the calendar range still fails closed.
        self.assertFalse(rfs.is_trading_day_config(
            datetime(2028, 1, 4).date(), cfg))

    def test_next_slot(self):
        cfg = _config()
        sched = rsch.load_schedule(mode='live')
        scan = [j for j in sched['jobs'] if j['name'] == 'scan'][0]
        self.assertEqual(
            rfs.next_slot(scan, _at(FRI, 8, 0), cfg),
            _at(FRI, 8, 45))
        # After Friday's slot, the next trading day is Monday.
        self.assertEqual(
            rfs.next_slot(scan, _at(FRI, 10, 0), cfg),
            datetime(2026, 11, 23, 8, 45, tzinfo=IST))
        # A holiday has no slot: next is the day after.
        self.assertEqual(
            rfs.next_slot(scan, _at(HOL, 8, 0), cfg),
            datetime(2026, 11, 25, 8, 45, tzinfo=IST))


class JobRunsTableTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'jobs.sqlite')
        rs.migrate(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_migrate_creates_render_job_runs(self):
        names = {r['name'] for r in self.store.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('render_job_runs', names)

    def test_start_finish_and_completed(self):
        ns, day = 'paper_v2', '2026-11-20'
        self.assertFalse(rfs.job_completed_today(
            self.store, ns, 'scan', day))
        self.assertTrue(rfs.record_job_start(
            self.store, ns, 'scan', day))
        self.assertFalse(rfs.job_completed_today(
            self.store, ns, 'scan', day))
        rfs.record_job_finish(self.store, ns, 'scan', day, 'ok')
        self.assertTrue(rfs.job_completed_today(
            self.store, ns, 'scan', day))
        self.assertEqual(rfs.completed_jobs_today(self.store, ns, day),
                         {'scan'})

    def test_start_after_ok_is_refused(self):
        ns, day = 'paper_v2', '2026-11-20'
        rfs.record_job_start(self.store, ns, 'scan', day)
        rfs.record_job_finish(self.store, ns, 'scan', day, 'ok')
        # A second start for the same trade_date is refused.
        self.assertFalse(rfs.record_job_start(
            self.store, ns, 'scan', day))
        row = self.store.execute(
            'SELECT status FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            (ns, 'scan', day))[0]
        self.assertEqual(row['status'], 'ok')

    def test_completed_via_paper_job_runs(self):
        # A job that finished through the older path (paper_job_runs
        # only) still counts as completed, so a restart never re-runs
        # it.
        ns, day = 'paper_v2', '2026-11-20'
        rj.run_job(self.store, ns, 'eod', day, owner_id='render:h:1:1',
                   runner=lambda name: {'exit_code': 0})
        self.assertTrue(rfs.job_completed_today(
            self.store, ns, 'eod', day))
        self.assertEqual(rfs.completed_jobs_today(self.store, ns, day),
                         {'eod'})

    def test_skip_is_idempotent(self):
        ns, day = 'paper_v2', '2026-11-20'
        self.assertTrue(rfs.record_job_skipped(
            self.store, ns, 'scan', day, 'lease_held_by_other'))
        # A second skip does not overwrite the first.
        self.assertFalse(rfs.record_job_skipped(
            self.store, ns, 'scan', day, 'lease_held_by_other'))
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            (ns, 'scan', day))[0]
        self.assertEqual((row['status'], row['error_code']),
                         ('skipped', 'lease_held_by_other'))
        # A skip is not a completion.
        self.assertFalse(rfs.job_completed_today(
            self.store, ns, 'scan', day))


class CatchUpTests(unittest.TestCase):
    def setUp(self):
        self.sched = rsch.load_schedule(mode='live')
        self.cfg = _config()

    def test_scan_caught_up_before_1500(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 10, 0), set(), self.cfg)
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_scan_caught_up_at_1510(self):
        # I23 on Render: the missed scan still retries at 15:10 —
        # the old 15:00 cutoff quietly gave up mid-afternoon.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 15, 10), set(), self.cfg)
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_scan_not_caught_up_at_1625(self):
        # I23 on Render: after the EOD deadline (16:20) the scan is
        # not caught up — only the EOD is (it is after 16:10).
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 16, 25), set(), self.cfg)
        self.assertEqual([j['name'] for j in due], ['eod'])

    def test_scan_not_caught_up_on_holiday_at_1510(self):
        # A holiday is a holiday even at 15:10, inside the retry
        # window: no catch-up scan.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(HOL, 15, 10), set(), self.cfg)
        self.assertEqual(due, [])

    def test_scan_catch_up_deadline_uses_config_scan_retry_until(self):
        # I23 rework (Grok review): the deadline is config
        # scan_retry_until, not the EOD 16:20 — a 15:00 value stops
        # the retry at 15:10, and a missing value falls back to
        # 15:30 (so 15:10 still retries).
        cfg = _config()
        cfg['scan_retry_until'] = '15:00'
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 15, 10), set(), cfg)
        self.assertEqual(due, [])
        cfg = _config()
        del cfg['scan_retry_until']
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 15, 10), set(), cfg)
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_scan_not_caught_up_at_1605(self):
        # I23 rework regression (Grok review): at 16:05 — after the
        # 15:30 retry deadline and after the 16:00 completed-bar
        # cutoff — no scan is offered. The old 16:20 deadline let
        # the scan run here, when today's bar is not loaded yet, so
        # every symbol was skipped and all watermarks moved.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 16, 5), set(), self.cfg)
        self.assertEqual(due, [])

    def test_scan_retry_deadline_reader(self):
        # scan_retry_until "15:30" from the config; a missing or
        # unparsable value fails closed to 15:30, never to 16:20.
        self.assertEqual(
            rfs.scan_retry_deadline(self.cfg).strftime('%H:%M'),
            '15:30')
        cfg = _config()
        cfg['scan_retry_until'] = '14:00'
        self.assertEqual(
            rfs.scan_retry_deadline(cfg).strftime('%H:%M'), '14:00')
        cfg = _config()
        del cfg['scan_retry_until']
        self.assertEqual(
            rfs.scan_retry_deadline(cfg).strftime('%H:%M'), '15:30')
        cfg = _config()
        cfg['scan_retry_until'] = 'not-a-time'
        self.assertEqual(
            rfs.scan_retry_deadline(cfg).strftime('%H:%M'), '15:30')

    def test_scan_catch_up_spacing_blocks_retry_within_15_minutes(self):
        # I23 on Render: a scan attempt 10 minutes ago is too soon
        # — retries are spaced at least 15 minutes apart.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 10, 10), set(), self.cfg,
            last_attempt={'scan': _at(FRI, 10, 0)})
        self.assertEqual(due, [])

    def test_scan_catch_up_spacing_allows_retry_at_15_minutes(self):
        # Exactly 15 minutes after the last attempt, the retry is due.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 10, 15), set(), self.cfg,
            last_attempt={'scan': _at(FRI, 10, 0)})
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_scan_catch_up_spacing_allows_retry_after_15_minutes(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 10, 16), set(), self.cfg,
            last_attempt={'scan': _at(FRI, 10, 0)})
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_scan_not_caught_up_before_slot(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 8, 0), set(), self.cfg)
        self.assertEqual(due, [])

    def test_eod_caught_up_after_1610(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 0), set(), self.cfg)
        self.assertEqual([j['name'] for j in due], ['eod'])

    def test_eod_not_caught_up_before_1610(self):
        # I23 rework: at 16:00 neither job is caught up — the scan
        # retry deadline (15:30) has passed and the EOD (16:10) has
        # not arrived yet.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 16, 0), set(), self.cfg)
        self.assertEqual(due, [])

    def test_no_catch_up_when_completed(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 10, 0), {'scan'}, self.cfg)
        self.assertEqual(due, [])

    def test_no_catch_up_on_weekend_or_holiday(self):
        self.assertEqual(rfs.catch_up_due_jobs(
            self.sched, _at(SUN, 10, 0), set(), self.cfg), [])
        self.assertEqual(rfs.catch_up_due_jobs(
            self.sched, _at(HOL, 10, 0), set(), self.cfg), [])

    def test_only_catch_up_jobs_are_caught_up(self):
        # At 18:30 the 17:30 sync_history slot has passed: it IS a
        # catch-up job now (sync-partial brief Task 3), so it is due
        # alongside eod. Since 2026-12-22 adaptive_archive (17:35)
        # and revalue (18:00) are evening catch-up jobs too -- the
        # busy one-at-a-time queue used to expire their 30-minute
        # due windows silently. B08 added digest/audit/surveillance.
        # adaptive_eod waits for an ok sync, so it is absent here.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 30), set(), self.cfg)
        self.assertEqual([j['name'] for j in due],
                         ['eod', 'sync_history', 'adaptive_archive',
                          'revalue', 'evening_action_digest',
                          'audit_export'])

    def test_evening_archive_and_revalue_catch_up_until_1900(self):
        # Missed 17:35/18:00 slots: still due at 18:59 (schedule
        # order keeps archive ahead of revalue), gone at 19:00 when
        # db_sync owns the evening.
        done = {'eod', 'sync_history', 'adaptive_eod'}
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 59), done, self.cfg)
        self.assertEqual([j['name'] for j in due],
                         ['adaptive_archive', 'revalue',
                          'evening_action_digest', 'audit_export',
                          'surveillance_snapshot'])
        # At 19:00 archive/revalue catch-up ends; the B08
        # surveillance snapshot catch-up runs until 23:30.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 19, 0), done, self.cfg)
        self.assertEqual([j['name'] for j in due],
                         ['evening_action_digest', 'audit_export',
                          'surveillance_snapshot'])

    def test_evening_catch_up_skips_completed_archive_revalue(self):
        done = {'eod', 'sync_history', 'adaptive_eod',
                'adaptive_archive', 'revalue',
                'evening_action_digest', 'audit_export'}
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 30), done, self.cfg)
        self.assertEqual(due, [])

    def test_surveillance_snapshot_catch_up_same_evening(self):
        # B08: Monday ASM/GSM fallback needs tonight's snapshot; a
        # busy/down supervisor past the 30-minute window (19:15)
        # must still catch the 18:45 job up the same evening, but
        # never after the trade date rolls over.
        done = {'eod', 'sync_history', 'adaptive_archive',
                'adaptive_eod', 'revalue'}
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 20, 16), done, self.cfg)
        self.assertEqual([j['name'] for j in due],
                         ['evening_action_digest', 'audit_export',
                          'surveillance_snapshot'])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 23, 45), done, self.cfg)
        self.assertEqual(due, [])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 20, 16),
            done | {'surveillance_snapshot', 'evening_action_digest',
                    'audit_export'}, self.cfg)
        self.assertEqual(due, [])

    def test_evening_digest_and_audit_export_catch_up(self):
        # B08: 1 Jan evening queue (sync/archive/adaptive/revalue,
        # one job at a time) starved the 18:15 digest and 18:20
        # audit_export past their 30-minute windows; both stayed
        # null in /health. They catch up the same evening instead:
        # digest until 21:00, audit_export until 23:30.
        done = {'eod', 'sync_history', 'adaptive_archive',
                'adaptive_eod', 'revalue', 'surveillance_snapshot'}
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 20, 16), done, self.cfg)
        self.assertEqual([j['name'] for j in due],
                         ['evening_action_digest', 'audit_export'])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 21, 30), done, self.cfg)
        self.assertEqual([j['name'] for j in due], ['audit_export'])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 23, 45), done, self.cfg)
        self.assertEqual(due, [])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 20, 16),
            done | {'evening_action_digest', 'audit_export'},
            self.cfg)
        self.assertEqual(due, [])

    def test_sync_history_caught_up_after_missed_1730_window(self):
        # P3-03: a missed 17:30 sync is caught up once before 19:00.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 10), set(), self.cfg)
        self.assertIn('sync_history', [j['name'] for j in due])
        # At 19:01 the evening window is over: no sync catch-up
        # (eod has no upper bound and is still due).
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 19, 1), set(), self.cfg)
        self.assertNotIn('sync_history', [j['name'] for j in due])
        self.assertEqual([j['name'] for j in due],
                         ['eod', 'evening_action_digest',
                          'audit_export', 'surveillance_snapshot'])

    def test_sync_history_not_caught_up_before_1730(self):
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 0), set(), self.cfg)
        self.assertNotIn('sync_history', [j['name'] for j in due])

    def test_sync_history_not_caught_up_on_weekend_or_holiday(self):
        self.assertEqual(rfs.catch_up_due_jobs(
            self.sched, _at(SUN, 18, 10), set(), self.cfg), [])
        self.assertEqual(rfs.catch_up_due_jobs(
            self.sched, _at(HOL, 18, 10), set(), self.cfg), [])

    def test_partial_sync_allows_one_retry_after_15_min(self):
        # P3-03: a 'partial' sync at 17:31 (attempt 1) is retried
        # once, only after 15 minutes of spacing.
        kw = dict(last_attempt={'sync_history': _at(FRI, 17, 31)},
                  last_outcome={'sync_history': {'status': 'partial',
                                                 'attempt': 1}})
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 40), set(), self.cfg, **kw)
        self.assertNotIn('sync_history', [j['name'] for j in due])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 46), set(), self.cfg, **kw)
        self.assertIn('sync_history', [j['name'] for j in due])
        # After the second 'partial' (attempt 2) there is no more
        # retry before 19:00.
        kw2 = dict(last_attempt={'sync_history': _at(FRI, 17, 46)},
                   last_outcome={'sync_history': {'status': 'partial',
                                                  'attempt': 2}})
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 10), set(), self.cfg, **kw2)
        self.assertNotIn('sync_history', [j['name'] for j in due])

    def test_partial_sync_retry_after_retry_status(self):
        # A 'retry' (exit 75, lock busy) outcome is retried the same
        # way as a 'partial' one.
        kw = dict(last_attempt={'sync_history': _at(FRI, 17, 31)},
                  last_outcome={'sync_history': {'status': 'retry',
                                                 'attempt': 1}})
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 46), set(), self.cfg, **kw)
        self.assertIn('sync_history', [j['name'] for j in due])

    def test_failed_sync_is_not_caught_up_again(self):
        # A failed/error sync is not retried by catch-up: the
        # existing breaker and in-window behaviour own crashes.
        kw = dict(last_attempt={'sync_history': _at(FRI, 17, 31)},
                  last_outcome={'sync_history': {'status': 'failed',
                                                 'attempt': 1}})
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 46), set(), self.cfg, **kw)
        self.assertNotIn('sync_history', [j['name'] for j in due])

    def test_ok_sync_is_not_caught_up_again(self):
        # An 'ok' sync stays completed; no second run.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 10), {'sync_history'}, self.cfg)
        self.assertNotIn('sync_history', [j['name'] for j in due])

    def test_adaptive_eod_catch_up_after_late_ok_sync(self):
        # P3-03: a late ok sync (18:10) is followed by adaptive the
        # same evening, before 19:00; at 19:01 it is not.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 10), {'sync_history'}, self.cfg)
        self.assertIn('adaptive_eod', [j['name'] for j in due])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 19, 1), {'sync_history'}, self.cfg)
        self.assertNotIn('adaptive_eod', [j['name'] for j in due])

    def test_adaptive_eod_waits_for_partial_sync(self):
        # No ok sync today: adaptive is never offered by catch-up,
        # even inside the evening window.
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 17, 46), set(), self.cfg)
        self.assertNotIn('adaptive_eod', [j['name'] for j in due])
        due = rfs.catch_up_due_jobs(
            self.sched, _at(FRI, 18, 10), set(), self.cfg)
        self.assertNotIn('adaptive_eod', [j['name'] for j in due])


class ScanRetryConfigTests(unittest.TestCase):
    def test_validate_scan_retry_config_ok(self):
        deadline, cutoff = rfs.validate_scan_retry_config(_config())
        self.assertEqual(deadline.strftime('%H:%M'), '15:30')
        self.assertEqual(cutoff.strftime('%H:%M'), '16:00')

    def test_validate_scan_retry_config_missing_key_ok(self):
        cfg = _config()
        del cfg['scan_retry_until']
        deadline, cutoff = rfs.validate_scan_retry_config(cfg)
        self.assertEqual(deadline.strftime('%H:%M'), '15:30')
        self.assertEqual(cutoff.strftime('%H:%M'), '16:00')

    def test_validate_scan_retry_config_at_cutoff_fails(self):
        # A deadline AT the 16:00 cutoff is a scan that targets a
        # bar that cannot be loaded yet — the supervisor must refuse
        # to start, with a clear error.
        cfg = _config()
        cfg['scan_retry_until'] = '16:00'
        with self.assertRaisesRegex(
                ValueError, 'must be before completed_bar_cutoff'):
            rfs.validate_scan_retry_config(cfg)

    def test_validate_scan_retry_config_after_cutoff_fails(self):
        cfg = _config()
        cfg['scan_retry_until'] = '16:20'
        with self.assertRaisesRegex(
                ValueError, 'must be before completed_bar_cutoff'):
            rfs.validate_scan_retry_config(cfg)

    def test_validate_scan_retry_config_unparsable_fails(self):
        cfg = _config()
        cfg['scan_retry_until'] = 'half past three'
        with self.assertRaisesRegex(ValueError, 'not an "HH:MM"'):
            rfs.validate_scan_retry_config(cfg)


class _SupervisorMixin:
    """A bare Supervisor (the established test pattern) with a fake
    job runner: no engine child is spawned, no Fyers, no network."""

    def _store(self):
        store = rs.SqliteStore(Path(self.tmp.name) / 'sched.sqlite')
        rs.migrate(store)
        return store

    def _sup(self, store, namespace='paper_v2', mode='live',
             lease_held=True):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.namespace = namespace
        sup.mode = mode
        sup.owner_id = 'render:h:1:1'
        sup.config = _config()
        sup.lease_held = lease_held
        sup.stopping = False
        sup.store_error = None
        sup.started_at = 0
        sup.last_tick_at = None
        sup.last_lease_renew_at = None
        sup.last_flag = 'render'
        sup.breakers = {}
        sup._job_thread = None
        sup._boot_actions_done = True  # skip probe/run-once in tests
        sup._health_cache = rh.new_health_cache()
        sup.worker = None
        self.calls = []
        self.fail_jobs = set()

        def _runner(job):
            def run(name):
                self.calls.append(name)
                if name in self.fail_jobs:
                    raise RuntimeError('fake job failure')
                return {'exit_code': 0, 'stdout_tail': '',
                        'stderr_tail': '', 'peak_rss_mb': 10}
            return run

        sup._job_runner = _runner
        return sup

    def _join(self, sup, timeout=10):
        th = sup._job_thread
        if th is not None:
            th.join(timeout=timeout)
            self.assertFalse(th.is_alive())


class SchedulerTests(_SupervisorMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def test_each_job_fires_once_at_its_time(self):
        sup = self._sup(self.store)
        for at, name in ((_at(FRI, 8, 15), 'preflight'),
                         (_at(FRI, 8, 45), 'scan'),
                         (_at(FRI, 16, 10), 'eod'),
                         (_at(FRI, 17, 30), 'sync_history')):
            sup._manage_jobs(now=at)
            self._join(sup)
            self.assertIn(name, self.calls, 'at %s' % at)
        # Each fired exactly once.
        for name in ('preflight', 'scan', 'eod', 'sync_history'):
            self.assertEqual(self.calls.count(name), 1, name)

    def test_no_job_on_holiday_or_weekend(self):
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(SUN, 10, 0))
        self._join(sup)
        sup._manage_jobs(now=_at(HOL, 10, 0))
        self._join(sup)
        self.assertEqual(self.calls, [])

    def test_restart_at_1000_runs_missed_scan_once(self):
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertEqual(self.calls, ['scan'])
        # A second tick at the same time does not run the scan again
        # (record_outages, a housekeeping job due at 10:00, may run).
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertEqual(self.calls.count('scan'), 1)
        row = self.store.execute(
            'SELECT status FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'scan', '2026-11-20'))
        self.assertEqual(len(row), 1)
        self.assertEqual(row[0]['status'], 'ok')

    def _seed_scan_attempts(self, starts, status='error'):
        """Seed one paper_job_runs row for scan/2026-11-20 whose
        result_json 'starts' are the given aware datetimes (a failed
        attempt the supervisor can retry)."""
        unix = [int(s.timestamp()) for s in starts]
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace, job, session_day,'
            ' attempt, status, owner_id, claimed_unix,'
            ' lease_until_unix, started_at, result_json)'
            ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('paper_v2', 'scan', '2026-11-20', len(unix), status,
             'render:h:1:1', unix[-1], unix[-1] + 90,
             datetime.fromtimestamp(unix[-1], tz=timezone.utc).strftime(
                 '%Y-%m-%dT%H:%M:%S'),
             json.dumps({'starts': unix})))

    def _events_table(self):
        self.store.execute_many([(s, ()) for s in al.SCHEMA.split(';')
                                 if s.strip()])

    def _set_budget_used(self, sup, used):
        cache = rh.new_health_cache()
        fields = dict(cache['fields'])
        fields['fyers_budget_day_used'] = used
        cache['fields'] = fields
        cache['ok'] = True
        sup._health_cache = cache

    def test_restart_catch_up_scan_skipped_when_lease_held_by_other(self):
        # I23 on Render: a restart at 10:00 with the lease held by
        # the other runner does not run the catch-up scan — the lease
        # guard covers the catch-up path too.
        sup = self._sup(self.store, lease_held=False)
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertEqual(self.calls, [])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'scan', '2026-11-20'))[0]
        self.assertEqual((row['status'], row['error_code']),
                         ('skipped', 'lease_held_by_other'))

    def test_spacing_holds_when_breaker_reopens(self):
        # I23 on Render: three scan starts at 09:00/09:15/09:30 open
        # the breaker; at 09:31 it has reopened (the oldest start
        # aged out of the rolling 30-minute window) — but the next
        # attempt must still wait out the 15-minute spacing, so there
        # is never a burst of 3 attempts back to back. At 09:45 the
        # retry is due again.
        self._seed_scan_attempts([_at(FRI, 9, 0), _at(FRI, 9, 15),
                                  _at(FRI, 9, 30)])
        day = '2026-11-20'
        self.assertTrue(rj.breaker_open(
            self.store, 'paper_v2', 'scan', day,
            now_unix=int(_at(FRI, 9, 30).timestamp())))
        self.assertFalse(rj.breaker_open(
            self.store, 'paper_v2', 'scan', day,
            now_unix=int(_at(FRI, 9, 31).timestamp())))
        cfg = _config()
        sched = rsch.load_schedule(mode='live')
        self.assertEqual(
            rfs.catch_up_due_jobs(
                sched, _at(FRI, 9, 31), set(), cfg,
                last_attempt={'scan': _at(FRI, 9, 30)}), [])
        due = rfs.catch_up_due_jobs(
            sched, _at(FRI, 9, 45), set(), cfg,
            last_attempt={'scan': _at(FRI, 9, 30)})
        self.assertEqual([j['name'] for j in due], ['scan'])

    def test_supervisor_spaces_scan_retries(self):
        # I23 on Render: a scan attempt 1 minute ago holds the
        # retry this tick; 16 minutes after the attempt it runs.
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 10, 0)])
        sup._manage_jobs(now=_at(FRI, 10, 1))
        self._join(sup)
        self.assertNotIn('scan', self.calls)
        sup._manage_jobs(now=_at(FRI, 10, 16))
        self._join(sup)
        self.assertIn('scan', self.calls)
        self.assertEqual(self.calls.count('scan'), 1)

    def test_scan_retry_budget_values(self):
        # I23 on Render: the reserve is 856 (config), the remaining
        # budget is the day limit less the used count, and trial mode
        # uses the trial day cap and counter.
        sup = self._sup(self.store)
        self.assertEqual(sup._scan_retry_budget(), (None, 856))
        self._set_budget_used(sup, 3200)
        self.assertEqual(sup._scan_retry_budget(), (800, 856))
        sup.mode = 'trial'
        cache = rh.new_health_cache()
        fields = dict(cache['fields'])
        fields['trial_budget_day_used'] = 200
        cache['fields'] = fields
        sup._health_cache = cache
        self.assertEqual(sup._scan_retry_budget(), (800, 856))

    def test_scan_retry_alert_only_when_budget_below_reserve(self):
        # I23 rework (Grok review): a failed 08:50 scan attempt,
        # 800 calls left (< reserve 856) at 10:00 — the retry still
        # RUNS (it costs 0 Fyers calls), and the low budget only
        # writes one ERROR scan_retry_budget_warning audit event for
        # the day; a second tick does not emit a second event. The old
        # behaviour abandoned the retry here. (M2: the warning has
        # its own event type so it cannot suppress a later
        # scan_abandoned deadline event for the same day.)
        self._events_table()
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 8, 50)])
        self._set_budget_used(sup, 3200)
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertIn('scan', self.calls)
        rows = self.store.execute(
            'SELECT event_type, severity, data_json FROM paper_events'
            " WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_type'],
                         'scan_retry_budget_warning')
        self.assertEqual(rows[0]['severity'], 'ERROR')
        data = json.loads(rows[0]['data_json'])
        self.assertEqual(
            data['reason'], 'fyers_budget_below_scan_retry_reserve')
        self.assertEqual(data['remaining_budget_requests'], 800)
        self.assertEqual(data['scan_retry_reserve_requests'], 856)
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertEqual(self.calls.count('scan'), 1)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)

    def test_scan_abandoned_written_once_when_deadline_passes(self):
        # I23 rework: at 15:45 — after the 15:30 retry deadline —
        # with no ok scan today, one ERROR scan_abandoned event
        # (reason scan_deadline_reached) is written; a second tick
        # does not write a second one. No job runs at 15:45.
        self._events_table()
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(FRI, 15, 45))
        self._join(sup)
        # No scan runs at 15:45 (a housekeeping job may — record_outages
        # is due around then — but the scan must not).
        self.assertNotIn('scan', self.calls)
        rows = self.store.execute(
            'SELECT event_type, severity, data_json FROM paper_events'
            " WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_type'], 'scan_abandoned')
        self.assertEqual(rows[0]['severity'], 'ERROR')
        data = json.loads(rows[0]['data_json'])
        self.assertEqual(data['reason'], 'scan_deadline_reached')
        sup._manage_jobs(now=_at(FRI, 15, 45))
        self._join(sup)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)

    def test_scan_abandoned_not_written_before_deadline(self):
        # Before 15:30 the deadline has not passed — no event, even
        # with no scan today.
        self._events_table()
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(FRI, 15, 0))
        self._join(sup)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 0)

    def test_scan_abandoned_not_written_when_scan_ran_ok(self):
        # An ok scan already today means the deadline passing is
        # not an abandonment — no event.
        self._events_table()
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 8, 50)], status='ok')
        sup._manage_jobs(now=_at(FRI, 15, 45))
        self._join(sup)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 0)

    def test_scan_abandoned_not_written_on_holiday(self):
        # A holiday has no scan to abandon — no event at 15:45.
        self._events_table()
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(HOL, 15, 45))
        self._join(sup)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 0)

    def test_scan_abandoned_not_written_without_lease(self):
        # A standby supervisor (no lease) never writes for the day.
        self._events_table()
        sup = self._sup(self.store, lease_held=False)
        sup._manage_jobs(now=_at(FRI, 15, 45))
        self._join(sup)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 0)

    def test_supervisor_init_rejects_deadline_at_cutoff(self):
        # Startup check, end to end: a real Supervisor refuses to
        # start when scan_retry_until is at or after the
        # completed-bar cutoff.
        cfg = _config()
        cfg['scan_retry_until'] = '16:20'
        with mock.patch.object(ra, 'repo_config',
                               return_value=cfg):
            with self.assertRaisesRegex(
                    ValueError, 'must be before completed_bar_cutoff'):
                ra.Supervisor(self.store, 'paper_v2', 'live',
                              'render:h:1:1')

    def test_scan_retry_runs_when_budget_above_reserve(self):
        self._events_table()
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 8, 50)])
        self._set_budget_used(sup, 3000)  # 1000 left >= reserve 856
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertIn('scan', self.calls)
        rows = self.store.execute(
            "SELECT 1 AS x FROM paper_events WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 0)

    def test_first_scan_of_day_not_gated_by_budget(self):
        # The first scan of the day is never gated: it makes no
        # Fyers calls itself, so even 100 calls left is enough.
        self._events_table()
        sup = self._sup(self.store)
        self._set_budget_used(sup, 3900)
        sup._manage_jobs(now=_at(FRI, 8, 45))
        self._join(sup)
        self.assertIn('scan', self.calls)

    def test_scan_retry_runs_when_budget_unknown(self):
        # Unknown budget fails open: the retry runs rather than
        # being abandoned on missing health data.
        self._events_table()
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 8, 50)])
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertIn('scan', self.calls)

    def test_budget_warning_then_deadline_still_writes_scan_abandoned(self):
        # M2 (Grok review): a low-budget retry at 10:00 writes the
        # alert-only scan_retry_budget_warning — NOT scan_abandoned —
        # and the retry still runs. When the deadline then passes at
        # 15:45 with still no ok scan, the scan_abandoned /
        # scan_deadline_reached event is still written: the warning
        # must never suppress the deadline alert (the old code wrote
        # both as scan_abandoned, and the once-per-day uniqueness on
        # (event_type, session_day) hid the later one). The 10:00
        # retry is made to fail so the day still has no ok scan.
        self._events_table()
        sup = self._sup(self.store)
        self._seed_scan_attempts([_at(FRI, 8, 50)])
        self._set_budget_used(sup, 3200)  # 800 left < reserve 856
        self.fail_jobs = {'scan'}
        sup._manage_jobs(now=_at(FRI, 10, 0))
        self._join(sup)
        self.assertIn('scan', self.calls)
        rows = self.store.execute(
            'SELECT event_type, severity, data_json FROM paper_events'
            " WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_type'],
                         'scan_retry_budget_warning')
        data = json.loads(rows[0]['data_json'])
        self.assertEqual(
            data['reason'], 'fyers_budget_below_scan_retry_reserve')
        sup._manage_jobs(now=_at(FRI, 15, 45))
        self._join(sup)
        self.assertEqual(self.calls.count('scan'), 1)
        rows = self.store.execute(
            'SELECT event_type, severity, data_json FROM paper_events'
            " WHERE namespace='paper_v2' ORDER BY event_type")
        self.assertEqual(len(rows), 2)
        by_type = {r['event_type']: r for r in rows}
        self.assertIn('scan_retry_budget_warning', by_type)
        self.assertIn('scan_abandoned', by_type)
        self.assertEqual(by_type['scan_abandoned']['severity'], 'ERROR')
        data = json.loads(by_type['scan_abandoned']['data_json'])
        self.assertEqual(data['reason'], 'scan_deadline_reached')

    def test_catch_up_scan_retry_when_token_unavailable_does_not_spend_fyers_budget(self):
        # M1 (Grok review): a missed morning scan is retried by
        # catch-up even when the Fyers token is unavailable — the
        # retry reads stored bars only, so it needs no token and
        # spends no Fyers budget. This supervisor has no token
        # manager at all; seed a failed 08:50 attempt, set the day
        # budget used to 3200, tick at 10:16: the scan runs and the
        # used count does not increase.
        self._events_table()
        sup = self._sup(self.store)
        self.assertIsNone(getattr(sup, '_fyers_auth', None))
        self._seed_scan_attempts([_at(FRI, 8, 50)])
        self._set_budget_used(sup, 3200)
        sup._manage_jobs(now=_at(FRI, 10, 16))
        self._join(sup)
        self.assertIn('scan', self.calls)
        self.assertEqual(sup._scan_retry_budget(), (800, 856))

    def test_scan_not_caught_up_at_exactly_1530(self):
        # S1: at 15:30:00 IST the scan-retry deadline has been
        # reached — catch_up_due_jobs offers no scan
        # (now.time() >= deadline). And the deadline event is
        # allowed at 15:30 (>=), not only at 15:45: a tick at 15:30
        # with no ok scan writes scan_abandoned.
        sched = rsch.load_schedule(mode='live')
        due = rfs.catch_up_due_jobs(
            sched, _at(FRI, 15, 30), set(), _config())
        self.assertEqual([j['name'] for j in due], [])
        self._events_table()
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(FRI, 15, 30))
        self._join(sup)
        self.assertNotIn('scan', self.calls)
        rows = self.store.execute(
            'SELECT event_type, severity, data_json FROM paper_events'
            " WHERE namespace='paper_v2'")
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['event_type'], 'scan_abandoned')
        data = json.loads(rows[0]['data_json'])
        self.assertEqual(data['reason'], 'scan_deadline_reached')

    def test_new_supervisor_reads_scan_spacing_from_store(self):
        # S2: scan spacing survives a supervisor restart because it
        # comes from paper_job_runs, not in-memory state. Seed a
        # failed 10:00 scan attempt; a new Supervisor ticks at 10:10
        # (no scan — 10 minutes < 15-minute spacing) and a second
        # NEW Supervisor ticks at 10:16 (scan runs once).
        self._seed_scan_attempts([_at(FRI, 10, 0)])
        sup1 = self._sup(self.store)
        sup1._manage_jobs(now=_at(FRI, 10, 10))
        self._join(sup1)
        self.assertNotIn('scan', self.calls)
        sup2 = self._sup(self.store)
        sup2._manage_jobs(now=_at(FRI, 10, 16))
        self._join(sup2)
        self.assertIn('scan', self.calls)
        self.assertEqual(self.calls.count('scan'), 1)

    def test_restart_at_1746_runs_sync_before_adaptive(self):
        # Grok review of PR #25: adaptive_eod (17:45) depends on
        # sync_history (17:30) being ok today. Restart at 17:46, both
        # due: the sync runs first, and adaptive only on the next tick
        # once the sync has finished ok. The day's scan and EOD are
        # seeded done so the startup catch-up does not grab the tick.
        sup = self._sup(self.store)
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        sup._manage_jobs(now=_at(FRI, 17, 46))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history'])
        # 2026-12-22: adaptive_archive (17:35) is an evening
        # catch-up job and sits between sync and adaptive_eod in
        # schedule order, so it runs next, then adaptive_eod.
        sup._manage_jobs(now=_at(FRI, 17, 46))
        self._join(sup)
        self.assertEqual(self.calls,
                         ['sync_history', 'adaptive_archive'])
        sup._manage_jobs(now=_at(FRI, 17, 46))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history',
                                      'adaptive_archive',
                                      'adaptive_eod'])

    def test_adaptive_eod_waits_when_sync_never_finished_ok(self):
        # Same restart, but the sync's 30-minute window has passed
        # (18:05) without an ok run: adaptive is due, but it must not
        # run on stale data. Since the sync-partial brief (P3-03) the
        # missed 17:30 sync itself is caught up before 19:00, so the
        # sync runs first — and adaptive still does not run.
        # Reverting the dependency filter fails this test (adaptive
        # would be first in the due list and would run).
        sup = self._sup(self.store)
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        sup._manage_jobs(now=_at(FRI, 18, 5))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history'])
        self.assertNotIn('adaptive_eod', self.calls)

    def test_adaptive_eod_runs_after_late_ok_sync_catch_up(self):
        # P3-03 end to end: the missed sync is caught up at 18:05
        # and finishes ok, so the next tick offers adaptive_eod
        # (catch-up, sync completed, before 19:00) instead of
        # leaving it for tomorrow.
        sup = self._sup(self.store)
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        sup._manage_jobs(now=_at(FRI, 18, 5))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history'])
        # Archive catch-up (2026-12-22) runs before adaptive_eod.
        sup._manage_jobs(now=_at(FRI, 18, 5))
        self._join(sup)
        self.assertEqual(self.calls,
                         ['sync_history', 'adaptive_archive'])
        sup._manage_jobs(now=_at(FRI, 18, 5))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history',
                                      'adaptive_archive',
                                      'adaptive_eod'])

    def test_breaker_blocked_eod_does_not_block_sync_history(self):
        # Grok review of the shadow fix: the breaker filter must be
        # applied to the catch-up list BEFORE deciding to fall back
        # to the normal schedule. If eod failed 3 times (breaker
        # open) and is the only catch-up job at 17:30, the tick
        # must still run sync_history (due now) instead of running
        # nothing for the rest of the evening.
        import render_jobs as rj
        from datetime import datetime as _dt
        from zoneinfo import ZoneInfo as _ZI
        sup = self._sup(self.store)
        # _refresh_breakers reads breakers for the real today, so
        # seed eod's breaker for today (not the simulated FRI date
        # used for the schedule). The filter itself only checks the
        # job name, so this tests the reorder correctly.
        today = _dt.now(_ZI('Asia/Kolkata')).date().isoformat()
        # Seed eod's breaker: 3 failed starts in the window.
        for _ in range(3):
            rj.run_job(self.store, 'paper_v2', 'eod', today,
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 1,
                                         'stdout_tail': '',
                                         'stderr_tail': '',
                                         'peak_rss_mb': 10})
        self.assertIn('eod', rj.open_breakers(
            self.store, 'paper_v2', today,
            max_starts=3, window_min=30))
        sup._manage_jobs(now=_at(FRI, 17, 30))
        self._join(sup)
        self.assertIn('sync_history', self.calls)
        self.assertNotIn('eod', self.calls)

    def test_no_job_runs_twice_same_day(self):
        sup = self._sup(self.store)
        sup._manage_jobs(now=_at(FRI, 8, 50))
        self._join(sup)
        self.assertIn('scan', self.calls)
        sup._manage_jobs(now=_at(FRI, 8, 55))
        self._join(sup)
        self.assertEqual(self.calls.count('scan'), 1)

    def test_held_lease_blocks_writes(self):
        sup = self._sup(self.store, lease_held=False)
        sup._manage_jobs(now=_at(FRI, 8, 50))
        self._join(sup)
        self.assertEqual(self.calls, [])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'scan', '2026-11-20'))
        self.assertEqual(len(row), 1)
        self.assertEqual((row[0]['status'], row[0]['error_code']),
                         ('skipped', 'lease_held_by_other'))

    def test_blocked_simulation_records_blocked_in_both_tables(self):
        # Grok review of PR #25: a BLOCKED adaptive simulation reports
        # 'blocked', not 'ok'. End to end through the real _job_runner:
        # the engine child prints a BLOCKED report, and the supervisor
        # records 'blocked' (with the reason) in both job tables, so
        # /health.schedule shows it and the day is not counted as done.
        sup = self._sup(self.store)
        report = json.dumps({'phase': 'eod', 'session_day': '2026-11-20',
                             'status': 'OK',
                             'simulation_status': 'BLOCKED_STALE_INPUT'})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 0,
                              'stdout_tail': report + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'adaptive_eod',
                               'command': 'adaptive-eod', 'time': '17:45'},
                              now=_at(FRI, 17, 50))
        finally:
            ra.run_job_streaming = orig
        paper = self.store.execute(
            "SELECT status FROM paper_job_runs WHERE namespace='paper_v2'"
            " AND job='adaptive_eod' AND session_day='2026-11-20'")
        self.assertEqual([r['status'] for r in paper], ['blocked'])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'adaptive_eod', '2026-11-20'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('blocked', 'BLOCKED_STALE_INPUT')])
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'adaptive_eod', '2026-11-20'))

    def test_failed_child_records_failed_in_both_tables(self):
        # The masked failure: the engine child exits 1 (e.g. the
        # adaptive runner file is missing), and the supervisor must
        # record 'failed'/'error', not 'ok', in both job tables, so
        # /health.schedule shows it and the day is not counted done.
        sup = self._sup(self.store)
        report = json.dumps({'phase': 'eod', 'session_day': '2026-11-20',
                             'status': 'FAILED',
                             'error': 'adaptive_runner_not_found'})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 1,
                              'stdout_tail': report + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'adaptive_eod',
                               'command': 'adaptive-eod', 'time': '17:45'},
                              now=_at(FRI, 17, 50))
        finally:
            ra.run_job_streaming = orig
        paper = self.store.execute(
            "SELECT status, exit_code FROM paper_job_runs"
            " WHERE namespace='paper_v2'"
            " AND job='adaptive_eod' AND session_day='2026-11-20'")
        self.assertEqual([(r['status'], r['exit_code']) for r in paper],
                         [('failed', 1)])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'adaptive_eod', '2026-11-20'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('error', 'child_exit_1')])
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'adaptive_eod', '2026-11-20'))

    def test_lock_busy_child_records_retry_in_both_tables(self):
        # The engine exits 75 (EX_TEMPFAIL) when its lock is held
        # by another engine command (e.g. the intraday worker,
        # which takes it every 30 s): a transient "retry later",
        # not a failure. The supervisor must record 'retry', not
        # 'failed' or 'ok', in both job tables, so /health.schedule
        # shows it and the day is not counted done.
        sup = self._sup(self.store)
        report = json.dumps({'status': 'another_engine_command_running'})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 75,
                              'stdout_tail': report + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'scan',
                               'command': 'scan', 'time': '08:45'},
                              now=_at(FRI, 8, 50))
        finally:
            ra.run_job_streaming = orig
        paper = self.store.execute(
            "SELECT status, exit_code FROM paper_job_runs"
            " WHERE namespace='paper_v2'"
            " AND job='scan' AND session_day='2026-11-20'")
        self.assertEqual([(r['status'], r['exit_code']) for r in paper],
                         [('retry', 75)])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'scan', '2026-11-20'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('retry', 'child_exit_75')])
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'scan', '2026-11-20'))

    def test_sync_history_partial_records_partial_in_both_tables(self):
        # P5-01 (sync-partial brief Task 2): a sync_history child
        # that exits 0 with a 'partial' report is recorded
        # 'partial' (not 'ok') in both job tables, with the stop
        # reason as the error code, so /health.schedule shows it
        # and the day is not counted as done.
        sup = self._sup(self.store)
        report = json.dumps({
            'status': 'partial', 'target_completed_bar': '2026-11-20',
            'sync': {'candidate_candles': 0, 'missing_before': 3,
                     'deferred': 3,
                     'stopped': 'market_data_budget_exhausted_reserve'},
            'benchmark_sync_error': None, 'universe_symbols': 3})
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 0,
                              'stdout_tail': report + '\n',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'sync_history',
                               'command': 'sync-history', 'time': '17:30'},
                              now=_at(FRI, 17, 31))
        finally:
            ra.run_job_streaming = orig
        paper = self.store.execute(
            "SELECT status, exit_code, result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'"
            " AND session_day='2026-11-20'")
        self.assertEqual([(r['status'], r['exit_code']) for r in paper],
                         [('partial', 0)])
        self.assertIn('market_data_budget_exhausted_reserve',
                      paper[0]['result_json'])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'sync_history', '2026-11-20'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('partial',
                           'market_data_budget_exhausted_reserve')])
        self.assertFalse(rfs.job_completed_today(
            self.store, 'paper_v2', 'sync_history', '2026-11-20'))
        self.assertNotIn('sync_history', rfs.completed_jobs_today(
            self.store, 'paper_v2', '2026-11-20'))
        state = rfs.schedule_state(
            self.store, 'paper_v2', '2026-11-20',
            rsch.load_schedule(mode='live'), _config(), now=_at(FRI, 17, 31))
        sync_state = state['jobs']['sync_history']
        self.assertEqual(sync_state['last_status'], 'partial')
        self.assertEqual(sync_state['last_error_code'],
                         'market_data_budget_exhausted_reserve')

    def test_sync_history_partial_from_truncated_stdout_via_paper_runs(self):
        # P5-01, stdout truncation: the 692-symbol report is longer
        # than the 2000-char tail, so the last JSON line is
        # unparseable — but the engine already wrote the 'partial'
        # row to paper_runs, and the job tables still become
        # 'partial' from that row.
        sup = self._sup(self.store)
        self.store.execute(
            'CREATE TABLE IF NOT EXISTS paper_runs(id INTEGER PRIMARY'
            ' KEY AUTOINCREMENT, namespace TEXT NOT NULL, kind TEXT'
            ' NOT NULL, at TEXT NOT NULL, status TEXT NOT NULL,'
            ' details_json TEXT NOT NULL)')
        self.store.execute(
            'INSERT INTO paper_runs(namespace, kind, at, status,'
            ' details_json) VALUES(?, ?, ?, ?, ?)',
            ('paper_v2', 'sync-history', '2026-11-20T12:01:00',
             'partial', json.dumps({
                 'status': 'partial',
                 'sync': {'candidate_candles': 0, 'missing_before': 3,
                          'deferred': 3,
                          'stopped':
                          'market_data_budget_exhausted_reserve'},
                 'benchmark_sync_error': None})))
        orig = ra.run_job_streaming
        ra.run_job_streaming = lambda cmd, env, timeout=1800, \
            rss_cap_mb=None: {'exit_code': 0,
                              'stdout_tail': '...{"status":"part',
                              'stderr_tail': '', 'peak_rss_mb': 10}
        try:
            sup._job_runner = lambda job: ra.Supervisor._job_runner(sup,
                                                                     job)
            sup._run_job_sync({'name': 'sync_history',
                               'command': 'sync-history', 'time': '17:30'},
                              now=_at(FRI, 17, 31))
        finally:
            ra.run_job_streaming = orig
        paper = self.store.execute(
            "SELECT status FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'"
            " AND session_day='2026-11-20'")
        self.assertEqual([r['status'] for r in paper], ['partial'])
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'sync_history', '2026-11-20'))
        self.assertEqual([(r['status'], r['error_code']) for r in row],
                         [('partial',
                           'market_data_budget_exhausted_reserve')])

    def test_adaptive_eod_waits_when_sync_partial(self):
        # P5-01 acceptance: a 'partial' sync row does not satisfy
        # the adaptive_eod dependency — at 17:46 adaptive is not
        # due, and the one bounded sync retry is offered instead.
        sup = self._sup(self.store)
        for name in ('scan', 'eod'):
            rj.run_job(self.store, 'paper_v2', name, '2026-11-20',
                       owner_id='render:h:1:1',
                       runner=lambda n: {'exit_code': 0})
        rj.run_job(self.store, 'paper_v2', 'sync_history', '2026-11-20',
                   owner_id='render:h:1:1',
                   runner=lambda n: {'exit_code': 0,
                                     'report_status': 'partial',
                                     'report': {
                                         'status': 'partial',
                                         'sync': {'deferred': 3,
                                                  'stopped':
                                                  'market_data_budget_exhausted_reserve',
                                                  'candidate_candles': 0,
                                                  'missing_before': 3}}})
        # Rewind the attempt start to the fixture's 17:31, so the
        # 15-minute spacing is satisfied at 17:46 (run_job records
        # the real wall-clock start, not the simulated tick).
        row = self.store.execute(
            "SELECT result_json FROM paper_job_runs"
            " WHERE namespace='paper_v2' AND job='sync_history'")
        data = json.loads(row[0]['result_json'])
        data['starts'] = [int(_at(FRI, 17, 31).timestamp())]
        self.store.execute(
            "UPDATE paper_job_runs SET result_json=?"
            " WHERE namespace='paper_v2' AND job='sync_history'",
            (json.dumps(data),))
        sup._manage_jobs(now=_at(FRI, 17, 46))
        self._join(sup)
        self.assertEqual(self.calls, ['sync_history'])
        self.assertNotIn('adaptive_eod', self.calls)

    def test_job_exception_recorded_and_scheduler_alive(self):
        sup = self._sup(self.store)
        self.fail_jobs = {'scan'}
        # The failing job is recorded, not raised.
        sup._run_job_sync({'name': 'scan', 'command': 'scan',
                           'time': '08:45'}, now=_at(FRI, 8, 50))
        row = self.store.execute(
            'SELECT status, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            ('paper_v2', 'scan', '2026-11-20'))
        self.assertEqual((row[0]['status'], row[0]['error_code']),
                         ('error', 'RuntimeError'))
        # The scheduler still works: the next job runs.
        self.fail_jobs = set()
        sup._manage_jobs(now=_at(FRI, 16, 10))
        self._join(sup)
        self.assertIn('eod', self.calls)

    def test_worker_still_starts_after_job_exception(self):
        sup = self._sup(self.store)
        self.fail_jobs = {'scan'}
        sup._run_job_sync({'name': 'scan', 'command': 'scan',
                           'time': '08:45'}, now=_at(FRI, 8, 50))
        old = os.environ.get('PAPER_FAKE_WORKER')
        os.environ['PAPER_FAKE_WORKER'] = '1'
        try:
            sup._manage_worker()
            self.assertIsNotNone(sup.worker)
            self.assertEqual(sup.worker.poll(), 'running')
        finally:
            if old is None:
                os.environ.pop('PAPER_FAKE_WORKER', None)
            else:
                os.environ['PAPER_FAKE_WORKER'] = old
            if sup.worker is not None:
                sup.worker.stop()


class PaperV1GuardTests(unittest.TestCase):
    def test_check_namespace_refuses_paper_v1(self):
        with mock.patch.object(ra.rm, 'resolve_namespace',
                               return_value='paper_v1'):
            ok, ns = ra.check_namespace()
        self.assertFalse(ok)
        self.assertIsNone(ns)

    def test_check_namespace_accepts_paper_v2(self):
        with mock.patch.object(ra.rm, 'resolve_namespace',
                               return_value='paper_v2'):
            ok, ns = ra.check_namespace()
        self.assertTrue(ok)
        self.assertEqual(ns, 'paper_v2')


class SurveillanceTests(unittest.TestCase):
    """The pre-flight surveillance fetch feeds a fail-closed BUY gate:
    when the reference feed has not loaded for the session, buys stay
    blocked. The engine already enforces this; the scheduler's job is
    to run the pre-flight that loads it."""

    class _FakeDb:
        def __init__(self):
            self.meta = {}

        def query(self, sql, args=()):
            if 'paper_meta' in sql:
                key = (args[0], args[1])
                return [{'value': self.meta[key]}] if key in self.meta \
                    else []
            return []

        def batch(self, stmts):
            for sql, args in stmts:
                if 'paper_meta' in sql:
                    self.meta[(args[0], args[1])] = args[2]

    def setUp(self):
        import engine as e
        self.e = e
        self.old_ns = e.NS
        e.NS = 'paper_v2'
        e._SURV_CACHE.clear()

    def tearDown(self):
        self.e.NS = self.old_ns
        self.e._SURV_CACHE.clear()

    def test_missing_reference_feed_blocks_buys(self):
        db = self._FakeDb()
        ready = self.e.surveillance_ready(db, '2026-11-20')
        self.assertFalse(ready['ready'])
        self.assertEqual(ready['reason'],
                         'reference_feed_not_loaded_for_session')

    def test_loaded_reference_feed_allows_buys(self):
        db = self._FakeDb()
        self.e.record_reference_status(db, '2026-11-20', {
            'sources': {'asm': {'status': 'ok'},
                        'gsm': {'status': 'ok'},
                        'series': {'status': 'ok'}}})
        ready = self.e.surveillance_ready(db, '2026-11-20')
        self.assertTrue(ready['ready'])

    def test_one_bad_source_blocks_buys(self):
        db = self._FakeDb()
        self.e.record_reference_status(db, '2026-11-20', {
            'sources': {'asm': {'status': 'ok'},
                        'gsm': {'status': 'failed'},
                        'series': {'status': 'ok'}}})
        ready = self.e.surveillance_ready(db, '2026-11-20')
        self.assertFalse(ready['ready'])
        self.assertEqual(ready['unavailable'], ['gsm'])


class ScheduleHealthTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(Path(self.tmp.name) / 'health.sqlite')
        rs.migrate(self.store)

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _schedule_field(self, now):
        sched = rsch.load_schedule(mode='live')
        out = rh.refresh_store_fields(
            self.store, 'paper_v2', 'live', now=now,
            schedule=sched, config=_config())
        return out['fields']['schedule']

    def test_schedule_field_shape(self):
        now = _at(FRI, 10, 0)
        sched = self._schedule_field(now)
        self.assertEqual(sched['namespace'], 'paper_v2')
        self.assertIsNone(sched['lease_holder'])
        scan = sched['jobs']['scan']
        self.assertEqual(set(scan), {'enabled', 'last_status',
                                    'last_run_at', 'next_run_at',
                                    'last_error_code'})
        self.assertTrue(scan['enabled'])
        self.assertIsNone(scan['last_status'])
        self.assertIsNone(scan['last_run_at'])
        self.assertIsNone(scan['last_error_code'])
        # Not run yet: the next slot is today 08:45... in the past,
        # so it is the next trading day's slot.
        self.assertEqual(scan['next_run_at'],
                         '2026-11-23T08:45:00+05:30')

    def test_schedule_field_after_scan(self):
        rfs.record_job_start(self.store, 'paper_v2', 'scan', '2026-11-20')
        rfs.record_job_finish(self.store, 'paper_v2', 'scan', '2026-11-20',
                              'ok')
        sched = self._schedule_field(_at(FRI, 10, 0))
        scan = sched['jobs']['scan']
        self.assertEqual(scan['last_status'], 'ok')
        self.assertIsNotNone(scan['last_run_at'])
        self.assertIsNone(scan['last_error_code'])
        self.assertEqual(scan['next_run_at'],
                         '2026-11-23T08:45:00+05:30')

    def test_schedule_field_after_error(self):
        rfs.record_job_start(self.store, 'paper_v2', 'eod', '2026-11-20')
        rfs.record_job_finish(self.store, 'paper_v2', 'eod', '2026-11-20',
                              'error', 'RuntimeError')
        sched = self._schedule_field(_at(FRI, 17, 0))
        eod = sched['jobs']['eod']
        self.assertEqual(eod['last_status'], 'error')
        self.assertEqual(eod['last_error_code'], 'RuntimeError')

    def test_schedule_field_shows_blocked_simulation(self):
        # Grok review of PR #25: a BLOCKED adaptive simulation reports
        # 'blocked', not 'ok', in /health.schedule, with the reason.
        # The paper_job_runs row (the run_job record) is the fallback
        # source; the render_job_runs row is preferred when present.
        rj.run_job(self.store, 'paper_v2', 'adaptive_eod', '2026-11-20',
                   owner_id='render:h:1:1',
                   runner=lambda n: {'exit_code': 0,
                                     'simulation_status':
                                         'BLOCKED_STALE_INPUT'})
        sched = self._schedule_field(_at(FRI, 18, 0))
        job = sched['jobs']['adaptive_eod']
        self.assertEqual(job['last_status'], 'blocked')
        self.assertEqual(job['last_error_code'], 'BLOCKED_STALE_INPUT')
        rfs.record_job_finish(self.store, 'paper_v2', 'adaptive_eod',
                              '2026-11-20', 'blocked',
                              'BLOCKED_STALE_INPUT')
        sched = self._schedule_field(_at(FRI, 18, 0))
        job = sched['jobs']['adaptive_eod']
        self.assertEqual(job['last_status'], 'blocked')
        self.assertEqual(job['last_error_code'], 'BLOCKED_STALE_INPUT')

    def test_schedule_field_shows_failed_child(self):
        # A failed adaptive_eod child (exit 1) shows as 'failed' in
        # /health.schedule from the paper_job_runs fallback, and
        # 'error' once the scheduler's render_job_runs row is
        # written — never 'ok'.
        rj.run_job(self.store, 'paper_v2', 'adaptive_eod', '2026-11-20',
                   owner_id='render:h:1:1',
                   runner=lambda n: {'exit_code': 1,
                                     'stdout_tail': json.dumps(
                                         {'phase': 'eod', 'status': 'FAILED',
                                          'error':
                                              'adaptive_runner_not_found'}),
                                     'stderr_tail': ''})
        sched = self._schedule_field(_at(FRI, 18, 0))
        job = sched['jobs']['adaptive_eod']
        self.assertEqual(job['last_status'], 'failed')
        self.assertEqual(job['last_error_code'], 'exit_1')
        rfs.record_job_finish(self.store, 'paper_v2', 'adaptive_eod',
                              '2026-11-20', 'error', 'child_exit_1')
        sched = self._schedule_field(_at(FRI, 18, 0))
        job = sched['jobs']['adaptive_eod']
        self.assertEqual(job['last_status'], 'error')
        self.assertEqual(job['last_error_code'], 'child_exit_1')

    def test_build_snapshot_carries_schedule(self):
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1', 'epoch': 1},
            worker={'state': 'running', 'pid': 1, 'rss_mb': 100},
            jobs={}, uptime_seconds=60, memory_mb=150,
            schedule={'jobs': {'scan': {'last_status': 'ok',
                                        'last_run_at': None,
                                        'next_run_at': None,
                                        'last_error_code': None}},
                      'lease_holder': 'render:h:1:1',
                      'namespace': 'paper_v2'})
        self.assertEqual(snap['schedule']['lease_holder'], 'render:h:1:1')
        self.assertEqual(snap['schedule']['jobs']['scan']['last_status'],
                         'ok')

    def test_snapshot_reads_no_store(self):
        # /health is cheap: building a snapshot must not touch the
        # store, so a ping adds no Turso reads.
        sched = rsch.load_schedule(mode='live')
        rh.refresh_store_fields(self.store, 'paper_v2', 'live',
                                now=_at(FRI, 10, 0),
                                schedule=sched, config=_config())
        before = self.store.read_count()
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1', 'epoch': 1},
            worker={'state': 'running', 'pid': 1, 'rss_mb': 100},
            jobs={}, uptime_seconds=60, memory_mb=150)
        code, _ = rh.health_response(snap)
        self.assertEqual(code, 200)
        self.assertEqual(self.store.read_count(), before)


class FrozenConstantTests(unittest.TestCase):
    def test_tick_and_refresh_constants(self):
        self.assertEqual(ra.SUPERVISOR_TICK_SECONDS, 60)
        old = os.environ.pop('RENDER_HEALTH_REFRESH_S', None)
        try:
            self.assertEqual(rh.health_refresh_seconds(_MARKET_HOURS_NOW), 300)
        finally:
            if old is not None:
                os.environ['RENDER_HEALTH_REFRESH_S'] = old


if __name__ == '__main__':
    unittest.main()
