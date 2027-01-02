"""Tests for the Fyers TOTP auto-refresh on Render (brief 23 Nov 2026).

All Fyers HTTP is faked (FakeFyersSession); no test ever touches Fyers.
No real secret is used: every credential and token below is a fake.
"""
import base64
import hashlib
import io
import json
import os
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from optional_deps import requires

import fyers_auth as fa
import render_fyers_auth as rfa
import render_health as rh
import render_state as rs

IST = rfa.IST

CREDS = {
    'FYERS_CLIENT_ID': 'CLIENT1',
    'FYERS_APP_ID': 'APPID-100',
    'FYERS_SECRET_ID': 'SECRET1',
    'FYERS_PIN': '1234',
    'FYERS_TOTP_SECRET': 'JBSWY3DPEHPK3PXP',
    'FYERS_REDIRECT_URI': 'https://trade.fyers.in/api-login/redirect-uri/index.html',
    'FYERS_AUTO_LOGIN': '1',
}

# Only the login / token endpoints are ever called. Any other URL
# (notably a broker endpoint) is a failure of the module.
ALLOWED_URL_TAILS = (
    'send_login_otp_v2', 'send_login_otp_v3', 'verify_otp',
    'verify_pin_v2', 'token', 'validate-authcode',
    'validate-refresh-token',
)


class FakeResp:
    def __init__(self, payload, status=200):
        self._payload = payload
        self.status_code = status
        self.text = json.dumps(payload)

    def json(self):
        return self._payload


class FakeNonJsonResp:
    """A Fyers error page: .json() raises, .text is HTML."""

    def __init__(self, text='<html>error</html>', status=502):
        self.status_code = status
        self.text = text

    def json(self):
        raise ValueError('no JSON here')


class FakeFyersSession:
    """Records every login call; emulates the Fyers login endpoints.

    fail_v2_otp: v2 answers without a request_key (the Render
    failure); v3 answers with one, so the fallback can be exercised.
    fail_v2_non_json: v2 answers a non-JSON error page; v3 succeeds.
    fail_both_otp: both v2 and v3 answer without a request_key (the
    v3 message is distinct, so the recorded detail is provably the
    last attempt's).
    """

    def __init__(self, fail_step=None, fail_refresh_token=False,
                 fail_transport=False, access_token='AT-NEW',
                 refresh_token='RT-NEW', rt_access_token='AT-RT',
                 fail_v2_otp=False, fail_v2_non_json=False,
                 fail_both_otp=False, fail_otp_429=False):
        self.calls = []
        self.headers = {}
        self.fail_step = fail_step
        self.fail_refresh_token = fail_refresh_token
        self.fail_transport = fail_transport
        self.access_token = access_token
        self.refresh_token = refresh_token
        self.rt_access_token = rt_access_token
        self.fail_v2_otp = fail_v2_otp
        self.fail_v2_non_json = fail_v2_non_json
        self.fail_both_otp = fail_both_otp
        self.fail_otp_429 = fail_otp_429

    def post(self, url, json=None, timeout=None, **kw):
        self.calls.append({'url': url, 'json': json})
        if self.fail_transport:
            raise ConnectionError('boom')
        step = url.rsplit('/', 1)[-1]
        if self.fail_step == step:
            return FakeResp({'s': 'error', 'code': -1,
                             'message': 'boom'}, 400)
        if step == 'send_login_otp_v2':
            if self.fail_otp_429:
                return FakeResp({'s': 'error', 'code': -99,
                                 'message': 'too many requests'}, 429)
            if self.fail_v2_non_json:
                return FakeNonJsonResp()
            if self.fail_v2_otp or self.fail_both_otp:
                return FakeResp({'s': 'error', 'code': -110,
                                 'message': 'otp v2 unavailable'}, 400)
            return FakeResp({'request_key': 'rk1', 's': 'ok'})
        if step == 'send_login_otp_v3':
            if self.fail_otp_429:
                return FakeResp({'s': 'error', 'code': -99,
                                 'message': 'too many requests'}, 429)
            if self.fail_both_otp:
                return FakeResp({'s': 'error', 'code': -111,
                                 'message': 'otp v3 unavailable'}, 400)
            return FakeResp({'request_key': 'rk1-v3', 's': 'ok'})
        if step == 'verify_otp':
            return FakeResp({'request_key': 'rk2', 's': 'ok'})
        if step == 'verify_pin_v2':
            return FakeResp({'data': {'access_token': 'sess1'}, 's': 'ok'})
        if step == 'token':
            return FakeResp(
                {'Url': 'https://trade.fyers.in/api-login/redirect-uri/'
                        'index.html?auth_code=AC1', 's': 'ok'})
        if step == 'validate-authcode':
            return FakeResp({'access_token': self.access_token,
                             'refresh_token': self.refresh_token,
                             's': 'ok'})
        if step == 'validate-refresh-token':
            if self.fail_refresh_token:
                return FakeResp({'s': 'error', 'code': -1,
                                 'message': 'bad refresh token'}, 400)
            return FakeResp({'access_token': self.rt_access_token,
                             's': 'ok'})
        raise AssertionError('unexpected url ' + url)


class FakeClock:
    """Controllable IST clock; FakeSleep records waits without waiting."""

    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now = self.now + timedelta(**kw)


class FakeSleep:
    def __init__(self):
        self.calls = []

    def __call__(self, seconds):
        self.calls.append(seconds)


def make_manager(env_extra=None, session=None, clock=None, sleep=None,
                 stored_refresh_token=None, token_store=None, mode='live',
                 nudge=True):
    """A manager with fakes. The clock starts Monday 2026-11-23 08:00
    IST with at least 10 s left in the TOTP window, so no test waits
    unless it sets the clock itself (nudge=False keeps the clock
    exactly as given)."""
    clock = clock or FakeClock(datetime(2026, 11, 23, 8, 0, 0, tzinfo=IST))
    if nudge:
        ts = clock.now.timestamp()
        remaining = 30 - (ts % 30)
        if remaining < 10:
            clock.advance(seconds=(10 - remaining) + 1)
    sleep = sleep if sleep is not None else FakeSleep()
    env = dict(CREDS)
    if env_extra is not None:
        env.update(env_extra)
    session = session if session is not None else FakeFyersSession()
    kwargs = dict(env=env, mode=mode, session_factory=lambda: session,
                  now_fn=clock, sleep_fn=sleep,
                  stored_refresh_token=stored_refresh_token)
    if token_store is not None:
        kwargs['token_store'] = token_store
    return rfa.FyersTokenManager(**kwargs), session, clock, sleep


