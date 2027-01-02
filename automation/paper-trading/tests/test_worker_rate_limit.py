"""WP-5 SM-6 quote rate-limit cooloff and SM-10 late-wake scan_missed.

SM-6 (14 Dec 2026: 31 quote_batch_failed in 16 minutes): the 180 s
rate-limit cooloff was capped to worker_backoff_max_seconds (30 s) in automation.worker, so
the worker retried every poll through the outage. These tests pin:

- a simulated rate-limit failure waits at least the full cooloff before
  the next quote request (monitor cycle);
- one worker_failure finding per outage (repeats suppressed until a
  cycle succeeds), and the support-agent episode detector folds repeated
  quote_batch_failed events into one open finding;
- the heartbeat keeps refreshing during the cooloff, in chunks shorter
  than the backoff stale budget, so the supervisor never kills a worker
  that is correctly cooling off;
- non-rate-limit failures keep the bounded worker backoff.

SM-10: a simulated late wake (service asleep through the 08:45 scan
slot, first monitor checks at 09:15, no scan) produces a scan_missed
finding from the existing support-agent detector. The second wake
pinger itself is documented in docs/render-keepalive.md; VVS adds it.
"""
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import test_engine as fixtures
import engine as e
import automation as a

T = fixtures.T


class WorkerRateLimitTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def cooloff(self):
        return int(e.CFG['market_data']['rate_limit_backoff_seconds'])

    def test_next_quote_request_at_least_cooloff_after_rate_limit(self):
        events = []

        def monitor(db, api):
            events.append(('monitor', None))
            raise RuntimeError('market_data_rate_limit')

        with patch.object(e, 'monitor', side_effect=monitor):
            a.worker(e, self.db,
                     sleep=lambda d: events.append(('sleep', d)),
                     max_polls=3, api_factory=lambda: object())
        # Sleep total between consecutive monitor cycles (quote requests).
        gaps, slept = [], 0
        for kind, value in events:
            if kind == 'sleep':
                slept += value
            elif slept or gaps:
                gaps.append(slept)
                slept = 0
        self.assertEqual(len(gaps), 2)
        for gap in gaps:
            self.assertGreaterEqual(gap, self.cooloff())
        # The final poll also sleeps the full cooloff.
        self.assertGreaterEqual(slept, self.cooloff())

    def _gaps(self, outcomes):
        events = []
        polls = len(outcomes)

        def monitor(db, api):
            events.append(('monitor', None))
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(e, 'monitor', side_effect=monitor), \
                patch.object(e, 'pnl', return_value={}):
            a.worker(e, self.db,
                     sleep=lambda d: events.append(('sleep', d)),
                     max_polls=polls,
                     api_factory=lambda: object())
        gaps, slept = [], 0
        for kind, value in events:
            if kind == 'sleep':
                slept += value
            elif slept or gaps:
                gaps.append(slept)
                slept = 0
        return gaps

    def test_b12_first_retry_inside_staleness_then_escalates(self):
        # B12 (1 Jan: fails 09:32:14/09:35:17/09:38:20, completed gap
        # 640 s): flat 180 s cooloff guarantees a >90 s staleness gap.
        # First retry waits out the per-minute window (config
        # rate_limit_backoff_seconds) inside worker_stale_seconds;
        # sustained 429s escalate 120/240 so request rate still falls.
        gaps = self._gaps([RuntimeError('market_data_rate_limit')] * 4)
        backoff = int(e.CFG['market_data']['rate_limit_backoff_seconds'])
        self.assertEqual(gaps, [backoff, 120, 240])
        self.assertLess(gaps[0], e.CFG['worker_stale_seconds'])

    def test_b12_burst_recovers_within_staleness(self):
        gaps = self._gaps([RuntimeError('market_data_rate_limit'),
                           {'status': 'ok'}])
        self.assertEqual(len(gaps), 1)
        self.assertLess(gaps[0], e.CFG['worker_stale_seconds'])

    def test_one_worker_failure_finding_per_outage(self):
        with patch.object(e, 'monitor',
                          side_effect=RuntimeError('market_data_rate_limit')):
            a.worker(e, self.db, sleep=lambda _: None, max_polls=3,
                     api_factory=lambda: object())
        rows = self.db.query(
            "SELECT event_type FROM paper_events WHERE namespace=?"
            " AND event_type='worker_failure'", (e.NS,))
        self.assertEqual(len(rows), 1)
        # Every failed cycle is still recorded as a monitor_check.
        checks = self.db.query(
            "SELECT event_type FROM paper_events WHERE namespace=?"
            " AND event_type='monitor_check'", (e.NS,))
        self.assertEqual(len(checks), 3)

    def test_new_outage_after_success_reports_again(self):
        outcomes = [RuntimeError('market_data_rate_limit'),
                    RuntimeError('market_data_rate_limit'),
                    {'status': 'ok'},
                    RuntimeError('market_data_rate_limit')]

        def monitor(db, api):
            outcome = outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

        with patch.object(e, 'monitor', side_effect=monitor), \
                patch.object(e, 'pnl', return_value={}):
            a.worker(e, self.db, sleep=lambda _: None, max_polls=4,
                     api_factory=lambda: object())
        rows = self.db.query(
            "SELECT event_type FROM paper_events WHERE namespace=?"
            " AND event_type='worker_failure'", (e.NS,))
        self.assertEqual(len(rows), 2)

    def test_heartbeat_stays_fresh_during_cooloff(self):
        beats = []
        real = a.heartbeat

        def record(e_, db, status, **detail):
            beats.append((status, detail))
            real(e_, db, status, **detail)

        delays = []
        with patch.object(a, 'heartbeat', side_effect=record), \
                patch.object(e, 'monitor',
                             side_effect=RuntimeError(
                                 'market_data_rate_limit')):
            a.worker(e, self.db, sleep=delays.append, max_polls=1,
                     api_factory=lambda: object())
        self.assertGreaterEqual(sum(delays), self.cooloff())
        # No single sleep chunk can age the heartbeat past its stale
        # budget, and the backoff heartbeat is refreshed between chunks.
        self.assertLess(max(delays),
                        e.CFG['backoff_heartbeat_stale_seconds'])
        backoff_beats = [d for status, d in beats if status == 'backoff']
        self.assertGreaterEqual(len(backoff_beats), len(delays))
        remaining = [d['cooloff_remaining_seconds'] for d in backoff_beats
                     if 'cooloff_remaining_seconds' in d]
        self.assertTrue(remaining)
        self.assertEqual(remaining, sorted(remaining, reverse=True))
        self.assertFalse(a.heartbeat_is_stale(
            e, a.health(e, self.db)['heartbeat']))

    def test_non_rate_limit_backoff_still_bounded(self):
        delays = []
        with patch.object(e, 'monitor',
                          side_effect=RuntimeError(
                              'market_data_transport_failed')):
            a.worker(e, self.db, sleep=delays.append, max_polls=3,
                     api_factory=lambda: object())
        cap = int(e.CFG['worker_backoff_max_seconds'])
        self.assertEqual(len(delays), 3)
        self.assertTrue(all(0 < d <= cap for d in delays))


