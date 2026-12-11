"""In-app Render self-keepalive: public /health pings during 08:00-19:35 IST.

The end is derived from render_schedule.json (last slot 19:00 + the
mirror_old_db 1200s timeout + 15 min), not hard-coded; see
render_keepalive.window_end_time."""
from __future__ import annotations

import unittest
from datetime import datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo
from unittest import mock

IST = ZoneInfo('Asia/Kolkata')

# A Monday, Friday and Saturday in the repo calendar window.
MON = datetime(2026, 11, 23, 10, 0, tzinfo=IST)  # weekday, not a holiday
FRI_0800 = datetime(2026, 11, 27, 8, 0, tzinfo=IST)
FRI_0759 = datetime(2026, 11, 27, 7, 59, tzinfo=IST)
FRI_1759 = datetime(2026, 11, 27, 17, 59, tzinfo=IST)
FRI_1800 = datetime(2026, 11, 27, 18, 0, tzinfo=IST)
FRI_1830 = datetime(2026, 11, 27, 18, 30, tzinfo=IST)
FRI_1914 = datetime(2026, 11, 27, 19, 14, tzinfo=IST)
FRI_1915 = datetime(2026, 11, 27, 19, 15, tzinfo=IST)
FRI_1916 = datetime(2026, 11, 27, 19, 16, tzinfo=IST)
FRI_1934 = datetime(2026, 11, 27, 19, 34, tzinfo=IST)
FRI_1935 = datetime(2026, 11, 27, 19, 35, tzinfo=IST)
FRI_1936 = datetime(2026, 11, 27, 19, 36, tzinfo=IST)
SAT = datetime(2026, 11, 28, 10, 0, tzinfo=IST)
SAT_1830 = datetime(2026, 11, 28, 18, 30, tzinfo=IST)
# 2026-11-11 is listed in config.json holidays? we'll inject our own.


def _cfg(holidays=None):
    return {
        'calendar_valid_from': '2026-01-01',
        'calendar_valid_through': '2026-12-31',
        'holidays': list(holidays or []),
        'regular_session': ['09:15', '15:30'],
        'special_sessions': {},
    }


class FakeClock:
    def __init__(self, start):
        self.now = start

    def __call__(self):
        return self.now

    def advance(self, **kw):
        self.now = self.now + timedelta(**kw)


class FakeSleep:
    def __init__(self, clock=None, stop_after=None):
        self.calls = []
        self.clock = clock
        self.stop_after = stop_after  # stop after this many sleep calls
        self._n = 0

    def __call__(self, seconds):
        self.calls.append(seconds)
        self._n += 1
        if self.clock is not None:
            self.clock.advance(seconds=seconds)
        if self.stop_after is not None and self._n >= self.stop_after:
            raise _StopLoop()


class _StopLoop(Exception):
    """Test-only: end the keepalive loop after enough sleeps."""


class FakeGet:
    def __init__(self, fail=False, fail_once=False):
        self.calls = []
        self.fail = fail
        self.fail_once = fail_once
        self._failed = False

    def __call__(self, url, timeout=None, **kw):
        self.calls.append({'url': url, 'timeout': timeout, 'kw': kw})
        if self.fail or (self.fail_once and not self._failed):
            self._failed = True
            raise ConnectionError('boom')
        return mock.Mock(status_code=200)


def _import():
    import render_keepalive as rk
    return rk


