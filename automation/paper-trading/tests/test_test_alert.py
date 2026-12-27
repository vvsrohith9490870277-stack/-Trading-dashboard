"""Tests for POST /admin/test-alert (Telegram delivery proof).

Mocked transport only: no network, no live DB, fake secrets only.
Covers happy path (one telegram send, one delivery row), auth
fail-closed (secret unset 404, wrong secret 403, no row), missing
Telegram config 503, HTTP 429 (no immediate retry, failed row),
idempotency (same correlation same IST day: one send, one row),
telegram-only pinning when other channels are configured, bad
correlation, and no secret in message/response/logs.
"""
import io
import json
import os
import sys
import unittest
import urllib.error
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import i22_alert
import manual_trigger as mt
import support_agent as sa
import test_alert as ta

NS = 'paper_v2'
# 2026-12-26 13:45 IST == 08:15 UTC (Saturday, market closed).
NOW = datetime(2026, 12, 26, 8, 15, tzinfo=timezone.utc)
ADMIN_SECRET = 'fake-admin-secret-26dec'
TOKEN = 'fake-telegram-token-26dec'
CHAT_ID = 'fake-chat-26dec'
ENV = {
    'ALERT_CHANNELS': 'telegram',
    'TELEGRAM_BOT_TOKEN': TOKEN,
    'TELEGRAM_CHAT_ID': CHAT_ID,
    'ADMIN_TRIGGER_SECRET': ADMIN_SECRET,
}


class FakeTransport:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target)))
        if self.error is not None:
            raise self.error
        return True


def _http_429():
    body = json.dumps(
        {'ok': False, 'error_code': 429,
         'description': 'Too Many Requests',
         'parameters': {'retry_after': 120}}).encode()
    return urllib.error.HTTPError(
        'https://api.telegram.org/bot%s/sendMessage' % TOKEN,
        429, 'Too Many Requests',
        {'Retry-After': '120'}, io.BytesIO(body))


class TestAlertTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.sup = SimpleNamespace(store=self.db, namespace=NS)
        self._env_patch = mock.patch.dict(
            os.environ, {'ADMIN_TRIGGER_SECRET': ADMIN_SECRET})
        self._env_patch.start()
        self.addCleanup(self._env_patch.stop)
        self.addCleanup(self.db.close)
        self.sleeps = []

    def _handle(self, body=None, secret=ADMIN_SECRET, env=None,
                transport=None, now=NOW):
        return ta.handle_test_alert(
            self.sup, body, secret,
            env=dict(ENV) if env is None else env,
            transport=transport or FakeTransport(), now=now,
            sleep_fn=self.sleeps.append,
            clock_fn=lambda: 1000.0)

    def _rows(self):
        try:
            return self.db.query(
                'SELECT * FROM support_alert_deliveries'
                ' WHERE namespace=?', (NS,))
        except Exception:
            return []

    def test_happy_one_telegram_send_one_row(self):
        transport = FakeTransport()
        code, payload = self._handle(
            {'correlation_id': 'proof-1'}, transport=transport)
        self.assertEqual(code, 200)
        self.assertEqual(payload['status'], 'delivered')
        self.assertEqual(payload['detector'], 'telegram_test')
        self.assertEqual(payload['correlation_id'], 'proof-1')
        self.assertEqual(payload['session_day'], '2026-12-26')
        self.assertEqual(payload['channel'], 'telegram')
        self.assertTrue(payload['delivered'])
        self.assertEqual(len(transport.calls), 1)
        channel, message, target = transport.calls[0]
        self.assertEqual(channel, 'telegram')
        self.assertIn('TEST alert', message)
        self.assertIn('correlation=proof-1', message)
        self.assertNotIn(TOKEN, message)
        self.assertNotIn(ADMIN_SECRET, message)
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['channel'], 'telegram')
        self.assertEqual(rows[0]['status'], 'delivered')
        self.assertEqual(rows[0]['session_day'], '2026-12-26')
        self.assertIn('telegram_test', rows[0]['dedupe_key'])
        self.assertIn('proof-1', rows[0]['dedupe_key'])

    def test_generated_correlation_is_unique(self):
        t1, t2 = FakeTransport(), FakeTransport()
        code1, p1 = self._handle({}, transport=t1)
        i22_alert._reset_delivery_state()
        code2, p2 = self._handle({}, transport=t2)
        self.assertEqual((code1, code2), (200, 200))
        self.assertNotEqual(p1['correlation_id'],
                            p2['correlation_id'])
        self.assertEqual(len(self._rows()), 2)

    def test_secret_unset_404_no_send_no_row(self):
        transport = FakeTransport()
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('ADMIN_TRIGGER_SECRET', None)
            code, payload = self._handle(
                {'correlation_id': 'x'}, transport=transport)
        self.assertEqual(code, 404)
        self.assertEqual(transport.calls, [])
        self.assertEqual(self._rows(), [])

    def test_wrong_secret_403_no_send_no_row_no_secret_log(self):
        transport = FakeTransport()
        out = io.StringIO()
        with redirect_stdout(out):
            code, payload = self._handle(
                {'correlation_id': 'x'}, secret='wrong-secret-value',
                transport=transport)
        self.assertEqual(code, 403)
        self.assertEqual(payload['reason'], 'bad_secret')
        self.assertEqual(transport.calls, [])
        self.assertEqual(self._rows(), [])
        self.assertNotIn('wrong-secret-value', out.getvalue())
        self.assertNotIn(ADMIN_SECRET, out.getvalue())

    def test_missing_telegram_config_503_no_send(self):
        for env in ({'ALERT_CHANNELS': 'telegram'},
                    {'TELEGRAM_BOT_TOKEN': TOKEN},
                    {'TELEGRAM_CHAT_ID': CHAT_ID},
                    {'ALERT_CHANNELS': 'ntfy',
                     'NTFY_TOPIC': 'fake-topic'}):
            i22_alert._reset_delivery_state()
            transport = FakeTransport()
            code, payload = self._handle(
                {'correlation_id': 'x'}, env=env,
                transport=transport)
            self.assertEqual(code, 503, env)
            self.assertEqual(payload['reason'],
                             'telegram_unconfigured')
            self.assertEqual(transport.calls, [])
        self.assertEqual(self._rows(), [])

    def test_telegram_only_even_with_other_channels(self):
        env = dict(ENV, ALERT_CHANNELS='telegram,resend,ntfy',
                   RESEND_API_KEY='fake-resend-key',
                   RESEND_TO='fake@example.invalid',
                   NTFY_TOPIC='fake-topic')
        transport = FakeTransport()
        code, payload = self._handle(
            {'correlation_id': 'only-tg'}, env=env,
            transport=transport)
        self.assertEqual(code, 200)
        self.assertEqual([c[0] for c in transport.calls],
                         ['telegram'])
        self.assertEqual(len(self._rows()), 1)

    def test_http_429_no_retry_failed_row_502(self):
        transport = FakeTransport(error=_http_429())
        code, payload = self._handle(
            {'correlation_id': 'rate-limited'},
            transport=transport)
        self.assertEqual(code, 502)
        self.assertEqual(payload['status'], 'failed')
        self.assertFalse(payload['delivered'])
        # 4xx: exactly one attempt, no immediate retry.
        self.assertEqual(len(transport.calls), 1)
        self.assertIn('429', payload['error'])
        self.assertNotIn(TOKEN, payload['error'])
        rows = self._rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['status'], 'failed')
        self.assertIn('429', rows[0]['error'])
        self.assertNotIn(TOKEN, rows[0]['error'])
        # Repeat inside the 4xx throttle window: 429, no send.
        transport2 = FakeTransport()
        code2, payload2 = self._handle(
            {'correlation_id': 'rate-limited'},
            transport=transport2,
            now=NOW + timedelta(minutes=5))
        self.assertEqual(code2, 429)
        self.assertEqual(payload2['status'], 'throttled')
        self.assertEqual(transport2.calls, [])
        self.assertEqual(len(self._rows()), 1)

    def test_idempotent_same_correlation_same_day(self):
        transport = FakeTransport()
        code1, p1 = self._handle({'correlation_id': 'same'},
                                 transport=transport)
        code2, p2 = self._handle({'correlation_id': 'same'},
                                 transport=transport,
                                 now=NOW + timedelta(hours=1))
        self.assertEqual((code1, code2), (200, 200))
        self.assertEqual(p1['status'], 'delivered')
        self.assertEqual(p2['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(self._rows()), 1)
        # Restart guard: memory cleared, table dedupe still holds.
        i22_alert._reset_delivery_state()
        code3, p3 = self._handle({'correlation_id': 'same'},
                                 transport=transport,
                                 now=NOW + timedelta(hours=2))
        self.assertEqual(code3, 200)
        self.assertEqual(p3['status'], 'already_delivered')
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(len(self._rows()), 1)

    def test_bad_correlation_400_no_send(self):
        for bad in ('has space', 'semi;colon', 'x' * 65, ''):
            transport = FakeTransport()
            code, payload = self._handle(
                {'correlation_id': bad}, transport=transport)
            self.assertEqual(code, 400, bad)
            self.assertEqual(transport.calls, [])
        self.assertEqual(self._rows(), [])

    def test_transport_error_secrets_scrubbed_everywhere(self):
        error = RuntimeError(
            'boom token=%s admin=%s chat=%s'
            % (TOKEN, ADMIN_SECRET, CHAT_ID))
        transport = FakeTransport(error=error)
        out = io.StringIO()
        with redirect_stdout(out):
            code, payload = self._handle(
                {'correlation_id': 'leak-check'},
                transport=transport)
        self.assertEqual(code, 502)
        blob = json.dumps(payload) + out.getvalue()
        for secret in (TOKEN, ADMIN_SECRET, CHAT_ID):
            self.assertNotIn(secret, blob)
        for row in self._rows():
            for secret in (TOKEN, ADMIN_SECRET, CHAT_ID):
                self.assertNotIn(secret, str(row.get('error') or ''))

    def test_ist_session_day_boundary(self):
        # 2026-12-26 19:00 UTC == 2026-12-27 00:30 IST.
        transport = FakeTransport()
        code, payload = self._handle(
            {'correlation_id': 'ist-boundary'},
            transport=transport,
            now=datetime(2026, 12, 26, 19, 0,
                         tzinfo=timezone.utc))
        self.assertEqual(code, 200)
        self.assertEqual(payload['session_day'], '2026-12-27')


if __name__ == '__main__':
    unittest.main()
