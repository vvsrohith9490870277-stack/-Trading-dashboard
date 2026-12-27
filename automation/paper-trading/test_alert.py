"""POST /admin/test-alert: one Telegram delivery proof (26 Dec 2026).

VVS configured Telegram alerts on Render (ALERT_CHANNELS=telegram)
but no dedicated test route existed: the manual trigger refuses
non-trading days and a support run could send many stale findings.
This handler sends exactly ONE fixed test message through
i22_alert.send_message with detector 'telegram_test', so delivery
is proven end to end without touching findings, jobs or the book.

Safety contract:
- Same auth as /admin/run-job: X-Admin-Trigger-Secret header vs
  ADMIN_TRIGGER_SECRET env, constant-time, fail closed. Secret env
  unset -> 404 for everyone; wrong secret -> 403, fixed log line,
  no DB write (an unauthenticated request must not fill tables).
- Telegram only: the env handed to send_message pins
  ALERT_CHANNELS='telegram', so exactly one channel sends and
  exactly one support_alert_deliveries row is recorded, even when
  Resend/ntfy credentials also exist. Telegram unconfigured
  (token/chat id missing, or channels pinned elsewhere) -> 503,
  nothing sent, fail closed.
- Bounded dedupe: send_message's indexed dedupe-key lookup
  (namespace, IST session day, detector, correlation). A caller
  may pass a correlation_id ([A-Za-z0-9._-]{1,64}); repeating the
  same correlation the same IST day returns already_delivered
  with no second send and no second row (idempotent). Without
  one, a fresh uuid correlation is generated per request.
- No stale findings are read or sent; the message body is fixed
  text plus the validated correlation id. Secrets never appear
  in the message, the response, or logs: transport errors come
  back redacted by i22_alert and are scrubbed again here for the
  admin secret, which i22_alert does not know about.
- HTTP 429 from Telegram: no immediate retry (i22_alert 4xx
  rule); the failed row records code/Retry-After and the handler
  returns 502. A repeat inside the throttle window returns 429.
"""
import os
import re
import uuid
from datetime import datetime, timedelta, timezone

import i22_alert
import manual_trigger as mt

DETECTOR = 'telegram_test'
IST = timezone(timedelta(hours=5, minutes=30))
_CORRELATION_RE = re.compile(r'^[A-Za-z0-9._-]{1,64}$')


def _scrub(text, env):
    """Remove secret values i22_alert does not redact (admin secret)."""
    out = str(text or '')
    for key in (mt.SECRET_ENV, 'TELEGRAM_BOT_TOKEN',
                'TELEGRAM_CHAT_ID'):
        value = str((env or {}).get(key) or '')
        if len(value) >= 4 and value in out:
            out = out.replace(value, '[redacted]')
    return out


def handle_test_alert(sup, body, secret_header, env=None,
                      transport=None, now=None, sleep_fn=None,
                      clock_fn=None):
    """The POST /admin/test-alert handler (after routing).

    Returns (http_status, payload). Never raises. `sup` is the
    Render supervisor (store + namespace); tests inject a fake
    transport and clock, so no network or live DB is touched.
    """
    env = os.environ if env is None else env
    try:
        if not mt.secret_configured():
            return 404, {'status': 'not_found'}
        if not mt.check_secret(secret_header):
            print('test_alert result=refused reason=bad_secret',
                  flush=True)
            return 403, {'status': 'forbidden',
                         'reason': 'bad_secret'}
        if body is not None and not isinstance(body, dict):
            return 400, {'status': 'error', 'reason': 'bad_request'}
        body = body or {}
        correlation = body.get('correlation_id')
        if correlation is not None:
            correlation = str(correlation)
            if not _CORRELATION_RE.match(correlation):
                return 400, {'status': 'error',
                             'reason': 'bad_correlation_id'}
        else:
            correlation = 'test-' + uuid.uuid4().hex
        store = getattr(sup, 'store', None)
        namespace = getattr(sup, 'namespace', None)
        if store is None or not namespace:
            return 503, {'status': 'error',
                         'reason': 'store_unavailable'}
        # Telegram only, whatever else is configured: one send,
        # one delivery row. Missing token/chat id fails closed.
        send_env = dict(env)
        send_env['ALERT_CHANNELS'] = 'telegram'
        if not i22_alert.configured_channels(send_env):
            return 503, {'status': 'error',
                         'reason': 'telegram_unconfigured'}
        now_dt = now if isinstance(now, datetime) else \
            datetime.now(timezone.utc)
        if now_dt.tzinfo is None:
            now_dt = now_dt.replace(tzinfo=timezone.utc)
        session_day = now_dt.astimezone(IST).date().isoformat()
        message = ('Signal Atlas TEST alert %s IST: Telegram '
                   'delivery test, no action needed. '
                   'correlation=%s' % (session_day, correlation))
        result = i22_alert.send_message(
            store, namespace, message, DETECTOR, correlation,
            session_day, severity='SEV2', priority='default',
            title='Signal Atlas test alert', env=send_env,
            transport=transport, now=now_dt, sleep_fn=sleep_fn,
            clock_fn=clock_fn)
        payload = {'status': result.get('status'),
                   'detector': DETECTOR,
                   'correlation_id': correlation,
                   'session_day': session_day,
                   'channel': result.get('channel'),
                   'delivered': bool(result.get('delivered'))}
        if result.get('error'):
            payload['error'] = _scrub(result['error'], env)[:500]
        status = result.get('status')
        if status in ('delivered', 'already_delivered'):
            return 200, payload
        if status == 'throttled':
            return 429, payload
        if status == 'unconfigured':
            return 503, payload
        return 502, payload
    except Exception:
        return 500, {'status': 'error', 'reason': 'internal'}