class KeepaliveWindowTests(unittest.TestCase):
    def test_module_importable(self):
        # Fails on main until render_keepalive.py exists.
        rk = _import()
        self.assertTrue(hasattr(rk, 'in_window'))
        self.assertTrue(hasattr(rk, 'enabled'))
        self.assertTrue(hasattr(rk, 'public_health_url'))

    def test_disabled_when_url_absent(self):
        rk = _import()
        self.assertFalse(rk.enabled(env={}))
        self.assertIsNone(rk.public_health_url(env={}))
        self.assertIsNone(rk.start_keepalive_thread(
            _cfg(), lambda: True, env={}))

    def test_disabled_when_flag_off(self):
        rk = _import()
        env = {
            'RENDER_EXTERNAL_URL': 'https://signal-atlas-paper.onrender.com',
            'RENDER_SELF_KEEPALIVE': '0',
        }
        self.assertFalse(rk.enabled(env=env))
        self.assertIsNone(rk.start_keepalive_thread(
            _cfg(), lambda: True, env=env))

    def test_enabled_when_public_url_set(self):
        rk = _import()
        env = {'RENDER_EXTERNAL_URL': 'https://signal-atlas-paper.onrender.com'}
        self.assertTrue(rk.enabled(env=env))
        self.assertEqual(
            rk.public_health_url(env=env),
            'https://signal-atlas-paper.onrender.com/health')
        self.assertEqual(
            rk.public_health_url(env={
                'RENDER_EXTERNAL_URL': 'signal-atlas-paper.onrender.com'}),
            'https://signal-atlas-paper.onrender.com/health')

    def test_loopback_url_is_rejected(self):
        # Loopback pings do not count as inbound traffic on Render.
        rk = _import()
        for raw in ('http://127.0.0.1:10000',
                    'http://localhost:10000',
                    'http://[::1]/'):
            self.assertIsNone(rk.public_health_url(env={
                'RENDER_EXTERNAL_URL': raw}), raw)
            self.assertFalse(rk.enabled(env={'RENDER_EXTERNAL_URL': raw}))

    def test_window_weekdays_0800_to_derived_end_ist(self):
        rk = _import()
        cfg = _cfg()
        self.assertTrue(rk.in_window(FRI_0800, cfg))
        self.assertTrue(rk.in_window(FRI_1759, cfg))
        self.assertTrue(rk.in_window(MON, cfg))
        self.assertFalse(rk.in_window(FRI_0759, cfg))
        # 18:00 is now inside the window (derived end is 19:35 today).
        self.assertTrue(rk.in_window(FRI_1800, cfg))
        self.assertFalse(rk.in_window(SAT, cfg))

    def test_window_on_at_1830_trading_day(self):
        # A record_outages slot is due at 18:30 on a Friday.
        rk = _import()
        self.assertTrue(rk.in_window(FRI_1830, _cfg()))

    def test_window_on_at_1800_and_until_margin(self):
        rk = _import()
        cfg = _cfg()
        self.assertTrue(rk.in_window(FRI_1800, cfg))
        self.assertTrue(rk.in_window(FRI_1914, cfg))
        # 19:15 is inside now: the 19:00 mirror job carries a 1200s
        # timeout, so the derived end moved to 19:35.
        self.assertTrue(rk.in_window(FRI_1915, cfg))
        self.assertTrue(rk.in_window(FRI_1934, cfg))
        # Exclusive end on today's derived 19:35.
        self.assertFalse(rk.in_window(FRI_1935, cfg))
        self.assertFalse(rk.in_window(FRI_1936, cfg))

    def test_window_off_on_weekend(self):
        rk = _import()
        self.assertFalse(rk.in_window(SAT_1830, _cfg()))
        self.assertFalse(rk.in_window(SAT, _cfg()))

    def test_window_off_on_holiday(self):
        rk = _import()
        # 2026-11-27 is a Friday; mark it a holiday.
        self.assertFalse(rk.in_window(
            FRI_1830, _cfg(holidays=['2026-11-27'])))
        self.assertTrue(rk.in_window(FRI_1830, _cfg(holidays=[])))

    def test_window_end_derived_from_schedule(self):
        rk = _import()
        # Latest slot 20:00, no timeout -> exclusive end 20:15.
        late = {'jobs': [
            {'name': 'a', 'enabled': True, 'time': '08:45'},
            {'name': 'b', 'enabled': True, 'time': '20:00'},
        ]}
        self.assertEqual(rk.window_end_time(late), dt_time(20, 15))
        # 18:50 slot + timeout_s=1200 (20 min) -> 19:10 + 15 = 19:25.
        timed = {'jobs': [
            {'name': 'a', 'enabled': True, 'time': '18:50',
             'timeout_s': 1200},
        ]}
        self.assertEqual(rk.window_end_time(timed), dt_time(19, 25))
        # Disabled jobs do not move the end.
        off = {'jobs': [
            {'name': 'a', 'enabled': True, 'time': '18:00'},
            {'name': 'b', 'enabled': False, 'time': '23:00'},
        ]}
        self.assertEqual(rk.window_end_time(off), dt_time(18, 15))
        # Today's real schedule derives 19:35 (mirror_old_db 19:00 +
        # 1200s timeout + 15 min margin).
        self.assertEqual(rk.window_end_time(), dt_time(19, 35))

    def test_window_skips_nse_holiday(self):
        rk = _import()
        # 2026-11-23 is a Monday; mark it a holiday.
        holiday = datetime(2026, 11, 23, 10, 0, tzinfo=IST)
        self.assertFalse(rk.in_window(holiday, _cfg(holidays=['2026-11-23'])))
        self.assertTrue(rk.in_window(holiday, _cfg(holidays=[])))


