"""Tests for the Resend email channel (Good Support Agent, Phase 2).

Resend is a second alert channel alongside ntfy (primary): a finding
goes out over every configured channel at once, with one delivery
row per channel, and the result reports per-channel outcomes. No
real HTTP in any test: the transport is injected, and the one
_default_transport test captures the urllib request. Only obvious
fake secrets are used ('fake-resend-key', 'fake-topic').
"""
import json
import unittest
import unittest.mock
import urllib.request
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import support_agent as sa
import i22_alert

NS = 'paper_v2'
DAY = '2026-12-04'

FAKE_KEY = 'fake-resend-key-1234'
FAKE_TO = 'owner@example.com'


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
    """Records (channel, message, target) calls; fails only the
    channels named in fail_channels, once per call."""

    def __init__(self, fail_channels=(), error=None):
        self.calls = []
        self.fail_channels = set(fail_channels)
        self.error = error or RuntimeError('fake transport down')

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target)))
        if channel in self.fail_channels:
            raise self.error
        return True


class _DeadDB:
    """Reads and writes both fail (Turso fully down)."""

    def query(self, sql, args=()):
        raise RuntimeError('fake turso down')

    def batch(self, statements):
        raise RuntimeError('fake turso down')


class ResendChannelTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.env = {
            'ALERT_CHANNEL': 'ntfy',
            'NTFY_TOPIC': 'test-topic',
            'RESEND_API_KEY': FAKE_KEY,
            'RESEND_TO': FAKE_TO,
        }

    def tearDown(self):
        self.db.close()

    def _deliveries(self, status=None, channel=None):
        sql = 'SELECT * FROM support_alert_deliveries WHERE namespace=?'
        args = [NS]
        if status is not None:
            sql += ' AND status=?'
            args.append(status)
        if channel is not None:
            sql += ' AND channel=?'
            args.append(channel)
        return self.db.query(sql, tuple(args))

    def test_resolve_channels_ntfy_plus_resend(self):
        self.assertEqual(i22_alert.resolve_channels(self.env),
                         ['ntfy', 'resend'])
        self.assertEqual(i22_alert.resolve_channel(self.env), 'ntfy')

    def test_resolve_channels_resend_only(self):
        env = {'RESEND_API_KEY': FAKE_KEY, 'RESEND_TO': FAKE_TO}
        self.assertEqual(i22_alert.resolve_channels(env), ['resend'])
        self.assertEqual(i22_alert.resolve_channel(env), 'resend')

    def test_resolve_channels_off_disables_email_too(self):
        env = {'ALERT_CHANNEL': 'off', 'NTFY_TOPIC': 'test-topic',
               'RESEND_API_KEY': FAKE_KEY, 'RESEND_TO': FAKE_TO}
        self.assertEqual(i22_alert.resolve_channels(env), [])

    def test_resolve_channels_unknown_channel_disables_all(self):
        env = {'ALERT_CHANNEL': 'smoke-signal', 'NTFY_TOPIC': 't',
               'RESEND_API_KEY': FAKE_KEY, 'RESEND_TO': FAKE_TO}
        self.assertEqual(i22_alert.resolve_channels(env), [])

    def test_email_sent_alongside_ntfy_one_row_per_channel(self):
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertTrue(res['delivered'])
        self.assertEqual(res['channel'], 'ntfy')
        self.assertEqual(
            [c['channel'] for c in res['channels']], ['ntfy', 'resend'])
        self.assertTrue(all(c['delivered'] for c in res['channels']))
        channels = [c[0] for c in transport.calls]
        self.assertEqual(channels, ['ntfy', 'resend'])
        rows = self._deliveries(status='delivered')
        self.assertEqual(len(rows), 2)
        self.assertEqual(sorted(r['channel'] for r in rows),
                         ['ntfy', 'resend'])

    def test_resend_only_when_no_primary(self):
        env = {'RESEND_API_KEY': FAKE_KEY, 'RESEND_TO': FAKE_TO}
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertEqual(res['channel'], 'resend')
        self.assertEqual([c[0] for c in transport.calls], ['resend'])
        self.assertEqual(len(self._deliveries(channel='resend')), 1)

    def test_resend_missing_key_no_email_attempt(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic',
               'RESEND_TO': FAKE_TO}
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertEqual([c[0] for c in transport.calls], ['ntfy'])
        self.assertEqual(self._deliveries(channel='resend'), [])

    def test_resend_missing_recipient_no_email_attempt(self):
        env = {'ALERT_CHANNEL': 'ntfy', 'NTFY_TOPIC': 'test-topic',
               'RESEND_API_KEY': FAKE_KEY}
        transport = FakeTransport()
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertEqual([c[0] for c in transport.calls], ['ntfy'])
        self.assertEqual(self._deliveries(channel='resend'), [])

    def test_email_failure_does_not_block_ntfy_and_is_recorded(self):
        transport = FakeTransport(
            fail_channels=('resend',),
            error=RuntimeError('fake resend 500'))
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertTrue(res['delivered'])
        by_channel = {c['channel']: c for c in res['channels']}
        self.assertTrue(by_channel['ntfy']['delivered'])
        self.assertFalse(by_channel['resend']['delivered'])
        self.assertIn('500', by_channel['resend']['error'])
        failed = self._deliveries(status='failed', channel='resend')
        self.assertEqual(len(failed), 1)
        self.assertEqual(len(self._deliveries(channel='ntfy')), 1)

    def test_both_channels_fail_reports_failed(self):
        transport = FakeTransport(
            fail_channels=('ntfy', 'resend'),
            error=RuntimeError('fake all down'))
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'failed')
        self.assertFalse(res['delivered'])
        self.assertIn('fake all down', res['error'])
        self.assertEqual(len(self._deliveries(status='failed')), 2)

    def test_email_error_redacts_api_key(self):
        transport = FakeTransport(
            fail_channels=('ntfy', 'resend'),
            error=RuntimeError('resend rejected key ' + FAKE_KEY))
        res = i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'failed')
        self.assertNotIn(FAKE_KEY, res['error'])
        self.assertNotIn(FAKE_KEY, json.dumps(res['channels']))
        for row in self._deliveries(status='failed'):
            self.assertNotIn(FAKE_KEY, row.get('error') or '')

    def test_email_sent_when_turso_fully_down(self):
        db = _DeadDB()
        transport = FakeTransport()
        res = i22_alert.send_alert(
            db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        self.assertEqual(res['status'], 'delivered')
        self.assertTrue(res['delivered'])
        self.assertEqual([c[0] for c in transport.calls],
                         ['ntfy', 'resend'])
        self.assertIn('record_error', res)

    def test_resolved_goes_over_both_channels(self):
        transport = FakeTransport()
        i22_alert.send_alert(
            self.db, NS, _finding(), env=self.env, transport=transport,
            now='2026-12-04T09:15:00+05:30')
        transport.calls.clear()
        results = i22_alert.deliver_resolved_findings(
            self.db, NS, DAY, [_finding(status='RESOLVED')],
            env=self.env, transport=transport,
            now='2026-12-04T09:20:00+05:30')
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0]['status'], 'delivered')
        self.assertEqual([c[0] for c in transport.calls],
                         ['ntfy', 'resend'])
        resolved = [r for r in self._deliveries()
                    if '|resolved' in r['dedupe_key']]
        self.assertEqual(len(resolved), 2)

    def test_redact_scrubs_resend_key_in_message(self):
        env = {'RESEND_API_KEY': FAKE_KEY, 'NTFY_TOPIC': 'test-topic'}
        finding = _finding(details={'reason': 'key is ' + FAKE_KEY})
        message = i22_alert._redact(i22_alert.build_message(finding), env)
        self.assertNotIn(FAKE_KEY, message)
        self.assertIn('[redacted]', message)