def make_store(tmpdir=None):
    tmp = Path(tempfile.mkdtemp(dir=tmpdir)) / 'store.sqlite'
    store = rs.SqliteStore(str(tmp))
    rs.migrate(store)
    return store


class RefreshTokenGrantTests(unittest.TestCase):
    def test_refresh_token_grant_shape(self):
        sess = FakeFyersSession()
        creds = dict(CREDS, FYERS_REFRESH_TOKEN='RT-OLD')
        out = rfa.refresh_via_refresh_token(creds, session=sess)
        self.assertEqual(out, {'access_token': 'AT-RT'})
        self.assertEqual(len(sess.calls), 1)
        call = sess.calls[0]
        self.assertTrue(call['url'].endswith('validate-refresh-token'))
        expect_hash = hashlib.sha256(b'APPID-100:SECRET1').hexdigest()
        self.assertEqual(call['json'], {
            'grant_type': 'refresh_token', 'appIdHash': expect_hash,
            'refresh_token': 'RT-OLD', 'pin': '1234'})
        # The refresh-token call carries the raw PIN (per the Fyers
        # endpoint), never the TOTP code.
        self.assertNotIn('otp', json.dumps(call['json']))

    def test_refresh_token_grant_failure_classified(self):
        sess = FakeFyersSession(fail_refresh_token=True)
        creds = dict(CREDS, FYERS_REFRESH_TOKEN='RT-OLD')
        with self.assertRaises(fa.FyersAuthError) as cm:
            rfa.refresh_via_refresh_token(creds, session=sess)
        self.assertEqual(str(cm.exception), 'refresh_token_failed')
        self.assertNotIn('1234', str(cm.exception))

    def test_refresh_token_grant_transport_failure(self):
        sess = FakeFyersSession(fail_transport=True)
        creds = dict(CREDS, FYERS_REFRESH_TOKEN='RT-OLD')
        with self.assertRaises(fa.FyersAuthError) as cm:
            rfa.refresh_via_refresh_token(creds, session=sess)
        self.assertEqual(str(cm.exception), 'token_refresh_failed')


class ManagerRefreshTests(unittest.TestCase):
    @requires('pyotp')
    def test_totp_login_success(self):
        mgr, sess, clock, sleep = make_manager()
        token = mgr.refresh()
        self.assertEqual(token, 'AT-NEW')
        st = mgr.status()
        self.assertEqual(st['source'], 'totp')
        self.assertTrue(st['valid'])
        self.assertEqual(st['obtained_at_ist'],
                         clock.now.isoformat())
        self.assertEqual(st['attempts_today'], 1)
        self.assertIsNone(st['last_error_code'])
        self.assertFalse(st['circuit_open'])
        # The full 5-step TOTP flow ran, and no refresh-token call.
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails, ['send_login_otp_v2', 'verify_otp',
                                 'verify_pin_v2', 'token',
                                 'validate-authcode'])
        self.assertEqual(sleep.calls, [])

    def test_refresh_token_path_first(self):
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-OLD'})
        token = mgr.refresh()
        self.assertEqual(token, 'AT-RT')
        self.assertEqual(mgr.status()['source'], 'refresh_token')
        # Only the refresh-token grant ran: no TOTP flow at all.
        self.assertEqual(len(sess.calls), 1)
        self.assertTrue(sess.calls[0]['url'].endswith(
            'validate-refresh-token'))
        expect_hash = hashlib.sha256(b'APPID-100:SECRET1').hexdigest()
        self.assertEqual(sess.calls[0]['json'], {
            'grant_type': 'refresh_token', 'appIdHash': expect_hash,
            'refresh_token': 'RT-OLD', 'pin': '1234'})

    def test_stored_refresh_token_used(self):
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': ''},
            stored_refresh_token=lambda: 'RT-STORED')
        token = mgr.refresh()
        self.assertEqual(token, 'AT-RT')
        self.assertEqual(mgr.status()['source'], 'refresh_token')
        self.assertEqual(sess.calls[0]['json']['refresh_token'],
                         'RT-STORED')

    @requires('pyotp')
    def test_refresh_token_failure_falls_back_to_totp(self):
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-BAD'},
            session=FakeFyersSession(fail_refresh_token=True))
        token = mgr.refresh()
        self.assertEqual(token, 'AT-NEW')
        self.assertEqual(mgr.status()['source'], 'totp')
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails, ['validate-refresh-token',
                                 'send_login_otp_v2', 'verify_otp',
                                 'verify_pin_v2', 'token',
                                 'validate-authcode'])

    def test_env_token_fallback_no_login(self):
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_ACCESS_TOKEN': 'AT-ENV',
                       'FYERS_CLIENT_ID': '', 'FYERS_APP_ID': '',
                       'FYERS_SECRET_ID': '', 'FYERS_PIN': '',
                       'FYERS_TOTP_SECRET': '', 'FYERS_AUTO_LOGIN': ''})
        token = mgr.get_access_token()
        self.assertEqual(token, 'AT-ENV')
        self.assertEqual(mgr.status()['source'], 'env')
        self.assertTrue(mgr.status()['valid'])
        # No Fyers call at all: the env token is used as-is.
        self.assertEqual(sess.calls, [])

    def test_totp_env_missing_legacy(self):
        mgr, sess, clock, sleep = make_manager(env_extra={
            k: '' for k in ('FYERS_CLIENT_ID', 'FYERS_APP_ID',
                            'FYERS_SECRET_ID', 'FYERS_PIN',
                            'FYERS_TOTP_SECRET', 'FYERS_AUTO_LOGIN',
                            'FYERS_REFRESH_TOKEN')})
        self.assertIsNone(mgr.get_access_token())
        self.assertIsNone(mgr.refresh())
        self.assertEqual(sess.calls, [])
        st = mgr.status()
        self.assertEqual(st, {'source': None, 'valid': False,
                              'obtained_at_ist': None,
                              'next_refresh_ist': None,
                              'last_error_code': None,
                              'last_error_detail': None,
                              'circuit_open': False,
                              'attempts_today': 0})

    def test_login_not_allowed_in_trial(self):
        mgr, sess, clock, sleep = make_manager(mode='trial')
        self.assertIsNone(mgr.get_access_token())
        self.assertIsNone(mgr.refresh())
        self.assertEqual(sess.calls, [])
        self.assertFalse(mgr.status()['valid'])

    @requires('pyotp')
    def test_cached_token_valid_today_no_second_login(self):
        mgr, sess, clock, sleep = make_manager()
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        calls_after_first = len(sess.calls)
        self.assertEqual(mgr.get_access_token(), 'AT-NEW')
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        self.assertEqual(len(sess.calls), calls_after_first)

    @requires('pyotp')
    def test_token_not_valid_next_day(self):
        mgr, sess, clock, sleep = make_manager()
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        calls_after_first = len(sess.calls)
        clock.advance(days=1)
        # Day 2 uses the refresh token from day 1 (valid 15 days),
        # not a full TOTP login: exactly one more call, the grant.
        self.assertEqual(mgr.get_access_token(), 'AT-RT')
        self.assertEqual(len(sess.calls), calls_after_first + 1)
        self.assertTrue(sess.calls[-1]['url'].endswith(
            'validate-refresh-token'))
        self.assertEqual(mgr.status()['source'], 'refresh_token')
        self.assertEqual(mgr.status()['attempts_today'], 1)