class KeepaliveLoopTests(unittest.TestCase):
    def _run(self, now, get, env=None, config=None, jitter=0,
             stop_after_sleeps=1):
        rk = _import()
        clock = FakeClock(now)
        sleep = FakeSleep(clock=clock, stop_after=stop_after_sleeps)
        stopper = {'stop': False}

        def stop_fn():
            return stopper['stop']

        keeper = rk.KeepAlive(
            config=config if config is not None else _cfg(),
            env=env or {
                'RENDER_EXTERNAL_URL':
                    'https://signal-atlas-paper.onrender.com',
            },
            get_fn=get, sleep_fn=sleep, now_fn=clock,
            jitter_fn=lambda lo, hi: jitter, stop_fn=stop_fn)
        try:
            keeper.serve_forever()
        except _StopLoop:
            stopper['stop'] = True
        return keeper, get, sleep, clock

    def test_ping_uses_public_health_url_not_loopback(self):
        get = FakeGet()
        self._run(MON, get, stop_after_sleeps=1)
        self.assertEqual(len(get.calls), 1)
        self.assertEqual(
            get.calls[0]['url'],
            'https://signal-atlas-paper.onrender.com/health')
        self.assertNotIn('127.0.0.1', get.calls[0]['url'])
        self.assertNotIn('localhost', get.calls[0]['url'])

    def test_timeout_is_about_10_seconds(self):
        get = FakeGet()
        self._run(MON, get, stop_after_sleeps=1)
        self.assertEqual(get.calls[0]['timeout'], 10)

    def test_no_ping_outside_window(self):
        get = FakeGet()
        self._run(FRI_0759, get, stop_after_sleeps=1)
        self.assertEqual(get.calls, [])

    def test_no_ping_after_window_ends(self):
        # 19:35 is past the derived end (19:00 mirror slot + 1200s
        # timeout + 15 min margin).
        get = FakeGet()
        self._run(FRI_1935, get, stop_after_sleeps=1)
        self.assertEqual(get.calls, [])
        self._run(FRI_1936, get, stop_after_sleeps=1)
        self.assertEqual(get.calls, [])

    def test_no_ping_on_holiday(self):
        get = FakeGet()
        self._run(MON, get, config=_cfg(holidays=['2026-11-23']),
                  stop_after_sleeps=1)
        self.assertEqual(get.calls, [])

    def test_interval_is_about_8_minutes_with_jitter(self):
        get = FakeGet()
        keeper, get, sleep, clock = self._run(
            MON, get, jitter=15, stop_after_sleeps=1)
        # After a ping, the loop sleeps ~8 minutes plus the injected jitter.
        self.assertTrue(sleep.calls, 'expected a sleep after the ping')
        # The first sleep may be a 1s slice; the planned wait is recorded.
        self.assertGreaterEqual(keeper.last_wait_s, 8 * 60 - 45)
        self.assertLessEqual(keeper.last_wait_s, 8 * 60 + 45)
        self.assertGreaterEqual(keeper.last_wait_s, 6 * 60)

    def test_failure_is_swallowed_no_tight_retry(self):
        get = FakeGet(fail=True)
        keeper, get, sleep, clock = self._run(
            MON, get, jitter=0, stop_after_sleeps=1)
        self.assertGreaterEqual(len(get.calls), 1)
        self.assertGreaterEqual(keeper.last_wait_s, 6 * 60)
        # last_ok_at stays unset; last_error is classified, not a secret.
        self.assertIsNone(keeper.status()['last_ok_at'])
        self.assertEqual(keeper.status()['last_error'], 'ConnectionError')

    def test_success_records_last_ok_at(self):
        get = FakeGet()
        keeper, get, sleep, clock = self._run(MON, get, stop_after_sleeps=1)
        st = keeper.status()
        self.assertTrue(st['enabled'])
        self.assertEqual(st['last_ok_at'], MON.isoformat())
        self.assertIsNone(st['last_error'])

    def test_clean_shutdown_stops_loop(self):
        rk = _import()
        get = FakeGet()
        clock = FakeClock(MON)
        sleeps = []
        stop = {'n': 0}

        def stop_fn():
            return stop['n'] >= 3

        def sleep_fn(seconds):
            sleeps.append(seconds)
            stop['n'] += 1
            clock.advance(seconds=min(seconds, 1))

        keeper = rk.KeepAlive(
            config=_cfg(),
            env={'RENDER_EXTERNAL_URL':
                 'https://signal-atlas-paper.onrender.com'},
            get_fn=get, sleep_fn=sleep_fn, now_fn=clock,
            jitter_fn=lambda lo, hi: 0, stop_fn=stop_fn)
        keeper.serve_forever()  # must return, not hang
        self.assertGreaterEqual(len(sleeps), 1)

    def test_start_twice_is_single_instance(self):
        rk = _import()
        rk._reset_for_tests()
        env = {'RENDER_EXTERNAL_URL':
               'https://signal-atlas-paper.onrender.com'}
        get = FakeGet()
        a = rk.start_keepalive_thread(
            _cfg(), lambda: True, env=env, get_fn=get)
        b = rk.start_keepalive_thread(
            _cfg(), lambda: True, env=env, get_fn=get)
        self.assertIsNotNone(a)
        self.assertIs(a, b)
        rk._reset_for_tests()