class ResendTransportTests(unittest.TestCase):
    def test_default_transport_posts_to_resend_api(self):
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{"id":"fake-id"}'

        def _fake_urlopen(req, timeout=None):
            captured['url'] = req.full_url
            captured['method'] = req.get_method()
            captured['headers'] = dict(req.header_items())
            captured['body'] = json.loads(req.data.decode('utf-8'))
            return _Resp()

        target = {'api_key': FAKE_KEY, 'to': FAKE_TO,
                  'from': 'onboarding@resend.dev'}
        with unittest.mock.patch.object(urllib.request, 'urlopen',
                                       _fake_urlopen):
            ok = i22_alert._default_transport(
                'resend', 'Signal Atlas SEV1 fyers_auth_or_budget_block '
                '2026-12-04: auth_circuit_open_30min', target)
        self.assertTrue(ok)
        self.assertEqual(captured['url'], 'https://api.resend.com/emails')
        self.assertEqual(captured['method'], 'POST')
        self.assertEqual(captured['headers'].get('Authorization'),
                         'Bearer ' + FAKE_KEY)
        self.assertEqual(captured['body']['from'],
                         'onboarding@resend.dev')
        self.assertEqual(captured['body']['to'], [FAKE_TO])
        self.assertIn('SEV1', captured['body']['subject'])
        self.assertIn('auth_circuit_open_30min',
                      captured['body']['text'])
        # The key travels only in the Authorization header, never in
        # the URL or the body.
        self.assertNotIn(FAKE_KEY, captured['url'])
        self.assertNotIn(FAKE_KEY, json.dumps(captured['body']))


if __name__ == '__main__':
    unittest.main()
