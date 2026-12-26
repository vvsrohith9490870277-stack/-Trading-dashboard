"""Tests for support-agent alert-noise fixes (fix/support-alert-noise).

Three problems, one test each (plus the read-budget fit case):

4.1 worker_heartbeat_stale fired at 07:45 and after the close, when
    the worker is meant to be stopped. It must fire only while the
    worker window (session open - 2 min to session close) is open
    and at least OPS_HEARTBEAT_STALE_S has passed since it opened.
4.2 _charge_policy_valid_through crashed with AttributeError when
    charge_policy.json was valid JSON but not an object.
4.3 An OPEN ops finding from an earlier session day was never
    resolved, because the resolver only looked at today's
    session_day. The previous 7 session days must resolve too,
    inside the ops-pass read budget (300 rows / 5 statements).

Every test here fails on origin/main for a behaviour reason
(finding present, AttributeError, still OPEN), using only APIs
that exist on main. Local in-memory sqlite only; no Turso writes;
charge_policy.json is never edited (temp ROOT).
"""
import json
import sys
import tempfile
import unittest
import unittest.mock
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import read_budget
import support_agent as sa

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'
# Same shape as test_support_ops_pass.CONFIG: Mon 2026-11-23 is a
# trading day, Tue 2026-11-24 is a holiday.
CONFIG = {
    'namespace': NS,
    'calendar_valid_from': '2026-11-01',
    'calendar_valid_through': '2026-12-31',
    'regular_session': ['09:15', '15:30'],
    'holidays': ['2026-11-24'],
    'special_sessions': {},
}


def _at(day, hh, mm):
    y, m, d = (int(p) for p in day.split('-'))
    return datetime(y, m, d, hh, mm, tzinfo=IST)


def _snapshot(heartbeat_age_s=5, memory_mb=120.0):
    return {
        'memory_mb': memory_mb,
        'rss_mb': memory_mb,
        'children_rss_mb': 0.0,
        'worker': {'state': 'running',
                   'last_heartbeat_age_s': heartbeat_age_s,
                   'status': 'ok', 'consecutive_failures': 0},
    }


class HeartbeatSessionGuardTests(unittest.TestCase):
    def _heartbeat_findings(self, now, heartbeat_age_s=900,
                            memory_mb=120.0):
        findings = sa._ops_detector_render_health(
            _snapshot(heartbeat_age_s, memory_mb), CONFIG,
            now.date().isoformat(), now, read_budget.OpsPassBudget())
        return [f for f in findings
                if f['details'].get('reason')
                == 'worker_heartbeat_stale'], findings

    def test_heartbeat_stale_only_inside_worker_window(self):
        # Worker window: 09:13 (open - 2 min) to 15:30. A stale
        # heartbeat outside it, or within the first
        # OPS_HEARTBEAT_STALE_S after it opens, is not a finding.
        quiet = [
            ('2026-11-23', 7, 45),    # ops window opens, worker off
            ('2026-11-23', 9, 5),     # before worker window
            ('2026-11-23', 9, 20),    # 7 min after open: start grace
            ('2026-11-23', 15, 31),   # just after close
            ('2026-11-23', 17, 0),    # evening, worker stopped
            ('2026-11-24', 10, 30),   # holiday: no session at all
        ]
        for day, hh, mm in quiet:
            with self.subTest(day=day, hh=hh, mm=mm):
                stale, _ = self._heartbeat_findings(_at(day, hh, mm))
                self.assertEqual(stale, [])
        # Inside the window, past the start grace, age 900s: the
        # SEV2 exactly as today.
        for hh, mm in ((9, 24), (10, 30)):
            with self.subTest(hh=hh, mm=mm):
                stale, _ = self._heartbeat_findings(
                    _at('2026-11-23', hh, mm))
                self.assertEqual(len(stale), 1)
                self.assertEqual(stale[0]['severity'], 'SEV2')
                self.assertEqual(
                    stale[0]['correlation_id'],
                    'render_health:heartbeat:2026-11-23')
                self.assertEqual(
                    stale[0]['details']['last_heartbeat_age_s'], 900.0)
        # Other render_health checks are unchanged outside the
        # worker window: memory over cap still flags SEV1 at 07:45,
        # with no heartbeat finding beside it.
        stale, findings = self._heartbeat_findings(
            _at('2026-11-23', 7, 45), memory_mb=500.0)
        self.assertEqual(stale, [])
        memory = [f for f in findings
                  if f['details'].get('reason') == 'memory_over_cap']
        self.assertEqual(len(memory), 1)
        self.assertEqual(memory[0]['severity'], 'SEV1')