class KeepaliveHealthTests(unittest.TestCase):
    def test_snapshot_includes_self_keepalive(self):
        import render_health as rh
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1', 'epoch': 1},
            worker={'state': 'running', 'pid': 1, 'rss_mb': 10,
                    'restarts': 0},
            jobs={}, uptime_seconds=1, memory_mb=10,
            self_keepalive={'enabled': True,
                            'last_ok_at': MON.isoformat(),
                            'last_error': None})
        self.assertIn('self_keepalive', snap)
        self.assertEqual(snap['self_keepalive']['last_ok_at'],
                         MON.isoformat())
        self.assertTrue(snap['self_keepalive']['enabled'])

    def test_snapshot_default_self_keepalive_when_omitted(self):
        import render_health as rh
        snap = rh.build_snapshot(
            mode='live', namespace='paper_v2', active_runner='render',
            lease_held=True, lease={'owner_id': 'render:h:1:1', 'epoch': 1},
            worker={'state': 'running', 'pid': 1, 'rss_mb': 10,
                    'restarts': 0},
            jobs={}, uptime_seconds=1, memory_mb=10)
        self.assertIn('self_keepalive', snap)
        self.assertFalse(snap['self_keepalive']['enabled'])
        self.assertIsNone(snap['self_keepalive']['last_ok_at'])

    def test_module_has_no_fyers_or_broker_imports(self):
        import ast
        from pathlib import Path
        src = Path(__file__).resolve().parents[1] / 'render_keepalive.py'
        tree = ast.parse(src.read_text())
        names = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(a.name.split('.')[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                names.add(node.module.split('.')[0])
        for banned in ('fyers_auth', 'render_fyers_auth', 'engine'):
            self.assertNotIn(banned, names)


if __name__ == '__main__':
    unittest.main()
