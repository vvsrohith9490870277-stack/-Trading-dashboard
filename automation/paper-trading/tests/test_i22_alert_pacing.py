"""Tests for WP-1 alert pacing/aggregation (Sprint W51, 15 Dec 2026).

Telegram main, Resend email backup, ntfy kept working. One aggregated
message per cycle for a batch of findings, at least 5 s between sends,
no immediate retry on 4xx, a 429 stores the error code/body and
Retry-After and backs off at least Retry-After (retry at most once per
hour after a 4xx failure). No real HTTP: transport, clock and sleep are
injected fakes. Only obvious fake secrets are used.
"""
import io
import unittest
import urllib.error
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import support_agent as sa
import i22_alert
import render_health as rh
import support_agent_render as sar

NS = 'paper_v2'
DAY = '2026-12-15'
NOW = '2026-12-15T09:15:00+05:30'

TELEGRAM_ENV = {
    'ALERT_CHANNEL': 'telegram',
    'TELEGRAM_BOT_TOKEN': 'fake-token',
    'TELEGRAM_CHAT_ID': 'fake-chat',
    'RESEND_API_KEY': 'fake-resend-key-1234',
    'RESEND_TO': 'owner@example.com',
}


def _finding(n, severity='SEV2', status='OPEN'):
    return {
        'finding_id': 'fid-%d' % n,
        'detector': 'detector_%d' % n,
        'correlation_id': 'detector_%d:%s' % (n, DAY),
        'session_day': DAY,
        'severity': severity,
        'status': status,
        'details': {'reason': 'reason_%d' % n},
    }


class FakeClock:
    """Monotonic clock + sleep that advances it; records sleeps."""

    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class TimedTransport:
    """Records (channel, message, target, clock_time) per call."""

    def __init__(self, clock, fail_channels=(), error=None):
        self.calls = []
        self.clock = clock
        self.fail_channels = set(fail_channels)
        self.error = error or RuntimeError('fake transport down')

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target),
                           self.clock.clock()))
        if channel in self.fail_channels:
            raise self.error
        return True


def _http_error(code, body=b'', retry_after=None):
    headers = {}
    if retry_after is not None:
        headers['Retry-After'] = str(retry_after)
    return urllib.error.HTTPError(
        'https://example.invalid/alert', code, 'fake http error',
        headers, io.BytesIO(body))


class PacingTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.clock = FakeClock()

    def tearDown(self):
        self.db.close()

    def _deliveries(self, status=None):
        sql = 'SELECT * FROM support_alert_deliveries WHERE namespace=?'
        args = [NS]
        if status is not None:
            sql += ' AND status=?'
            args.append(status)
        return self.db.query(sql, tuple(args))

    def test_seven_findings_one_aggregated_message_two_requests(self):
        transport = TimedTransport(self.clock)
        findings = [_finding(n) for n in range(7)]
        results = i22_alert.deliver_open_findings(
            self.db, NS, DAY, findings, env=TELEGRAM_ENV,
            transport=transport, now=NOW,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        # At most 2 HTTP requests (telegram + email), >= 5 s apart.
        self.assertEqual(len(transport.calls), 2)
        self.assertEqual([c[0] for c in transport.calls],
                         ['telegram', 'resend'])
        self.assertGreaterEqual(
            transport.calls[1][3] - transport.calls[0][3], 5.0)
        # One aggregated message naming every finding, same on both.
        message = transport.calls[0][1]
        self.assertEqual(message, transport.calls[1][1])
        for n in range(7):
            self.assertIn('detector_%d' % n, message)
        self.assertEqual(len(results), 7)
        self.assertTrue(all(r['delivered'] for r in results))
        # One delivery row per finding per channel.
        self.assertEqual(len(self._deliveries(status='delivered')), 14)

    def test_telegram_failure_falls_back_to_email(self):
        transport = TimedTransport(self.clock,
                                   fail_channels=('telegram',))
        findings = [_finding(n) for n in range(4)]
        results = i22_alert.deliver_open_findings(
            self.db, NS, DAY, findings, env=TELEGRAM_ENV,
            transport=transport, now=NOW,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        channels = [c[0] for c in transport.calls]
        self.assertIn('resend', channels)
        self.assertTrue(all(r['delivered'] for r in results))
        by_channel = {c['channel']: c for c in results[0]['channels']}
        self.assertFalse(by_channel['telegram']['delivered'])
        self.assertTrue(by_channel['resend']['delivered'])
        # Sends stayed paced even across the retry/fallback.
        times = [c[3] for c in transport.calls]
        for earlier, later in zip(times, times[1:]):
            self.assertGreaterEqual(later - earlier, 5.0)

    def test_429_no_immediate_retry_stores_code_and_retry_after(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic'}
        transport = TimedTransport(
            self.clock, fail_channels=('ntfy',),
            error=_http_error(429, b'{"code":42901,"error":"limit"}',
                              retry_after=120))
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now=NOW,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'failed')
        # No immediate retry on 4xx: exactly one HTTP request.
        self.assertEqual(len(transport.calls), 1)
        rows = self._deliveries(status='failed')
        self.assertEqual(len(rows), 1)
        self.assertIn('429', rows[0]['error'])
        self.assertIn('42901', rows[0]['error'])
        self.assertIn('retry_after=120', rows[0]['error'])
        # Retry at most once per hour after a 4xx failure.
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now='2026-12-15T09:45:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'throttled')
        self.assertEqual(len(transport.calls), 1)
        # After the hour, a retry is allowed again.
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now='2026-12-15T10:16:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(len(transport.calls), 2)

    def test_429_backs_off_at_least_retry_after(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic'}
        transport = TimedTransport(
            self.clock, fail_channels=('ntfy',),
            error=_http_error(429, b'{"code":42902}', retry_after=7200))
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now=NOW,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'failed')
        # One hour later is still inside Retry-After=7200.
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now='2026-12-15T10:16:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'throttled')
        self.assertEqual(len(transport.calls), 1)
        res = i22_alert.send_alert(
            self.db, NS, _finding(1, severity='SEV1'), env=env,
            transport=transport, now='2026-12-15T11:16:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(len(transport.calls), 2)

    def test_404_no_immediate_retry(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic'}
        transport = TimedTransport(
            self.clock, fail_channels=('ntfy',),
            error=_http_error(404, b'not found'))
        res = i22_alert.send_alert(
            self.db, NS, _finding(1), env=env, transport=transport,
            now=NOW, sleep_fn=self.clock.sleep,
            clock_fn=self.clock.clock)
        self.assertEqual(res['status'], 'failed')
        self.assertEqual(len(transport.calls), 1)
        self.assertIn('404', self._deliveries(status='failed')[0]['error'])

    def test_sends_paced_at_least_five_seconds_apart(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic'}
        transport = TimedTransport(self.clock)
        for n in (1, 2):
            res = i22_alert.send_alert(
                self.db, NS, _finding(n), env=env,
                transport=transport, now=NOW,
                sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
            self.assertTrue(res['delivered'])
        self.assertEqual(len(transport.calls), 2)
        self.assertGreaterEqual(
            transport.calls[1][3] - transport.calls[0][3], 5.0)

    def test_telegram_is_main_channel_when_unset(self):
        env = {'TELEGRAM_BOT_TOKEN': 'fake-token',
               'TELEGRAM_CHAT_ID': 'fake-chat',
               'NTFY_TOPIC': 'test-topic',
               'RESEND_API_KEY': 'fake-resend-key-1234',
               'RESEND_TO': 'owner@example.com'}
        self.assertEqual(i22_alert.resolve_channels(env),
                         ['telegram', 'resend'])
        # ntfy kept working when it is the only channel configured.
        self.assertEqual(
            i22_alert.resolve_channels({'NTFY_TOPIC': 'test-topic'}),
            ['ntfy'])

    def test_resolved_batch_aggregated(self):
        transport = TimedTransport(self.clock)
        findings = [_finding(n) for n in range(4)]
        i22_alert.deliver_open_findings(
            self.db, NS, DAY, findings, env=TELEGRAM_ENV,
            transport=transport, now=NOW,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        transport.calls.clear()
        resolved = [_finding(n, status='RESOLVED') for n in range(4)]
        results = i22_alert.deliver_resolved_findings(
            self.db, NS, DAY, resolved, env=TELEGRAM_ENV,
            transport=transport, now='2026-12-15T10:15:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(len(transport.calls), 2)
        self.assertIn('RESOLVED', transport.calls[0][1])
        self.assertTrue(all(r['delivered'] for r in results))


class HealthChannelTests(unittest.TestCase):
    """WP-1 item 4: /health shows the configured channel (inside
    the support_agent dict it already carries); unconfigured =
    alerts_status degraded. Top-level status/key set unchanged:
    existing supervisor tests require 'ok' with no alert env."""

    def _snapshot(self, support_agent):
        return rh.build_snapshot(
            mode='live', namespace=NS, active_runner='render',
            lease_held=True,
            lease={'owner_id': 'render:h:1:1', 'epoch': 1},
            worker={'state': 'running', 'pid': 123, 'rss_mb': 200},
            jobs={}, uptime_seconds=60, memory_mb=150,
            support_agent=support_agent)

    def test_health_shows_configured_channel(self):
        import os
        import unittest.mock
        env = {'ALERT_CHANNEL': 'telegram',
               'TELEGRAM_BOT_TOKEN': 'fake-token',
               'TELEGRAM_CHAT_ID': 'fake-chat',
               'RESEND_API_KEY': 'fake-resend-key-1234',
               'RESEND_TO': 'owner@example.com'}
        with unittest.mock.patch.dict(os.environ, env, clear=False):
            state = sar.default_state(enabled=True)
        snap = self._snapshot(state)
        self.assertEqual(snap['status'], 'ok')
        agent = snap['support_agent']
        self.assertTrue(agent['alerts_configured'])
        self.assertEqual(agent['alert_channel'], 'telegram')
        self.assertEqual(agent['alert_channels'],
                         ['telegram', 'resend'])
        self.assertEqual(agent['alerts_status'], 'ok')
        # Names only: no secret value anywhere in the state.
        self.assertNotIn('fake-token', str(agent))
        self.assertNotIn('fake-chat', str(agent))

    def test_health_unconfigured_alerts_degraded(self):
        import os
        import unittest.mock
        clean = {k: v for k, v in os.environ.items()
                 if k not in ('ALERT_CHANNEL', 'NTFY_TOPIC',
                              'TELEGRAM_BOT_TOKEN',
                              'TELEGRAM_CHAT_ID', 'RESEND_API_KEY',
                              'RESEND_TO')}
        with unittest.mock.patch.dict(os.environ, clean, clear=True):
            state = sar.default_state(enabled=True)
        snap = self._snapshot(state)
        agent = snap['support_agent']
        self.assertFalse(agent['alerts_configured'])
        self.assertIsNone(agent['alert_channel'])
        self.assertEqual(agent['alert_channels'], [])
        self.assertEqual(agent['alerts_status'], 'degraded')


if __name__ == '__main__':
    unittest.main()
