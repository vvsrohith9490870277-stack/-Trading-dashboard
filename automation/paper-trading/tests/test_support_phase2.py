"""Tests for the Good Support Agent, Phase 2.

Vercel dashboard probes (vercel_dashboard_health), the once-a-day
post-sync pass (archive_coverage, daily_bars_present, 3,000-row /
10-statement cap), the Agent's post-sync due-gate, and EXPLAIN QUERY
PLAN for each new query. No real HTTP in any test: the probe function
is injected. No real secrets (only obvious fakes). Tests use
local/temp SQLite and fake clocks only.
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
MONDAY = datetime(2026, 11, 23, 10, 30, tzinfo=IST)
MONDAY_0850 = datetime(2026, 11, 23, 8, 50, tzinfo=IST)
MONDAY_1540 = datetime(2026, 11, 23, 15, 40, tzinfo=IST)
MONDAY_1755 = datetime(2026, 11, 23, 17, 55, tzinfo=IST)
MONDAY_1749 = datetime(2026, 11, 23, 17, 49, tzinfo=IST)
MONDAY_1809 = datetime(2026, 11, 23, 18, 9, tzinfo=IST)
MONDAY_1815 = datetime(2026, 11, 23, 18, 15, tzinfo=IST)
SATURDAY_1755 = datetime(2026, 11, 28, 17, 55, tzinfo=IST)
SATURDAY_1815 = datetime(2026, 11, 28, 18, 15, tzinfo=IST)
HOLIDAY_1755 = datetime(2026, 11, 24, 17, 55, tzinfo=IST)
HOLIDAY_1815 = datetime(2026, 11, 24, 18, 15, tzinfo=IST)
URL = 'https://tradingdashboard-rust.vercel.app'


def _probe_ok(view, read_at='2026-11-23T10:29:00+05:30'):
    return (200, {'namespace': 'paper_v2', 'readAt': read_at}, None)


class FakeProbe:
    """Records (url, view) calls; returns a canned outcome per view."""

    def __init__(self, outcomes=None, error=None,
                 read_at='2026-11-23T10:29:00+05:30'):
        self.calls = []
        self.outcomes = outcomes or {}
        self.error = error
        self.read_at = read_at

    def __call__(self, url, view):
        self.calls.append((url, view))
        if self.error is not None:
            raise self.error
        return self.outcomes.get(view, _probe_ok(view, self.read_at))


class VercelProbeTests(unittest.TestCase):
    def setUp(self):
        sa._reset_vercel_probe_state()
        self.env = {'DASHBOARD_URL': URL}

    def _run(self, now, probe=None, config=None, day=DAY):
        return sa._detect_vercel_dashboard(
            {}, config or CONFIG, day, now, read_budget.OpsPassBudget(),
            probe_fn=probe, env=self.env)

    def test_no_url_detector_off(self):
        probe = FakeProbe()
        self.assertEqual(
            sa._detect_vercel_dashboard(
                {}, CONFIG, DAY, MONDAY, read_budget.OpsPassBudget(),
                probe_fn=probe, env={}), [])
        self.assertEqual(probe.calls, [])

    def test_healthy_overview_positions_quiet(self):
        probe = FakeProbe()
        self.assertEqual(self._run(MONDAY, probe), [])
        self.assertEqual([v for _, v in probe.calls],
                         ['overview', 'positions'])
        self.assertTrue(all(u == URL for u, _ in probe.calls))

    def test_503_reports_error_code_sev1(self):
        probe = FakeProbe(outcomes={
            'overview': (503, {'error': {'code': 'DB_SCHEMA_MISSING',
                                         'message': 'no such table'}}, None),
            'positions': _probe_ok('positions')})
        findings = self._run(MONDAY, probe)
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['detector'],
                         'vercel_dashboard_health')
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'],
                         'dashboard_503')
        self.assertEqual(findings[0]['details']['error_code'],
                         'DB_SCHEMA_MISSING')
        self.assertEqual(findings[0]['details']['view'], 'overview')

    def test_wrong_namespace_sev1(self):
        probe = FakeProbe(outcomes={
            'overview': (200, {'namespace': 'paper_v1',
                               'readAt': '2026-11-23T10:29:00+05:30'},
                         None)})
        findings = self._run(MONDAY, probe)
        flagged = [f for f in findings
                   if f['details'].get('reason')
                   == 'dashboard_wrong_namespace']
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]['severity'], 'SEV1')

    def test_stale_readat_sev2(self):
        probe = FakeProbe(outcomes={
            'overview': (200, {'namespace': 'paper_v2',
                               'readAt': '2026-11-23T10:00:00+05:30'},
                         None)})
        findings = self._run(MONDAY, probe)
        flagged = [f for f in findings
                   if f['details'].get('reason') == 'dashboard_stale_read']
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]['severity'], 'SEV2')

    def test_missing_readat_sev2(self):
        probe = FakeProbe(outcomes={
            'overview': (200, {'namespace': 'paper_v2'}, None)})
        findings = self._run(MONDAY, probe)
        self.assertEqual(len([f for f in findings
                              if f['details'].get('reason')
                              == 'dashboard_stale_read']), 1)

    def test_unreachable_sev1(self):
        probe = FakeProbe(error=RuntimeError('fake dns down'))
        findings = self._run(MONDAY, probe)
        flagged = [f for f in findings
                   if f['details'].get('reason')
                   == 'dashboard_unreachable']
        self.assertEqual(len(flagged), 2)  # overview + positions
        self.assertTrue(all(f['severity'] == 'SEV1' for f in flagged))

    def test_other_http_error_sev2(self):
        probe = FakeProbe(outcomes={'overview': (500, None, None)})
        findings = self._run(MONDAY, probe)
        flagged = [f for f in findings
                   if f['details'].get('reason')
                   == 'dashboard_http_error']
        self.assertEqual(len(flagged), 1)
        self.assertEqual(flagged[0]['severity'], 'SEV2')
        self.assertEqual(flagged[0]['details']['status'], 500)

    def test_outside_market_hours_no_market_probes(self):
        probe = FakeProbe()
        early = datetime(2026, 11, 23, 8, 0, tzinfo=IST)
        self.assertEqual(self._run(early, probe), [])
        self.assertEqual(probe.calls, [])

    def test_toppicks_twice_a_day_one_probe_per_window(self):
        probe = FakeProbe(read_at='2026-11-23T08:49:00+05:30')
        # First window (~08:50): toppicks + toppicks-performance.
        self.assertEqual(self._run(MONDAY_0850, probe), [])
        self.assertEqual([v for _, v in probe.calls],
                         ['toppicks', 'toppicks-performance'])
        # Same window again: no re-probe.
        probe.calls.clear()
        self.assertEqual(self._run(MONDAY_0850, probe), [])
        self.assertEqual(probe.calls, [])
        # Second window (after 15:35): probes again, once.
        probe.read_at = '2026-11-23T15:39:00+05:30'
        self.assertEqual(self._run(MONDAY_1540, probe), [])
        self.assertEqual([v for _, v in probe.calls],
                         ['toppicks', 'toppicks-performance'])
        probe.calls.clear()
        self.assertEqual(self._run(MONDAY_1540, probe), [])
        self.assertEqual(probe.calls, [])
        # Next day, first window again: probes again.
        probe.read_at = '2026-11-24T08:49:00+05:30'
        next_day = datetime(2026, 11, 24, 8, 50, tzinfo=IST)
        self.assertEqual(self._run(next_day, probe, day='2026-11-24'), [])
        self.assertEqual([v for _, v in probe.calls],
                         ['toppicks', 'toppicks-performance'])

    def test_probe_never_sends_refresh(self):
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return (b'{"namespace":"paper_v2",'
                        b'"readAt":"2026-11-23T10:29:00+05:30"}')

        def _fake_urlopen(req, timeout=None):
            captured['url'] = req.full_url
            return _Resp()

        with unittest.mock.patch.object(
                sa.urllib.request, 'urlopen', _fake_urlopen):
            status, payload, error = sa._probe_dashboard_view(
                URL, 'overview')
        self.assertEqual(status, 200)
        self.assertEqual(payload['namespace'], 'paper_v2')
        self.assertIsNone(error)
        self.assertEqual(captured['url'],
                         URL + '/api/dashboard?view=overview')
        self.assertNotIn('refresh', captured['url'])

    def test_probe_charges_ops_budget_statements(self):
        probe = FakeProbe()
        detector = lambda s, c, d, n, b: sa._detect_vercel_dashboard(
            s, c, d, n, b, probe_fn=probe, env=self.env)
        budget = read_budget.OpsPassBudget()
        findings = sa.run_ops_pass(
            sa.SupportStore(':memory:'), NS, {}, CONFIG, now=MONDAY,
            detectors=[detector], budget=budget)
        self.assertTrue(findings['ran'])
        self.assertEqual(budget.statements, 2)  # overview + positions
        self.assertEqual(budget.rows, 0)

    def test_ops_budget_cap_stops_the_pass(self):
        db = sa.SupportStore(':memory:')
        budget = read_budget.OpsPassBudget(max_statements=1)
        probe = FakeProbe()
        detector = lambda s, c, d, n, b: sa._detect_vercel_dashboard(
            s, c, d, n, b, probe_fn=probe, env=self.env)
        result = sa.run_ops_pass(
            db, NS, {}, CONFIG, now=MONDAY,
            detectors=[detector], budget=budget)
        self.assertTrue(result['ran'])
        self.assertIn('ops_read_budget_exceeded', result['error'] or '')

    def test_severity_rule_exists(self):
        rule = sev.rule_for('vercel_dashboard_health')
        self.assertIsNotNone(rule)
        self.assertEqual(rule['severity'], 'SEV1')
        self.assertLessEqual(len(rule['action']), 140)

    def test_503_finding_auto_resolves_on_next_healthy_pass(self):
        # Review fix: vercel_dashboard_health is an ops-pass-owned
        # detector, so a transient 503 resolves on the next healthy
        # pass (one RESOLVED alert) instead of repeating all day.
        db = sa.SupportStore(':memory:')
        sa.init(db, include_extended=True)
        self.addCleanup(db.close)

        def latest_status():
            rows = db.query(
                'SELECT finding_id, detector, status, status_seq'
                ' FROM support_findings WHERE namespace=?'
                ' AND session_day=? ORDER BY finding_id, status_seq',
                (NS, DAY))
            latest = {}
            for r in rows:
                latest[r['finding_id']] = r
            return {r['detector']: r['status']
                    for r in latest.values()}

        down = FakeProbe(outcomes={
            'overview': (503, {'error': {'code': 'DB_SCHEMA_MISSING'}},
                         None),
            'positions': _probe_ok('positions')})
        with unittest.mock.patch.dict(os.environ,
                                      {'DASHBOARD_URL': URL}):
            with unittest.mock.patch.object(
                    sa, '_probe_dashboard_view', down):
                first = sa.run_ops_pass(
                    db, NS, {}, CONFIG, now=MONDAY,
                    detectors=[sa._ops_detector_vercel_dashboard])
            self.assertTrue(first['ran'])
            self.assertEqual(first['created'], 1)
            self.assertEqual(first['resolved'], 0)
            self.assertEqual(latest_status(),
                             {'vercel_dashboard_health': 'OPEN'})
            # Dashboard healthy again: the finding auto-resolves.
            healthy = FakeProbe(
                read_at='2026-11-23T10:44:00+05:30')
            with unittest.mock.patch.object(
                    sa, '_probe_dashboard_view', healthy):
                second = sa.run_ops_pass(
                    db, NS, {}, CONFIG,
                    now=MONDAY + timedelta(minutes=15),
                    detectors=[sa._ops_detector_vercel_dashboard])
            self.assertIsNone(second['error'])
            self.assertEqual(second['created'], 0)
            self.assertEqual(second['resolved'], 1)
            self.assertEqual(latest_status(),
                             {'vercel_dashboard_health': 'RESOLVED'})
            # A further healthy pass resolves nothing again.
            healthy = FakeProbe(
                read_at='2026-11-23T10:59:00+05:30')
            with unittest.mock.patch.object(
                    sa, '_probe_dashboard_view', healthy):
                third = sa.run_ops_pass(
                    db, NS, {}, CONFIG,
                    now=MONDAY + timedelta(minutes=30),
                    detectors=[sa._ops_detector_vercel_dashboard])
            self.assertEqual(third['resolved'], 0)

    def _ops_db(self):
        db = sa.SupportStore(':memory:')
        sa.init(db, include_extended=True)
        self.addCleanup(db.close)
        return db

    def _latest_status(self, db):
        rows = db.query(
            'SELECT finding_id, detector, status, status_seq'
            ' FROM support_findings WHERE namespace=?'
            ' AND session_day=? ORDER BY finding_id, status_seq',
            (NS, DAY))
        latest = {}
        for r in rows:
            latest[r['finding_id']] = r
        return {r['detector']: r['status'] for r in latest.values()}

    def _pass(self, db, now, probe, env=None):
        with unittest.mock.patch.dict(
                os.environ, env if env is not None
                else {'DASHBOARD_URL': URL}, clear=env == {}):
            with unittest.mock.patch.object(
                    sa, '_probe_dashboard_view', probe):
                return sa.run_ops_pass(
                    db, NS, {}, CONFIG, now=now,
                    detectors=[sa._ops_detector_vercel_dashboard])

    def test_vercel_alert_not_resolved_after_close(self):
        db = self._ops_db()
        down = FakeProbe(outcomes={
            'overview': (503, {'error': {'code': 'X'}}, None),
            'positions': _probe_ok(
                'positions', '2026-11-23T15:09:00+05:30')})
        first = self._pass(
            db, datetime(2026, 11, 23, 15, 10, tzinfo=IST), down)
        self.assertEqual(first['created'], 1)
        # 15:41 probes only the toppicks views; overview not probed.
        healthy = FakeProbe(read_at='2026-11-23T15:40:00+05:30')
        second = self._pass(
            db, datetime(2026, 11, 23, 15, 41, tzinfo=IST), healthy)
        self.assertEqual(
            [v for _, v in healthy.calls],
            ['toppicks', 'toppicks-performance'])
        self.assertEqual(second['resolved'], 0)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'OPEN'})
        # After all windows: nothing probed, still open.
        third = self._pass(db, MONDAY_1755, FakeProbe())
        self.assertEqual(third['resolved'], 0)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'OPEN'})

    def test_vercel_toppicks_alert_not_resolved_when_window_already_probed(self):
        db = self._ops_db()
        down = FakeProbe(outcomes={
            'toppicks': (503, {'error': {'code': 'X'}}, None),
            'toppicks-performance': _probe_ok(
                'toppicks-performance',
                '2026-11-23T08:49:00+05:30')})
        first = self._pass(db, MONDAY_0850, down)
        self.assertEqual(first['created'], 1)
        # Same window: no re-probe, alert must stay open.
        again = FakeProbe(read_at='2026-11-23T08:54:00+05:30')
        second = self._pass(
            db, datetime(2026, 11, 23, 8, 55, tzinfo=IST), again)
        self.assertEqual(again.calls, [])
        self.assertEqual(second['resolved'], 0)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'OPEN'})
        # After the window ends (before market open): still open.
        third = self._pass(
            db, datetime(2026, 11, 23, 9, 5, tzinfo=IST), FakeProbe())
        self.assertEqual(third['resolved'], 0)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'OPEN'})

    def test_vercel_alert_resolves_after_real_healthy_probe(self):
        db = self._ops_db()
        down = FakeProbe(outcomes={
            'toppicks': (503, {'error': {'code': 'X'}}, None),
            'toppicks-performance': _probe_ok(
                'toppicks-performance',
                '2026-11-23T08:49:00+05:30')})
        self.assertEqual(self._pass(db, MONDAY_0850, down)['created'], 1)
        # Afternoon toppicks window probes toppicks healthy: resolves.
        healthy = FakeProbe(read_at='2026-11-23T15:35:00+05:30')
        second = self._pass(
            db, datetime(2026, 11, 23, 15, 36, tzinfo=IST), healthy)
        self.assertIn('toppicks', [v for _, v in healthy.calls])
        self.assertEqual(second['resolved'], 1)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'RESOLVED'})

    def test_vercel_alert_unchanged_when_dashboard_url_unset(self):
        db = self._ops_db()
        down = FakeProbe(outcomes={
            'overview': (503, {'error': {'code': 'X'}}, None),
            'positions': _probe_ok('positions')})
        self.assertEqual(self._pass(db, MONDAY, down)['created'], 1)
        second = self._pass(
            db, MONDAY + timedelta(minutes=15), FakeProbe(), env={})
        self.assertEqual(second['resolved'], 0)
        self.assertEqual(self._latest_status(db),
                         {'vercel_dashboard_health': 'OPEN'})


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

    def plan(self, sql, args=()):
        return [r[3] for r in self.c.execute(
            'EXPLAIN QUERY PLAN ' + sql, args)]


ARCHIVE_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS bhavcopy_series_archive('
    'trade_date TEXT NOT NULL,symbol TEXT NOT NULL,series TEXT NOT NULL,'
    'open REAL,high REAL,low REAL,close REAL,volume INTEGER,turnover REAL,'
    'isin TEXT,source TEXT NOT NULL,data_hash TEXT NOT NULL,'
    'recorded_at TEXT NOT NULL,PRIMARY KEY(trade_date,symbol));'
    'CREATE INDEX IF NOT EXISTS bhavcopy_series_date_idx'
    ' ON bhavcopy_series_archive(trade_date,series,symbol);')
BARS_SCHEMA = (
    'CREATE TABLE IF NOT EXISTS daily_ohlcv('
    'trade_date TEXT NOT NULL,symbol TEXT NOT NULL,open REAL,high REAL,'
    'low REAL,close REAL,volume INTEGER,turnover REAL,source TEXT,'
    'loaded_at TEXT,PRIMARY KEY(trade_date,symbol));'
    'CREATE INDEX IF NOT EXISTS daily_ohlcv_symbol_trade_date_idx'
    ' ON daily_ohlcv(symbol, trade_date);')


class PostSyncTests(unittest.TestCase):
    def setUp(self):
        sa._reset_vercel_probe_state()
        self.db = MemDB()
        sa.init(self.db, include_extended=True)
        self.db.batch([(s.strip(), ()) for s in ARCHIVE_SCHEMA.split(';')
                       if s.strip()])
        self.db.batch([(s.strip(), ()) for s in BARS_SCHEMA.split(';')
                       if s.strip()])

    def _fill_archive(self, dates, rows_per_date=3):
        for d in dates:
            for i in range(rows_per_date):
                self.db.batch([(
                    'INSERT INTO bhavcopy_series_archive(trade_date,'
                    'symbol,series,open,high,low,close,volume,turnover,'
                    'isin,source,data_hash,recorded_at)'
                    ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                    (d, f'SYM{i}-EQ', 'EQ', 100, 101, 99, 100, 1000,
                     100000.0, None, 'TEST', 'hash', d + 'T18:00:00+05:30'))])

    def _fill_bars(self, date, count):
        for i in range(count):
            self.db.batch([(
                'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,'
                'close,volume,turnover,source,loaded_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                (date, f'SYM{i:04d}-EQ', 100, 101, 99, 100, 1000,
                 100000.0, 'TEST', date + 'T18:00:00+05:30'))])

    def _all_dates(self):
        # Last 5 session days up to Mon 2026-11-23: 23, 20, 19, 18, 17
        # (21-22 weekend; 24 is a holiday but after today).
        return ['2026-11-23', '2026-11-20', '2026-11-19',
                '2026-11-18', '2026-11-17']

    def test_recent_session_days_skip_weekend_and_holiday(self):
        self.assertEqual(
            sa._recent_session_days(
                CONFIG, datetime(2026, 11, 27).date(), 5),
            ['2026-11-27', '2026-11-26', '2026-11-25', '2026-11-23',
             '2026-11-20'])

    def test_post_sync_window(self):
        # Starts 18:10 IST, after sync_history (17:30) and
        # adaptive_eod (17:45, up to 20 min) have finished.
        self.assertTrue(sa.in_post_sync_window(MONDAY_1815, CONFIG))
        self.assertTrue(sa.in_post_sync_window(
            datetime(2026, 11, 23, 23, 30, tzinfo=IST), CONFIG))
        self.assertFalse(sa.in_post_sync_window(MONDAY_1809, CONFIG))
        self.assertFalse(sa.in_post_sync_window(MONDAY_1755, CONFIG))
        self.assertFalse(sa.in_post_sync_window(MONDAY_1749, CONFIG))
        self.assertFalse(sa.in_post_sync_window(SATURDAY_1815, CONFIG))
        self.assertFalse(sa.in_post_sync_window(HOLIDAY_1815, CONFIG))

    def test_archive_all_present_quiet(self):
        self._fill_archive(self._all_dates())
        budget = read_budget.PostSyncBudget()
        self.assertEqual(
            sa._detect_archive_coverage(
                self.db, CONFIG, DAY, MONDAY_1755, budget), [])
        self.assertEqual(budget.statements, 5)
        self.assertEqual(budget.rows, 5)

    def test_archive_latest_missing_sev1_stalled(self):
        self._fill_archive(self._all_dates()[1:])
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, MONDAY_1755, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'],
                         'archive_stalled')
        self.assertEqual(findings[0]['details']['missing_dates'],
                         ['2026-11-23'])

    def test_archive_all_missing_sev1_empty(self):
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, MONDAY_1755, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'], 'archive_empty')

    def test_archive_old_missing_sev2(self):
        self._fill_archive(self._all_dates()[:4])
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, MONDAY_1755, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV2')
        self.assertEqual(findings[0]['details']['reason'],
                         'archive_date_missing')
        self.assertEqual(findings[0]['details']['missing_dates'],
                         ['2026-11-17'])

    def test_bars_full_quiet(self):
        for d in ('2026-11-23', '2026-11-20'):
            self._fill_bars(d, 692)
        budget = read_budget.PostSyncBudget()
        self.assertEqual(
            sa._detect_daily_bars_present(
                self.db, CONFIG, DAY, MONDAY_1755, budget), [])
        self.assertEqual(budget.statements, 2)
        self.assertEqual(budget.rows, 1384)

    def test_bars_today_zero_sev1(self):
        self._fill_bars('2026-11-20', 692)
        findings = sa._detect_daily_bars_present(
            self.db, CONFIG, DAY, MONDAY_1755, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'], 'bars_missing')
        self.assertEqual(findings[0]['details']['trade_date'],
                         '2026-11-23')

    def test_bars_partial_sev2(self):
        self._fill_bars('2026-11-23', 500)
        self._fill_bars('2026-11-20', 692)
        findings = sa._detect_daily_bars_present(
            self.db, CONFIG, DAY, MONDAY_1755, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV2')
        self.assertEqual(findings[0]['details']['reason'], 'bars_partial')
        self.assertEqual(findings[0]['details']['bars'], 500)
        self.assertEqual(findings[0]['details']['expected'], 692)
        # W53 bounded diagnostics from the counts already read (no
        # extra statement): actual/shortfall/coverage, plus the
        # other checked date so a one-day hole (other date full)
        # is told apart from universe-size drift.
        details = findings[0]['details']
        self.assertEqual(details['actual'], 500)
        self.assertEqual(details['shortfall'], 192)
        self.assertEqual(details['coverage_pct'], 72.25)
        self.assertEqual(details['checked_bars'],
                         {'2026-11-23': 500, '2026-11-20': 692})
        self.assertFalse(details['universe_drift_suspected'])

    def test_bars_partial_both_dates_equal_suspects_universe_drift(self):
        # Same partial count on both checked dates: a stable
        # shortfall points at universe-size drift from the frozen
        # 692 expectation, not a one-day sync hole.
        self._fill_bars('2026-11-23', 690)
        self._fill_bars('2026-11-20', 690)
        budget = read_budget.PostSyncBudget()
        findings = sa._detect_daily_bars_present(
            self.db, CONFIG, DAY, MONDAY_1755, budget)
        self.assertEqual(len(findings), 2)
        for finding in findings:
            self.assertEqual(finding['details']['shortfall'], 2)
            self.assertTrue(
                finding['details']['universe_drift_suspected'])
        # Diagnostics cost no extra reads: still 2 COUNT statements.
        self.assertEqual(budget.statements, 2)
        self.assertEqual(budget.rows, 1380)

    def test_run_post_sync_pass_records_findings_and_run_row(self):
        self._fill_archive(self._all_dates())
        self._fill_bars('2026-11-23', 692)
        # Previous session has no bars at all.
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG, now=MONDAY_1755)
        self.assertTrue(result['ran'])
        self.assertEqual(result['evaluated'], 1)
        self.assertEqual(result['created'], 1)
        self.assertIsNone(result['error'])
        # 5 + 692 + 0 detector rows, +1 resolver row (the finding
        # just created, re-read by the auto-resolve SELECT, W53).
        self.assertEqual(result['budget']['rows'], 698)
        # 5 archive + 2 bars + 1 adaptive-blocked probe (JM-8)
        # + 1 auto-resolve SELECT (W53), inside the 10 cap.
        self.assertEqual(result['budget']['statements'], 9)
        self.assertEqual(result['resolved'], 0)
        rows = self.db.query(
            'SELECT detector, severity FROM support_findings'
            ' WHERE session_day=?', (DAY,))
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['detector'], 'daily_bars_present')
        self.assertEqual(rows[0]['severity'], 'SEV1')
        run_rows = self.db.query(
            'SELECT run_id FROM support_detector_runs'
            " WHERE run_id LIKE 'postsync:%'")
        self.assertEqual(len(run_rows), 1)
        self.assertEqual(
            sa.last_post_sync_pass_at(self.db, NS),
            MONDAY_1755.isoformat())

    def test_post_sync_adaptive_blocked_today_and_yesterday(self):
        # JM-8: adaptive_eod runs 17:45 for up to 20 min, after the
        # 18:00 ops window can close, so the 18:10 post-sync pass
        # checks the recorded job status for today and the previous
        # session. A blocked run is a SEV1 adaptive_blocked finding
        # correlated to the blocked day (dedupe with the ops pass).
        self.db.batch([(
            'CREATE TABLE render_job_runs(namespace TEXT, job TEXT,'
            ' trade_date TEXT, status TEXT, started_at TEXT,'
            ' finished_at TEXT, error_code TEXT)', ())])
        self.db.batch([(
            'INSERT INTO render_job_runs VALUES(?,?,?,?,?,?,?)',
            (NS, 'adaptive_eod', '2026-11-20', 'blocked',
             '2026-11-20T12:15:00', '2026-11-20T12:20:00',
             'BLOCKED_PIT_SERIES_ARCHIVE_P1'))])
        findings = sa._detect_adaptive_blocked_job(
            self.db, CONFIG, DAY, MONDAY_1815,
            read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['detector'], 'adaptive_blocked')
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['correlation_id'],
                         'adaptive_blocked:2026-11-20')
        self.assertEqual(
            findings[0]['details']['simulation_status'],
            'BLOCKED_PIT_SERIES_ARCHIVE_P1')
        # An ok run today does not hide yesterday's blocked run,
        # and a clean table is quiet.
        self.db.batch([(
            'INSERT INTO render_job_runs VALUES(?,?,?,?,?,?,?)',
            (NS, 'adaptive_eod', DAY, 'ok', None, None, None))])
        self.assertEqual(len(sa._detect_adaptive_blocked_job(
            self.db, CONFIG, DAY, MONDAY_1815,
            read_budget.PostSyncBudget())), 1)
        self.db.batch([(
            "DELETE FROM render_job_runs WHERE status='blocked'", ())])
        self.assertEqual(sa._detect_adaptive_blocked_job(
            self.db, CONFIG, DAY, MONDAY_1815,
            read_budget.PostSyncBudget()), [])

    def test_post_sync_row_cap_stops_the_pass(self):
        self._fill_archive(self._all_dates())
        self._fill_bars('2026-11-23', 2000)
        self._fill_bars('2026-11-20', 2000)
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG, now=MONDAY_1755)
        self.assertTrue(result['ran'])
        self.assertIn('post_sync_read_budget_exceeded',
                      result['error'] or '')
        # The bars detector stopped mid-way; the run row records it.
        self.assertEqual(result['created'], 0)

    def test_post_sync_statement_cap_stops_the_pass(self):
        self._fill_archive(self._all_dates())
        budget = read_budget.PostSyncBudget(max_statements=2)
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG, now=MONDAY_1755, budget=budget)
        self.assertTrue(result['ran'])
        self.assertIn('post_sync_read_budget_exceeded',
                      result['error'] or '')

    def test_post_sync_write_guard(self):
        with self.assertRaises(PermissionError):
            sa._write_support_only(self.db, [(
                'INSERT INTO daily_ohlcv(trade_date,symbol)'
                ' VALUES(?,?)', ('2026-11-23', 'X-EQ'))])
        with self.assertRaises(PermissionError):
            sa._write_support_only(self.db, [(
                'INSERT INTO bhavcopy_series_archive(trade_date,symbol)'
                ' VALUES(?,?)', ('2026-11-23', 'X-EQ'))])

    # -- Post-sync auto-resolve (W53): superseded OPEN findings from
    # a detector that ran cleanly but did not re-emit them resolve
    # append-only within the 7-session-day lookback.

    def _seed_finding(self, detector, correlation_id, day,
                      severity='SEV1'):
        return sa.append_finding(
            self.db, NS, detector, correlation_id,
            f'{day}T18:10:00+05:30', day, severity=severity,
            status='OPEN', details={'reason': 'seeded'},
            observation_only=True, notified=False,
            recorded_at=f'{day}T18:10:00+05:30')

    def _latest(self, correlation_id):
        rows = self.db.query(
            'SELECT status, status_seq, severity FROM support_findings'
            ' WHERE namespace=? AND correlation_id=?'
            ' ORDER BY status_seq DESC LIMIT 1', (NS, correlation_id))
        return rows[0] if rows else None

    @staticmethod
    def _archive_backfill_detector(db, config, day, now, budget):
        return [sa._ops_finding(
            'archive_coverage', 'archive_coverage:backfill_incomplete',
            'SEV2', {'reason': 'archive_backfill_incomplete',
                     'known_blocked': True})]

    def test_post_sync_resolves_superseded_archive_sev1(self):
        # Dec 15-18 SEV1 archive_coverage:<day> rows; the Dec 21
        # pass emits only the stable SEV2 backfill_incomplete
        # finding, so all four superseded SEV1 rows resolve
        # (append-only) while backfill_incomplete stays OPEN.
        for d in ('2026-12-15', '2026-12-16', '2026-12-17',
                  '2026-12-18'):
            self._seed_finding('archive_coverage',
                               f'archive_coverage:{d}', d)
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 21, 18, 15, tzinfo=IST),
            detectors=[self._archive_backfill_detector])
        self.assertIsNone(result['error'])
        self.assertEqual(result['resolved'], 4)
        for d in ('2026-12-15', '2026-12-16', '2026-12-17',
                  '2026-12-18'):
            latest = self._latest(f'archive_coverage:{d}')
            self.assertEqual(latest['status'], 'RESOLVED', d)
            self.assertEqual(latest['status_seq'], 2, d)
        latest = self._latest('archive_coverage:backfill_incomplete')
        self.assertEqual(latest['status'], 'OPEN')
        self.assertEqual(latest['status_seq'], 1)
        # Append-only: original OPEN rows are still there.
        rows = self.db.query(
            'SELECT COUNT(*) AS n FROM support_findings'
            ' WHERE namespace=?', (NS,))
        self.assertEqual(rows[0]['n'], 4 * 2 + 1)
        # Run row details carry the resolved count.
        run_rows = self.db.query(
            'SELECT details_json FROM support_detector_runs'
            " WHERE run_id LIKE 'postsync:%'")
        self.assertEqual(len(run_rows), 1)
        self.assertEqual(
            json.loads(run_rows[0]['details_json'])['resolved'], 4)

    def test_post_sync_detector_error_never_resolves(self):
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-18', '2026-12-18')

        def boom(db, config, day, now, budget):
            raise RuntimeError('detector blew up')

        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 21, 18, 15, tzinfo=IST),
            detectors=[boom])
        self.assertEqual(result['resolved'], 0)
        self.assertIn('detector_error', result['error'] or '')
        latest = self._latest('archive_coverage:2026-12-18')
        self.assertEqual(latest['status'], 'OPEN')
        self.assertEqual(latest['status_seq'], 1)

    def test_post_sync_budget_exceeded_never_resolves_that_detector(self):
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-18', '2026-12-18')
        self._seed_finding(
            'daily_bars_present',
            'daily_bars_present:2026-12-18:2026-12-18', '2026-12-18',
            severity='SEV2')

        def over_budget(db, config, day, now, budget):
            raise read_budget.PostSyncBudgetExceeded(
                'post_sync_read_budget_exceeded:rows=3001>max=3000')

        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 21, 18, 15, tzinfo=IST),
            detectors=[self._archive_backfill_detector, over_budget])
        self.assertIn('post_sync_read_budget_exceeded',
                      result['error'] or '')
        # archive_coverage ran cleanly: its superseded row resolves.
        self.assertEqual(
            self._latest('archive_coverage:2026-12-18')['status'],
            'RESOLVED')
        # daily_bars_present never ran: its row stays OPEN.
        latest = self._latest(
            'daily_bars_present:2026-12-18:2026-12-18')
        self.assertEqual(latest['status'], 'OPEN')
        self.assertEqual(latest['status_seq'], 1)
        self.assertEqual(result['resolved'], 1)

    def test_post_sync_resolve_lookback_boundary(self):
        # Pass on Mon 2026-12-21: the 7 previous session days are
        # 18, 17, 16, 15, 14, 11, 10 Dec. Dec 10 is inside the
        # window; Dec 9 is stale SEV1 and resolves on the fresh
        # cleared evidence of this pass (detector ran, exact
        # correlation not re-emitted), never on age alone.
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-10', '2026-12-10')
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-09', '2026-12-09')
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 21, 18, 15, tzinfo=IST),
            detectors=[self._archive_backfill_detector])
        self.assertEqual(result['resolved'], 2)
        self.assertEqual(
            self._latest('archive_coverage:2026-12-10')['status'],
            'RESOLVED')
        latest = self._latest('archive_coverage:2026-12-09')
        self.assertEqual(latest['status'], 'RESOLVED')
        self.assertEqual(latest['status_seq'], 2)

    def test_post_sync_resolver_untouched_ops_and_uncovered(self):
        # calendar_expiry is an ops-pass detector; daily_bars_present
        # did not run in this pass. Neither may be resolved by the
        # post-sync resolver.
        self._seed_finding('calendar_expiry',
                           'calendar_expiry:2026-12-18', '2026-12-18',
                           severity='SEV2')
        self._seed_finding(
            'daily_bars_present',
            'daily_bars_present:2026-12-18:2026-12-18', '2026-12-18',
            severity='SEV2')
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 21, 18, 15, tzinfo=IST),
            detectors=[self._archive_backfill_detector])
        self.assertEqual(result['resolved'], 0)
        self.assertEqual(
            self._latest('calendar_expiry:2026-12-18')['status'],
            'OPEN')
        self.assertEqual(
            self._latest(
                'daily_bars_present:2026-12-18:2026-12-18')['status'],
            'OPEN')

    def test_post_sync_yesterday_unnotified_sev1_not_resolved_yet(self):
        # Mirror the ops resolver: delivery scans today+yesterday,
        # so yesterday's never-notified SEV1/SEV2 must stay OPEN for
        # its first alert; an older unnotified row resolves (a
        # RESOLVED message is only sent for previously alerted
        # findings, so resolving yesterday's would silence it).
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-17', '2026-12-17')
        self._seed_finding('archive_coverage',
                           'archive_coverage:2026-12-16', '2026-12-16')
        result = sa.run_post_sync_pass(
            self.db, NS, CONFIG,
            now=datetime(2026, 12, 18, 18, 15, tzinfo=IST),
            detectors=[self._archive_backfill_detector])
        self.assertEqual(result['resolved'], 1)
        self.assertEqual(
            self._latest('archive_coverage:2026-12-17')['status'],
            'OPEN')
        self.assertEqual(
            self._latest('archive_coverage:2026-12-16')['status'],
            'RESOLVED')

    def test_severity_rules_exist(self):
        for detector in ('archive_coverage', 'daily_bars_present'):
            rule = sev.rule_for(detector)
            self.assertIsNotNone(rule, detector)
            self.assertEqual(rule['severity'], 'SEV1', detector)
            self.assertLessEqual(len(rule['action']), 140, detector)

    def test_explain_archive_probe_is_pk_seek(self):
        plan = self.db.plan(
            'SELECT 1 AS present FROM bhavcopy_series_archive'
            ' WHERE trade_date=? LIMIT 1', ('2026-11-23',))
        self.assertTrue(any('SEARCH bhavcopy_series_archive USING '
                            'COVERING INDEX '
                            'sqlite_autoindex_bhavcopy_series_archive_1'
                            ' (trade_date=?)' in p for p in plan), plan)
        self.assertFalse(any('SCAN bhavcopy_series_archive' in p
                             for p in plan), plan)

    def test_explain_bars_count_is_pk_seek(self):
        plan = self.db.plan(
            'SELECT COUNT(*) AS n FROM daily_ohlcv WHERE trade_date=?',
            ('2026-11-23',))
        self.assertTrue(any('SEARCH daily_ohlcv USING COVERING INDEX '
                            'sqlite_autoindex_daily_ohlcv_1'
                            ' (trade_date=?)' in p
                            for p in plan), plan)
        self.assertFalse(any('SCAN daily_ohlcv' in p for p in plan), plan)

    def test_explain_last_post_sync_pass_is_tiny_table(self):
        plan = self.db.plan(
            'SELECT MAX(ran_at) AS last_at FROM support_detector_runs'
            " WHERE namespace=? AND run_id LIKE 'postsync:%'", (NS,))
        self.assertFalse(any('SCAN support_detector_runs' in p
                             for p in plan), plan)

    def test_explain_insights_select_is_index_seek(self):
        # The exact statement server/data.mjs issues for
        # view=insights: newest findings in the last 3 days.
        plan = self.db.plan(
            'SELECT finding_id,detector,severity,status,correlation_id,'
            'first_event_at,session_day,details_json,recorded_at'
            ' FROM support_findings WHERE namespace=?'
            ' AND recorded_at>=? ORDER BY recorded_at DESC,'
            'status_seq DESC LIMIT ?',
            (NS, '2026-11-20T00:00:00+05:30', 200))
        self.assertTrue(any('SEARCH support_findings USING INDEX '
                            'support_findings_recorded_idx' in p
                            for p in plan), plan)
        self.assertFalse(any('SCAN support_findings' in p for p in plan),
                         plan)


class AgentPostSyncTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        sa._reset_vercel_probe_state()
        self.tmp = tempfile.TemporaryDirectory()
        self.db = os.path.join(self.tmp.name, 'store.sqlite')
        self.store = rs.SqliteStore(self.db)
        for sql in ARCHIVE_SCHEMA.split(';'):
            if sql.strip():
                self.store.execute(sql.strip())
        for sql in BARS_SCHEMA.split(';'):
            if sql.strip():
                self.store.execute(sql.strip())

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _agent(self):
        return sar.Agent(self.store, NS, CONFIG)

    def _fill_archive(self, dates):
        for d in dates:
            self.store.execute(
                'INSERT INTO bhavcopy_series_archive(trade_date,symbol,'
                'series,open,high,low,close,volume,turnover,isin,source,'
                'data_hash,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (d, 'SYM0-EQ', 'EQ', 100, 101, 99, 100, 1000, 100000.0,
                 None, 'TEST', 'hash', d + 'T18:00:00+05:30'))

    def _fill_bars(self, date, count):
        for i in range(count):
            self.store.execute(
                'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,'
                'close,volume,turnover,source,loaded_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                (date, f'SYM{i:04d}-EQ', 100, 101, 99, 100, 1000,
                 100000.0, 'TEST', date + 'T18:00:00+05:30'))

    def test_state_has_post_sync_counter(self):
        agent = self._agent()
        state = agent.state()
        self.assertEqual(state, sar.default_state(enabled=True))
        self.assertIsNone(state['last_post_sync_pass_at'])

    def test_post_sync_runs_once_per_day(self):
        self._fill_archive(['2026-11-23', '2026-11-20', '2026-11-19',
                            '2026-11-18', '2026-11-17'])
        self._fill_bars('2026-11-23', 692)
        self._fill_bars('2026-11-20', 692)
        agent = self._agent()
        result = agent._maybe_run_post_sync_pass(MONDAY_1815)
        self.assertTrue(result['ran'])
        self.assertEqual(result['created'], 0)
        self.assertEqual(agent.state()['last_post_sync_pass_at'],
                         MONDAY_1815.isoformat())
        # Same day again: not due.
        self.assertIsNone(
            agent._maybe_run_post_sync_pass(MONDAY_1815))
        self.assertIsNone(
            agent._maybe_run_post_sync_pass(
                MONDAY_1815 + timedelta(hours=2)))
        # Next trading day: due again.
        tuesday = datetime(2026, 11, 24, 18, 15, tzinfo=IST)
        # 2026-11-24 is a holiday in CONFIG: the pass must not run.
        self.assertIsNone(agent._maybe_run_post_sync_pass(tuesday))
        wednesday = datetime(2026, 11, 25, 18, 15, tzinfo=IST)
        self.assertTrue(agent._maybe_run_post_sync_pass(wednesday)['ran'])

    def test_post_sync_not_run_outside_window(self):
        agent = self._agent()
        self.assertIsNone(agent._maybe_run_post_sync_pass(MONDAY_1749))
        self.assertIsNone(agent._maybe_run_post_sync_pass(MONDAY_1755))
        self.assertIsNone(agent._maybe_run_post_sync_pass(MONDAY_1809))
        self.assertIsNone(agent._maybe_run_post_sync_pass(SATURDAY_1815))
        self.assertIsNone(agent._maybe_run_post_sync_pass(HOLIDAY_1815))
        self.assertIsNone(agent.state()['last_post_sync_pass_at'])

    def test_post_sync_budget_stop_does_not_advance_and_retries(self):
        self._fill_archive(['2026-11-23', '2026-11-20', '2026-11-19',
                            '2026-11-18', '2026-11-17'])
        self._fill_bars('2026-11-23', 2000)
        self._fill_bars('2026-11-20', 2000)
        agent = self._agent()
        first = agent._maybe_run_post_sync_pass(MONDAY_1815)
        self.assertTrue(first['ran'])
        self.assertIn('post_sync_read_budget_exceeded',
                      first['error'] or '')
        self.assertIsNone(agent.state()['last_post_sync_pass_at'])
        # 16 minutes later the retry gate has passed: it runs again
        # (and stops on the budget again) instead of going silent.
        second = agent._maybe_run_post_sync_pass(
            MONDAY_1815 + timedelta(minutes=16))
        self.assertTrue(second['ran'])
        self.assertIn('post_sync_read_budget_exceeded',
                      second['error'] or '')
        self.assertIsNone(agent.state()['last_post_sync_pass_at'])

    def test_cycle_runs_post_sync_pass(self):
        self._fill_archive(['2026-11-23', '2026-11-20', '2026-11-19',
                            '2026-11-18', '2026-11-17'])
        self._fill_bars('2026-11-23', 692)
        self._fill_bars('2026-11-20', 692)
        agent = self._agent()
        with unittest.mock.patch.object(
                sa, 'run_v3_production_detectors',
                return_value={'results': []}):
            with unittest.mock.patch.object(
                    sar, 'in_agent_window', return_value=True):
                state = agent.cycle(MONDAY_1815)
        self.assertEqual(state['last_post_sync_pass_at'],
                         MONDAY_1815.isoformat())


if __name__ == '__main__':
    unittest.main()
