"""Tests for the I22 delivery helper (brief 5 Dec 2026: trim the support agent).

One small, tested module that can actually send a short alert to a human,
with persistent dedupe in support_alert_deliveries. No real HTTP in any
test: the transport is injected. Only obvious fake secrets are used
('test-topic', 'fake-token', 'fake-chat').
"""
import os
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import support_agent as sa
import i22_alert

NS = 'paper_v2'
DAY = '2026-12-04'
NEXT_DAY = '2026-12-05'


def _finding(detector='fyers_auth_or_budget_block',
             correlation_id='fyers_auth_or_budget_block:2026-12-04',
             session_day=DAY, severity='SEV1', finding_id='fid-auth-1',
             status='OPEN', details=None):
    return {
        'finding_id': finding_id,
        'detector': detector,
        'correlation_id': correlation_id,
        'session_day': session_day,
        'severity': severity,
        'status': status,
        'details': details or {
            'reasons': ['auth_circuit_open_30min'],
            'count': 1,
        },
    }


class FakeTransport:
    """Records (channel, message, target) calls; returns True, or raises
    the configured sequence of errors first."""

    def __init__(self, failures=0, error=None):
        self.calls = []
        self.failures = failures
        self.error = error or RuntimeError('fake transport down')

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target)))
        if self.failures > 0:
            self.failures -= 1
            raise self.error
        return True