class V3FallbackTests(unittest.TestCase):
    """send_login_otp_v3 fallback (brief 23 Nov 2026): Fyers no longer
    issues a request_key on v2 for this client, so the login must try
    v3 before failing, exactly as the box script does."""

    @requires('pyotp')
    def test_v2_no_key_falls_back_to_v3(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_v2_otp=True))
        token = mgr.refresh()
        self.assertEqual(token, 'AT-NEW')
        self.assertEqual(mgr.status()['source'], 'totp')
        self.assertTrue(mgr.status()['valid'])
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails, ['send_login_otp_v2',
                                 'send_login_otp_v3', 'verify_otp',
                                 'verify_pin_v2', 'token',
                                 'validate-authcode'])
        # Only the client ID (base64) and app_id "2" are sent at
        # step 1, on both URLs.
        expect = {'fy_id': base64.b64encode(b'CLIENT1').decode('ascii'),
                  'app_id': '2'}
        self.assertEqual(sess.calls[0]['json'], expect)
        self.assertEqual(sess.calls[1]['json'], expect)
        self.assertIsNone(mgr.status()['last_error_detail'])

    @requires('pyotp')
    def test_v2_non_json_falls_back_to_v3(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_v2_non_json=True))
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails[:2], ['send_login_otp_v2',
                                     'send_login_otp_v3'])

    def test_both_otp_fail_raises_send_otp_failed(self):
        sess = FakeFyersSession(fail_both_otp=True)
        with self.assertRaises(fa.FyersAuthError) as cm:
            fa.refresh_token(dict(CREDS), session=sess)
        self.assertEqual(str(cm.exception), 'send_otp_failed')
        # The detail is the LAST attempt's (v3's), not v2's.
        self.assertEqual(cm.exception.detail,
                         {'s': 'error', 'code': -111,
                          'message': 'otp v3 unavailable',
                          'http_status': 400})
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails, ['send_login_otp_v2',
                                 'send_login_otp_v3'])

    def test_last_error_detail_in_health(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_both_otp=True))
        self.assertIsNone(mgr.refresh())
        st = mgr.status()
        self.assertEqual(st['last_error_code'], 'send_otp_failed')
        self.assertEqual(st['last_error_detail'],
                         {'s': 'error', 'code': -111,
                          'message': 'otp v3 unavailable',
                          'http_status': 400})
        self.assertTrue(st['circuit_open'])
        # The health payload never carries a secret.
        blob = json.dumps(st)
        for secret in ('1234', 'JBSWY3DPEHPK3PXP', 'CLIENT1', 'SECRET1'):
            self.assertNotIn(secret, blob)

    def test_last_error_detail_message_truncated_to_160(self):
        long_msg = 'x' * 500
        sess = FakeFyersSession(fail_both_otp=True)
        orig_post = sess.post

        def post(url, json=None, timeout=None, **kw):
            if url.endswith('send_login_otp_v3'):
                sess.calls.append({'url': url, 'json': json})
                return FakeResp({'s': 'error', 'code': -111,
                                 'message': long_msg}, 400)
            return orig_post(url, json=json, timeout=timeout, **kw)

        sess.post = post
        with self.assertRaises(fa.FyersAuthError) as cm:
            fa.refresh_token(dict(CREDS), session=sess)
        self.assertEqual(cm.exception.detail['message'], 'x' * 160)
        self.assertEqual(len(cm.exception.detail['message']), 160)

    def test_last_error_detail_redacts_secrets(self):
        sess = FakeFyersSession(fail_both_otp=True)
        orig_post = sess.post

        def post(url, json=None, timeout=None, **kw):
            if url.endswith('send_login_otp_v3'):
                sess.calls.append({'url': url, 'json': json})
                return FakeResp({'s': 'error', 'code': -111,
                                 'message': 'bad pin 1234 totp '
                                            'JBSWY3DPEHPK3PXP'}, 400)
            return orig_post(url, json=json, timeout=timeout, **kw)

        sess.post = post
        with self.assertRaises(fa.FyersAuthError) as cm:
            fa.refresh_token(dict(CREDS), session=sess)
        detail = cm.exception.detail
        self.assertNotIn('1234', detail['message'])
        self.assertNotIn('JBSWY3DPEHPK3PXP', detail['message'])
        self.assertIn('<redacted>', detail['message'])

    @requires('pyotp')
    def test_last_error_detail_cleared_on_success(self):
        sess = FakeFyersSession(fail_both_otp=True)
        mgr, sess, clock, sleep = make_manager(session=sess)
        self.assertIsNone(mgr.refresh())
        self.assertEqual(mgr.status()['last_error_code'],
                         'send_otp_failed')
        self.assertIsNotNone(mgr.status()['last_error_detail'])
        # 31 minutes on: the circuit has closed. The fake now
        # answers v2 fine, so the retry succeeds.
        clock.advance(minutes=31)
        sess.fail_both_otp = False
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        self.assertIsNone(mgr.status()['last_error_code'])
        self.assertIsNone(mgr.status()['last_error_detail'])
        self.assertTrue(mgr.status()['valid'])


