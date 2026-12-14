"""Tests for the Good Support Agent, Phase 1 ops pass.

The 15-minute ops pass (support_agent.run_ops_pass) evaluates
snapshot-only detectors against the in-process /health snapshot:
render_health, job_slots, fyers_budget_alert, adaptive_blocked,
calendar_expiry, plus turso_read_blocked from a failing query's
exception text. It is capped at 300 rows / 5 statements
(read_budget.OpsPassBudget), writes only support tables, and records
one support_detector_runs row per run. No real HTTP in any test; no
real secrets (only obvious fakes).
"""
import json
import os
import sqlite3
import tempfile
import unittest
import unittest.mock
from datetime import datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import i22_alert
import read_budget
import render_state as rs
import support_agent as sa
import support_agent_render as sar
import support_severity as sev

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'
CONFIG = {
    'namespace': NS,
    'calendar_valid_from': '2026-11-01',
    'calendar_valid_through': '2026-12-31',
    'regular_session': ['09:15', '15:30'],
    'holidays': ['2026-11-24'],
    'special_sessions': {},
}
DAY = '2026-11-23'
MONDAY_0700 = datetime(2026, 11, 23, 7, 0, tzinfo=IST)
MONDAY_0744 = datetime(2026, 11, 23, 7, 44, tzinfo=IST)
MONDAY_0745 = datetime(2026, 11, 23, 7, 45, tzinfo=IST)
MONDAY_0800 = datetime(2026, 11, 23, 8, 0, tzinfo=IST)
MONDAY_1030 = datetime(2026, 11, 23, 10, 30, tzinfo=IST)
MONDAY_1645 = datetime(2026, 11, 23, 16, 45, tzinfo=IST)
MONDAY_1730 = datetime(2026, 11, 23, 17, 30, tzinfo=IST)
MONDAY_1800 = datetime(2026, 11, 23, 18, 0, tzinfo=IST)
SATURDAY_1030 = datetime(2026, 11, 28, 10, 30, tzinfo=IST)
HOLIDAY_1030 = datetime(2026, 11, 24, 10, 30, tzinfo=IST)


def _job(last_status='ok', last_run_at=None, next_run_at=None,
         last_error_code=None):
    return {'last_status': last_status, 'last_run_at': last_run_at,
            'next_run_at': next_run_at, 'last_error_code': last_error_code}


def _snapshot(**overrides):
    snap = {
        'ok': True,
        'rss_mb': 120.0,
        'memory_mb': 120.0,
        'uptime_s': 3600,
        'worker': {'state': 'running', 'last_heartbeat_age_s': 5,
                   'status': 'ok', 'consecutive_failures': 0},
        'jobs': {},
        'jobs_today': {},
        'last_job': None,
        'schedule': {'jobs': {
            'preflight': _job(
                last_run_at='2026-11-23T08:15:00+05:30',
                next_run_at='2026-11-24T08:15:00+05:30'),
            'scan': _job(
                last_run_at='2026-11-23T08:50:00+05:30',
                next_run_at='2026-11-24T08:45:00+05:30'),
            'eod': _job(
                last_run_at='2026-11-22T16:17:00+05:30',
                next_run_at='2026-11-23T16:10:00+05:30'),
            'support': _job(
                last_run_at='2026-11-22T16:45:00+05:30',
                next_run_at='2026-11-23T16:45:00+05:30'),
            'sync_history': _job(
                last_run_at='2026-11-22T17:30:00+05:30',
                next_run_at='2026-11-23T17:30:00+05:30'),
            'adaptive_eod': _job(
                last_run_at='2026-11-22T17:45:00+05:30',
                next_run_at='2026-11-23T17:45:00+05:30'),
            'revalue': _job(
                last_run_at='2026-11-22T18:00:00+05:30',
                next_run_at='2026-11-23T18:00:00+05:30'),
            'audit_export': _job(
                last_run_at='2026-11-22T18:20:00+05:30',
                next_run_at='2026-11-23T18:20:00+05:30'),
            'retention': _job(
                last_run_at='2026-11-22T18:40:00+05:30',
                next_run_at='2026-11-23T18:40:00+05:30'),
        }},
        'fyers_budget': {'day_used': 120, 'per_day_limit': 4000},
        'fyers_auth': {'valid': True, 'circuit_open': False,
                       'next_refresh_ist': '2026-11-24T08:00:00+05:30'},
        'store_ok': True,
        'store_rows_read': {'rows_read_today': 1000},
        'calendar_valid_through': '2026-12-31',
        'calendar_days_left': 38,
    }
    snap.update(overrides)
    return snap


def _unhealthy_snapshot():
    snap = _snapshot(rss_mb=500.0, memory_mb=500.0,
                     fyers_budget={'day_used': 4100,
                                   'per_day_limit': 4000})
    snap['schedule']['jobs']['adaptive_eod'] = _job(
        last_status='blocked',
        last_run_at='2026-11-23T17:45:00+05:30',
        next_run_at='2026-11-24T17:45:00+05:30',
        last_error_code='BLOCKED_PIT_SERIES_ARCHIVE_P1')
    return snap


class OpsWindowTests(unittest.TestCase):
    def test_weekday_in_window(self):
        self.assertTrue(sa.in_ops_pass_window(MONDAY_1030))
        self.assertTrue(sa.in_ops_pass_window(MONDAY_0745))
        self.assertTrue(sa.in_ops_pass_window(MONDAY_1645))

    def test_outside_window(self):
        self.assertFalse(sa.in_ops_pass_window(MONDAY_0700))
        self.assertFalse(sa.in_ops_pass_window(MONDAY_0744))
        self.assertFalse(sa.in_ops_pass_window(MONDAY_1800))

    def test_weekend_out(self):
        self.assertFalse(sa.in_ops_pass_window(SATURDAY_1030))

    def test_holiday_weekday_is_in_window(self):
        # The ops pass uses weekdays, NOT the calendar: it keeps
        # watching on a holiday, when the heavy v3 suite does not run.
        self.assertTrue(sa.in_ops_pass_window(HOLIDAY_1030))


