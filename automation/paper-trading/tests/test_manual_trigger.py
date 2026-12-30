"""Tests for the manual trigger for missed routines (Grok-approved spec).

POST /admin/run-job runs one missed routine by hand, recovery only.
Tests use a fake clock (injected `now`), a fake job runner (no engine
child is spawned) and a local SqliteStore — no Fyers, no Turso, no
network. The secret is a test-only env value, never a real one.
"""
import http.client
import json
import os
import socket
import sys
import tempfile
import threading
import unittest
import urllib.request
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import manual_trigger as mt
import render_app as ra
import render_full_schedule as rfs
import render_health as rh
import render_jobs as rj
import render_schedule as rsch
import render_state as rs

IST = ZoneInfo('Asia/Kolkata')

# Friday 2026-11-20 is a trading day; Thursday 2026-11-19 is the
# previous trading day; Sunday 2026-11-22 is a weekend; Tuesday
# 2026-11-24 is a holiday (config.json).
FRI = datetime(2026, 11, 20, tzinfo=IST)
THU = datetime(2026, 11, 19, tzinfo=IST)
SUN = datetime(2026, 11, 22, tzinfo=IST)
HOL = datetime(2026, 11, 24, tzinfo=IST)

TEST_SECRET = 'test-trigger-secret-123'


def _at(day, hour, minute=0):
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=IST)


def _config():
    return json.loads((HERE.parent / 'config.json').read_text())


class _ManualMixin:
    """A bare Supervisor (the established test pattern) with a fake
    job runner: no engine child is spawned, no Fyers, no network.
    The runner returns an ok JSON report for sync_history so the
    supervisor's report check does not mark it partial."""

    def _store(self, audit=True, name='manual.sqlite'):
        store = rs.SqliteStore(Path(self.tmp.name) / name)
        rs.migrate(store)
        if audit:
            mt.ensure_audit_table(store)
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
        sup.last_snapshot = None
        sup._boot_actions_done = True
        sup._health_cache = rh.new_health_cache()
        sup.worker = None
        self.calls = []
        self.fail_jobs = set()
        self.block = None

        def _runner(job):
            def run(name):
                self.calls.append(name)
                if self.block is not None:
                    self.block.wait(timeout=10)
                if name in self.fail_jobs:
                    raise RuntimeError('fake job failure')
                tail = '{"status": "ok"}' \
                    if name == 'sync_history' else ''
                return {'exit_code': 0, 'stdout_tail': tail,
                        'stderr_tail': '', 'peak_rss_mb': 10}
            return run

        sup._job_runner = _runner
        return sup

    def _join(self, thread, timeout=10):
        if thread is not None:
            thread.join(timeout=timeout)
            self.assertFalse(thread.is_alive())

    def _seed_ok(self, job, day):
        """An ok paper_job_runs row for a job/day, via run_job."""
        rj.run_job(self.store, 'paper_v2', job, day,
                   owner_id='render:h:1:1',
                   runner=lambda name: {'exit_code': 0})

    def _seed_running(self, job, day, started_at):
        """A 'running' paper_job_runs row with a given start time."""
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace, job, session_day,'
            ' attempt, status, owner_id, claimed_unix,'
            ' lease_until_unix, started_at, result_json)'
            ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
            ('paper_v2', job, day, 1, 'running', 'render:h:1:1',
             int(started_at.timestamp()), int(started_at.timestamp()),
             started_at.astimezone(timezone.utc).strftime(
                 '%Y-%m-%dT%H:%M:%S'),
             json.dumps({'starts': [int(started_at.timestamp())]})))

    def _audit_rows(self, routine=None):
        sql = 'SELECT * FROM paper_manual_trigger_audit'
        args = ()
        if routine is not None:
            sql += ' WHERE routine=?'
            args = (routine,)
        return self.store.execute(sql, args)

    def tearDown(self):
        # A leaked lock poisons later tests in this process: join
        # anything still running, then free it.
        try:
            th = getattr(self, '_last_thread', None)
            if th is not None and th.is_alive():
                th.join(timeout=10)
        except Exception:
            pass
        if mt.JOB_LOCK.locked():
            try:
                mt.JOB_LOCK.release()
            except Exception:
                pass
        try:
            self.store.close()
        except Exception:
            pass
        try:
            self.tmp.cleanup()
        except Exception:
            pass


class DecideTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def test_scan_window_opens_at_slot(self):
        # The brief's scan overlap: slot+catch-up is 09:15 but the
        # hard window closes 09:10, so a scan is triggerable once
        # its slot has passed — but only after the scheduler's own
        # 15-minute scan-retry spacing, so a trigger at 08:45 cannot
        # pre-empt the scheduled scan that starts at 08:45. The
        # window therefore opens at 09:00, not at the slot.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 9, 0))
        self.assertTrue(d['ok'], d)
        self.assertEqual(d['reason'], 'missed')

    def test_scan_at_slot_is_not_missed(self):
        # 08:45 is the scan slot itself: the scheduler starts the
        # scan on its next 60-second tick, so the scan is not missed
        # yet and a manual trigger must be refused.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 8, 45))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'not_missed')

    def test_scan_inside_grace_is_not_missed(self):
        # Inside the 15-minute grace after the slot the scheduler
        # may still be about to start the scan (restart, lease
        # handover), so the scan is still not missed.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        for minute in (50, 59):
            d = mt.decide(sup, 'scan', now=_at(FRI, 8, minute))
            self.assertFalse(d['ok'], minute)
            self.assertEqual(d['reason'], 'not_missed')

    def test_scan_after_grace_is_missed(self):
        # At 09:05 the grace has passed with no ok or running row:
        # the scan is genuinely missed and still inside the 09:10
        # hard window, so it is triggerable.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 9, 5))
        self.assertTrue(d['ok'], d)
        self.assertEqual(d['reason'], 'missed')

    def test_scan_too_early_is_not_missed(self):
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 8, 20))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'not_missed')

    def test_scan_after_0910_is_wrong_window(self):
        # 09:12 is past the 09:10 close but before the 09:15 market
        # block, so the reason is the routine window, not market hours.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 9, 12))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'wrong_window')

    def test_preflight_needs_slot_plus_catchup(self):
        sup = self._sup(self.store)
        d = mt.decide(sup, 'preflight', now=_at(FRI, 8, 20))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'not_missed')
        d = mt.decide(sup, 'preflight', now=_at(FRI, 9, 0))
        self.assertTrue(d['ok'], d)

    def test_eod_window_opens_at_slot_plus_catchup(self):
        sup = self._sup(self.store)
        d = mt.decide(sup, 'eod', now=_at(FRI, 16, 30))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'wrong_window')
        d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertTrue(d['ok'], d)

    def test_market_hours_block(self):
        sup = self._sup(self.store)
        d = mt.decide(sup, 'eod', now=_at(FRI, 12, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'market_hours')

    def test_token_refresh_block(self):
        sup = self._sup(self.store)
        d = mt.decide(sup, 'scan', now=_at(FRI, 8, 30))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'token_refresh_window')

    def test_non_trading_day(self):
        sup = self._sup(self.store)
        d = mt.decide(sup, 'eod', now=_at(SUN, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'non_trading_day')
        d = mt.decide(sup, 'eod', now=_at(HOL, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'non_trading_day')

    def test_never_allowed_routines(self):
        sup = self._sup(self.store)
        for routine in ('retention', 'record_outages', 'bogus',
                        'exit_selftest'):
            d = mt.decide(sup, routine, now=_at(FRI, 17, 0))
            self.assertFalse(d['ok'], routine)
            self.assertEqual(d['reason'], 'routine_not_allowed',
                             routine)

    def test_no_lease(self):
        sup = self._sup(self.store, lease_held=False)
        d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'no_lease')

    def test_turso_blocked(self):
        sup = self._sup(self.store)
        orig = self.store.execute

        def _fail_probe(sql, args=()):
            if sql.strip().upper().startswith('SELECT 1'):
                raise RuntimeError('probe failed')
            return orig(sql, args)

        with mock.patch.object(self.store, 'execute', _fail_probe):
            d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'turso_blocked')

    def test_scan_missing_dependency(self):
        # No sync_history ok for the previous trading day (Thu 19th).
        sup = self._sup(self.store)
        d = mt.decide(sup, 'scan', now=_at(FRI, 9, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'missing_dependency')
        self.assertIn('sync_history_not_ok_for_2026-11-19',
                      d['detail']['missing_dependency'])

    def test_adaptive_and_revalue_need_eod(self):
        sup = self._sup(self.store)
        for routine, at in (('adaptive_eod', _at(FRI, 18, 30)),
                            ('revalue', _at(FRI, 18, 45))):
            d = mt.decide(sup, routine, now=at)
            self.assertFalse(d['ok'], routine)
            self.assertEqual(d['reason'], 'missing_dependency',
                             routine)
            self.assertEqual(d['detail']['missing_dependency'],
                             'eod_not_ok_today')
        self._seed_ok('eod', '2026-11-20')
        for routine, at in (('adaptive_eod', _at(FRI, 18, 30)),
                            ('revalue', _at(FRI, 18, 45))):
            d = mt.decide(sup, routine, now=at)
            self.assertTrue(d['ok'], (routine, d))

    def test_already_ran(self):
        sup = self._sup(self.store)
        self._seed_ok('eod', '2026-11-20')
        d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'already_ran')

    def test_live_running_row_blocks(self):
        sup = self._sup(self.store)
        self._seed_running('eod', '2026-11-20',
                           _at(FRI, 16, 55))
        d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertFalse(d['ok'])
        self.assertEqual(d['reason'], 'already_running')

    def test_stale_running_row_does_not_block(self):
        # A 'running' row started 2 hours ago, nothing running in
        # this process: stale, so the routine still counts as missed.
        sup = self._sup(self.store)
        self._seed_running('eod', '2026-11-20',
                           _at(FRI, 15, 0))
        d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
        self.assertTrue(d['ok'], d)

    def test_audit_table_missing_is_unavailable(self):
        store = self._store(audit=False, name='manual-noaudit.sqlite')
        try:
            sup = self._sup(store)
            d = mt.decide(sup, 'eod', now=_at(FRI, 17, 0))
            self.assertFalse(d['ok'])
            self.assertEqual(d['reason'], 'audit_unavailable')
        finally:
            store.close()


class TriggerTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def _run(self, sup, routine, at, **kw):
        res = mt.trigger(sup, routine, reason='test recovery',
                         caller='tester', now=at, **kw)
        self._last_thread = res.get('thread')
        self._join(res.get('thread'))
        return res

    def test_success_each_allowed_routine(self):
        # (routine, trigger time, dependency to seed)
        cases = [
            ('preflight', _at(FRI, 9, 0), None),
            ('scan', _at(FRI, 9, 0), ('sync_history', '2026-11-19')),
            ('eod', _at(FRI, 17, 0), None),
            ('support', _at(FRI, 17, 30), None),
            ('sync_history', _at(FRI, 18, 30), None),
            ('adaptive_eod', _at(FRI, 18, 30),
             ('eod', '2026-11-20')),
            ('revalue', _at(FRI, 18, 45), ('eod', '2026-11-20')),
            ('audit_export', _at(FRI, 19, 0), None),
        ]
        for routine, at, seed in cases:
            with self.subTest(routine=routine):
                self.tmp = tempfile.TemporaryDirectory()
                self.store = self._store()
                sup = self._sup(self.store)
                if seed is not None:
                    self._seed_ok(seed[0], seed[1])
                res = self._run(sup, routine, at)
                self.assertEqual(res['http_status'], 202, res)
                self.assertEqual(res['payload']['status'], 'accepted')
                self.assertTrue(
                    res['payload']['run_id'].startswith(
                        'manual-%s-' % routine))
                self.assertEqual(self.calls, [routine])
                rows = self.store.execute(
                    'SELECT status FROM render_job_runs'
                    ' WHERE namespace=? AND job=? AND trade_date=?',
                    ('paper_v2', routine, '2026-11-20'))
                self.assertEqual(len(rows), 1)
                self.assertEqual(rows[0]['status'], 'ok')
                audit = self._audit_rows(routine)
                self.assertEqual(len(audit), 1)
                self.assertEqual(audit[0]['result'], 'ok')
                self.assertEqual(
                    audit[0]['run_id'], res['payload']['run_id'])
                self.assertEqual(audit[0]['reason'], 'test recovery')
                self.assertEqual(audit[0]['caller'], 'tester')
                # Close this iteration's store/temp dir before the
                # next one reassigns self.tmp (avoids an
                # implicit-cleanup warning); tearDown tolerates the
                # already-closed last pair.
                self.store.close()
                self.tmp.cleanup()
                self.assertFalse(mt.JOB_LOCK.locked())
                self.store.close()
                self.tmp.cleanup()

    def test_refusals(self):
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        cases = [
            ('scan', _at(FRI, 8, 20), 409, 'not_missed'),
            ('scan', _at(FRI, 9, 12), 409, 'wrong_window'),
            ('scan', _at(FRI, 9, 20), 409, 'market_hours'),
            ('scan', _at(FRI, 8, 30), 409, 'token_refresh_window'),
            ('eod', _at(FRI, 12, 0), 409, 'market_hours'),
            ('eod', _at(FRI, 16, 30), 409, 'wrong_window'),
            ('eod', _at(SUN, 17, 0), 409, 'non_trading_day'),
            ('retention', _at(FRI, 19, 0), 409, 'routine_not_allowed'),
            ('bogus', _at(FRI, 17, 0), 409, 'routine_not_allowed'),
        ]
        for routine, at, status, reason in cases:
            with self.subTest(routine=routine, at=at):
                res = self._run(sup, routine, at)
                self.assertEqual(res['http_status'], status, res)
                self.assertEqual(res['payload']['reason'], reason, res)
                self.assertEqual(self.calls, [])

    def test_scan_dry_run_at_slot_would_not_run(self):
        # A dry run at 08:45 must report the scan as not missed:
        # the scheduler has not had its chance to start it yet.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        res = mt.trigger(sup, 'scan', reason='test', caller='tester',
                         dry_run=True, now=_at(FRI, 8, 45))
        self.assertEqual(res['http_status'], 200, res)
        self.assertFalse(res['payload']['would_run'])
        self.assertEqual(res['payload']['reason'], 'not_missed')
        self.assertEqual(self.calls, [])

    def test_scan_dry_run_after_grace_would_run(self):
        # A dry run at 09:05 reports the scan as missed: the grace
        # has passed, no ok or running row, still inside 09:10.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        res = mt.trigger(sup, 'scan', reason='test', caller='tester',
                         dry_run=True, now=_at(FRI, 9, 5))
        self.assertEqual(res['http_status'], 200, res)
        self.assertTrue(res['payload']['would_run'])
        self.assertEqual(res['payload']['reason'], 'missed')
        self.assertEqual(self.calls, [])

    def test_second_trigger_of_day_refused(self):
        # A failed first run still consumes the day's trigger.
        sup = self._sup(self.store)
        self.fail_jobs = {'eod'}
        res = self._run(sup, 'eod', _at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(self.calls, ['eod'])
        audit = self._audit_rows('eod')
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]['result'], 'error')
        res = self._run(sup, 'eod', _at(FRI, 17, 5))
        self.assertEqual(res['http_status'], 409, res)
        self.assertEqual(res['payload']['reason'],
                         'already_triggered_today')
        self.assertEqual(self.calls, ['eod'])

    def test_second_trigger_after_success_is_already_ran(self):
        sup = self._sup(self.store)
        res = self._run(sup, 'eod', _at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 202, res)
        res = self._run(sup, 'eod', _at(FRI, 17, 5))
        self.assertEqual(res['http_status'], 409, res)
        self.assertEqual(res['payload']['reason'], 'already_ran')

    def test_dry_run_runs_nothing(self):
        sup = self._sup(self.store)
        res = self._run(sup, 'eod', _at(FRI, 17, 0), dry_run=True)
        self.assertEqual(res['http_status'], 200, res)
        self.assertTrue(res['payload']['would_run'])
        self.assertEqual(res['payload']['reason'], 'missed')
        self.assertEqual(self.calls, [])
        # No claim row, no accepted audit row: the day's trigger is
        # still free, so a real trigger afterwards still works.
        rows = self.store.execute(
            'SELECT 1 AS x FROM render_job_runs'
            " WHERE namespace='paper_v2' AND job='eod'")
        self.assertEqual(len(rows), 0)
        audit = self._audit_rows('eod')
        self.assertEqual(len(audit), 1)
        self.assertEqual(audit[0]['result'], 'dry_run')
        res = self._run(sup, 'eod', _at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 202, res)

    def test_dry_run_reports_refusal(self):
        sup = self._sup(self.store)
        res = self._run(sup, 'eod', _at(FRI, 12, 0), dry_run=True)
        self.assertEqual(res['http_status'], 200, res)
        self.assertFalse(res['payload']['would_run'])
        self.assertEqual(res['payload']['reason'], 'market_hours')
        self.assertEqual(self.calls, [])

    def test_missing_audit_table_is_503(self):
        # When the audit table is missing AND auto-creation fails
        # (e.g. read-only store / DB error), trigger fails closed
        # with 503 audit_unavailable and runs nothing.
        store = self._store(audit=False, name='manual-noaudit.sqlite')
        try:
            sup = self._sup(store)
            with mock.patch.object(
                    mt, 'ensure_audit_table',
                    side_effect=RuntimeError('readonly')):
                res = self._run(sup, 'eod', _at(FRI, 17, 0))
            self.assertEqual(res['http_status'], 503, res)
            self.assertEqual(res['payload']['reason'],
                             'audit_unavailable')
            self.assertEqual(self.calls, [])
        finally:
            store.close()

    def test_calls_same_function_as_scheduler(self):
        # The manual run goes through Supervisor._run_job_sync — the
        # same function the scheduler calls — with the schedule's own
        # job dict.
        sup = self._sup(self.store)
        seen = []
        orig = sup._run_job_sync

        def _spy(job, now=None):
            seen.append(job)
            return orig(job, now)

        sup._run_job_sync = _spy
        res = self._run(sup, 'eod', _at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(len(seen), 1)
        self.assertEqual(seen[0]['name'], 'eod')
        self.assertEqual(seen[0]['command'], 'eod')
        self.assertEqual(self.calls, ['eod'])


class ClaimTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def _claim(self, job='eod', day='2026-11-20'):
        return mt.claim_slot(self.store, 'paper_v2', job, day,
                             _at(FRI, 17, 0))

    def test_claim_wins_when_no_row(self):
        claimed, prior = self._claim()
        self.assertTrue(claimed)
        self.assertIsNone(prior)

    def test_claim_wins_after_error(self):
        rfs.record_job_start(self.store, 'paper_v2', 'eod',
                             '2026-11-20')
        rfs.record_job_finish(self.store, 'paper_v2', 'eod',
                              '2026-11-20', 'error', 'child_exit_1')
        claimed, prior = self._claim()
        self.assertTrue(claimed)
        self.assertEqual(prior, 'error')

    def test_claim_loses_when_ok(self):
        rfs.record_job_start(self.store, 'paper_v2', 'eod',
                             '2026-11-20')
        rfs.record_job_finish(self.store, 'paper_v2', 'eod',
                              '2026-11-20', 'ok')
        claimed, prior = self._claim()
        self.assertFalse(claimed)
        self.assertEqual(prior, 'ok')

    def test_claim_loses_when_live_running(self):
        rfs.record_job_start(self.store, 'paper_v2', 'eod',
                             '2026-11-20')
        claimed, prior = self._claim()
        self.assertFalse(claimed)
        self.assertEqual(prior, 'running')

    def test_claim_wins_after_stale_running(self):
        # A 'running' row started 2 hours ago is stale: the claim
        # resets it to 'error' first, then wins.
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            ' status, started_at, finished_at, error_code)'
            ' VALUES(?, ?, ?, ?, ?, NULL, NULL)',
            ('paper_v2', 'eod', '2026-11-20', 'running',
             '2026-11-20T09:30:00'))
        claimed, prior = self._claim()
        self.assertTrue(claimed)
        self.assertEqual(prior, 'running')
        row = self.store.execute(
            'SELECT status FROM render_job_runs'
            " WHERE namespace='paper_v2' AND job='eod'"
            " AND trade_date='2026-11-20'")[0]
        self.assertEqual(row['status'], 'running')

    def test_rollback_restores_prior(self):
        rfs.record_job_start(self.store, 'paper_v2', 'eod',
                             '2026-11-20')
        rfs.record_job_finish(self.store, 'paper_v2', 'eod',
                              '2026-11-20', 'error', 'child_exit_1')
        claimed, prior = self._claim()
        self.assertTrue(claimed)
        mt.rollback_claim(self.store, 'paper_v2', 'eod', '2026-11-20',
                          prior)
        row = self.store.execute(
            'SELECT status FROM render_job_runs'
            " WHERE namespace='paper_v2' AND job='eod'"
            " AND trade_date='2026-11-20'")[0]
        self.assertEqual(row['status'], 'error')

    def test_rollback_deletes_when_no_prior_row(self):
        claimed, prior = self._claim()
        self.assertTrue(claimed)
        self.assertIsNone(prior)
        mt.rollback_claim(self.store, 'paper_v2', 'eod', '2026-11-20',
                          prior)
        rows = self.store.execute(
            'SELECT 1 AS x FROM render_job_runs'
            " WHERE namespace='paper_v2' AND job='eod'"
            " AND trade_date='2026-11-20'")
        self.assertEqual(len(rows), 0)


class RaceTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def test_scheduler_first_then_manual_refused(self):
        # The scheduler starts eod (blocking runner); a manual
        # trigger for the same slot is refused; only one run happens.
        sup = self._sup(self.store)
        self.block = threading.Event()
        sup._manage_jobs(now=_at(FRI, 17, 0))
        self.assertIsNotNone(sup._job_thread)
        res = mt.trigger(sup, 'eod', reason='race', caller='tester',
                         now=_at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 409, res)
        self.assertEqual(res['payload']['reason'], 'already_running')
        self.assertIsNone(res['thread'])
        self.block.set()
        self._join(sup._job_thread)
        self.assertEqual(self.calls, ['eod'])
        rows = self.store.execute(
            'SELECT attempt, status FROM paper_job_runs'
            " WHERE namespace='paper_v2' AND job='eod'"
            " AND session_day='2026-11-20'")
        self.assertEqual(len(rows), 1)
        self.assertEqual((rows[0]['attempt'], rows[0]['status']),
                         (1, 'ok'))

    def test_manual_first_then_scheduler_defers(self):
        # A manual trigger starts eod (blocking runner); the
        # scheduler tick does not start a second run.
        sup = self._sup(self.store)
        self.block = threading.Event()
        res = mt.trigger(sup, 'eod', reason='race', caller='tester',
                         now=_at(FRI, 17, 0))
        self.assertEqual(res['http_status'], 202, res)
        self._last_thread = res['thread']
        sup._manage_jobs(now=_at(FRI, 17, 0))
        # The scheduler did not start its own run: the manual thread
        # is still the only job thread.
        self.assertIs(sup._job_thread, res['thread'])
        self.block.set()
        self._join(res['thread'])
        self.assertEqual(self.calls, ['eod'])

    def test_scheduler_respects_lock(self):
        # The lock alone (no job thread) still stops the scheduler
        # from starting a job.
        sup = self._sup(self.store)
        mt.JOB_LOCK.acquire()
        try:
            sup._manage_jobs(now=_at(FRI, 17, 0))
        finally:
            mt.JOB_LOCK.release()
        self.assertEqual(self.calls, [])
        self.assertIsNone(sup._job_thread)

    def test_two_manual_triggers_at_once_only_one_runs(self):
        sup = self._sup(self.store)
        self.block = threading.Event()
        results = []

        def _go():
            results.append(mt.trigger(
                sup, 'eod', reason='race', caller='tester',
                now=_at(FRI, 17, 0)))

        t1 = threading.Thread(target=_go)
        t2 = threading.Thread(target=_go)
        t1.start()
        t2.start()
        t1.join(timeout=10)
        t2.join(timeout=10)
        accepted = [r for r in results
                    if r['http_status'] == 202]
        refused = [r for r in results
                   if r['http_status'] == 409]
        self.assertEqual(len(accepted), 1)
        self.assertEqual(len(refused), 1)
        self.assertEqual(refused[0]['payload']['reason'],
                         'already_running')
        self.block.set()
        self._join(accepted[0]['thread'])
        self.assertEqual(self.calls, ['eod'])


class SecretTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def test_secret_unset_returns_404(self):
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ADMIN_TRIGGER_SECRET', None)
            code, payload = mt.handle_run_job(
                sup, {'routine': 'eod'}, 'anything')
        self.assertEqual(code, 404)
        self.assertEqual(payload['status'], 'not_found')

    def test_bad_secret_returns_403_and_writes_no_audit_row(self):
        # A wrong secret is refused with 403 and must NOT write an
        # audit row: an unauthenticated request from the internet
        # must not be able to fill the audit table. The refusal is
        # logged to the Render logs only, never the database.
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, payload = mt.handle_run_job(
                sup, {'routine': 'eod'}, 'wrong-secret')
        self.assertEqual(code, 403)
        self.assertEqual(payload['reason'], 'bad_secret')
        self.assertEqual(self._audit_rows(), [])

    def test_many_bad_secrets_write_no_audit_rows(self):
        # Fifty wrong-secret requests in a row — different routines,
        # callers, and one with no routine at all — write zero audit
        # rows and do not grow the table. Afterwards an authenticated
        # dry run still writes exactly its own row, proving real
        # decisions are still audited.
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            for i in range(50):
                body = {'routine': 'eod' if i % 2 else 'scan',
                        'reason': 'flood %d' % i,
                        'caller': 'attacker-%d' % i}
                if i == 49:
                    body = {}
                code, _ = mt.handle_run_job(sup, body, 'wrong-%d' % i)
                self.assertEqual(code, 403)
        self.assertEqual(self._audit_rows(), [])
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, payload = mt.handle_run_job(
                sup, {'routine': 'eod', 'dry_run': True},
                TEST_SECRET)
        self.assertEqual(code, 200)
        rows = self._audit_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['result'], 'dry_run')

    def test_good_secret_proceeds(self):
        # 'retention' is never allowed, at any time: with the right
        # secret the request passes auth (not 403/404) and reaches
        # the routine check (409), proving the secret check passed.
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, payload = mt.handle_run_job(
                sup, {'routine': 'retention', 'reason': 'test',
                      'caller': 'tester'}, TEST_SECRET)
        self.assertEqual(code, 409)
        self.assertEqual(payload['reason'], 'routine_not_allowed')

    def test_bad_body_returns_400(self):
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, _ = mt.handle_run_job(sup, {'nope': 1}, TEST_SECRET)
            self.assertEqual(code, 400)
            code, _ = mt.handle_run_job(sup, 'not-a-dict', TEST_SECRET)
            self.assertEqual(code, 400)


