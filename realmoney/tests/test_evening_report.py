import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(REPO / 'automation' / 'paper-trading'))

from realmoney.evening_report import (ReadOnlyGuard, build_report,
                                      latest_payload, write_report)


class WriteTripwire:
    """Connection double: any write attempt fails the test."""

    def __init__(self):
        self.queries = []

    def query(self, sql, args=()):
        head = sql.strip().split(None, 1)[0].upper()
        assert head in ('SELECT', 'WITH'), sql
        self.queries.append(sql)
        raise RuntimeError('no such table: fixture')

    def execute(self, sql, args=()):
        raise AssertionError('write attempted: %s' % sql)

    def batch(self, statements):
        raise AssertionError('batch write attempted')


class EveningReportTests(unittest.TestCase):
    def test_schedule_ordering_after_adaptive_eod(self):
        data = json.loads((REPO / 'automation' / 'paper-trading'
                           / 'render_schedule.json').read_text())
        jobs = data['jobs']
        names = [j['name'] for j in jobs]
        self.assertIn('realmoney_report', names)
        self.assertGreater(names.index('realmoney_report'),
                           names.index('adaptive_eod'))
        entry = jobs[names.index('realmoney_report')]
        self.assertTrue(entry['enabled'])
        self.assertEqual(entry['timeout_s'], 300)
        adaptive = jobs[names.index('adaptive_eod')]
        self.assertGreater(entry['time'], adaptive['time'])
        trial = data['modes']['trial']['jobs']
        trial_entry = [j for j in trial
                       if j['name'] == 'realmoney_report'][0]
        self.assertFalse(trial_entry['enabled'])

    def test_manual_trigger_name_registered(self):
        import manual_trigger as mt
        self.assertIn('realmoney_report', mt.ALLOWED_ROUTINES)

    def test_read_only_enforcement(self):
        guard = ReadOnlyGuard(WriteTripwire())
        with self.assertRaises(PermissionError):
            guard.query('INSERT INTO paper_positions VALUES(1)')
        with self.assertRaises(PermissionError):
            guard.batch([('DELETE FROM paper_positions', ())])
        # Full report against a tripwire: sections fail isolated,
        # no write is ever attempted.
        report = build_report(WriteTripwire(), '2027-01-04',
                              inputs={'top_picks': [],
                                      'ledger': [], 'fills': []})
        self.assertTrue(report['read_only'])
        self.assertIn('sections', report)

    def test_endpoint_shape_and_failure_isolation(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'realmoney_latest.json'
            code, payload = latest_payload(path)
            self.assertEqual(code, 404)
            self.assertIsNone(payload['generated_at'])
            conn = sqlite3.connect(':memory:')
            report = build_report(conn, '2027-01-04',
                                  inputs={'top_picks': [],
                                          'ledger': [],
                                          'fills': []})
            write_report(report, path)
            code, payload = latest_payload(path)
            self.assertEqual(code, 200)
            self.assertEqual(payload['status'], 'ok')
            self.assertTrue(payload['generated_at'])
            self.assertTrue(payload['generated_at_ist']
                            .endswith('IST'))
            for section in ('no_trade_gate_next_session',
                            'exit_risk_top_picks', 'go_no_go',
                            'shadow_tracker', 'fill_log'):
                self.assertIn(section,
                              payload['report']['sections'])

    def test_render_failure_isolation_helper(self):
        import render_jobs as rj

        def boom(name):
            raise RuntimeError('child exploded')

        out = rj.run_realmoney_job_isolated(boom)
        self.assertEqual(out['exit_code'], 1)
        self.assertIn('realmoney_report_failed',
                      out['report_error'])
        argv = rj.realmoney_argv('python3', REPO,
                                 __import__('datetime').date(
                                     2027, 1, 4))
        self.assertTrue(argv[1].endswith(
            'realmoney/evening_report.py'))


if __name__ == '__main__':
    unittest.main()