class SupportEpisodeTests(unittest.TestCase):
    """Finding-level behaviour via the existing support-agent detector."""

    def setUp(self):
        import test_render_support_agent as rsa
        import render_state as rs
        self.rsa = rsa
        self.tmp = tempfile.TemporaryDirectory()
        self.store = rs.SqliteStore(os.path.join(self.tmp.name, 's.sqlite'))
        for stmt in rsa.PAPER_TABLES:
            self.store.execute(stmt, ())

    def tearDown(self):
        self.store.close()
        self.tmp.cleanup()

    def _cycle(self, when):
        import support_agent_render as sar
        agent = sar.Agent(self.store, self.rsa.NS, self.rsa.CONFIG)
        state = agent.cycle(when)
        self.assertIsNone(state['last_error'])
        # support_findings is append-only: one finding has one row per
        # status transition. Keep the highest status_seq per finding_id.
        rows = self.store.execute(
            'SELECT finding_id, status_seq, detector, severity, status'
            ' FROM support_findings WHERE session_day=?', ('2026-11-23',))
        latest = {}
        for r in rows:
            if (r['finding_id'] not in latest
                    or r['status_seq'] > latest[r['finding_id']]['status_seq']):
                latest[r['finding_id']] = r
        return sorted((r['detector'], r['severity'], r['status'])
                      for r in latest.values())

    def _monitor_checks(self, start, end):
        rsa = self.rsa
        t, i = start, 0
        while t <= end:
            rsa._event(self.store, f'mon-{i}', 'monitor_completed',
                       t.isoformat())
            t += timedelta(minutes=1)
            i += 1

    def test_repeated_quote_failures_one_open_finding(self):
        rsa = self.rsa
        rsa._event(self.store, 'scan-start', 'scan_started',
                   '2026-11-23T08:45:00+05:30')
        rsa._event(self.store, 'scan-done', 'scan_completed',
                   '2026-11-23T08:50:00+05:30')
        ist = rsa.IST
        self._monitor_checks(datetime(2026, 11, 23, 9, 15, tzinfo=ist),
                             datetime(2026, 11, 23, 10, 30, tzinfo=ist))
        for i, minute in enumerate((20, 23, 26, 29)):
            rsa._event(
                self.store, f'qf-{i}', 'quote_batch_failed',
                f'2026-11-23T09:{minute}:00+05:30',
                data={'error_code': 'market_data_rate_limit',
                      'duration_ms': 120})
            # _event writes outcome ok; the detector keys on event_type.
        detectors = self._cycle(rsa.MONDAY_1030)
        quote = [d for d in detectors if d[0] == 'quote_batch_failed']
        self.assertEqual(len(quote), 1)
        self.assertEqual(quote[0][2], 'OPEN')

    def test_late_wake_no_scan_gives_scan_missed(self):
        # SM-10: service asleep through the 08:45 scan slot (catch-up
        # ends ~09:15); first monitor checks at 09:15, no scan events.
        rsa = self.rsa
        self._monitor_checks(datetime(2026, 11, 23, 9, 15, tzinfo=rsa.IST),
                             datetime(2026, 11, 23, 10, 30, tzinfo=rsa.IST))
        detectors = self._cycle(rsa.MONDAY_1030)
        self.assertIn(('scan_missed', 'SEV1', 'OPEN'), detectors)


if __name__ == '__main__':
    unittest.main()
