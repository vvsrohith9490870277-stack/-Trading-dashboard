"""Fyers access tokens expire daily at 06:30 IST (Fyers API v3 docs).

Incident 4 Dec 2026: the Render service woke at 02:49 IST, logged in,
and stored a token issued 02:49. That token died at 06:30, but the
manager treated "issued today (IST calendar date)" as valid: the 07:01
wake reused it from the store, the 08:30 refresh was skipped, /health
showed fyers_auth.valid=True, and the worker got the dead token -> Fyers
auth error -> engine's own TOTP login -> HTTP 429 -> 30-minute circuit
-> paused_auth -> restart loop all session.

A token is valid only inside the Fyers token day it was issued in
(06:30 IST to the next 06:30 IST). All Fyers HTTP is faked; no secrets.
"""
import sys
import unittest
from datetime import date, datetime
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import render_fyers_auth as rfa
from test_render_fyers_auth import (
    FakeClock, FakeFyersSession, MemoryTokenStore, make_manager, make_store)

IST = rfa.IST


def ist(*a):
    return datetime(*a, tzinfo=IST)


class TokenDayHelperTests(unittest.TestCase):
    def test_before_0630_belongs_to_previous_day(self):
        self.assertEqual(rfa.fyers_token_day(ist(2026, 12, 4, 2, 49, 52)),
                         date(2026, 12, 3))
        self.assertEqual(rfa.fyers_token_day(ist(2026, 12, 4, 6, 29, 59)),
                         date(2026, 12, 3))

    def test_from_0630_belongs_to_same_day(self):
        self.assertEqual(rfa.fyers_token_day(ist(2026, 12, 4, 6, 30)),
                         date(2026, 12, 4))
        self.assertEqual(rfa.fyers_token_day(ist(2026, 12, 4, 23, 59)),
                         date(2026, 12, 4))

    def test_utc_input_is_converted_to_ist(self):
        from zoneinfo import ZoneInfo
        utc = datetime(2026, 12, 3, 21, 19, 52, tzinfo=ZoneInfo('UTC'))
        self.assertEqual(rfa.fyers_token_day(utc), date(2026, 12, 3))


class PreDawnStoreTokenTests(unittest.TestCase):
    def _store_0249(self):
        return MemoryTokenStore({
            'access_token': 'AT-0249', 'refresh_token': 'RT-STORED',
            'issued_at': ist(2026, 12, 4, 2, 49, 52).isoformat()})

    def test_0701_boot_refresh_does_not_reuse_0249_store_token(self):
        mem = self._store_0249()
        clock = FakeClock(ist(2026, 12, 4, 7, 1, 45))
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(), token_store=mem, clock=clock)
        token = mgr.refresh(kind='scheduled')
        self.assertNotEqual(token, 'AT-0249')
        # The stored refresh token is used first (no OTP needed).
        self.assertEqual(token, 'AT-RT')
        self.assertEqual(mgr.status()['source'], 'refresh_token')
        self.assertTrue(mgr.status()['valid'])
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertEqual(tails, ['validate-refresh-token'])

    def test_worker_child_token_is_not_the_dead_0249_token(self):
        mem = self._store_0249()
        clock = FakeClock(ist(2026, 12, 4, 9, 13, 5))
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(), token_store=mem, clock=clock)
        self.assertNotEqual(mgr.get_access_token(), 'AT-0249')

    def test_store_token_issued_after_0630_is_still_reused(self):
        mem = MemoryTokenStore({
            'access_token': 'AT-0701', 'refresh_token': 'RT-STORED',
            'issued_at': ist(2026, 12, 4, 7, 1, 50).isoformat()})
        clock = FakeClock(ist(2026, 12, 4, 9, 13, 5))
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(), token_store=mem, clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-0701')
        self.assertEqual(mgr.status()['source'], 'store')
        self.assertEqual(sess.calls, [])

    def test_previous_day_token_still_valid_before_0630(self):
        # A token from 08:30 yesterday is genuinely valid until 06:30.
        mem = MemoryTokenStore({
            'access_token': 'AT-YDAY', 'refresh_token': 'RT-STORED',
            'issued_at': ist(2026, 12, 3, 8, 30, 10).isoformat()})
        clock = FakeClock(ist(2026, 12, 4, 2, 49, 47))
        mgr, sess, clock, sleep = make_manager(
            session=FakeFyersSession(), token_store=mem, clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-YDAY')
        self.assertEqual(sess.calls, [])


class InMemoryTokenAcross0630Tests(unittest.TestCase):
    def test_cached_0249_token_is_invalid_after_0630(self):
        clock = FakeClock(ist(2026, 12, 4, 2, 49, 47))
        mgr, sess, clock, sleep = make_manager(clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-NEW')
        self.assertTrue(mgr.status()['valid'])
        clock.advance(hours=3, minutes=40)   # 06:29:47+
        self.assertTrue(mgr.status()['valid'])
        clock.advance(minutes=1)             # past 06:30
        st = mgr.status()
        self.assertFalse(st['valid'])
        self.assertEqual(st['next_refresh_ist'],
                         ist(2026, 12, 4, 8, 30).isoformat())
        self.assertNotEqual(mgr.last_success_date(), clock.now.date())

    def test_get_access_token_after_0630_gets_a_new_token(self):
        clock = FakeClock(ist(2026, 12, 4, 2, 49, 47))
        sess = FakeFyersSession(access_token='AT-0249')
        mgr, sess, clock, sleep = make_manager(session=sess, clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-0249')
        clock.advance(hours=6, minutes=24)   # 09:13
        sess.access_token = 'AT-0913'
        sess.rt_access_token = 'AT-0913-RT'
        token = mgr.get_access_token()
        self.assertIsNotNone(token)
        self.assertNotEqual(token, 'AT-0249')


class SupervisorDailyRefreshTests(unittest.TestCase):
    def test_0830_refresh_runs_when_only_token_is_from_0249(self):
        import render_app as ra
        import render_schedule as rsch
        store = make_store()
        self.addCleanup(store.close)
        clock = FakeClock(ist(2026, 12, 4, 2, 49, 47))
        sess = FakeFyersSession(access_token='AT-0249')
        mgr, sess, clock, sleep = make_manager(session=sess, clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-0249')
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.lease_held = True
        sup._fyers_auth = mgr
        clock.now = ist(2026, 12, 4, 8, 30, 5)
        sess.access_token = 'AT-0830'
        before = len(sess.calls)
        with mock.patch.object(rsch, 'is_trading_day', lambda d: True):
            sup._maybe_refresh_token(now=clock.now)
        self.assertGreater(len(sess.calls), before)
        self.assertTrue(mgr.status()['valid'])
        self.assertEqual(mgr.last_success_date(), date(2026, 12, 4))

    def test_0830_refresh_skipped_when_token_from_0701(self):
        import render_app as ra
        import render_schedule as rsch
        store = make_store()
        self.addCleanup(store.close)
        clock = FakeClock(ist(2026, 12, 4, 7, 1, 45))
        mgr, sess, clock, sleep = make_manager(clock=clock)
        self.assertEqual(mgr.refresh(kind='scheduled'), 'AT-NEW')
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.lease_held = True
        sup._fyers_auth = mgr
        clock.now = ist(2026, 12, 4, 8, 30, 5)
        before = len(sess.calls)
        with mock.patch.object(rsch, 'is_trading_day', lambda d: True):
            sup._maybe_refresh_token(now=clock.now)
        self.assertEqual(len(sess.calls), before)


if __name__ == '__main__':
    unittest.main()