class DeliveryTests(unittest.TestCase):
    def setUp(self):
        # The in-memory delivery state is process-global: reset it
        # per test so tests stay independent (each uses a fresh DB).
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.env = {
            'ALERT_CHANNEL': 'ntfy',
            'NTFY_TOPIC': 'test-topic',
        }

    def tearDown(self):
        self.db.close()

    def _deliveries(self, status=None):
        sql = 'SELECT * FROM support_alert_deliveries WHERE namespace=?'
        args = [NS]
        if status is not None:
            sql += ' AND status=?'
            args.append(status)
        return self.db.query(sql, tuple(args))

    def test_unconfigured_env_no_http_no_exception(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env={}, transport=transport)
        self.assertEqual(res['status'], 'unconfigured')
        self.assertFalse(res['delivered'])
        self.assertEqual(transport.calls, [])
        self.assertEqual(self._deliveries(), [])

    def test_off_channel_no_http(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(),
            env={'ALERT_CHANNEL': 'off', 'NTFY_TOPIC': 'test-topic'},
            transport=transport)
        self.assertEqual(res['status'], 'unconfigured')
        self.assertFalse(res['delivered'])
        self.assertEqual(transport.calls, [])

    def test_ntfy_called_with_topic_from_env_and_short_body(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport)
        self.assertTrue(res['delivered'])
        self.assertEqual(res['status'], 'delivered')
        self.assertEqual(len(transport.calls), 1)
        channel, message, target = transport.calls[0]
        self.assertEqual(channel, 'ntfy')
        self.assertEqual(target['topic'], 'test-topic')
        self.assertIn('SEV1', message)
        self.assertIn('fyers_auth_or_budget_block', message)
        self.assertIn(DAY, message)
        self.assertIn('auth_circuit_open_30min', message)
        self.assertLessEqual(len(message), 280)

    def test_ntfy_default_when_topic_set_and_no_channel(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(),
            env={'NTFY_TOPIC': 'test-topic'}, transport=transport)
        self.assertTrue(res['delivered'])
        self.assertEqual(transport.calls[0][0], 'ntfy')

    def test_telegram_called_when_channel_telegram(self):
        transport = FakeTransport()
        env = {'ALERT_CHANNEL': 'telegram',
               'TELEGRAM_BOT_TOKEN': 'fake-token',
               'TELEGRAM_CHAT_ID': 'fake-chat'}
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport)
        self.assertTrue(res['delivered'])
        channel, message, target = transport.calls[0]
        self.assertEqual(channel, 'telegram')
        self.assertEqual(target['chat_id'], 'fake-chat')
        self.assertIn('SEV1', message)

    def test_first_delivers_once_140_repeats_zero_more_fresh_state(self):
        transport = FakeTransport()
        finding = _finding()
        first = i22_alert.send_alert(
            self.db, NS, finding, env=self.env, transport=transport)
        self.assertTrue(first['delivered'])
        # 140 more attempts, as if 140 restarts each ran the cycle again.
        # The in-memory sent set blocks the repeats here; the delivery
        # table is the guard for a fresh process (it reads the row).
        for _ in range(140):
            res = i22_alert.send_alert(
                self.db, NS, finding, env=self.env, transport=transport)
            self.assertFalse(res['delivered'])
            self.assertEqual(res['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(self._deliveries(status='delivered')), 1)

    def test_different_detector_or_next_day_may_deliver_again(self):
        transport = FakeTransport()
        self.assertTrue(i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env,
            transport=transport)['delivered'])
        other = _finding(detector='worker_down',
                         correlation_id='worker_down:2026-12-04',
                         finding_id='fid-worker-1',
                         details={'first_check': '09:17:00'})
        self.assertTrue(i22_alert.send_alert(
            self.db, NS, other, env=self.env,
            transport=transport)['delivered'])
        next_day = _finding(
            correlation_id='fyers_auth_or_budget_block:2026-12-05',
            session_day=NEXT_DAY, finding_id='fid-auth-2')
        self.assertTrue(i22_alert.send_alert(
            self.db, NS, next_day, env=self.env,
            transport=transport)['delivered'])
        self.assertEqual(len(transport.calls), 3)
        self.assertEqual(len(self._deliveries(status='delivered')), 3)

    def test_sev3_not_delivered(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(severity='SEV3'), env=self.env,
            transport=transport)
        self.assertEqual(res['status'], 'skipped')
        self.assertFalse(res['delivered'])
        self.assertEqual(transport.calls, [])

    def test_transport_failure_recorded_and_later_cycle_retries(self):
        transport = FakeTransport(failures=2)
        # The first attempt fails at 09:15; the later cycle is 30 min
        # later, past the 10-minute retry backoff, so it may retry.
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        # One retry inside the call (2 attempts), both failed.
        self.assertEqual(res['status'], 'failed')
        self.assertFalse(res['delivered'])
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(self._deliveries(status='failed')), 1)
        # A later cycle retries until one success is stored.
        res2 = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:45:00+05:30')
        self.assertTrue(res2['delivered'])
        self.assertEqual(len(self._deliveries(status='delivered')), 1)

    def test_retry_success_after_first_failure_is_delivered_once(self):
        # First send fails, the retry succeeds: the alert is delivered,
        # not recorded 'failed', and the next cycle sends nothing.
        transport = FakeTransport(failures=1)
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport)
        self.assertEqual(res['status'], 'delivered')
        self.assertTrue(res['delivered'])
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(self._deliveries(status='delivered')), 1)
        self.assertEqual(self._deliveries(status='failed'), [])
        res2 = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport)
        self.assertEqual(res2['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 2)

    def test_transport_failure_does_not_raise(self):
        transport = FakeTransport(failures=10)
        try:
            res = i22_alert.send_alert(
                self.db, NS, _finding(), env=self.env, transport=transport)
        except Exception as ex:  # pragma: no cover - must not happen
            self.fail('send_alert raised %r' % (ex,))
        self.assertEqual(res['status'], 'failed')

    def test_secrets_not_in_returned_logs_or_exceptions(self):
        transport = FakeTransport(
            failures=2,
            error=RuntimeError('boom test-topic fake-token fake-chat'))
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env={
                'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic',
                'TELEGRAM_BOT_TOKEN': 'fake-token',
                'TELEGRAM_CHAT_ID': 'fake-chat'},
            transport=transport)
        self.assertEqual(res['status'], 'failed')
        blob = str(res)
        self.assertNotIn('test-topic', blob)
        self.assertNotIn('fake-token', blob)
        self.assertNotIn('fake-chat', blob)
        rows = self._deliveries(status='failed')
        self.assertEqual(len(rows), 1)
        self.assertNotIn('test-topic', rows[0].get('error') or '')
        self.assertNotIn('fake-token', rows[0].get('error') or '')

    def test_deliver_open_findings_only_sev1_sev2(self):
        transport = FakeTransport()
        findings = [
            _finding(),
            _finding(detector='worker_down',
                     correlation_id='worker_down:2026-12-04',
                     finding_id='fid-worker-1', severity='SEV2',
                     details={'first_check': '09:17:00'}),
            _finding(detector='quote_batch_failed',
                     correlation_id='quote_batch_failed:2026-12-04',
                     finding_id='fid-quote-1', severity='SEV3',
                     details={}),
            _finding(detector='eod_missed',
                     correlation_id='eod_missed:2026-12-04',
                     finding_id='fid-eod-1', severity='SEV1',
                     status='RESOLVED', details={}),
        ]
        results = i22_alert.deliver_open_findings(
            self.db, NS, DAY, findings, env=self.env, transport=transport)
        delivered = [r for r in results if r['delivered']]
        self.assertEqual(len(delivered), 2)
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(
            {r['detector'] for r in delivered},
            {'fyers_auth_or_budget_block', 'worker_down'})

    def test_alert_counts(self):
        transport = FakeTransport()
        counts0 = i22_alert.alert_counts(self.db, NS)
        self.assertEqual(counts0['alerts_sent_total'], 0)
        self.assertIsNone(counts0['last_alert_at'])
        i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        counts = i22_alert.alert_counts(self.db, NS)
        self.assertEqual(counts['alerts_sent_total'], 1)
        self.assertEqual(counts['last_alert_at'], '2026-12-04T09:15:00+05:30')

    def test_dedupe_key_shape(self):
        key = i22_alert.dedupe_key(
            NS, DAY, 'fyers_auth_or_budget_block',
            'fyers_auth_or_budget_block:2026-12-04')
        self.assertIn(NS, key)
        self.assertIn(DAY, key)
        self.assertIn('fyers_auth_or_budget_block', key)


class _ReadsFailDB:
    """Reads fail (Turso down), writes still work."""

    def __init__(self, inner):
        self.inner = inner

    def query(self, sql, args=()):
        raise RuntimeError('fake turso read down')

    def batch(self, statements):
        return self.inner.batch(statements)


class _DeadDB:
    """Reads and writes both fail (Turso fully down)."""

    def query(self, sql, args=()):
        raise RuntimeError('fake turso down')

    def batch(self, statements):
        raise RuntimeError('fake turso down')


class Phase1DeliveryTests(unittest.TestCase):
    """Phase 1 alert path: memory dedupe, throttle, reminders, RESOLVED,
    sending when Turso is down, and redaction of DB URLs and tokens."""

    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.env = {
            'ALERT_CHANNEL': 'ntfy',
            'NTFY_TOPIC': 'test-topic',
        }

    def tearDown(self):
        self.db.close()

    def test_memory_dedupe_when_db_reads_fail(self):
        # The delivery table cannot be read (Turso down), but the
        # first send still records and the second is deduped in
        # memory, not re-sent.
        db = _ReadsFailDB(self.db)
        transport = FakeTransport()
        first = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertTrue(first['delivered'])
        second = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:16:00+05:30')
        self.assertEqual(second['status'], 'already_delivered')
        self.assertFalse(second['delivered'])
        self.assertEqual(len(transport.calls), 1)
        rows = self.db.query(
            "SELECT * FROM support_alert_deliveries WHERE namespace=?",
            (NS,))
        self.assertEqual(len(rows), 1)

    def test_send_succeeds_when_db_fully_down(self):
        # Even when the delivery table cannot be read OR written, the
        # alert still goes out; the result says so and names the
        # record failure. A second cycle is deduped in memory.
        db = _DeadDB()
        transport = FakeTransport()
        res = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertTrue(res['delivered'])
        self.assertIn('record_error', res)
        second = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:16:00+05:30')
        self.assertEqual(second['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 1)

    def test_throttle_three_failures_per_hour_with_backoff(self):
        transport = FakeTransport(failures=10)
        t0 = '2026-12-04T09:15:00+05:30'
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now=t0)
        self.assertEqual(res['status'], 'failed')
        # One minute later: inside the 10-minute backoff, no send.
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:16:00+05:30')
        self.assertEqual(res['status'], 'throttled')
        self.assertEqual(len(transport.calls), 2)
        # 11 and 22 minutes later: past the backoff, two more failures.
        for at in ('2026-12-04T09:26:00+05:30',
                   '2026-12-04T09:37:00+05:30'):
            res = i22_alert.send_alert(
                self.db, NS, _finding(), env=self.env, transport=transport,
                now=at)
            self.assertEqual(res['status'], 'failed')
        self.assertEqual(len(transport.calls), 6)
        # 33 minutes later: 3 failures in the hour, throttled.
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:48:00+05:30')
        self.assertEqual(res['status'], 'throttled')
        self.assertEqual(len(transport.calls), 6)
        # 70 minutes after the first failure it aged out: retry allowed.
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T10:25:00+05:30')
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(len(transport.calls), 8)

    def test_reminder_sev1_every_two_hours(self):
        transport = FakeTransport()
        env = {**self.env, 'ALERT_REMINDERS_ENABLED': '1'}
        first = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertTrue(first['delivered'])
        self.assertFalse(first['reminder'])
        one_hour = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T10:15:00+05:30')
        self.assertEqual(one_hour['status'], 'already_delivered')
        reminder = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T11:16:00+05:30')
        self.assertTrue(reminder['delivered'])
        self.assertTrue(reminder['reminder'])
        self.assertIn('REMINDER', transport.calls[-1][1])
        self.assertEqual(len(transport.calls), 2)
        # The reminder resets the clock: one minute later, no re-send.
        again = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T11:17:00+05:30')
        self.assertEqual(again['status'], 'already_delivered')

    def test_reminder_sev2_every_four_hours(self):
        transport = FakeTransport()
        env = {**self.env, 'ALERT_REMINDERS_ENABLED': '1'}
        sev2 = _finding(detector='worker_down',
                        correlation_id='worker_down:2026-12-04',
                        finding_id='fid-worker-1', severity='SEV2',
                        details={'first_check': '09:17:00'})
        first = i22_alert.send_alert(
            self.db, NS, sev2, env=env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertTrue(first['delivered'])
        two_hours = i22_alert.send_alert(
            self.db, NS, sev2, env=env, transport=transport,
            now='2026-12-04T11:15:00+05:30')
        self.assertEqual(two_hours['status'], 'already_delivered')
        reminder = i22_alert.send_alert(
            self.db, NS, sev2, env=env, transport=transport,
            now='2026-12-04T13:16:00+05:30')
        self.assertTrue(reminder['delivered'])
        self.assertTrue(reminder['reminder'])
        self.assertEqual(len(transport.calls), 2)

    def test_resolved_sent_once_after_alert(self):
        transport = FakeTransport()
        alert = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertTrue(alert['delivered'])
        resolved = _finding(status='RESOLVED')
        results = i22_alert.deliver_resolved_findings(
            self.db, NS, DAY, [resolved], env=self.env,
            transport=transport, now='2026-12-04T09:45:00+05:30')
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['delivered'])
        self.assertEqual(results[0]['status'], 'delivered')
        self.assertIn('RESOLVED', transport.calls[-1][1])
        self.assertTrue(
            results[0]['dedupe_key'].endswith('|resolved'))
        # A second cycle does not re-send the RESOLVED message.
        again = i22_alert.deliver_resolved_findings(
            self.db, NS, DAY, [resolved], env=self.env,
            transport=transport, now='2026-12-04T10:15:00+05:30')
        self.assertEqual(again[0]['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 2)

    def test_resolved_skipped_when_never_alerted(self):
        transport = FakeTransport()
        resolved = _finding(status='RESOLVED')
        results = i22_alert.deliver_resolved_findings(
            self.db, NS, DAY, [resolved], env=self.env,
            transport=transport, now='2026-12-04T09:45:00+05:30')
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['status'], 'skipped')
        self.assertEqual(transport.calls, [])

    def test_resolved_sent_when_db_down_but_memory_has_alert(self):
        db = _DeadDB()
        transport = FakeTransport()
        alert = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertTrue(alert['delivered'])
        resolved = _finding(status='RESOLVED')
        results = i22_alert.deliver_resolved_findings(
            db, NS, DAY, [resolved], env=self.env,
            transport=transport, now='2026-12-04T09:45:00+05:30')
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['delivered'])
        self.assertEqual(len(transport.calls), 2)

    def test_redact_scrubs_db_url_bearer_jwt_and_tokens(self):
        text = ('read libsql://db-abc.turso.io failed; '
                'Authorization: Bearer abc123XYZ; '
                'jwt eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9'
                '.eyJzdWIiOiIxMjM0NTY3ODkwIn0'
                '.SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c; '
                'token=secret123')
        out = i22_alert._redact(text, {})
        self.assertNotIn('libsql://', out)
        self.assertNotIn('abc123XYZ', out)
        self.assertNotIn('SflKxwRJSMeKKF2QT4fwpMeJf36POk6yJV_adQssw5c', out)
        self.assertNotIn('secret123', out)
        self.assertIn('[redacted-db-url]', out)
        self.assertIn('Bearer [redacted]', out)
        self.assertIn('[redacted-jwt]', out)
        self.assertIn('token=[redacted]', out)
        env = {'TURSO_AUTH_TOKEN': 'fake-turso-token',
               'NTFY_TOPIC': 'test-topic'}
        out = i22_alert._redact(
            'failed with fake-turso-token on test-topic', env)
        self.assertNotIn('fake-turso-token', out)
        self.assertNotIn('test-topic', out)


if __name__ == '__main__':
    unittest.main()
