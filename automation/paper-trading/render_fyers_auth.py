"""Fyers token auto-refresh for the Render service (brief 23 Nov 2026).

The supervisor owns one FyersTokenManager. After a successful
refresh-token grant or TOTP login it writes the access token (and
the refresh token, when one is returned) to the existing Fernet-
encrypted token store, so a later Render process can reuse a
same-day token without another TOTP login. It never writes a token
to disk or to .env, and it never logs a token value. A previous-day
store token is ignored (Fyers access tokens do not survive the
IST day). The engine's own on-demand refresh (MarketData.refresh)
still writes to the same store, as before.

How the token is obtained (in order):
  1. the in-memory cache, when the token was obtained today IST;
  2. FYERS_ACCESS_TOKEN from the environment (the hand-pasted token,
     kept for backward compatibility);
  3. a same-day access token from the encrypted token store;
  4. the refresh-token grant: POST validate-refresh-token with the
     stored FYERS_REFRESH_TOKEN and the PIN (the refresh token is
     valid 15 days, so this avoids a full login most days);
  5. the full TOTP+PIN login via fyers_auth.refresh_token.

A login is only ever attempted when render_trial.login_allowed says so
(live mode, FYERS_AUTO_LOGIN=1, and the login secrets present); in
trial mode, or with no secrets, the manager stays in legacy mode and
never touches Fyers. Attempts are bounded (at most 3 per hour, with
backoff) and an auth failure opens a 30-minute circuit, so a bad
secret can never hammer the login or lock the Fyers account. Every
log line and exception text passes through the redactor, and the
/health status never carries a token value.

Fyers access tokens expire daily at 06:30 IST, so a token is valid
only inside its 06:30-to-06:30 "token day": a datetime before 06:30
belongs to the previous token day (see fyers_token_day). A token
issued at 02:49 is dead from 06:30 even though it is the same IST
calendar date; the manager must not reuse it, must not skip the
08:30 refresh for it, and /health must not report it valid.
"""
from __future__ import annotations

import hashlib
import threading
import time
from datetime import datetime, time as dtime, timedelta
from zoneinfo import ZoneInfo

import requests

import fyers_auth as fa

IST = ZoneInfo('Asia/Kolkata')

BASE_API = 'https://api-t1.fyers.in/api/v3'
VALIDATE_REFRESH_URL = BASE_API + '/validate-refresh-token'

# Daily refresh slot (IST) and its retry window.
REFRESH_AT = dtime(8, 30)
REFRESH_WINDOW_END = dtime(9, 5)
# Auth/lockout circuit: how long a failed login blocks further attempts.
CIRCUIT_OPEN_SECONDS = 1800
# A Fyers send_otp HTTP 429 is a rate limit: 30 minutes is shorter than
# a typical Render free-tier sleep/wake cycle, so the cooldown is
# persisted and lasts 6 hours (long enough to cover every morning wake).
OTP_RATE_LIMIT_COOLDOWN_SECONDS = 6 * 3600
# At most this many login attempts in any rolling hour.
MAX_ATTEMPTS_PER_HOUR = 3
# On-demand refreshes (from get_access_token) are throttled to at most
# one attempt per this many seconds; scheduled refreshes are not.
ON_DEMAND_MIN_INTERVAL_S = 600
# A TOTP code is only used when at least this many seconds remain in
# its 30-second window.
TOTP_MIN_REMAINING_S = 5
# Fyers access tokens expire daily at 06:30 IST. A token counts as
# "today's" only if it was issued at or after the most recent 06:30.
TOKEN_EXPIRY_AT = dtime(6, 30)


def fyers_token_day(dt):
    """The token day a datetime belongs to (06:30-to-06:30 IST).

    A datetime before 06:30 IST belongs to the previous token day,
    so a token issued at 02:49 is already on the previous token day
    by 07:01 the same calendar date. `dt` must be timezone-aware
    (IST); a naive datetime is read as IST.
    """
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    dt = dt.astimezone(IST)
    day = dt.date()
    if dt.time() < TOKEN_EXPIRY_AT:
        day = day - timedelta(days=1)
    return day