class CircuitAndBoundsTests(unittest.TestCase):
    @requires('pyotp')
    def test_auth_error_opens_circuit_blocks_30min(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_step='verify_pin_v2'))
        self.assertIsNone(mgr.refresh())
        st = mgr.status()
        self.assertEqual(st['last_error_code'], 'verify_pin_failed')
        self.assertTrue(st['circuit_open'])
        calls_after_fail = len(sess.calls)
        # Blocked inside the 30-minute circuit: no new Fyers call.
        self.assertIsNone(mgr.refresh())
        self.assertIsNone(mgr.get_access_token())
        self.assertEqual(len(sess.calls), calls_after_fail)
        clock.advance(minutes=29)
        self.assertIsNone(mgr.refresh())
        self.assertEqual(len(sess.calls), calls_after_fail)
        # 31 minutes on: the circuit has closed, a retry is allowed.
        clock.advance(minutes=2)
        self.assertIsNone(mgr.refresh())
        self.assertGreater(len(sess.calls), calls_after_fail)

    def test_transport_error_no_circuit_but_throttled(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_transport=True),
            env_extra={'FYERS_REFRESH_TOKEN': ''})
        self.assertIsNone(mgr.get_access_token())
        st = mgr.status()
        self.assertEqual(st['last_error_code'], 'token_refresh_failed')
        self.assertFalse(st['circuit_open'])
        calls_after_fail = len(sess.calls)
        # On-demand attempts are throttled to one per 10 minutes.
        self.assertIsNone(mgr.get_access_token())
        self.assertEqual(len(sess.calls), calls_after_fail)
        clock.advance(minutes=9)
        self.assertIsNone(mgr.get_access_token())
        self.assertEqual(len(sess.calls), calls_after_fail)
        clock.advance(minutes=2)
        self.assertIsNone(mgr.get_access_token())
        self.assertGreater(len(sess.calls), calls_after_fail)

    def test_attempts_bounded_3_per_hour(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_transport=True),
            env_extra={'FYERS_REFRESH_TOKEN': ''})
        for _ in range(3):
            self.assertIsNone(mgr.refresh(kind='scheduled'))
        self.assertEqual(len(sess.calls), 3)
        self.assertEqual(mgr.status()['attempts_today'], 3)
        # The 4th attempt inside the hour is refused, no Fyers call.
        self.assertIsNone(mgr.refresh(kind='scheduled'))
        self.assertEqual(len(sess.calls), 3)
        self.assertEqual(mgr.status()['last_error_code'],
                         'login_attempts_exceeded')
        # An hour on: attempts are allowed again.
        clock.advance(minutes=61)
        self.assertIsNone(mgr.refresh(kind='scheduled'))
        self.assertEqual(len(sess.calls), 4)

    @requires('pyotp')
    def test_totp_window_wait(self):
        clock = FakeClock(datetime(2026, 11, 23, 8, 0, 0, tzinfo=IST))
        # Put the clock where under 5 s remain in the TOTP window.
        ts = clock.now.timestamp()
        remaining = 30 - (ts % 30)
        clock.advance(seconds=remaining + 26)
        sleep = FakeSleep()
        mgr, sess, clock, sleep = make_manager(
            clock=clock, sleep=sleep, nudge=False)
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        self.assertEqual(len(sleep.calls), 1)
        self.assertGreater(sleep.calls[0], 0)