class ChargePolicyNonDictTests(unittest.TestCase):
    def test_charge_policy_non_dict_returns_none(self):
        # Valid JSON that is not an object must yield None, the same
        # as unreadable JSON, never AttributeError. Temp ROOT only;
        # the frozen charge_policy.json is never touched.
        with tempfile.TemporaryDirectory() as tmp:
            policy_path = Path(tmp) / 'charge_policy.json'
            with unittest.mock.patch.object(sa, 'ROOT', Path(tmp)):
                for payload in ('["2026-12-31"]', '"2026-12-31"',
                                '20261231', 'true', 'null'):
                    with self.subTest(payload=payload):
                        policy_path.write_text(payload,
                                               encoding='utf8')
                        self.assertIsNone(
                            sa._charge_policy_valid_through({}))
                # A real object still reads through.
                policy_path.write_text(
                    json.dumps({'valid_through': '2026-12-31'}),
                    encoding='utf8')
                self.assertEqual(
                    sa._charge_policy_valid_through({}), '2026-12-31')


class StaleOpsFindingResolveTests(unittest.TestCase):
    def setUp(self):
        self.db = sa.SupportStore(':memory:')
        sa.init(self.db, include_extended=True)

    def tearDown(self):
        self.db.close()

    def _seed_open(self, detector, correlation_id, session_day,
                   severity='SEV2'):
        result = sa.append_finding(
            self.db, NS, detector, correlation_id,
            f'{session_day}T10:30:00+05:30', session_day,
            severity=severity, status='OPEN',
            details={'reason': 'seeded_stale'},
            observation_only=True, notified=False,
            recorded_at=f'{session_day}T10:30:00+05:30')
        self.assertTrue(result.get('created'), result)

    def _latest_status(self, correlation_id):
        rows = self.db.query(
            'SELECT status, status_seq FROM support_findings'
            ' WHERE namespace=? AND correlation_id=?'
            ' ORDER BY status_seq', (NS, correlation_id))
        self.assertTrue(rows, correlation_id)
        return rows[-1]['status']

    def test_stale_open_ops_findings_resolve_within_7_session_days(self):
        # Today is Mon 2026-11-23. Previous session days: 20, 19,
        # 18, 17, 16, 13, 12 Nov. 2026-11-10 is older than that.
        self._seed_open('render_health',
                        'render_health:heartbeat:2026-11-18',
                        '2026-11-18')   # 3 session days ago
        self._seed_open('render_health',
                        'render_health:heartbeat:2026-11-12',
                        '2026-11-12')   # 7th previous session day
        self._seed_open('render_health',
                        'render_health:heartbeat:2026-11-10',
                        '2026-11-10')   # older than 7 session days
        self._seed_open('fyers_budget_alert',
                        'fyers_budget_alert:2026-11-18',
                        '2026-11-18')   # detector will not run below
        self._seed_open('render_health',
                        'render_health:memory:2026-11-22',
                        '2026-11-22')   # yesterday, never notified
        # Clean pass where only render_health ran successfully.
        result = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=_at('2026-11-23', 10, 30),
            detectors=[sa._ops_detector_render_health])
        self.assertIsNone(result['error'])
        self.assertEqual(result['resolved'], 3)
        self.assertEqual(
            self._latest_status('render_health:heartbeat:2026-11-18'),
            'RESOLVED')
        self.assertEqual(
            self._latest_status('render_health:heartbeat:2026-11-12'),
            'RESOLVED')
        # Older than 7 session days (stale SEV2): resolves only
        # because render_health ran cleanly this pass and did not
        # re-detect it -- fresh cleared evidence, never age alone.
        self.assertEqual(
            self._latest_status('render_health:heartbeat:2026-11-10'),
            'RESOLVED')
        # Detector did not run this pass: not resolved.
        self.assertEqual(
            self._latest_status('fyers_budget_alert:2026-11-18'),
            'OPEN')
        # Yesterday's never-notified SEV2: delivery still scans
        # yesterday, so it stays OPEN for its first alert instead
        # of being resolved away (existing delivery behaviour).
        self.assertEqual(
            self._latest_status('render_health:memory:2026-11-22'),
            'OPEN')
        # Read-budget counters stay within the ops-pass cap.
        self.assertLessEqual(result['budget']['rows'], 300)
        self.assertLessEqual(result['budget']['statements'], 5)

    def test_stale_sev1_audit_idempotent_and_fail_closed(self):
        # Stale SEV1 with fresh clean evidence resolves append-only
        # with audit details; rerun is a no-op (idempotent).
        self._seed_open('render_health', 'render_health:old:sev1',
                        '2026-10-01', severity='SEV1')
        # Stale SEV3 is outside Task C scope: stays OPEN.
        self._seed_open('render_health', 'render_health:old:sev3',
                        '2026-10-01', severity='SEV3')
        # Stale SEV1 whose detector does not run: age alone must
        # never resolve it (fail closed).
        self._seed_open('fyers_budget_alert',
                        'fyers_budget_alert:old', '2026-10-01',
                        severity='SEV1')
        result = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=_at('2026-11-23', 10, 30),
            detectors=[sa._ops_detector_render_health])
        self.assertIsNone(result['error'])
        self.assertEqual(result['resolved'], 1)
        self.assertEqual(
            self._latest_status('render_health:old:sev1'),
            'RESOLVED')
        self.assertEqual(
            self._latest_status('render_health:old:sev3'), 'OPEN')
        self.assertEqual(
            self._latest_status('fyers_budget_alert:old'), 'OPEN')
        rows = self.db.query(
            'SELECT details_json FROM support_findings'
            ' WHERE namespace=? AND correlation_id=?'
            ' ORDER BY status_seq', (NS, 'render_health:old:sev1'))
        self.assertEqual(len(rows), 2)  # OPEN + appended RESOLVED
        audit = json.loads(rows[-1]['details_json'])
        self.assertTrue(audit['stale_auto_resolved'])
        self.assertEqual(
            audit['cleared_evidence']['basis'],
            'detector_ran_clean_not_redetected')
        self.assertEqual(
            audit['cleared_evidence']['evidence_day'],
            '2026-11-23')
        # Idempotent: a second clean pass resolves nothing new
        # and appends no rows for the already-resolved finding.
        again = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=_at('2026-11-23', 10, 45),
            detectors=[sa._ops_detector_render_health])
        self.assertEqual(again['resolved'], 0)
        rows2 = self.db.query(
            'SELECT COUNT(*) AS n FROM support_findings'
            ' WHERE namespace=? AND correlation_id=?',
            (NS, 'render_health:old:sev1'))
        self.assertEqual(rows2[0]['n'], 2)

    def test_stale_detector_error_never_resolves(self):
        self._seed_open('render_health', 'render_health:old:err',
                        '2026-10-01', severity='SEV1')

        def boom(snapshot, config, day, now, budget):
            raise RuntimeError('detector blew up')

        boom.__name__ = '_ops_detector_render_health'
        result = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=_at('2026-11-23', 10, 30), detectors=[boom])
        self.assertEqual(result['resolved'], 0)
        self.assertEqual(
            self._latest_status('render_health:old:err'), 'OPEN')


    def test_stale_resolve_respects_remaining_read_budget(self):
        # 10 stale OPEN findings, budget nearly spent before the
        # pass: resolve only what fits (5 rows left), leave the
        # rest OPEN for the next pass, counters never over cap.
        for i in range(10):
            self._seed_open('render_health',
                            f'render_health:stale:{i}', '2026-11-20')
        budget = read_budget.OpsPassBudget()
        budget.charge(rows=295)
        result = sa.run_ops_pass(
            self.db, NS, _snapshot(), CONFIG,
            now=_at('2026-11-23', 10, 30),
            detectors=[sa._ops_detector_render_health],
            budget=budget)
        self.assertIsNone(result['error'])
        self.assertEqual(result['resolved'], 5)
        still_open = sum(
            1 for i in range(10)
            if self._latest_status(f'render_health:stale:{i}')
            == 'OPEN')
        self.assertEqual(still_open, 5)
        self.assertLessEqual(result['budget']['rows'], 300)
        self.assertLessEqual(result['budget']['statements'], 5)


if __name__ == '__main__':
    unittest.main()