LOGIN_CREDS = ('FYERS_CLIENT_ID', 'FYERS_APP_ID', 'FYERS_SECRET_ID',
               'FYERS_PIN', 'FYERS_TOTP_SECRET')

# Error codes that mean the credentials (not the network) failed. Only
# these open the 30-minute circuit; a transport failure does not.
AUTH_ERROR_CODES = frozenset({
    'send_otp_failed', 'verify_otp_failed', 'verify_pin_failed',
    'no_auth_code', 'no_access_token', 'refresh_token_failed',
})


def redact(text, secrets):
    """Remove every secret from `text` (fyers_auth.redact, same rule)."""
    return fa.redact(str(text), list(secrets or []))


def _app_id_hash(app_id_full, app_secret):
    return hashlib.sha256(
        ('%s:%s' % (app_id_full, app_secret)).encode()).hexdigest()


def refresh_via_refresh_token(creds, session=None):
    """One access token from a stored refresh token + PIN.

    POST validate-refresh-token with grant_type refresh_token, the
    appIdHash, the refresh token and the raw PIN. Returns
    {'access_token', 'refresh_token'?}. Raises FyersAuthError with a
    classified code (never a secret) on any failure. The refresh
    token is static for 15 days, so a new one is only returned when
    Fyers rotates it; the caller keeps whatever comes back.
    """
    app_id_full = creds['FYERS_APP_ID']
    app_secret = creds['FYERS_SECRET_ID']
    refresh_token = creds['FYERS_REFRESH_TOKEN']
    pin = creds['FYERS_PIN']
    if session is None:
        session = requests.Session()
    try:
        r = session.post(
            VALIDATE_REFRESH_URL,
            json={'grant_type': 'refresh_token',
                  'appIdHash': _app_id_hash(app_id_full, app_secret),
                  'refresh_token': refresh_token, 'pin': pin},
            timeout=30)
    except Exception:
        raise fa.FyersAuthError('token_refresh_failed') from None
    try:
        data = r.json()
    except Exception:
        raise fa.FyersAuthError('refresh_token_failed') from None
    access_token = (data or {}).get('access_token')
    if not access_token:
        raise fa.FyersAuthError('refresh_token_failed')
    out = {'access_token': access_token}
    if (data or {}).get('refresh_token'):
        out['refresh_token'] = data['refresh_token']
    return out