class RedactionAndHealthTests(unittest.TestCase):
    def test_redactor_removes_secrets(self):
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_ACCESS_TOKEN': 'AT-ENV-SECRET',
                       'FYERS_REFRESH_TOKEN': 'RT-OLD-SECRET'})
        secrets = ['1234', 'JBSWY3DPEHPK3PXP', 'AT-ENV-SECRET',
                   'RT-OLD-SECRET', 'CLIENT1', 'SECRET1']
        text = ('pin 1234 totp JBSWY3DPEHPK3PXP access AT-ENV-SECRET '
                'refresh RT-OLD-SECRET client CLIENT1 secret SECRET1')
        out = rfa.redact(text, mgr._secrets())
        for secret in secrets:
            self.assertNotIn(secret, out)
        self.assertIn('<redacted>', out)
        # A classified auth error carries no secret either.
        mgr2, sess2, _, _ = make_manager(
            session=FakeFyersSession(fail_step='verify_pin_v2'))
        self.assertIsNone(mgr2.refresh())
        self.assertNotIn('1234', mgr2.status()['last_error_code'])
        self.assertNotIn('JBSWY3DPEHPK3PXP',
                         mgr2.status()['last_error_code'])

    @requires('pyotp')
    def test_health_never_contains_token(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(access_token='AT-FAKE-XYZ'))
        self.assertEqual(mgr.refresh(), 'AT-FAKE-XYZ')
        st = mgr.status()
        self.assertEqual(set(st), {'source', 'valid', 'obtained_at_ist',
                                   'next_refresh_ist', 'last_error_code',
                                   'last_error_detail',
                                   'circuit_open', 'attempts_today'})
        self.assertNotIn('AT-FAKE-XYZ', json.dumps(st))
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1',
                                    'epoch': 1},
            worker={'state': 'running', 'pid': 123, 'rss_mb': 200},
            jobs={}, uptime_seconds=60, memory_mb=150, fyers_auth=st)
        self.assertEqual(snap['fyers_auth'], st)
        self.assertNotIn('AT-FAKE-XYZ', json.dumps(snap))

    def test_health_default_unknown(self):
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1',
                                    'epoch': 1},
            worker={'state': 'running', 'pid': 123, 'rss_mb': 200},
            jobs={}, uptime_seconds=60, memory_mb=150)
        self.assertEqual(snap['fyers_auth'], {
            'source': None, 'valid': False, 'obtained_at_ist': None,
            'next_refresh_ist': None, 'last_error_code': None,
            'last_error_detail': None,
            'circuit_open': None, 'attempts_today': 0})

    @requires('pyotp')
    def test_next_refresh_ist(self):
        mgr, sess, clock, sleep = make_manager()
        # Before 08:30 with no success today: next is 08:30 today.
        self.assertEqual(mgr.status()['next_refresh_ist'],
                         '2026-11-23T08:30:00+05:30')
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        # After a success today: next is 08:30 tomorrow.
        self.assertEqual(mgr.status()['next_refresh_ist'],
                         '2026-11-24T08:30:00+05:30')

    @requires('pyotp')
    def test_no_order_endpoint_called(self):
        # Full TOTP login plus a refresh-token login: assert on the
        # fake's URL list that no broker endpoint was ever called.
        sess = FakeFyersSession()
        mgr, sess, clock, sleep = make_manager(session=sess)
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        mgr2, sess2, _, _ = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-OLD'})
        self.assertEqual(mgr2.refresh(), 'AT-RT')
        for call in sess.calls + sess2.calls:
            url = call['url']
            for bad in ('orders', 'place', 'modify', 'cancel'):
                self.assertNotIn(bad, url)
            tail = url.rsplit('/', 1)[-1]
            self.assertIn(tail, ALLOWED_URL_TAILS)


class EngineOnDemandTests(unittest.TestCase):
    def test_expired_token_quote_one_refresh_one_retry(self):
        import engine as e
        store = make_store()
        key = 'test-key-not-a-real-fernet-key'
        env = {'PAPER_RUNTIME': 'render',
               'PAPER_TEST_DATABASE': store.path,
               'TOKEN_ENC_KEY': key, 'FYERS_APP_ID': 'APPID-100',
               'FYERS_ACCESS_TOKEN': 'AT-OLD'}
        with mock.patch.dict(os.environ, env, clear=False):
            md = e.MarketData()
            calls = {'n': 0}

            def fake_get(url, params=None, headers=None, timeout=None):
                calls['n'] += 1
                if calls['n'] == 1:
                    return FakeResp({'s': 'error', 'code': -8}, 401)
                return FakeResp({'s': 'ok', 'd': [{'lp': 100.0}]}, 200)

            refreshed = {'n': 0}

            def fake_refresh():
                refreshed['n'] += 1
                md.env['FYERS_ACCESS_TOKEN'] = 'AT-NEW'

            with mock.patch.object(e.requests, 'get',
                                   side_effect=fake_get):
                with mock.patch.object(md, 'refresh',
                                       side_effect=fake_refresh):
                    out = md.get('quotes',
                                 {'symbols': 'NSE:RELIANCE-EQ'})
            self.assertEqual(out, {'s': 'ok', 'd': [{'lp': 100.0}]})
            # Exactly one refresh and one retry of the quote.
            self.assertEqual(refreshed['n'], 1)
            self.assertEqual(calls['n'], 2)

    @requires('cryptography')
    def test_quotes_401_tries_refresh_grant_when_otp_circuit_open(self):
        # A 401 on quotes must try the refresh-token grant even while
        # the OTP-429 cooldown is open, and must never fall through
        # to send_otp / fa.refresh_token (full TOTP).
        import engine as e
        import token_store as ts
        from token_store import TokenStore
        store = make_store()
        key = ts.generate_key()
        t0 = e.now()
        until = (t0 + timedelta(hours=6)).isoformat()
        toks = TokenStore(store, enc_key=key)
        toks.put_token({'access_token': 'AT-OLD', 'refresh_token': 'RT-STORED',
                        'issued_at': t0.isoformat()})
        toks.put_circuit(True, t0.isoformat(), until=until)
        env = {'PAPER_RUNTIME': 'render',
               'PAPER_TEST_DATABASE': store.path,
               'TOKEN_ENC_KEY': key, 'FYERS_APP_ID': 'APPID-100',
               'FYERS_SECRET_ID': 'SECRET1', 'FYERS_PIN': '1234',
               'FYERS_ACCESS_TOKEN': 'AT-OLD',
               'FYERS_REFRESH_TOKEN': 'RT-STORED'}
        with mock.patch.dict(os.environ, env, clear=False):
            md = e.MarketData()
            self.assertTrue(e._circuit_open())
            calls = {'n': 0}

            def fake_get(url, params=None, headers=None, timeout=None):
                calls['n'] += 1
                if calls['n'] == 1:
                    return FakeResp({'s': 'error', 'code': -8}, 401)
                return FakeResp({'s': 'ok', 'd': [{'lp': 100.0}]}, 200)

            grant = mock.Mock(return_value={'access_token': 'AT-NEW'})
            with mock.patch.object(e.requests, 'get', side_effect=fake_get):
                with mock.patch.object(rfa, 'refresh_via_refresh_token',
                                       grant):
                    with mock.patch.object(fa, 'refresh_token') as totp:
                        out = md.get('quotes',
                                     {'symbols': 'NSE:RELIANCE-EQ'})
            self.assertEqual(out, {'s': 'ok', 'd': [{'lp': 100.0}]})
            self.assertEqual(calls['n'], 2)
            grant.assert_called_once()
            totp.assert_not_called()
            self.assertFalse(e._circuit_open())

    @requires('cryptography')
    def test_quotes_401_without_refresh_token_still_raises_when_circuit_open(self):
        import engine as e
        import token_store as ts
        from token_store import TokenStore
        store = make_store()
        key = ts.generate_key()
        t0 = e.now()
        until = (t0 + timedelta(hours=6)).isoformat()
        TokenStore(store, enc_key=key).put_circuit(
            True, t0.isoformat(), until=until)
        env = {'PAPER_RUNTIME': 'render',
               'PAPER_TEST_DATABASE': store.path,
               'TOKEN_ENC_KEY': key, 'FYERS_APP_ID': 'APPID-100',
               'FYERS_ACCESS_TOKEN': 'AT-OLD'}
        with mock.patch.dict(os.environ, env, clear=False):
            md = e.MarketData()
            self.assertTrue(e._circuit_open())

            def fake_get(url, params=None, headers=None, timeout=None):
                return FakeResp({'s': 'error', 'code': -8}, 401)

            with mock.patch.object(e.requests, 'get', side_effect=fake_get):
                with mock.patch.object(rfa, 'refresh_via_refresh_token') as grant:
                    with mock.patch.object(fa, 'refresh_token') as totp:
                        with self.assertRaises(RuntimeError) as cm:
                            md.get('quotes',
                                   {'symbols': 'NSE:RELIANCE-EQ'})
            self.assertEqual(str(cm.exception), 'auth_circuit_open_30min')
            grant.assert_not_called()
            totp.assert_not_called()
            self.assertTrue(e._circuit_open())
            self.assertEqual(
                TokenStore(store, enc_key=key).get_circuit().get('until'),
                until)


