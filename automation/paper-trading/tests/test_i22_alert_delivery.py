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
        # The helper holds no in-memory dedupe state, so even a fresh
        # import / fresh caller against the same table must not re-send.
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
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport)
        # One retry inside the call (2 attempts), both failed.
        self.assertEqual(res['status'], 'failed')
        self.assertFalse(res['delivered'])
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual(len(self._deliveries(status='failed')), 1)
        # A later cycle retries until one success is stored.
        res2 = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport)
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


if __name__ == '__main__':
    unittest.main()