class TursoReadBlockedTests(unittest.TestCase):
    def test_block_signals_flag_sev1(self):
        for text in (
                'TURSO_OPERATION_FAILED: read blocked by quota',
                'database is blocked: quota exceeded',
                'HTTP 429 too many requests',
                'rate limit exceeded on read',
                'TURSO_OPERATION_FAILED: read limit exceeded'):
            finding = sa.detect_turso_read_blocked(text, DAY)
            self.assertIsNotNone(finding, text)
            self.assertEqual(finding['detector'], 'turso_read_blocked')
            self.assertEqual(finding['severity'], 'SEV1')
            self.assertEqual(
                finding['correlation_id'], f'turso_read_blocked:{DAY}')

    def test_generic_failures_do_not_flag(self):
        for text in ('TURSO_OPERATION_FAILED: transient',
                     'connection reset by peer', '', None):
            self.assertIsNone(sa.detect_turso_read_blocked(text, DAY),
                              text)


class SnapshotDetectorTests(unittest.TestCase):
    def _run(self, snapshot, now=MONDAY_1030, config=None):
        out = []
        for detector in sa.OPS_PASS_DETECTORS:
            out.extend(detector(snapshot, config or CONFIG, DAY, now,
                                read_budget.OpsPassBudget()))
        return out

    def test_render_health_memory_over_cap_sev1(self):
        findings = self._run(_snapshot(rss_mb=500.0, memory_mb=500.0))
        memory = [f for f in findings
                  if f['detector'] == 'render_health'
                  and f['details'].get('reason') == 'memory_over_cap']
        self.assertEqual(len(memory), 1)
        self.assertEqual(memory[0]['severity'], 'SEV1')
        self.assertEqual(memory[0]['details']['rss_mb'], 500.0)

    def test_render_health_heartbeat_stale_sev2(self):
        snap = _snapshot(worker={'state': 'running',
                                 'last_heartbeat_age_s': 700,
                                 'status': 'ok',
                                 'consecutive_failures': 3})
        findings = self._run(snap)
        stale = [f for f in findings
                 if f['detector'] == 'render_health'
                 and f['details'].get('reason')
                 == 'worker_heartbeat_stale']
        self.assertEqual(len(stale), 1)
        self.assertEqual(stale[0]['severity'], 'SEV2')

    def test_render_health_healthy_is_quiet(self):
        self.assertEqual(self._run(_snapshot()), [])

    def test_render_health_counts_children_rss(self):
        # Supervisor alone is under the cap; supervisor + job children
        # is over it. The 450 MB Render limit covers both.
        findings = self._run(_snapshot(
            rss_mb=120.0, memory_mb=120.0, children_rss_mb=400.0))
        memory = [f for f in findings
                  if f['detector'] == 'render_health'
                  and f['details'].get('reason') == 'memory_over_cap']
        self.assertEqual(len(memory), 1)
        self.assertEqual(memory[0]['details']['memory_mb'], 120.0)
        self.assertEqual(memory[0]['details']['children_rss_mb'], 400.0)
        self.assertEqual(memory[0]['details']['rss_mb'], 520.0)
        # Both parts under the cap together stays quiet.
        quiet = self._run(_snapshot(
            rss_mb=120.0, memory_mb=120.0, children_rss_mb=300.0))
        self.assertEqual(
            [f for f in quiet if f['detector'] == 'render_health'], [])

    def test_job_slots_missed_eod_sev2(self):
        snap = _snapshot()
        snap['schedule']['jobs']['eod'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T16:10:00+05:30',
            next_run_at='2026-11-24T16:10:00+05:30',
            last_error_code='exit 1')
        findings = self._run(snap, now=MONDAY_1645)
        missed = [f for f in findings if f['detector'] == 'job_slots']
        self.assertEqual(len(missed), 1)
        self.assertEqual(missed[0]['severity'], 'SEV2')
        self.assertEqual(missed[0]['details']['job'], 'eod')

    def test_job_slots_scan_is_excluded(self):
        # The v3 scan_missed detector already covers the scan job.
        snap = _snapshot()
        snap['schedule']['jobs']['scan'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T08:45:00+05:30',
            next_run_at='2026-11-24T08:45:00+05:30')
        self.assertEqual(
            [f for f in self._run(snap) if f['detector'] == 'job_slots'],
            [])

    def test_job_slots_no_fixed_slot_skipped(self):
        snap = _snapshot()
        snap['schedule']['jobs']['record_outages'] = _job(
            last_status=None, next_run_at=None)
        self.assertEqual(
            [f for f in self._run(snap) if f['detector'] == 'job_slots'],
            [])

    def test_job_slots_running_job_not_missed(self):
        snap = _snapshot()
        snap['schedule']['jobs']['eod'] = _job(
            last_status='running',
            last_run_at='2026-11-23T16:10:00+05:30',
            next_run_at='2026-11-24T16:10:00+05:30')
        self.assertEqual(
            [f for f in self._run(snap, now=MONDAY_1645)
             if f['detector'] == 'job_slots'], [])

    def test_job_slots_holiday_is_quiet(self):
        # Fix round 1, gap 3: on an NSE holiday no job is expected
        # to run, so a slot that "passed" is not a miss. Both jobs
        # below look missed (failed, next run tomorrow, slot + grace
        # passed) and must NOT flag on the 2026-11-24 holiday.
        snap = _snapshot()
        snap['schedule']['jobs']['preflight'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T08:15:00+05:30',
            next_run_at='2026-11-25T08:15:00+05:30')
        snap['schedule']['jobs']['support'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T16:45:00+05:30',
            next_run_at='2026-11-25T09:00:00+05:30')
        self.assertEqual(
            [f for f in self._run(snap, now=HOLIDAY_1030)
             if f['detector'] == 'job_slots'], [])

    def test_job_slots_holiday_control_flags_on_trading_day(self):
        # The same missed-looking jobs DO flag on a trading day.
        snap = _snapshot()
        snap['schedule']['jobs']['preflight'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T08:15:00+05:30',
            next_run_at='2026-11-25T08:15:00+05:30')
        snap['schedule']['jobs']['support'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T16:45:00+05:30',
            next_run_at='2026-11-25T09:00:00+05:30')
        missed = [f for f in self._run(snap, now=MONDAY_1030)
                  if f['detector'] == 'job_slots']
        self.assertEqual(len(missed), 2)
        self.assertEqual({f['details']['job'] for f in missed},
                         {'preflight', 'support'})

    def test_job_slots_disabled_job_is_skipped(self):
        snap = _snapshot()
        snap['schedule']['jobs']['eod'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T16:10:00+05:30',
            next_run_at='2026-11-24T16:10:00+05:30',
            last_error_code='exit 1')
        snap['schedule']['jobs']['eod']['enabled'] = False
        findings = self._run(snap, now=MONDAY_1645)
        self.assertEqual(
            [f for f in findings if f['detector'] == 'job_slots'], [])
        # Control: the same job enabled is flagged.
        snap['schedule']['jobs']['eod']['enabled'] = True
        findings = self._run(snap, now=MONDAY_1645)
        self.assertEqual(
            len([f for f in findings
                 if f['detector'] == 'job_slots']), 1)

    def test_job_slots_special_session_still_flags(self):
        # A special session day IS a trading day, so missed jobs
        # still flag even when the date is also listed as a holiday.
        snap = _snapshot()
        snap['schedule']['jobs']['preflight'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T08:15:00+05:30',
            next_run_at='2026-11-25T08:15:00+05:30')
        snap['schedule']['jobs']['support'] = _job(
            last_status='failed',
            last_run_at='2026-11-22T16:45:00+05:30',
            next_run_at='2026-11-25T09:00:00+05:30')
        config = dict(CONFIG)
        config['special_sessions'] = {'2026-11-24': ['14:20', '15:15']}
        missed = [f for f in self._run(snap, now=HOLIDAY_1030,
                                        config=config)
                  if f['detector'] == 'job_slots']
        self.assertEqual(len(missed), 2)
        self.assertEqual({f['details']['job'] for f in missed},
                         {'preflight', 'support'})

    def test_fyers_budget_thresholds(self):
        for used, expected in ((120, None), (2500, 'SEV2'),
                               (3999, 'SEV2'), (4000, 'SEV1'),
                               (4500, 'SEV1')):
            findings = self._run(_snapshot(
                fyers_budget={'day_used': used, 'per_day_limit': 4000}))
            flagged = [f for f in findings
                       if f['detector'] == 'fyers_budget_alert']
            if expected is None:
                self.assertEqual(flagged, [], used)
            else:
                self.assertEqual(len(flagged), 1, used)
                self.assertEqual(flagged[0]['severity'], expected, used)

    def test_adaptive_blocked_from_schedule_entry(self):
        snap = _snapshot()
        snap['schedule']['jobs']['adaptive_eod'] = _job(
            last_status='blocked',
            last_run_at='2026-11-23T17:45:00+05:30',
            next_run_at='2026-11-24T17:45:00+05:30',
            last_error_code='BLOCKED_PIT_SERIES_ARCHIVE_P1')
        findings = self._run(snap)
        flagged = [f for f in findings
                   if f['detector'] == 'adaptive_blocked']
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]['severity'], 'SEV1')
        self.assertEqual(flagged[0]['details']['simulation_status'],
                         'BLOCKED_PIT_SERIES_ARCHIVE_P1')

    def test_adaptive_blocked_fallback_from_jobs_today(self):
        snap = _snapshot()
        snap['schedule']['jobs'].pop('adaptive_eod')
        snap['jobs_today'] = {'blocked': 1}
        flagged = [f for f in self._run(snap)
                   if f['detector'] == 'adaptive_blocked']
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]['severity'], 'SEV1')

    def test_adaptive_ok_is_quiet(self):
        self.assertEqual(
            [f for f in self._run(_snapshot())
             if f['detector'] == 'adaptive_blocked'], [])

    def test_calendar_expiry_thresholds(self):
        # I13: warn from 15 Dec 2026 (16 days before 31 Dec) for BOTH
        # the NSE calendar and the charge policy, independently.
        config = dict(CONFIG, charge_policy_valid_through='2026-12-31')
        cases = (
            (datetime(2026, 11, 23, 10, 30, tzinfo=IST), []),
            (datetime(2026, 12, 14, 10, 30, tzinfo=IST), []),
            (datetime(2026, 12, 15, 10, 30, tzinfo=IST),
             [('calendar_expiring', 'SEV2'),
              ('charge_policy_expiring', 'SEV2')]),
            (datetime(2026, 12, 20, 10, 30, tzinfo=IST),
             [('calendar_expiring', 'SEV2'),
              ('charge_policy_expiring', 'SEV2')]),
            (datetime(2026, 12, 31, 10, 30, tzinfo=IST),
             [('calendar_expiring', 'SEV2'),
              ('charge_policy_expiring', 'SEV2')]),
            (datetime(2027, 1, 2, 10, 30, tzinfo=IST),
             [('calendar_expired', 'SEV1'),
              ('charge_policy_expired', 'SEV1')]),
        )
        for now, expected in cases:
            findings = self._run(_snapshot(), now=now, config=config)
            flagged = [f for f in findings
                       if f['detector'] == 'calendar_expiry']
            self.assertEqual(
                [(f['details']['reason'], f['severity'])
                 for f in flagged], expected, now)
            # Each expiring item is its own finding so it resolves
            # independently once that date is updated.
            self.assertEqual(
                len({f['correlation_id'] for f in flagged}),
                len(flagged), now)

    def test_year_end_warning_ist_boundary(self):
        config = dict(CONFIG, charge_policy_valid_through='2026-12-31')
        from datetime import timezone
        # 14 Dec 23:30 IST: still silent.
        findings = self._run(
            _snapshot(), config=config,
            now=datetime(2026, 12, 14, 18, 0, tzinfo=timezone.utc))
        self.assertEqual(
            [f for f in findings if f['detector'] == 'calendar_expiry'],
            [])
        # 15 Dec 01:00 IST (14 Dec 19:30 UTC): warns.
        findings = self._run(
            _snapshot(), config=config,
            now=datetime(2026, 12, 14, 19, 30, tzinfo=timezone.utc))
        self.assertEqual(
            len([f for f in findings
                 if f['detector'] == 'calendar_expiry']), 2)

    def test_year_end_warning_silent_once_dates_updated(self):
        now = datetime(2026, 12, 15, 10, 30, tzinfo=IST)
        both_updated = dict(CONFIG, calendar_valid_through='2027-12-31',
                            charge_policy_valid_through='2027-12-31')
        self.assertEqual(
            [f for f in self._run(_snapshot(), now=now,
                                  config=both_updated)
             if f['detector'] == 'calendar_expiry'], [])
        # Only one still expiring: warn for that one only, by name.
        only_calendar = dict(CONFIG,
                             charge_policy_valid_through='2027-12-31')
        flagged = [f for f in self._run(_snapshot(), now=now,
                                        config=only_calendar)
                   if f['detector'] == 'calendar_expiry']
        self.assertEqual([f['details']['reason'] for f in flagged],
                         ['calendar_expiring'])
        self.assertEqual(flagged[0]['details']['expiring'], 'calendar')
        only_charge = dict(CONFIG, calendar_valid_through='2027-12-31',
                           charge_policy_valid_through='2026-12-31')
        flagged = [f for f in self._run(_snapshot(), now=now,
                                        config=only_charge)
                   if f['detector'] == 'calendar_expiry']
        self.assertEqual([f['details']['reason'] for f in flagged],
                         ['charge_policy_expiring'])
        self.assertEqual(flagged[0]['details']['expiring'],
                         'charge_policy')
        self.assertEqual(
            flagged[0]['details']['charge_policy_valid_through'],
            '2026-12-31')

    def test_calendar_detector_does_not_edit_config(self):
        config = dict(CONFIG)
        self._run(_snapshot(), now=datetime(2026, 12, 20, 10, 30,
                                            tzinfo=IST), config=config)
        self.assertEqual(config, CONFIG)

    def test_new_detectors_have_severity_rules(self):
        for detector, severity in (
                ('turso_read_blocked', 'SEV1'),
                ('adaptive_blocked', 'SEV1'),
                ('render_health', 'SEV1'),
                ('job_slots', 'SEV2'),
                ('fyers_budget_alert', 'SEV2'),
                ('calendar_expiry', 'SEV2')):
            rule = sev.RULES.get(detector)
            self.assertIsNotNone(rule, detector)
            self.assertEqual(rule['severity'], severity, detector)
            self.assertLessEqual(len(rule['action']), 140, detector)