class SupervisorWiringTests(unittest.TestCase):
    def _sup(self, store, manager=None):
        import render_app as ra
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.namespace = 'paper_v2'
        sup.mode = 'live'
        sup.owner_id = 'render:h:1:1'
        sup.lease_held = False
        sup.breakers = {}
        sup._job_thread = None
        sup._boot_actions_done = False
        if manager is not None:
            sup._fyers_auth = manager
        return sup

    def test_child_env_injects_token(self):
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager(
                env_extra={'FYERS_ACCESS_TOKEN': 'AT-ENV'})
            sup = self._sup(store, manager=mgr)
            with mock.patch.dict(os.environ, {}, clear=True):
                env = sup._child_env()
            self.assertEqual(env['FYERS_ACCESS_TOKEN'], 'AT-ENV')
            self.assertEqual(env['PAPER_RUNTIME'], 'render')
            self.assertEqual(env['RENDER_MODE'], 'live')
            self.assertEqual(env['RENDER_OWNER_ID'], 'render:h:1:1')
        finally:
            store.close()

    def test_child_env_legacy_no_token(self):
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager(env_extra={
                k: '' for k in ('FYERS_CLIENT_ID', 'FYERS_APP_ID',
                                'FYERS_SECRET_ID', 'FYERS_PIN',
                                'FYERS_TOTP_SECRET', 'FYERS_AUTO_LOGIN',
                                'FYERS_REFRESH_TOKEN')})
            sup = self._sup(store, manager=mgr)
            with mock.patch.dict(os.environ, {}, clear=True):
                env = sup._child_env()
            self.assertNotIn('FYERS_ACCESS_TOKEN', env)
            self.assertEqual(sess.calls, [])
        finally:
            store.close()

    @requires('pyotp')
    def test_boot_refresh_calls_manager(self):
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager()
            sup = self._sup(store, manager=mgr)
            with mock.patch.dict(os.environ, {}, clear=True):
                sup._run_boot_actions()
            # The startup refresh ran the full TOTP login.
            self.assertEqual(mgr.status()['source'], 'totp')
            self.assertTrue(mgr.status()['valid'])
            self.assertGreater(len(sess.calls), 0)
        finally:
            store.close()

    @requires('pyotp')
    def test_0830_tick_triggers_refresh(self):
        import render_schedule as rsch
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager()
            sup = self._sup(store, manager=mgr)
            sup.lease_held = True
            orig_day = rsch.is_trading_day
            rsch.is_trading_day = lambda day: True
            try:
                sup._maybe_refresh_token(
                    now=datetime(2026, 11, 23, 8, 30, tzinfo=IST))
            finally:
                rsch.is_trading_day = orig_day
            self.assertEqual(mgr.status()['source'], 'totp')
            self.assertTrue(mgr.status()['valid'])
        finally:
            store.close()

    def test_tick_outside_window_no_refresh(self):
        import render_schedule as rsch
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager()
            sup = self._sup(store, manager=mgr)
            sup.lease_held = True
            orig_day = rsch.is_trading_day
            rsch.is_trading_day = lambda day: True
            try:
                sup._maybe_refresh_token(
                    now=datetime(2026, 11, 23, 10, 0, tzinfo=IST))
            finally:
                rsch.is_trading_day = orig_day
            self.assertEqual(sess.calls, [])
            self.assertFalse(mgr.status()['valid'])
        finally:
            store.close()

    @requires('pyotp')
    def test_tick_no_refresh_when_already_done_today(self):
        import render_schedule as rsch
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager()
            sup = self._sup(store, manager=mgr)
            sup.lease_held = True
            orig_day = rsch.is_trading_day
            rsch.is_trading_day = lambda day: True
            try:
                sup._maybe_refresh_token(
                    now=datetime(2026, 11, 23, 8, 30, tzinfo=IST))
                calls_after_first = len(sess.calls)
                sup._maybe_refresh_token(
                    now=datetime(2026, 11, 23, 8, 45, tzinfo=IST))
            finally:
                rsch.is_trading_day = orig_day
            self.assertEqual(len(sess.calls), calls_after_first)
        finally:
            store.close()

    def test_tick_no_refresh_when_lease_not_held(self):
        import render_schedule as rsch
        store = make_store()
        try:
            mgr, sess, clock, sleep = make_manager()
            sup = self._sup(store, manager=mgr)
            sup.lease_held = False
            orig_day = rsch.is_trading_day
            rsch.is_trading_day = lambda day: True
            try:
                sup._maybe_refresh_token(
                    now=datetime(2026, 11, 23, 8, 30, tzinfo=IST))
            finally:
                rsch.is_trading_day = orig_day
            self.assertEqual(sess.calls, [])
        finally:
            store.close()