class AuditTableTests(_ManualMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def test_ensure_audit_table_is_idempotent(self):
        self.assertTrue(mt.ensure_audit_table(self.store))
        self.assertTrue(mt.ensure_audit_table(self.store))
        names = {r['name'] for r in self.store.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertIn('paper_manual_trigger_audit', names)

    def test_schema_sql_creates_audit_table(self):
        # The DDL in schema.sql (the production creation path via
        # `engine.py init`) creates the same table.
        tmp = tempfile.TemporaryDirectory()
        store = rs.SqliteStore(Path(tmp.name) / 'schema.sqlite')
        try:
            import sqlite3
            sql = (HERE.parent / 'schema.sql').read_text()
            conn = sqlite3.connect(':memory:')
            conn.executescript(sql)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn('paper_manual_trigger_audit', names)
        finally:
            store.close()
            tmp.cleanup()


class _FailingJobRowStore:
    """Delegates to a real store except job-record reads raise."""

    def __init__(self, inner):
        self.inner = inner

    def execute(self, sql, args=()):
        if 'FROM render_job_runs' in sql or \
                'FROM paper_job_runs' in sql:
            raise RuntimeError('job record unreadable (test)')
        return self.inner.execute(sql, args)

    def affected_rows(self, sql, args=()):
        return self.inner.affected_rows(sql, args)


class ShouldFixTests(_ManualMixin, unittest.TestCase):
    """Grok review 2.2 should-fixes + Senior's truncation item."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def test_job_row_raises_on_read_error(self):
        # _job_row must not swallow a read error into (None, None):
        # that made decide()'s job_record_unreadable refusal dead
        # code and could treat an unreadable record as "missed".
        failing = _FailingJobRowStore(self.store)
        with self.assertRaises(RuntimeError):
            mt._job_row(failing, 'paper_v2', 'scan', '2026-11-20')

    def test_decide_refuses_when_job_record_unreadable(self):
        sup = self._sup(_FailingJobRowStore(self.store))
        self._seed_ok('sync_history', '2026-11-19')
        d = mt.decide(sup, 'scan', now=_at(FRI, 9, 5))
        self.assertFalse(d['ok'], d)
        self.assertEqual(d['reason'], 'job_record_unreadable')

    def test_trigger_refuses_when_job_record_unreadable(self):
        sup = self._sup(_FailingJobRowStore(self.store))
        self._seed_ok('sync_history', '2026-11-19')
        result = mt.trigger(sup, 'scan', reason='recover',
                            caller='tester', now=_at(FRI, 9, 5))
        self.assertEqual(result['http_status'], 409)
        self.assertEqual(result['payload']['reason'],
                         'job_record_unreadable')
        self.assertEqual(self.calls, [])
        rows = self._audit_rows('scan')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['result'],
                         'refused:job_record_unreadable')

    def test_decide_refuses_disabled_job(self):
        # decide() must check job['enabled'] itself, not rely on
        # the schedule loader filtering disabled jobs out.
        sup = self._sup(self.store)
        self._seed_ok('sync_history', '2026-11-19')
        schedule = {'catch_up_minutes': 30, 'jobs': [
            {'name': 'scan', 'command': 'scan', 'time': '08:45',
             'enabled': False}]}
        with mock.patch.object(mt.rsch, 'load_schedule',
                               return_value=schedule):
            d = mt.decide(sup, 'scan', now=_at(FRI, 9, 5))
        self.assertFalse(d['ok'], d)
        self.assertEqual(d['reason'], 'job_disabled')

    def test_audit_reason_and_caller_are_truncated(self):
        # Authenticated audit rows bound attacker/operator text:
        # reason to 500 chars, caller to 100, prefix kept.
        sup = self._sup(self.store)
        result = mt.trigger(sup, 'eod', reason='r' * 2000,
                            caller='c' * 500, dry_run=True,
                            now=_at(FRI, 17, 0))
        self.assertEqual(result['http_status'], 200)
        rows = self._audit_rows('eod')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['reason'], 'r' * 500)
        self.assertEqual(rows[0]['caller'], 'c' * 100)

    def test_audit_short_reason_and_caller_unchanged(self):
        sup = self._sup(self.store)
        mt.trigger(sup, 'eod', reason='missed eod', caller='vvs',
                   dry_run=True, now=_at(FRI, 17, 0))
        rows = self._audit_rows('eod')
        self.assertEqual(rows[0]['reason'], 'missed eod')
        self.assertEqual(rows[0]['caller'], 'vvs')


def _free_port():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


class HttpTests(_ManualMixin, unittest.TestCase):
    """The real HTTP handler: routing, auth, and the dry-run path."""

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()
        self.sup = self._sup(self.store)
        from http.server import ThreadingHTTPServer
        self.httpd = ThreadingHTTPServer(
            ('127.0.0.1', _free_port()), ra._Handler)
        self.httpd.supervisor = self.sup
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True)
        self.thread.start()
        self.port = self.httpd.server_address[1]

    def tearDown(self):
        try:
            self.httpd.shutdown()
            self.httpd.server_close()
        except Exception:
            pass
        _ManualMixin.tearDown(self)

    def _post(self, path, body=None, headers=None):
        url = 'http://127.0.0.1:%d%s' % (self.port, path)
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url, data=data, method='POST')
        for k, v in (headers or {}).items():
            req.add_header(k, v)
        if data is not None:
            req.add_header('Content-Type', 'application/json')
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, json.loads(raw) if raw else {}

    def _get(self, path):
        url = 'http://127.0.0.1:%d%s' % (self.port, path)
        try:
            with urllib.request.urlopen(url, timeout=10) as r:
                return r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raw = e.read().decode()
            return e.code, json.loads(raw) if raw else {}

    def test_health_still_200(self):
        code, payload = self._get('/health')
        self.assertEqual(code, 200)

    def test_unknown_post_is_405(self):
        code, _ = self._post('/nope', {})
        self.assertEqual(code, 405)

    def test_secret_unset_is_404(self):
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ADMIN_TRIGGER_SECRET', None)
            code, payload = self._post(
                '/admin/run-job', {'routine': 'eod'},
                {mt.SECRET_HEADER: 'anything'})
        self.assertEqual(code, 404)

    def test_bad_secret_is_403(self):
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, payload = self._post(
                '/admin/run-job', {'routine': 'eod'},
                {mt.SECRET_HEADER: 'wrong'})
        self.assertEqual(code, 403)
        self.assertEqual(payload['reason'], 'bad_secret')

    def test_many_bad_secrets_over_http_write_no_audit_rows(self):
        # Ten wrong-secret POSTs over real HTTP: every one is 403
        # and none writes an audit row.
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            for i in range(10):
                code, payload = self._post(
                    '/admin/run-job', {'routine': 'eod'},
                    {mt.SECRET_HEADER: 'wrong-%d' % i})
                self.assertEqual(code, 403)
                self.assertEqual(payload['reason'], 'bad_secret')
        self.assertEqual(self._audit_rows(), [])

    def test_dry_run_over_http(self):
        with mock.patch.dict(os.environ,
                             {'ADMIN_TRIGGER_SECRET': TEST_SECRET}):
            code, payload = self._post(
                '/admin/run-job',
                {'routine': 'eod', 'dry_run': True,
                 'reason': 'http test', 'caller': 'http-tester'},
                {mt.SECRET_HEADER: TEST_SECRET})
        self.assertEqual(code, 200)
        self.assertEqual(payload['status'], 'dry_run')
        self.assertIn('would_run', payload)
        self.assertEqual(self.calls, [])

    def test_get_run_job_is_404(self):
        code, _ = self._get('/admin/run-job')
        self.assertEqual(code, 404)


if __name__ == '__main__':
    unittest.main()