class RecordingStore:
    """Wraps a SupportStore and records every batch statement."""

    def __init__(self, inner):
        self.inner = inner
        self.statements = []

    def query(self, sql, args=()):
        return self.inner.query(sql, args)

    def batch(self, statements):
        for sql, _args in statements:
            self.statements.append(sql)
        return self.inner.batch(statements)


class CountingStore:
    """Wraps a store and counts rows read, like Turso's rows_read.

    query() charges the rows it returns; batch() charges one row per
    statement (the index row a write touches). Exposes the
    rows_read_total()/rows_read_source() pair read_budget reads.
    """

    def __init__(self, inner):
        self.inner = inner
        self.rows_read = 0

    def query(self, sql, args=()):
        rows = self.inner.query(sql, args)
        self.rows_read += len(rows)
        return rows

    def batch(self, statements):
        self.rows_read += len(statements)
        return self.inner.batch(statements)

    def rows_read_total(self):
        return self.rows_read

    def rows_read_source(self):
        return 'counting_store'


class OpsPassRunTests(unittest.TestCase):
    def setUp(self):
        self.db = sa.SupportStore(':memory:')
        sa.init(self.db, include_extended=True)
        self.recording = RecordingStore(self.db)

    def tearDown(self):
        self.db.close()

    def _findings(self, detector=None):
        rows = self.db.query(
            'SELECT detector, severity, status, correlation_id'
            ' FROM support_findings WHERE session_day=? ORDER BY detector',
            (DAY,))
        if detector:
            rows = [r for r in rows if r['detector'] == detector]
        return rows

    def _run_rows(self):
        return self.db.query(
            'SELECT run_id, findings_evaluated, findings_created'
            ' FROM support_detector_runs WHERE namespace=?', (NS,))

    def test_healthy_pass_records_run_row_and_no_findings(self):
        result = sa.run_ops_pass(self.db, NS, _snapshot(), CONFIG,
                                 now=MONDAY_1030)
        self.assertTrue(result['ran'])
        self.assertEqual(result['evaluated'], 0)
        self.assertEqual(result['created'], 0)
        self.assertIsNone(result['error'])
        self.assertEqual(self._findings(), [])
        rows = self._run_rows()
        self.assertEqual(len(rows), 1)
        self.assertTrue(rows[0]['run_id'].startswith('ops:'))
        self.assertEqual(sa.last_ops_pass_at(self.db, NS),
                         MONDAY_1030.isoformat())

    def test_unhealthy_pass_records_findings_and_is_idempotent(self):
        result = sa.run_ops_pass(self.db, NS, _unhealthy_snapshot(),
                                 CONFIG, now=MONDAY_1030)
        self.assertTrue(result['ran'])
        self.assertEqual(result['evaluated'], 3)
        self.assertEqual(result['created'], 3)
        self.assertIsNone(result['error'])
        detectors = {r['detector'] for r in self._findings()}
        self.assertEqual(detectors, {'render_health', 'fyers_budget_alert',
                                     'adaptive_blocked'})
        severities = {r['severity'] for r in self._findings()}
        self.assertEqual(severities, {'SEV1'})
        # A second pass the same day re-evaluates but creates nothing.
        again = sa.run_ops_pass(self.db, NS, _unhealthy_snapshot(),
                                CONFIG, now=MONDAY_1030)
        self.assertEqual(again['evaluated'], 3)
        self.assertEqual(again['created'], 0)
        self.assertEqual(len(self._run_rows()), 2)

    def _latest_statuses(self):
        rows = self.db.query(
            'SELECT finding_id, detector, status, status_seq'
            ' FROM support_findings WHERE namespace=? AND session_day=?'
            ' ORDER BY finding_id, status_seq', (NS, DAY))
        latest = {}
        for r in rows:
            latest[r['finding_id']] = r
        return {r['detector']: r['status'] for r in latest.values()}

    def test_cleared_ops_findings_resolve(self):
        sa.run_ops_pass(self.db, NS, _unhealthy_snapshot(), CONFIG,
                        now=MONDAY_1030)
        self.assertEqual(set(self._latest_statuses().values()), {'OPEN'})
        # Conditions clear: the next healthy pass resolves all three,
        # so SEV1 reminders stop and the RESOLVED message can fire.
        result = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=MONDAY_1030 + timedelta(minutes=15))
        self.assertIsNone(result['error'])
        self.assertEqual(result['resolved'], 3)
        self.assertEqual(set(self._latest_statuses().values()),
                         {'RESOLVED'})
        # A further healthy pass resolves nothing again.
        again = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=MONDAY_1030 + timedelta(minutes=30))
        self.assertEqual(again['resolved'], 0)

    def test_still_detected_ops_finding_stays_open(self):
        sa.run_ops_pass(self.db, NS, _unhealthy_snapshot(), CONFIG,
                        now=MONDAY_1030)
        # Memory clears but Fyers/adaptive stay bad: only the
        # render_health finding resolves.
        snap = _unhealthy_snapshot()
        snap['rss_mb'] = 120.0
        snap['memory_mb'] = 120.0
        result = sa.run_ops_pass(
            self.db, NS, snap, CONFIG,
            now=MONDAY_1030 + timedelta(minutes=15))
        self.assertEqual(result['resolved'], 1)
        statuses = self._latest_statuses()
        self.assertEqual(statuses['render_health'], 'RESOLVED')
        self.assertEqual(statuses['fyers_budget_alert'], 'OPEN')
        self.assertEqual(statuses['adaptive_blocked'], 'OPEN')

    def test_resolved_ops_finding_reopens_when_it_recurs(self):
        sa.run_ops_pass(self.db, NS, _unhealthy_snapshot(), CONFIG,
                        now=MONDAY_1030)
        sa.run_ops_pass(self.db, NS, _snapshot(), CONFIG,
                        now=MONDAY_1030 + timedelta(minutes=15))
        self.assertEqual(set(self._latest_statuses().values()),
                         {'RESOLVED'})
        result = sa.run_ops_pass(
            self.db, NS, _unhealthy_snapshot(), CONFIG,
            now=MONDAY_1030 + timedelta(minutes=30))
        self.assertEqual(result['reopened'], 3)
        self.assertEqual(set(self._latest_statuses().values()), {'OPEN'})

    def test_ops_pass_rows_read_delta_within_budget(self):
        counting = CountingStore(self.db)
        before = counting.rows_read_total()
        result = sa.run_ops_pass(counting, NS, _unhealthy_snapshot(),
                                 CONFIG, now=MONDAY_1030)
        delta = counting.rows_read_total() - before
        self.assertIsNone(result['error'])
        # The pass measures its own real reads (append_finding and
        # resolve reads included), not just detector charges.
        self.assertEqual(result['budget']['rows_read_delta'], delta)
        self.assertLessEqual(delta, 300)
        # And a healthy pass that resolves them stays in budget too.
        before = counting.rows_read_total()
        result = sa.run_ops_pass(
            counting, NS, _snapshot(), CONFIG,
            now=MONDAY_1030 + timedelta(minutes=15))
        delta = counting.rows_read_total() - before
        self.assertEqual(result['resolved'], 3)
        self.assertLessEqual(delta, 300)

    def test_last_ops_pass_at_is_bounded_and_indexed(self):
        for i, (ns, run_id, ran_at) in enumerate((
                (NS, 'ops:2026-11-23:aaa', '2026-11-23T10:30:00+05:30'),
                (NS, 'ops:2026-11-23:bbb', '2026-11-23T10:45:00+05:30'),
                (NS, 'v3:2026-11-23:ccc', '2026-11-23T11:00:00+05:30'),
                ('other_ns', 'ops:2026-11-23:ddd',
                 '2026-11-23T12:00:00+05:30'))):
            self.db.batch([(
                'INSERT INTO support_detector_runs(run_id,namespace,'
                'session_day,ran_at,findings_evaluated,findings_created,'
                'details_json) VALUES(?,?,?,?,0,0,?)',
                (run_id, ns, DAY, ran_at, '{}'))])
        self.assertEqual(sa.last_ops_pass_at(self.db, NS),
                         '2026-11-23T10:45:00+05:30')
        indexes = {r['name'] for r in self.db.query(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='support_detector_runs'")}
        self.assertIn('support_detector_runs_namespace_ran_idx', indexes)
        plan = self.db.query(
            'EXPLAIN QUERY PLAN SELECT ran_at AS last_at'
            ' FROM support_detector_runs'
            " WHERE namespace=? AND run_id LIKE 'ops:%'"
            ' ORDER BY ran_at DESC LIMIT 1', (NS,))
        detail = ' '.join(str(r.get('detail') or '') for r in plan)
        self.assertIn('SEARCH', detail)
        self.assertNotIn('SCAN support_detector_runs', detail)

    def test_no_snapshot_does_not_run(self):
        result = sa.run_ops_pass(self.db, NS, None, CONFIG,
                                 now=MONDAY_1030)
        self.assertFalse(result['ran'])
        self.assertEqual(result['error'], 'no_snapshot')
        self.assertEqual(self._run_rows(), [])
        self.assertIsNone(sa.last_ops_pass_at(self.db, NS))

    def test_budget_statement_cap_stops_the_pass(self):
        def greedy(snapshot, config, day, now, budget):
            for _ in range(6):
                budget.charge(rows=1)
            return []

        result = sa.run_ops_pass(self.db, NS, _snapshot(), CONFIG,
                                 now=MONDAY_1030, detectors=[greedy])
        self.assertTrue(result['ran'])
        self.assertIn('ops_read_budget_exceeded', result['error'])
        self.assertEqual(self._findings(), [])
        row = self._run_rows()[0]
        self.assertEqual(row['findings_created'], 0)

    def test_budget_row_cap_stops_the_pass(self):
        def greedy(snapshot, config, day, now, budget):
            budget.charge(rows=301)
            return []

        result = sa.run_ops_pass(self.db, NS, _snapshot(), CONFIG,
                                 now=MONDAY_1030, detectors=[greedy])
        self.assertIn('ops_read_budget_exceeded', result['error'])

    def test_budget_allows_small_detection_reads(self):
        def reader(snapshot, config, day, now, budget):
            budget.charge(rows=10)
            budget.charge(rows=5)
            return []

        result = sa.run_ops_pass(self.db, NS, _snapshot(), CONFIG,
                                 now=MONDAY_1030, detectors=[reader])
        self.assertIsNone(result['error'])
        self.assertEqual(result['budget']['statements'], 2)
        self.assertEqual(result['budget']['rows'], 15)

    def test_ops_pass_writes_only_support_tables(self):
        sa.run_ops_pass(self.recording, NS, _unhealthy_snapshot(),
                        CONFIG, now=MONDAY_1030)
        self.assertTrue(self.recording.statements)
        for sql in self.recording.statements:
            norm = ' '.join(str(sql).strip().split()).upper()
            self.assertTrue(
                norm.startswith('INSERT INTO SUPPORT_')
                or norm.startswith('CREATE TABLE IF NOT EXISTS SUPPORT_'),
                sql)

    def test_write_guard_rejects_trading_tables(self):
        with self.assertRaises(PermissionError):
            sa._write_support_only(self.db, [(
                'INSERT INTO paper_signals(namespace,id) VALUES(?,?)',
                (NS, 'x'))])
        with self.assertRaises(PermissionError):
            sa._write_support_only(self.db, [(
                'UPDATE support_findings SET severity=?', ('SEV1',))])


class RedactionTests(unittest.TestCase):
    def setUp(self):
        self.db = sa.SupportStore(':memory:')
        sa.init(self.db, include_extended=True)

    def tearDown(self):
        self.db.close()

    def _stored_details(self, finding_id):
        rows = self.db.query(
            'SELECT details_json FROM support_findings'
            ' WHERE finding_id=? ORDER BY status_seq DESC LIMIT 1',
            (finding_id,))
        return rows[0]['details_json']

    def test_fake_token_in_finding_is_stored_redacted(self):
        fake = 'fake-turso-token-12345'
        with unittest.mock.patch.dict(
                os.environ,
                {'TURSO_AUTH_TOKEN': fake,
                 'NTFY_TOPIC': 'fake-topic-xyz',
                 'FYERS_CLIENT_ID': 'fake-client-99'}):
            result = sa.append_finding(
                self.db, NS, 'render_health', 'render_health:memory:2026-11-23',
                '2026-11-23T10:30:00+05:30', DAY, severity='SEV1',
                status='OPEN',
                details={'reason': 'memory_over_cap', 'rss_mb': 500,
                         'error': 'read libsql://db-abc.turso.io with '
                                  f'{fake} and fake-client-99 on '
                                  'fake-topic-xyz'},
                observation_only=True, notified=False)
        stored = self._stored_details(result['finding_id'])
        self.assertNotIn(fake, stored)
        self.assertNotIn('libsql://', stored)
        self.assertNotIn('fake-client-99', stored)
        self.assertNotIn('fake-topic-xyz', stored)
        self.assertIn('[redacted]', stored)

    def test_transition_note_is_stored_redacted(self):
        fake = 'fake-turso-token-12345'
        with unittest.mock.patch.dict(
                os.environ, {'TURSO_AUTH_TOKEN': fake}):
            created = sa.append_finding(
                self.db, NS, 'render_health', 'render_health:memory:2026-11-23',
                '2026-11-23T10:30:00+05:30', DAY, severity='SEV1',
                status='OPEN', details={'reason': 'memory_over_cap'},
                observation_only=True, notified=False)
            sa.transition_finding(
                self.db, NS, created['finding_id'], 'ACKNOWLEDGED',
                note=f'checking with {fake}')
        stored = self._stored_details(created['finding_id'])
        self.assertNotIn(fake, stored)
        self.assertIn('[redacted]', stored)


class MemDB:
    """Minimal query/batch store over an in-memory sqlite DB."""

    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


def _fresh_db_from_schema_sql():
    db = MemDB()
    schema = (Path(__file__).resolve().parents[1] / 'schema.sql'
              ).read_text()
    for sql in schema.split(';'):
        if sql.strip():
            db.batch([(sql.strip(), ())])
    return db


class FreshDBTests(unittest.TestCase):
    """A fresh DB initialised the way the cutover does (schema.sql)
    must accept a SEV1 finding and a delivery row. This fails on the
    old schema.sql, whose CHECK only allowed INFO/WARN/ERROR/CRITICAL."""

    def test_sev1_finding_stored_as_sev1(self):
        db = _fresh_db_from_schema_sql()
        result = sa.append_finding(
            db, NS, 'turso_read_blocked', 'turso_read_blocked:2026-11-23',
            '2026-11-23T10:30:00+05:30', DAY, severity='SEV1',
            status='OPEN', details={'reason': 'turso_read_blocked'},
            observation_only=True, notified=False)
        self.assertTrue(result['created'])
        rows = db.query(
            'SELECT severity FROM support_findings WHERE finding_id=?',
            (result['finding_id'],))
        self.assertEqual(rows[0]['severity'], 'SEV1')

    def test_sev1_delivery_row_recorded(self):
        db = _fresh_db_from_schema_sql()
        i22_alert.ensure_alert_table(db)
        i22_alert._record(db, NS, 'paper_v2|2026-11-23|turso_read_blocked|'
                          'turso_read_blocked:2026-11-23', DAY, 'ntfy',
                          '2026-11-23T10:30:00+05:30', 'fid-1', 'SEV1',
                          'delivered')
        rows = db.query(
            'SELECT severity, status FROM support_alert_deliveries'
            ' WHERE namespace=?', (NS,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['severity'], 'SEV1')
        self.assertEqual(rows[0]['status'], 'delivered')


    def test_alert_deliveries_dedupe_index(self):
        db = _fresh_db_from_schema_sql()
        i22_alert.ensure_alert_table(db)
        indexes = {r['name'] for r in db.query(
            "SELECT name FROM sqlite_master WHERE type='index'"
            " AND tbl_name='support_alert_deliveries'")}
        self.assertIn('support_alert_deliveries_dedupe_idx', indexes)
        # The _last_delivered_at read seeks on the index, no scan.
        plan = db.query(
            'EXPLAIN QUERY PLAN SELECT MAX(delivered_at) AS last_at'
            ' FROM support_alert_deliveries'
            " WHERE namespace=? AND dedupe_key=? AND status='delivered'",
            (NS, 'k'))
        detail = ' '.join(str(r.get('detail') or '') for r in plan)
        self.assertIn('SEARCH', detail)
        self.assertIn('support_alert_deliveries_dedupe_idx', detail)
        self.assertNotIn('SCAN support_alert_deliveries', detail)


class FakeTransport:
    """Records calls; returns True, or raises the configured errors first."""

    def __init__(self, failures=0):
        self.calls = []
        self.failures = failures

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target)))
        if self.failures > 0:
            self.failures -= 1
            raise RuntimeError('fake transport down')
        return True