class MemoryTokenStore:
    """In-memory stand-in for token_store.TokenStore (no encryption)."""

    def __init__(self, token=None):
        self.puts = []
        self.circuits = []
        self._token = dict(token) if token else None
        self._circuit = {'open': False, 'at': None, 'until': None}

    def get_token(self):
        return dict(self._token) if self._token else None

    def put_token(self, token):
        data = dict(token)
        self.puts.append(data)
        self._token = data
        return data

    def get_circuit(self):
        return dict(self._circuit)

    def put_circuit(self, is_open, at=None, until=None):
        data = {'open': bool(is_open), 'at': at, 'until': until}
        self.circuits.append(data)
        self._circuit = data
        return data


class TokenPersistTests(unittest.TestCase):
    """A successful manager login must persist the token so the next
    Render process can reuse a same-day store token without TOTP."""

    @requires('pyotp', 'cryptography')
    def test_successful_totp_login_writes_access_and_refresh(self):
        import token_store as ts
        store = make_store()
        self.addCleanup(store.close)
        key = ts.generate_key()
        toks = ts.TokenStore(store, enc_key=key)
        mgr, sess, clock, sleep = make_manager(token_store=toks)
        self.assertEqual(mgr.refresh(), 'AT-NEW')
        raw = toks._kv_get(ts.TOKEN_KEY)
        self.assertIsNotNone(raw)
        self.assertNotIn('AT-NEW', raw)
        self.assertNotIn('RT-NEW', raw)
        got = toks.get_token()
        self.assertEqual(got['access_token'], 'AT-NEW')
        self.assertEqual(got['refresh_token'], 'RT-NEW')
        issued = datetime.fromisoformat(got['issued_at'])
        self.assertEqual(issued.date(), clock.now.date())

    def test_successful_refresh_grant_writes_access_keeps_refresh(self):
        mem = MemoryTokenStore({
            'access_token': 'AT-OLD', 'refresh_token': 'RT-OLD',
            'issued_at': datetime(2026, 11, 22, 8, 0, tzinfo=IST).isoformat()})
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-OLD'},
            token_store=mem)
        self.assertEqual(mgr.refresh(), 'AT-RT')
        self.assertEqual(len(mem.puts), 1)
        self.assertEqual(mem.puts[0]['access_token'], 'AT-RT')
        # The grant does not return a new refresh token: keep the old one.
        self.assertEqual(mem.puts[0]['refresh_token'], 'RT-OLD')

    @requires('pyotp', 'cryptography')
    def test_fresh_process_uses_same_day_store_token_without_totp(self):
        import token_store as ts
        store = make_store()
        self.addCleanup(store.close)
        key = ts.generate_key()
        toks = ts.TokenStore(store, enc_key=key)
        mgr1, sess1, clock, sleep = make_manager(token_store=toks)
        self.assertEqual(mgr1.refresh(), 'AT-NEW')
        # A new manager in a new process: no env token, same store.
        sess2 = FakeFyersSession(access_token='AT-SHOULD-NOT-LOGIN')
        mgr2, sess2, clock, sleep = make_manager(
            session=sess2, token_store=toks, clock=clock, nudge=False)
        self.assertEqual(mgr2.get_access_token(), 'AT-NEW')
        self.assertEqual(mgr2.status()['source'], 'store')
        self.assertTrue(mgr2.status()['valid'])
        self.assertEqual(sess2.calls, [])

    @requires('pyotp')
    def test_previous_day_store_token_is_ignored(self):
        yesterday = datetime(2026, 11, 22, 8, 0, tzinfo=IST).isoformat()
        mem = MemoryTokenStore({
            'access_token': 'AT-YDAY', 'refresh_token': '',
            'issued_at': yesterday})
        mgr, sess, clock, sleep = make_manager(token_store=mem)
        token = mgr.get_access_token()
        self.assertEqual(token, 'AT-NEW')
        self.assertNotEqual(token, 'AT-YDAY')
        self.assertEqual(mgr.status()['source'], 'totp')
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertIn('send_login_otp_v2', tails)

    def test_send_otp_failed_detail_includes_http_status_no_secrets(self):
        sess = FakeFyersSession(fail_both_otp=True)
        with self.assertRaises(fa.FyersAuthError) as cm:
            fa.refresh_token(dict(CREDS), session=sess)
        self.assertEqual(str(cm.exception), 'send_otp_failed')
        detail = cm.exception.detail
        self.assertEqual(detail['http_status'], 400)
        self.assertEqual(detail['code'], -111)
        self.assertEqual(detail['s'], 'error')
        blob = json.dumps(detail)
        for secret in ('1234', 'JBSWY3DPEHPK3PXP', 'CLIENT1', 'SECRET1'):
            self.assertNotIn(secret, blob)

    def test_health_last_error_detail_includes_http_status(self):
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(fail_both_otp=True))
        self.assertIsNone(mgr.refresh())
        st = mgr.status()
        self.assertEqual(st['last_error_code'], 'send_otp_failed')
        self.assertEqual(st['last_error_detail']['http_status'], 400)
        self.assertEqual(st['last_error_detail']['code'], -111)
        self.assertNotIn('1234', json.dumps(st))

    def test_scheduled_refresh_reuses_same_day_store_token_without_login(self):
        # Boot / 08:30 refresh used to skip the store and call send_otp
        # (or validate-refresh-token) even when a same-day access token
        # was already persisted — each Render hibernate wake burned an
        # OTP attempt and hit HTTP 429. refresh() must reuse the store
        # token the same way get_access_token already does.
        today = datetime(2026, 11, 23, 7, 50, 55, tzinfo=IST).isoformat()
        mem = MemoryTokenStore({
            'access_token': 'AT-STORED', 'refresh_token': 'RT-STORED',
            'issued_at': today})
        sess = FakeFyersSession()
        mgr, sess, clock, sleep = make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-STORED'},
            session=sess, token_store=mem)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-STORED')
        self.assertEqual(mgr.status()['source'], 'store')
        self.assertTrue(mgr.status()['valid'])
        self.assertEqual(sess.calls, [])

    def test_send_otp_429_cooldown_survives_new_process(self):
        # A send_otp HTTP 429 must persist the auth cooldown in the
        # token store so a new process (Render sleep/wake) cannot
        # immediately retry TOTP and trip the rate limit again.
        mem = MemoryTokenStore()
        sess1 = FakeFyersSession(fail_otp_429=True)
        mgr1, sess1, clock, sleep = make_manager(
            session=sess1, token_store=mem)
        self.assertIsNone(mgr1.refresh(kind='scheduled'))
        self.assertEqual(mgr1.status()['last_error_code'], 'send_otp_failed')
        self.assertEqual(mgr1.status()['last_error_detail']['http_status'], 429)
        self.assertTrue(mgr1.status()['circuit_open'])
        self.assertTrue(mem.get_circuit()['open'])
        self.assertIsNotNone(mem.get_circuit().get('until'))
        # Fresh manager, same store, a few minutes later (in-memory
        # circuit would have been lost; persisted cooldown must hold).
        clock.advance(minutes=5)
        sess2 = FakeFyersSession(fail_otp_429=True)
        mgr2, sess2, clock, sleep = make_manager(
            session=sess2, token_store=mem, clock=clock, nudge=False)
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertIsNone(mgr2.refresh(kind='scheduled'))
        self.assertEqual(sess2.calls, [])

    def test_cooldown_open_uses_refresh_grant_not_send_otp(self):
        # After a send_otp HTTP 429 cooldown, a stored refresh token
        # must still be usable via validate-refresh-token. send_otp
        # must not be called; the full TOTP login stays blocked.
        mem = MemoryTokenStore()
        sess1 = FakeFyersSession(fail_otp_429=True)
        mgr1, sess1, clock, sleep = make_manager(
            session=sess1, token_store=mem)
        self.assertIsNone(mgr1.refresh(kind='scheduled'))
        self.assertTrue(mgr1.status()['circuit_open'])
        until = mem.get_circuit().get('until')
        self.assertIsNotNone(until)
        mem.put_token({'refresh_token': 'RT-STORED',
                       'issued_at': '2026-11-22T10:00:00+05:30'})
        sess2 = FakeFyersSession()
        mgr2, sess2, clock, sleep = make_manager(
            session=sess2, token_store=mem, clock=clock, nudge=False,
            env_extra={'FYERS_REFRESH_TOKEN': ''})
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertEqual(mgr2.refresh(kind='scheduled'), 'AT-RT')
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess2.calls]
        self.assertEqual(tails, ['validate-refresh-token'])
        self.assertEqual(sess2.calls[0]['json']['refresh_token'],
                         'RT-STORED')
        self.assertFalse(mgr2.status()['circuit_open'])
        self.assertEqual(mgr2.status()['source'], 'refresh_token')

    def test_cooldown_open_grant_failure_keeps_circuit_no_send_otp(self):
        mem = MemoryTokenStore()
        sess1 = FakeFyersSession(fail_otp_429=True)
        mgr1, sess1, clock, sleep = make_manager(
            session=sess1, token_store=mem)
        self.assertIsNone(mgr1.refresh(kind='scheduled'))
        until = mem.get_circuit().get('until')
        self.assertIsNotNone(until)
        mem.put_token({'refresh_token': 'RT-STORED',
                       'issued_at': '2026-11-22T10:00:00+05:30'})
        sess2 = FakeFyersSession(fail_refresh_token=True)
        mgr2, sess2, clock, sleep = make_manager(
            session=sess2, token_store=mem, clock=clock, nudge=False,
            env_extra={'FYERS_REFRESH_TOKEN': ''})
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertIsNone(mgr2.refresh(kind='scheduled'))
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess2.calls]
        self.assertEqual(tails, ['validate-refresh-token'])
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertEqual(mem.get_circuit().get('until'), until)

    def test_cooldown_open_without_refresh_token_returns_none(self):
        mem = MemoryTokenStore()
        sess1 = FakeFyersSession(fail_otp_429=True)
        mgr1, sess1, clock, sleep = make_manager(
            session=sess1, token_store=mem)
        self.assertIsNone(mgr1.refresh(kind='scheduled'))
        until = mem.get_circuit().get('until')
        sess2 = FakeFyersSession()
        mgr2, sess2, clock, sleep = make_manager(
            session=sess2, token_store=mem, clock=clock, nudge=False)
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertIsNone(mgr2.refresh(kind='scheduled'))
        self.assertEqual(sess2.calls, [])
        self.assertTrue(mgr2.status()['circuit_open'])
        self.assertEqual(mem.get_circuit().get('until'), until)

    def test_same_day_store_token_reuse_zero_http_during_cooldown(self):
        clock = FakeClock(datetime(2026, 11, 23, 8, 0, 0, tzinfo=IST))
        today = clock.now.isoformat()
        until = (clock.now + timedelta(hours=6)).isoformat()
        mem = MemoryTokenStore({
            'access_token': 'AT-STORED', 'refresh_token': 'RT-STORED',
            'issued_at': today})
        mem.put_circuit(True, today, until=until)
        sess = FakeFyersSession()
        mgr, sess, clock, sleep = make_manager(
            session=sess, token_store=mem, clock=clock, nudge=False)
        self.assertTrue(mgr.status()['circuit_open'])
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-STORED')
        self.assertEqual(mgr.status()['source'], 'store')
        self.assertEqual(sess.calls, [])
        # Reuse must not close or rewrite the cooldown.
        self.assertTrue(mgr.status()['circuit_open'])
        self.assertEqual(mem.get_circuit().get('until'), until)



if __name__ == '__main__':
    unittest.main()
