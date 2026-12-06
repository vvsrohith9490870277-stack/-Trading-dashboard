"""Tests for the Fyers 06:30 token-day expiry (brief 4 Dec 2026).

Fyers access tokens expire daily at 06:30 IST. A token issued at
02:49 is dead from 06:30, but the auth manager used to treat a token
as valid for the whole IST calendar date it was issued, so it kept
reusing the dead token, skipped the 08:30 refresh, and /health
showed valid=True. A token counts as "today's" only if it was
issued at or after the most recent 06:30 IST (its "token day").

All Fyers HTTP is faked (FakeFyersSession from test_render_fyers_auth);
no test ever touches Fyers. No real secret is used: every credential
and token below is a fake.
"""
import sys
import unittest
from datetime import date, datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import render_fyers_auth as rfa
import test_render_fyers_auth as tfa

IST = rfa.IST


def _store_token(issued):
    return tfa.MemoryTokenStore({
        'access_token': 'AT-0249', 'refresh_token': 'RT-STORED',
        'issued_at': issued.isoformat()})


class TokenDayTests(unittest.TestCase):
    def test_fyers_token_day_boundary(self):
        # Exactly 06:30:00 belongs to the new day; 06:29:59 to the old.
        self.assertEqual(
            rfa.fyers_token_day(datetime(2026, 12, 4, 6, 30, 0, tzinfo=IST)),
            date(2026, 12, 4))
        self.assertEqual(
            rfa.fyers_token_day(datetime(2026, 12, 4, 6, 29, 59, tzinfo=IST)),
            date(2026, 12, 3))
        self.assertEqual(
            rfa.fyers_token_day(datetime(2026, 12, 4, 0, 0, 0, tzinfo=IST)),
            date(2026, 12, 3))
        self.assertEqual(
            rfa.fyers_token_day(datetime(2026, 12, 4, 23, 59, 59, tzinfo=IST)),
            date(2026, 12, 4))
        self.assertEqual(
            rfa.fyers_token_day(datetime(2026, 12, 5, 6, 30, 0, tzinfo=IST)),
            date(2026, 12, 5))

    def test_token_0249_not_valid_at_0701(self):
        # The 4 Dec incident: token issued 02:49, boot at 07:01 must
        # NOT reuse it, and the boot refresh must do a real refresh.
        mem = _store_token(datetime(2026, 12, 4, 2, 49, tzinfo=IST))
        clock = tfa.FakeClock(datetime(2026, 12, 4, 7, 1, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-STORED'},
            token_store=mem, clock=clock, nudge=False)
        self.assertIsNone(mgr._same_day_store_token(clock.now))
        token = mgr.refresh(kind='scheduled')
        self.assertEqual(token, 'AT-RT')
        self.assertNotEqual(token, 'AT-0249')
        tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
        self.assertIn('validate-refresh-token', tails)

    def test_token_0249_valid_at_0600(self):
        # Before 06:30 the 02:49 token is still inside its token day.
        mem = _store_token(datetime(2026, 12, 4, 2, 49, tzinfo=IST))
        clock = tfa.FakeClock(datetime(2026, 12, 4, 6, 0, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            token_store=mem, clock=clock, nudge=False)
        self.assertIsNotNone(mgr._same_day_store_token(clock.now))
        self.assertEqual(mgr.get_access_token(), 'AT-0249')
        self.assertEqual(sess.calls, [])

    def test_token_0705_valid_late_then_dead_next_0631(self):
        mem = _store_token(datetime(2026, 12, 4, 7, 5, tzinfo=IST))
        # The stored token here was issued 07:05, so rename it for
        # clarity: the fixture token is AT-0249 in name only.
        mem._token['access_token'] = 'AT-0705'
        clock = tfa.FakeClock(datetime(2026, 12, 4, 23, 59, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            token_store=mem, clock=clock, nudge=False)
        self.assertEqual(mgr.get_access_token(), 'AT-0705')
        self.assertEqual(sess.calls, [])
        # Same token at 06:31 the next day: past the 06:30 expiry.
        clock.now = datetime(2026, 12, 5, 6, 31, tzinfo=IST)
        mgr2, sess2, _, _ = tfa.make_manager(
            token_store=mem, clock=clock, nudge=False)
        self.assertIsNone(mgr2._same_day_store_token(clock.now))

    def test_0830_refresh_runs_when_store_token_0249(self):
        # The 08:30 scheduled refresh must run when the stored token
        # was issued 02:49 the same calendar date (it is already
        # expired under the 06:30 rule).
        import render_app as ra
        import render_schedule as rsch
        mem = _store_token(datetime(2026, 12, 4, 2, 49, tzinfo=IST))
        clock = tfa.FakeClock(datetime(2026, 12, 4, 8, 30, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-STORED'},
            token_store=mem, clock=clock, nudge=False)
        store = tfa.make_store()
        try:
            sup = ra.Supervisor.__new__(ra.Supervisor)
            sup.store = store
            sup.namespace = 'paper_v2'
            sup.mode = 'live'
            sup.owner_id = 'render:h:1:1'
            sup.lease_held = True
            sup.breakers = {}
            sup._job_thread = None
            sup._boot_actions_done = False
            sup._fyers_auth = mgr
            orig_day = rsch.is_trading_day
            rsch.is_trading_day = lambda day: True
            try:
                sup._maybe_refresh_token(
                    now=datetime(2026, 12, 4, 8, 30, tzinfo=IST))
            finally:
                rsch.is_trading_day = orig_day
            self.assertNotEqual(mgr.status()['source'], 'store')
            self.assertGreater(len(sess.calls), 0)
            tails = [c['url'].rsplit('/', 1)[-1] for c in sess.calls]
            self.assertIn('validate-refresh-token', tails)
        finally:
            store.close()

    def test_status_valid_false_for_0249_token_at_0915(self):
        # Reproduce the /health bug: a token accepted at 03:00 (still
        # inside its token day) must show valid=False at 09:15, after
        # the 06:30 expiry.
        mem = _store_token(datetime(2026, 12, 4, 2, 49, tzinfo=IST))
        clock = tfa.FakeClock(datetime(2026, 12, 4, 3, 0, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            token_store=mem, clock=clock, nudge=False)
        self.assertEqual(mgr.get_access_token(), 'AT-0249')
        self.assertTrue(mgr.status()['valid'])
        clock.now = datetime(2026, 12, 4, 9, 15, tzinfo=IST)
        self.assertFalse(mgr.status()['valid'])

    def test_child_env_does_not_inject_expired_token(self):
        # A child (worker/job) must never be handed the dead 02:49
        # token after 06:30; it gets a fresh one (or none) instead.
        import os
        from unittest import mock
        import render_app as ra
        mem = _store_token(datetime(2026, 12, 4, 2, 49, tzinfo=IST))
        clock = tfa.FakeClock(datetime(2026, 12, 4, 9, 15, tzinfo=IST))
        mgr, sess, clock, sleep = tfa.make_manager(
            env_extra={'FYERS_REFRESH_TOKEN': 'RT-STORED'},
            token_store=mem, clock=clock, nudge=False)
        store = tfa.make_store()
        try:
            sup = ra.Supervisor.__new__(ra.Supervisor)
            sup.store = store
            sup.namespace = 'paper_v2'
            sup.mode = 'live'
            sup.owner_id = 'render:h:1:1'
            sup.lease_held = False
            sup.breakers = {}
            sup._job_thread = None
            sup._boot_actions_done = False
            sup._fyers_auth = mgr
            with mock.patch.dict(os.environ, {}, clear=True):
                env = sup._child_env()
            self.assertNotEqual(env.get('FYERS_ACCESS_TOKEN'), 'AT-0249')
            self.assertGreater(len(sess.calls), 0)
        finally:
            store.close()


if __name__ == '__main__':
    unittest.main()