class BlockedStore:
    """Every read/write raises a Turso quota-block error."""

    def execute(self, sql, args=()):
        raise RuntimeError(
            'TURSO_OPERATION_FAILED: read blocked by quota')

    def execute_many(self, statements):
        raise RuntimeError(
            'TURSO_OPERATION_FAILED: read blocked by quota')

    def close(self):
        pass


class AgentCounterTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, 'store.sqlite')
        self.store = rs.SqliteStore(self.db)
        self.env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic'}

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _agent(self, snapshot_fn=None, transport_fn=None):
        return sar.Agent(self.store, NS, CONFIG,
                         health_snapshot_fn=snapshot_fn,
                         transport_fn=transport_fn)

    def test_state_has_phase1_counters(self):
        agent = self._agent()
        state = agent.state()
        self.assertEqual(state, sar.default_state(enabled=True))
        self.assertIsNone(state['last_ops_pass_at'])
        self.assertEqual(state['alerts_failed_total'], 0)
        self.assertIsNone(state['last_alert_error'])

    def test_ops_pass_sets_last_ops_pass_at(self):
        agent = self._agent(snapshot_fn=_unhealthy_snapshot)
        result = agent._maybe_run_ops_pass(MONDAY_1030)
        self.assertTrue(result['ran'])
        self.assertEqual(result['created'], 3)
        self.assertEqual(agent.state()['last_ops_pass_at'],
                         MONDAY_1030.isoformat())
        # A second call at the same time is not due: no re-run.
        self.assertIsNone(agent._maybe_run_ops_pass(MONDAY_1030))
        # 16 minutes later it is due again; findings already exist.
        later = agent._maybe_run_ops_pass(MONDAY_1030
                                          + timedelta(minutes=16))
        self.assertTrue(later['ran'])
        self.assertEqual(later['created'], 0)

    def test_ops_pass_not_run_outside_window_or_without_snapshot(self):
        agent = self._agent(snapshot_fn=_unhealthy_snapshot)
        self.assertIsNone(agent._maybe_run_ops_pass(MONDAY_0700))
        self.assertIsNone(agent._maybe_run_ops_pass(SATURDAY_1030))
        self.assertIsNone(agent.state()['last_ops_pass_at'])
        no_snapshot = self._agent(snapshot_fn=None)
        self.assertIsNone(no_snapshot._maybe_run_ops_pass(MONDAY_1030))

    def test_failed_delivery_counted_and_error_recorded(self):
        # The Agent reads the alert channel from os.environ (as on
        # Render), so the test env must carry the ntfy topic.
        agent = self._agent(transport_fn=FakeTransport(failures=10))
        sar.ensure_support_tables(agent.adapter)
        sa.append_finding(
            agent.adapter, NS, 'render_health',
            'render_health:memory:2026-11-23',
            '2026-11-23T10:30:00+05:30', DAY, severity='SEV1',
            status='OPEN', details={'reason': 'memory_over_cap'},
            observation_only=True, notified=False)
        with unittest.mock.patch.dict(os.environ, self.env):
            delivered, error = agent._deliver_open_findings(
                DAY, MONDAY_1030)
        self.assertEqual(delivered, 0)
        self.assertEqual(error, 'i22_alert_error')
        self.assertEqual(agent.alerts_failed_total, 1)
        self.assertIsNotNone(agent.last_alert_error)
        self.assertNotIn('test-topic', agent.last_alert_error)
        # A working transport 30 minutes later delivers it.
        agent.transport_fn = FakeTransport()
        with unittest.mock.patch.dict(os.environ, self.env):
            delivered, error = agent._deliver_open_findings(
                DAY, MONDAY_1030 + timedelta(minutes=30))
        self.assertEqual(delivered, 1)
        self.assertIsNone(error)
        self.assertEqual(agent.alerts_failed_total, 1)

    def test_cycle_exception_reports_turso_read_blocked(self):
        agent = self._agent(snapshot_fn=_snapshot)
        with unittest.mock.patch(
                'support_agent.run_v3_production_detectors',
                side_effect=RuntimeError(
                    'TURSO_OPERATION_FAILED: read blocked by quota')):
            state = agent.cycle(MONDAY_1030)
        self.assertEqual(state['last_error'], 'RuntimeError')
        rows = self.store.execute(
            'SELECT detector, severity, status FROM support_findings'
            ' WHERE session_day=?', (DAY,))
        blocked = [r for r in rows
                   if r['detector'] == 'turso_read_blocked']
        self.assertEqual(len(blocked), 1)
        self.assertEqual(blocked[0]['severity'], 'SEV1')
        self.assertEqual(blocked[0]['status'], 'OPEN')
        # A second failing cycle does not mint a second finding.
        with unittest.mock.patch(
                'support_agent.run_v3_production_detectors',
                side_effect=RuntimeError(
                    'TURSO_OPERATION_FAILED: read blocked by quota')):
            agent.cycle(MONDAY_1030)
        rows = self.store.execute(
            'SELECT detector FROM support_findings WHERE session_day=?',
            (DAY,))
        self.assertEqual(
            len([r for r in rows
                 if r['detector'] == 'turso_read_blocked']), 1)

    def test_cycle_exception_without_block_signal_reports_nothing(self):
        agent = self._agent(snapshot_fn=_snapshot)
        with unittest.mock.patch(
                'support_agent.run_v3_production_detectors',
                side_effect=ValueError('boom')):
            agent.cycle(MONDAY_1030)
        rows = self.store.execute(
            'SELECT detector FROM support_findings WHERE session_day=?',
            (DAY,))
        self.assertEqual(
            [r for r in rows if r['detector'] == 'turso_read_blocked'],
            [])

    def test_morning_ops_finding_delivered_before_window_opens(self):
        # Fix round 1, gap 1: an ops-pass finding raised at 08:00
        # (outside the 09:10-17:00 agent window) must be sent in the
        # same cycle, not wait for the window to open.
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_unhealthy_snapshot,
                            transport_fn=transport)
        with unittest.mock.patch.dict(os.environ, self.env):
            state = agent.cycle(MONDAY_0800)
        self.assertEqual(state['runs_total'], 0)
        self.assertEqual(state['alerts_sent_total'], 3)
        self.assertEqual(state['last_alert_at'], MONDAY_0800.isoformat())
        self.assertEqual(len(transport.calls), 3)

    def test_evening_ops_finding_delivered_same_day(self):
        # Fix round 1, gap 1: a finding raised at 17:30 (after the
        # 17:00 window close) must go out the same evening, not wait
        # for the next trading day (whose delivery would never look
        # at yesterday's session day).
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_unhealthy_snapshot,
                            transport_fn=transport)
        with unittest.mock.patch.dict(os.environ, self.env):
            state = agent.cycle(MONDAY_1730)
            agent.cycle(MONDAY_1730)
        self.assertEqual(state['runs_total'], 0)
        self.assertEqual(state['alerts_sent_total'], 3)
        self.assertEqual(len(transport.calls), 3)

    def test_holiday_ops_finding_delivered(self):
        # Fix round 1, gap 1: a finding raised on an NSE holiday
        # (the v3 suite never runs, so its window never opens) must
        # still be sent. And gap 3: no false job_slots finding.
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_unhealthy_snapshot,
                            transport_fn=transport)
        with unittest.mock.patch.dict(os.environ, self.env):
            state = agent.cycle(HOLIDAY_1030)
        self.assertEqual(state['runs_total'], 0)
        self.assertEqual(state['alerts_sent_total'], 3)
        self.assertEqual(len(transport.calls), 3)
        rows = self.store.execute(
            'SELECT detector FROM support_findings WHERE session_day=?',
            ('2026-11-24',))
        self.assertEqual(
            [r for r in rows if r['detector'] == 'job_slots'], [])

    def test_yesterday_evening_finding_delivered_next_morning(self):
        # Fix round 1, gap 1: a finding recorded yesterday evening
        # (17:00-18:00, after the window closed) is delivered by the
        # next morning's out-of-window cycle, which also looks at
        # yesterday's session day.
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_snapshot,
                            transport_fn=transport)
        sar.ensure_support_tables(agent.adapter)
        sa.append_finding(
            agent.adapter, NS, 'render_health',
            'render_health:memory:2026-11-22',
            '2026-11-22T17:30:00+05:30', '2026-11-22', severity='SEV1',
            status='OPEN', details={'reason': 'memory_over_cap'},
            observation_only=True, notified=False)
        agent._tables_ensured = True
        with unittest.mock.patch.dict(os.environ, self.env):
            state = agent.cycle(MONDAY_0800)
        self.assertEqual(state['alerts_sent_total'], 1)
        self.assertEqual(len(transport.calls), 1)
        _channel, message, _target = transport.calls[0]
        self.assertIn('2026-11-22', message)

    def test_no_delivery_before_ops_window(self):
        # The out-of-window delivery runs only while the ops pass is
        # in its window (weekdays 07:45-18:00): nothing goes out at
        # 07:00, when no finding can be created either.
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_snapshot,
                            transport_fn=transport)
        sar.ensure_support_tables(agent.adapter)
        sa.append_finding(
            agent.adapter, NS, 'render_health',
            'render_health:memory:2026-11-23',
            '2026-11-23T06:30:00+05:30', DAY, severity='SEV1',
            status='OPEN', details={'reason': 'memory_over_cap'},
            observation_only=True, notified=False)
        agent._tables_ensured = True
        with unittest.mock.patch.dict(os.environ, self.env):
            state = agent.cycle(MONDAY_0700)
        self.assertEqual(state['alerts_sent_total'], 0)
        self.assertEqual(len(transport.calls), 0)

    def test_turso_blocked_alert_sent_from_memory_when_db_down(self):
        # Fix round 1, gap 2: with Turso blocked, the alert goes out
        # from the in-memory finding — it must not depend on reading
        # the finding back from the blocked database.
        transport = FakeTransport()
        agent = sar.Agent(BlockedStore(), NS, CONFIG,
                          transport_fn=transport)
        agent._tables_ensured = True
        with unittest.mock.patch.dict(os.environ, self.env):
            agent._report_turso_read_blocked(
                RuntimeError('TURSO_OPERATION_FAILED: read blocked '
                             'by quota'), MONDAY_1030)
        self.assertEqual(len(transport.calls), 1)
        _channel, message, _target = transport.calls[0]
        self.assertIn('SEV1', message)
        self.assertIn('turso_read_blocked', message)
        self.assertIn('2026-11-23', message)
        self.assertEqual(agent.alerts_sent_total, 1)
        self.assertEqual(agent.last_alert_at, MONDAY_1030)
        # A second failing cycle does not send again.
        with unittest.mock.patch.dict(os.environ, self.env):
            agent._report_turso_read_blocked(
                RuntimeError('TURSO_OPERATION_FAILED: read blocked '
                             'by quota'), MONDAY_1030)
        self.assertEqual(len(transport.calls), 1)

    def test_cycle_exception_sends_turso_blocked_alert(self):
        # Fix round 1, gap 2, end to end: a cycle that fails on a
        # blocked Turso read sends the SEV1 alert in the same cycle
        # and records the finding, marked notified.
        transport = FakeTransport()
        agent = self._agent(snapshot_fn=_snapshot,
                            transport_fn=transport)
        with unittest.mock.patch(
                'support_agent.run_v3_production_detectors',
                side_effect=RuntimeError(
                    'TURSO_OPERATION_FAILED: read blocked by quota')):
            with unittest.mock.patch.dict(os.environ, self.env):
                state = agent.cycle(MONDAY_1030)
        self.assertEqual(state['last_error'], 'RuntimeError')
        self.assertEqual(state['alerts_sent_total'], 1)
        self.assertEqual(len(transport.calls), 1)
        _channel, message, _target = transport.calls[0]
        self.assertIn('turso_read_blocked', message)
        rows = self.store.execute(
            'SELECT finding_id, detector, severity, status'
            ' FROM support_findings WHERE session_day=?', (DAY,))
        blocked = [r for r in rows
                   if r['detector'] == 'turso_read_blocked']
        # One finding (two rows: the initial row plus the
        # i22_notified_at evidence row appended by the send).
        self.assertEqual(
            len({r['finding_id'] for r in blocked}), 1)
        self.assertTrue(all(r['severity'] == 'SEV1' for r in blocked))
        self.assertTrue(all(r['status'] == 'OPEN' for r in blocked))
        delivered = self.store.execute(
            "SELECT * FROM support_alert_deliveries"
            " WHERE status='delivered'", ())
        self.assertEqual(len(delivered), 1)
        self.assertEqual(delivered[0]['finding_id'],
                         blocked[0]['finding_id'])
        detail_rows = self.store.execute(
            'SELECT details_json FROM support_findings'
            " WHERE detector='turso_read_blocked'", ())
        self.assertTrue(any(
            'i22_notified_at' in json.loads(r['details_json'])
            for r in detail_rows))


if __name__ == '__main__':
    unittest.main()
