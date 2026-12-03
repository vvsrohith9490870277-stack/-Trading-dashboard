"""Self-keepalive for the Render free tier (public /health pings).

The free plan sleeps a web service after about 15 minutes without
*inbound* HTTP. The supervisor, the scheduler and the engine worker all
stop when that happens. Loopback requests do not count. Once some
external request (cron-job.org, a dashboard visit, a manual /health)
has woken the process, this module keeps it awake through weekday
08:00-18:00 IST by GETting the service's own public URL.

It never talks to Fyers, never places an order, never writes the
store, and never raises into the supervisor. RENDER_EXTERNAL_URL
must be set (Render provides it); without it this is a no-op, so
local tests and the box are untouched. Set RENDER_SELF_KEEPALIVE=0
to disable even when the URL is present.
"""
from __future__ import annotations

import os
import random
import threading
import time
import urllib.error
import urllib.request
from urllib.parse import urlparse
from datetime import datetime, time as dt_time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')

INTERVAL_S = 8 * 60
JITTER_S = 30
MIN_INTERVAL_S = 6 * 60
TIMEOUT_S = 10
RECHECK_S = 60
WINDOW_START = dt_time(8, 0)
WINDOW_END = dt_time(18, 0)
URL_ENV = 'RENDER_EXTERNAL_URL'
FLAG_ENV = 'RENDER_SELF_KEEPALIVE'

_lock = threading.Lock()
_instance = None


def public_health_url(env=None):
    """Absolute public /health URL, or None when unset or loopback."""
    env = os.environ if env is None else env
    raw = (env.get(URL_ENV) or '').strip()
    if not raw:
        return None
    parsed = urlparse(raw if '://' in raw else 'https://' + raw)
    host = (parsed.hostname or '').lower()
    if host in ('127.0.0.1', 'localhost', '::1', '0.0.0.0'):
        return None
    base = raw.rstrip('/')
    if '://' not in base:
        base = 'https://' + base
    if base.endswith('/health'):
        return base
    return base + '/health'


def enabled(env=None):
    """True when a public URL is configured and the disable flag is off."""
    env = os.environ if env is None else env
    flag = (env.get(FLAG_ENV) or '1').strip().lower()
    if flag in ('0', 'false', 'no', 'off'):
        return False
    return public_health_url(env) is not None


def default_status():
    return {'enabled': False, 'last_ok_at': None, 'last_error': None}


def in_window(now, config=None):
    """Weekdays 08:00-18:00 IST, skipping NSE holidays when config is given."""
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    else:
        now = now.astimezone(IST)
    moment = now.timetz().replace(tzinfo=None)
    if not (WINDOW_START <= moment < WINDOW_END):
        return False
    return _is_keepalive_day(now.date(), config)


def _is_keepalive_day(day, config):
    if config is None:
        return day.weekday() < 5
    key = day.isoformat()
    if key in (config.get('special_sessions') or {}):
        return True
    lo = config.get('calendar_valid_from') or ''
    hi = config.get('calendar_valid_through') or ''
    if lo and hi and not (lo <= key <= hi):
        return False
    if key in (config.get('holidays') or []):
        return False
    return day.weekday() < 5


def _default_get(url, timeout=None, **_kw):
    """HTTPS GET. HTTP error statuses still mean inbound traffic arrived."""
    req = urllib.request.Request(url, method='GET')
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read(256)
            return resp
    except urllib.error.HTTPError as ex:
        # 503 (lease_lost / degraded) still reached the public proxy.
        try:
            ex.read(256)
        except Exception:
            pass
        return ex


class KeepAlive:
    """One ping loop. Injectable clock/sleep/GET so tests never wait or net."""

    def __init__(self, config, env=None, get_fn=None, sleep_fn=None,
                 now_fn=None, jitter_fn=None, stop_fn=None, state_fn=None):
        self.config = config or {}
        self.env = dict(os.environ if env is None else env)
        self._get = get_fn or _default_get
        self._sleep = sleep_fn or time.sleep
        self._now = now_fn or (lambda: datetime.now(IST))
        self._jitter = jitter_fn or random.uniform
        self._stop = stop_fn or (lambda: False)
        self._state_fn = state_fn
        self._last_ok_at = None
        self._last_error = None
        self.last_wait_s = None

    def status(self):
        return {
            'enabled': enabled(self.env),
            'last_ok_at': self._last_ok_at,
            'last_error': self._last_error,
        }

    def _publish(self):
        if self._state_fn is not None:
            try:
                self._state_fn(self.status())
            except Exception:
                pass

    def _sleep_sliced(self, seconds):
        remaining = max(0, float(seconds))
        while remaining > 0 and not self._stop():
            slice_s = 1 if remaining > 1 else remaining
            self._sleep(slice_s)
            remaining -= slice_s

    def _wait_s(self):
        wait = INTERVAL_S + float(self._jitter(-JITTER_S, JITTER_S))
        return max(MIN_INTERVAL_S, wait)

    def _ping(self, now):
        url = public_health_url(self.env)
        if not url:
            return
        self._get(url, timeout=TIMEOUT_S)
        self._last_ok_at = now.isoformat()
        self._last_error = None
        print('self-keepalive ping ok', flush=True)

    def serve_forever(self):
        """Run until stop_fn is true. Never raises to the caller."""
        while not self._stop():
            try:
                now = self._now()
                if enabled(self.env) and in_window(now, self.config):
                    try:
                        self._ping(now)
                    except Exception as ex:
                        self._last_error = type(ex).__name__
                        print('self-keepalive ping error: %s' % type(ex).__name__,
                              flush=True)
                    self.last_wait_s = self._wait_s()
                    self._publish()
                    self._sleep_sliced(self.last_wait_s)
                else:
                    self.last_wait_s = RECHECK_S
                    self._publish()
                    self._sleep_sliced(self.last_wait_s)
            except Exception:
                # A sleep/clock failure must not kill the thread; back off.
                try:
                    self._sleep_sliced(RECHECK_S)
                except Exception:
                    return


def start_keepalive_thread(config, stop_fn, env=None, state_fn=None,
                           get_fn=None, sleep_fn=None, now_fn=None,
                           jitter_fn=None):
    """Start at most one daemon loop. Returns the KeepAlive, or None."""
    global _instance
    if not enabled(env):
        return None
    with _lock:
        if _instance is not None:
            return _instance
        keeper = KeepAlive(
            config, env=env, get_fn=get_fn, sleep_fn=sleep_fn,
            now_fn=now_fn, jitter_fn=jitter_fn, stop_fn=stop_fn,
            state_fn=state_fn)
        thread = threading.Thread(target=_run_safe, args=(keeper,),
                                  daemon=True, name='render-self-keepalive')
        thread.start()
        _instance = keeper
        return keeper


def _run_safe(keeper):
    try:
        keeper.serve_forever()
    except Exception:
        pass


def _reset_for_tests():
    """Drop the singleton so tests can start a fresh instance."""
    global _instance
    with _lock:
        _instance = None