class FyersTokenManager:
    """In-memory Fyers token for one supervisor process.

    `env` is the environment to read secrets from (defaults to
    os.environ). `mode` is the render mode ('live' or 'trial'); a
    login is only attempted when render_trial.login_allowed allows
    it. `session_factory` builds the HTTP session (injectable for
    tests). `now_fn` returns the current aware IST datetime and
    `sleep_fn` sleeps (both injectable so tests never wait).
    `stored_refresh_token` is an optional callable returning the
    refresh token held in the encrypted token store, or None; a
    failure there fails closed to None. `token_store` is the
    encrypted TokenStore used to persist a successful login and to
    load a same-day access token; the manager never writes a token
    anywhere else. Persist failures are swallowed so this process
    can still use the in-memory token.
    """

    def __init__(self, env=None, mode='live', session_factory=None,
                 now_fn=None, sleep_fn=None, stored_refresh_token=None,
                 token_store=None):
        import os
        self._env = dict(os.environ) if env is None else dict(env)
        self._mode = mode
        self._session_factory = session_factory or requests.Session
        self._now_fn = now_fn or (lambda: datetime.now(IST))
        self._sleep_fn = sleep_fn or time.sleep
        self._stored_refresh_token = stored_refresh_token
        self._token_store = token_store
        self._lock = threading.Lock()
        self._token = None
        self._refresh_token = self._env.get('FYERS_REFRESH_TOKEN')
        self._source = None
        self._obtained_at = None
        self._attempts = []
        self._attempts_today = 0
        self._attempts_date = None
        self._last_error_code = None
        self._last_error_detail = None
        self._circuit_open_until = None
        self._last_attempt_at = None
        self._last_success_date = None
        self._load_persisted_circuit()

    # -- configuration -----------------------------------------------
    def credentials_present(self):
        return all(self._env.get(k) for k in LOGIN_CREDS)

    def login_allowed(self):
        import render_trial as rt
        return bool(rt.login_allowed(self._mode, self._env))

    def _can_login(self):
        return self.login_allowed() and self.credentials_present()

    def _available_refresh_token(self):
        """Refresh token from memory, the injected callback, or the store."""
        if self._refresh_token:
            return self._refresh_token
        if self._stored_refresh_token is not None:
            try:
                token = self._stored_refresh_token()
            except Exception:
                token = None
            if token:
                return token
        if self._token_store is not None:
            try:
                stored = self._token_store.get_token() or {}
                return stored.get('refresh_token')
            except Exception:
                return None
        return None

    def _secrets(self):
        return [self._env.get(k, '') for k in LOGIN_CREDS] + [
            self._env.get('FYERS_ACCESS_TOKEN', ''),
            self._env.get('FYERS_REFRESH_TOKEN', ''),
            self._token or '', self._refresh_token or '']

    # -- state ---------------------------------------------------------
    def _today(self):
        return self._now_fn().date()

    def _circuit_open(self, now):
        return (self._circuit_open_until is not None
                and now < self._circuit_open_until)

    def _open_circuit(self, now, seconds=None):
        seconds = CIRCUIT_OPEN_SECONDS if seconds is None else seconds
        self._circuit_open_until = now + timedelta(seconds=seconds)
        self._persist_circuit(True)

    def _close_circuit(self):
        self._circuit_open_until = None
        self._persist_circuit(False)

    def _load_persisted_circuit(self):
        """Restore a still-open cooldown after a process restart."""
        if (self._token_store is None
                or not hasattr(self._token_store, 'get_circuit')):
            return
        try:
            c = self._token_store.get_circuit() or {}
        except Exception:
            return
        if not c.get('open'):
            return
        until = (self._parse_issued_at(c.get('until'))
                 if c.get('until') else None)
        if until is None:
            at = self._parse_issued_at(c.get('at'))
            if at is None:
                return
            until = at + timedelta(seconds=CIRCUIT_OPEN_SECONDS)
        if self._now_fn() < until:
            self._circuit_open_until = until

    def _persist_circuit(self, is_open):
        if (self._token_store is None
                or not hasattr(self._token_store, 'put_circuit')):
            return
        try:
            until = (self._circuit_open_until.isoformat()
                     if is_open and self._circuit_open_until is not None
                     else None)
            at = self._now_fn().isoformat()
            self._token_store.put_circuit(bool(is_open), at=at, until=until)
        except Exception:
            return

    def _prune_attempts(self, now):
        hour_ago = now - timedelta(hours=1)
        self._attempts = [t for t in self._attempts if t > hour_ago]

    def _cached_token(self, now):
        if (self._token and self._obtained_at is not None
                and fyers_token_day(self._obtained_at) == fyers_token_day(now)):
            return self._token
        return None

    def last_success_date(self):
        with self._lock:
            return self._last_success_date

    # -- token ---------------------------------------------------------
    def get_access_token(self):
        """The token for today's IST session, refreshing if needed.

        Returns the cached token when it was obtained today, else the
        FYERS_ACCESS_TOKEN env value when set, else a same-day token
        from the encrypted store, else triggers one on-demand refresh
        (throttled to one attempt per 10 minutes). Returns None when
        no token is available; never raises.
        """
        now = self._now_fn()
        with self._lock:
            token = self._cached_token(now)
            if token:
                return token
            env_token = self._env.get('FYERS_ACCESS_TOKEN')
            if env_token:
                self._token = env_token
                self._source = 'env'
                self._obtained_at = now
                return env_token
            stored = self._same_day_store_token(now)
            if stored:
                self._accept_store_token(stored)
                return self._token
        return self.refresh(kind='on_demand')

    def refresh(self, kind='scheduled'):
        """Obtain a fresh token (refresh-token path, then full login).

        `kind` is 'scheduled' (startup / 08:30) or 'on_demand' (from
        get_access_token). Returns the access token, or None when no
        token could be obtained. Never raises, never logs a secret,
        and persists it to the encrypted token store when one was
        provided. Bounded: at most 3 attempts per rolling hour, a
        30-minute circuit after an auth failure, and on-demand
        attempts at most once per 10 minutes.

        An open OTP-429 cooldown still allows the refresh-token grant
        (validate-refresh-token) when a refresh token is available.
        It never falls through to send_otp / TOTP while the circuit
        is open. Trial mode still refuses all Fyers traffic.
        """
        now = self._now_fn()
        with self._lock:
            token = self._cached_token(now)
            if token:
                return token
            stored = self._same_day_store_token(now)
            if stored:
                self._accept_store_token(stored)
                return self._token
            grant_only = self._circuit_open(now)
            if grant_only and not self._available_refresh_token():
                return None
            self._prune_attempts(now)
            if len(self._attempts) >= MAX_ATTEMPTS_PER_HOUR:
                self._last_error_code = 'login_attempts_exceeded'
                # No Fyers response behind this refusal, so no detail.
                self._last_error_detail = None
                return None
            if (kind == 'on_demand' and self._last_attempt_at is not None
                    and (now - self._last_attempt_at).total_seconds()
                    < ON_DEMAND_MIN_INTERVAL_S):
                return None
            if grant_only:
                if self._mode == 'trial':
                    return None
            elif not self._can_login():
                return None
            self._attempts.append(now)
            if self._attempts_date != now.date():
                self._attempts_date = now.date()
                self._attempts_today = 0
            self._attempts_today += 1
            self._last_attempt_at = now
        return self._do_refresh(allow_totp=not grant_only)

    def _do_refresh(self, allow_totp=True):
        """One login attempt (no lock held: this does network I/O).

        allow_totp=False is the OTP-429 cooldown path: only the
        refresh-token grant may run. A grant failure leaves the
        existing cooldown (including a 6-hour until) untouched.
        """
        session = self._session_factory()
        creds = {k: self._env.get(k) for k in LOGIN_CREDS}
        creds['FYERS_REDIRECT_URI'] = self._env.get(
            'FYERS_REDIRECT_URI',
            'https://trade.fyers.in/api-login/redirect-uri/index.html')
        refresh_token = self._available_refresh_token()
        if refresh_token:
            creds['FYERS_REFRESH_TOKEN'] = refresh_token
        error_code = None
        error_detail = None
        try:
            result = self._attempt_login(creds, session, allow_totp=allow_totp)
        except fa.FyersAuthError as ex:
            error_code = str(ex) or 'token_refresh_failed'
            # The classified Fyers error detail (s, code, message),
            # when the failure carried one; never a secret.
            error_detail = getattr(ex, 'detail', None)
            result = None
        except Exception as ex:
            error_code = 'token_refresh_failed'
            result = None
        with self._lock:
            if result is not None:
                self._token = result['access_token']
                self._source = result['source']
                self._obtained_at = self._now_fn()
                self._last_success_date = fyers_token_day(self._obtained_at)
                if result.get('refresh_token'):
                    self._refresh_token = result['refresh_token']
                self._close_circuit()
                self._last_error_code = None
                self._last_error_detail = None
                self._persist_token(result)
                return self._token
            self._last_error_code = error_code
            self._last_error_detail = error_detail
            if error_code in AUTH_ERROR_CODES:
                # Do not shorten or rewrite a cooldown that is already
                # open (the grant-only path after a send_otp 429).
                if not allow_totp and self._circuit_open(self._now_fn()):
                    return None
                seconds = CIRCUIT_OPEN_SECONDS
                if (error_code == 'send_otp_failed'
                        and isinstance(error_detail, dict)
                        and error_detail.get('http_status') == 429):
                    seconds = OTP_RATE_LIMIT_COOLDOWN_SECONDS
                self._open_circuit(self._now_fn(), seconds=seconds)
            return None

    def _attempt_login(self, creds, session, allow_totp=True):
        """Refresh-token path, then the full TOTP login. One attempt.

        The refresh-token failure never opens the circuit here: the
        full login is still tried when allow_totp is True. Only a
        failed full login (or a refresh-token failure with no login
        available) is an auth failure for the circuit. When
        allow_totp is False (OTP-429 cooldown), a grant failure or
        missing refresh token raises and send_otp is never called.
        """
        if creds.get('FYERS_REFRESH_TOKEN'):
            try:
                out = refresh_via_refresh_token(creds, session=session)
            except fa.FyersAuthError as ex:
                refresh_error = str(ex) or 'refresh_token_failed'
            else:
                out['source'] = 'refresh_token'
                return out
        else:
            refresh_error = None
        if not allow_totp:
            raise fa.FyersAuthError(
                refresh_error or 'refresh_token_failed')
        if not self.credentials_present():
            raise fa.FyersAuthError(
                refresh_error or 'refresh_token_failed')
        self._wait_for_totp_window()
        out = fa.refresh_token(creds, session=session)
        out['source'] = 'totp'
        return out

    def _parse_issued_at(self, value):
        if not value:
            return None
        try:
            issued = datetime.fromisoformat(value)
        except (TypeError, ValueError):
            return None
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=IST)
        return issued.astimezone(IST)

    def _same_day_store_token(self, now):
        """Access-token dict from the store when issued in the current
        token day (06:30-to-06:30 IST)."""
        if self._token_store is None:
            return None
        try:
            tok = self._token_store.get_token()
        except Exception:
            return None
        if not tok or not tok.get('access_token'):
            return None
        issued = self._parse_issued_at(tok.get('issued_at'))
        if issued is None or fyers_token_day(issued) != fyers_token_day(now):
            return None
        return tok

    def _accept_store_token(self, tok):
        self._token = tok['access_token']
        self._source = 'store'
        self._obtained_at = self._parse_issued_at(tok.get('issued_at')) or self._now_fn()
        self._last_success_date = fyers_token_day(self._obtained_at)
        if tok.get('refresh_token'):
            self._refresh_token = tok['refresh_token']

    def _persist_token(self, result):
        """Write access (and refresh if returned) to the token store.

        Merges with any existing store record so a refresh-token grant
        that returns only a new access token does not drop the stored
        refresh token. Failures are swallowed. Never logs a token.
        Called with the manager lock held.
        """
        if self._token_store is None:
            return
        try:
            try:
                existing = self._token_store.get_token() or {}
            except Exception:
                existing = {}
            data = dict(existing)
            data['access_token'] = result['access_token']
            if result.get('refresh_token'):
                data['refresh_token'] = result['refresh_token']
            data['issued_at'] = self._now_fn().isoformat()
            self._token_store.put_token(data)
        except Exception:
            return

    def _wait_for_totp_window(self):
        """Wait until at least 5 s remain in the 30 s TOTP window, so
        the code the login uses is inside its window."""
        remaining = 30 - (self._now_fn().timestamp() % 30)
        if remaining < TOTP_MIN_REMAINING_S:
            self._sleep_fn(remaining + 0.15)

    # -- /health ---------------------------------------------------------
    def status(self):
        """The /health.fyers_auth payload. Never carries a token."""
        now = self._now_fn()
        with self._lock:
            valid = (self._token is not None
                     and self._obtained_at is not None
                     and fyers_token_day(self._obtained_at) == fyers_token_day(now))
            if self._attempts_date != now.date():
                attempts_today = 0
            else:
                attempts_today = self._attempts_today
            circuit_open = self._circuit_open(now)
            if not self._can_login():
                next_refresh = None
            elif self._last_success_date == fyers_token_day(now):
                nxt = datetime.combine(now.date() + timedelta(days=1),
                                       REFRESH_AT, tzinfo=IST)
                next_refresh = nxt.isoformat()
            else:
                nxt = datetime.combine(now.date(), REFRESH_AT, tzinfo=IST)
                if now >= nxt:
                    nxt = datetime.combine(
                        now.date() + timedelta(days=1), REFRESH_AT,
                        tzinfo=IST)
                next_refresh = nxt.isoformat()
            return {
                'source': self._source,
                'valid': valid,
                'obtained_at_ist': (
                    self._obtained_at.isoformat()
                    if self._obtained_at is not None else None),
                'next_refresh_ist': next_refresh,
                'last_error_code': self._last_error_code,
                'last_error_detail': self._last_error_detail,
                'circuit_open': circuit_open,
                'attempts_today': attempts_today,
            }
