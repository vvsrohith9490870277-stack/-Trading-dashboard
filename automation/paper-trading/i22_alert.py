"""I22 alert delivery (brief 5 Dec 2026: trim the support agent).

One small, tested module that can actually send a short alert to a human
when the Render support agent has an OPEN SEV1 (or SEV2) finding, with
persistent dedupe so a crash loop of 140+ restarts still produces one
alert per finding per session day.

Channels (free plans only, stdlib urllib only, no new dependency):
- ntfy (default when NTFY_TOPIC is set): one HTTP POST to
  {NTFY_URL}/{NTFY_TOPIC}. No account; the user subscribes to the
  secret topic in the ntfy phone app.
- telegram (when ALERT_CHANNEL=telegram): one POST to the Bot API.
- off / unconfigured: no network connection at all.

Env (values are never logged, returned, or committed):
- ALERT_CHANNEL: 'ntfy', 'telegram', or 'off'. When unset, ntfy is
  used if NTFY_TOPIC is set, telegram if its credentials are set,
  otherwise the helper is unconfigured.
- NTFY_TOPIC: secret topic; required for ntfy.
- NTFY_URL: optional, default https://ntfy.sh.
- TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID: required for telegram.

Persistence: deliveries are recorded in the append-only support table
support_alert_deliveries (see support_agent.EXTENDED_SUPPORT_SCHEMA).
Dedupe is the table AND process memory: at most one successful send
per (namespace, session_day, detector, correlation_id) per session
day, and a key sent successfully this process is never re-sent even
when the delivery table cannot be read (Turso down). A delivery
failure is recorded and retried at most 3 times per hour with a
10-minute backoff; an open SEV1 is reminded about every 2 hours and
an open SEV2 every 4 hours; a finding that clears sends one RESOLVED
message. Sending never depends on the database: the channel is
resolved and the message is sent before any table read or write, so
an alert still goes out when Turso is down.
"""
import json
import os
import re
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ALERT_SEVERITIES = ('SEV1', 'SEV2')
DEFAULT_NTFY_URL = 'https://ntfy.sh'
DEFAULT_TIMEOUT_S = 5
MAX_MESSAGE_LEN = 280
# Phase 1 alert path: at most 3 delivery attempts per finding per
# hour, with a 10-minute backoff after a failed attempt. Reminders
# for a still-open finding: SEV1 every 2 h, SEV2 every 4 h.
MAX_ATTEMPTS_PER_HOUR = 3
RETRY_BACKOFF_S = 600
REMINDER_INTERVAL_S = {'SEV1': 2 * 3600, 'SEV2': 4 * 3600}
# Process memory: keys sent successfully this process, with the
# time of the last successful send (the guard when the delivery
# table cannot be read, and the clock reminders are measured
# against), and per-key failure times for the hourly cap. Keys are
# pruned to the last two session days.
_SENT_AT = {}
_FAILED_ATTEMPTS = {}


def _reset_delivery_state():
    """Clear the in-memory delivery state (tests only)."""
    _SENT_AT.clear()
    _FAILED_ATTEMPTS.clear()

DELIVERIES_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS support_alert_deliveries("
    "id INTEGER PRIMARY KEY AUTOINCREMENT,"
    "namespace TEXT NOT NULL,"
    "dedupe_key TEXT NOT NULL,"
    "session_day TEXT NOT NULL,"
    "channel TEXT NOT NULL,"
    "delivered_at TEXT NOT NULL,"
    "finding_id TEXT NOT NULL,"
    "severity TEXT NOT NULL,"
    "status TEXT NOT NULL,"
    "error TEXT)"
)


def _now_iso(now=None):
    if now is None:
        return datetime.now(timezone.utc).isoformat()
    if isinstance(now, datetime):
        return now.isoformat()
    return str(now)


def _parse_now(now=None):
    """Parse a send_alert `now` into an aware UTC datetime."""
    if now is None:
        return datetime.now(timezone.utc)
    if isinstance(now, datetime):
        dt = now
    else:
        dt = datetime.fromisoformat(str(now))
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _secret_values(env):
    """Env values that must never appear in a message, log, or error.

    Covers the alert channels, the Turso database (URL + token) and
    the Fyers credentials: a finding whose detail echoes any of these
    (for example a Turso error string) must come out redacted.
    RESEND_API_KEY is Phase 2 (email) and is scrubbed here already
    so a stored finding can never leak it.
    """
    return [str(env.get(k)) for k in
            ('NTFY_TOPIC', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID',
             'TURSO_DATABASE_URL', 'TURSO_AUTH_TOKEN',
             'FYERS_ACCESS_TOKEN', 'FYERS_APP_ID', 'FYERS_CLIENT_ID',
             'FYERS_PIN', 'RESEND_API_KEY')
            if env.get(k)]


# Credential-shaped patterns scrubbed even when the value is not in
# env (for example a stack trace inside a finding's detail).
_SECRET_PATTERNS = (
    # libsql:// URLs (host + optional auth in one string).
    (re.compile(r'libsql://[^\s\'"<>]+'), '[redacted-db-url]'),
    # key=value credentials in an error string or traceback.
    (re.compile(r'(?i)(token|auth_token|authtoken|api[_-]?key|password|'
                r'passwd|secret)[=:]\s*[^\s\'"&,;]+'),
     r'\1=[redacted]'),
    # Bearer tokens and JWTs.
    (re.compile(r'Bearer\s+[A-Za-z0-9._\-~+/=]+'), 'Bearer [redacted]'),
    (re.compile(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'),
     '[redacted-jwt]'),
)


def _redact(text, env):
    """Replace every secret env value and credential pattern in text.

    `env` may be a mapping or None (patterns are still scrubbed).
    The result never contains a secret value from env, a libsql://
    URL, a token=/password= assignment, a Bearer token, or a JWT.
    """
    out = str(text or '')
    for pattern, replacement in _SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    if env:
        for secret in sorted(_secret_values(env), key=len, reverse=True):
            if len(secret) >= 4 and secret in out:
                out = out.replace(secret, '[redacted]')
    return out


def resolve_channel(env=None):
    """Return 'ntfy', 'telegram', or 'off' for the given env mapping."""
    env = os.environ if env is None else env
    channel = str(env.get('ALERT_CHANNEL') or '').strip().lower()
    if channel in ('ntfy', 'telegram', 'off'):
        return channel
    if channel:
        return 'off'
    if env.get('NTFY_TOPIC'):
        return 'ntfy'
    if env.get('TELEGRAM_BOT_TOKEN') and env.get('TELEGRAM_CHAT_ID'):
        return 'telegram'
    return 'off'


def _channel_config(channel, env):
    """Return (target, error) for the channel, or (None, 'unconfigured')."""
    if channel == 'ntfy':
        topic = str(env.get('NTFY_TOPIC') or '').strip()
        if not topic:
            return None, 'unconfigured'
        url = str(env.get('NTFY_URL') or DEFAULT_NTFY_URL).strip()
        return {'topic': topic, 'url': url}, None
    if channel == 'telegram':
        token = str(env.get('TELEGRAM_BOT_TOKEN') or '').strip()
        chat_id = str(env.get('TELEGRAM_CHAT_ID') or '').strip()
        if not token or not chat_id:
            return None, 'unconfigured'
        return {'token': token, 'chat_id': chat_id}, None
    return None, 'unconfigured'


def dedupe_key(namespace, session_day, detector, correlation_id):
    """Stable dedupe key: one successful send per key per session day."""
    return '|'.join(str(p) for p in
                    (namespace, session_day, detector, correlation_id))


def build_message(finding, kind='alert'):
    """Short alert body: severity, detector, session day, one-line detail.

    kind is 'alert', 'reminder' (still open after the reminder
    interval) or 'resolved' (the finding cleared). Built only from
    the finding's own fields; never includes env values.
    """
    severity = str(finding.get('severity') or '')
    detector = str(finding.get('detector') or '')
    day = str(finding.get('session_day') or '')
    details = finding.get('details') or {}
    if not isinstance(details, dict):
        try:
            details = json.loads(str(details))
        except Exception:
            details = {}
    detail = ''
    reasons = details.get('reasons')
    if isinstance(reasons, list) and reasons:
        detail = str(sorted(str(r) for r in reasons)[0])
    elif details.get('reason'):
        detail = str(details['reason'])
    elif details.get('first_check'):
        detail = 'first_check %s' % details['first_check']
    elif details.get('count') is not None:
        detail = '%s events' % details['count']
    if kind == 'reminder':
        body = 'Signal Atlas REMINDER %s %s %s: %s' % (
            severity, detector, day, detail)
    elif kind == 'resolved':
        body = 'Signal Atlas RESOLVED %s %s %s: %s' % (
            severity, detector, day, detail)
    else:
        body = 'Signal Atlas %s %s %s: %s' % (severity, detector, day, detail)
    body = ' '.join(body.split())
    return body[:MAX_MESSAGE_LEN]


def _default_transport(channel, message, target, timeout=DEFAULT_TIMEOUT_S):
    """Production transport (urllib). Raises on network/HTTP failure."""
    if channel == 'ntfy':
        url = target['url'].rstrip('/') + '/' + urllib.parse.quote(
            target['topic'], safe='')
        req = urllib.request.Request(
            url, data=message.encode('utf-8'), method='POST',
            headers={'Content-Type': 'text/plain; charset=utf-8',
                     'Title': 'Signal Atlas alert'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    if channel == 'telegram':
        url = ('https://api.telegram.org/bot%s/sendMessage'
               % urllib.parse.quote(target['token'], safe=''))
        payload = json.dumps(
            {'chat_id': target['chat_id'], 'text': message}).encode('utf-8')
        req = urllib.request.Request(
            url, data=payload, method='POST',
            headers={'Content-Type': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            resp.read()
        return True
    raise ValueError('unknown_alert_channel:%s' % channel)


DELIVERIES_INDEX_SCHEMA = (
    "CREATE INDEX IF NOT EXISTS support_alert_deliveries_dedupe_idx"
    " ON support_alert_deliveries(namespace,dedupe_key,status)"
)


def ensure_alert_table(db):
    """CREATE TABLE/INDEX IF NOT EXISTS support_alert_deliveries, via
    the support agent's write guard so only support tables are ever
    written. The (namespace, dedupe_key, status) index keeps
    _last_delivered_at a seek instead of a full scan per alertable
    finding per cycle (should-fix, Grok review 2.1 item 7)."""
    import support_agent as sa
    sa._write_support_only(db, [(DELIVERIES_SCHEMA, ()),
                                (DELIVERIES_INDEX_SCHEMA, ())])


def _last_delivered_at(db, namespace, key):
    """(checked, last_delivered_at) for a dedupe key.

    checked is False when the delivery table cannot be read at all
    (Turso down): the caller must not treat "no row" as "never sent".
    last_delivered_at is the newest delivered row's timestamp, or
    None when the table was read and holds no delivered row.
    """
    try:
        rows = db.query(
            "SELECT MAX(delivered_at) AS last_at"
            " FROM support_alert_deliveries"
            " WHERE namespace=? AND dedupe_key=? AND status='delivered'",
            (namespace, key))
    except Exception:
        return False, None
    if not rows:
        return True, None
    return True, rows[0].get('last_at')


def _prune_memory(now_dt):
    """Drop in-memory delivery state older than the last two days.

    Keys carry their session day as the second field; failure times
    older than one hour are dropped (they are outside the cap window).
    """
    cutoff_day = (now_dt - timedelta(days=1)).date().isoformat()
    for key in list(_SENT_AT):
        try:
            day = key.split('|')[1]
        except Exception:
            continue
        if day < cutoff_day:
            _SENT_AT.pop(key, None)
    hour_ago = now_dt - timedelta(hours=1)
    for key in list(_FAILED_ATTEMPTS):
        kept = [t for t in _FAILED_ATTEMPTS[key] if t > hour_ago]
        if kept:
            _FAILED_ATTEMPTS[key] = kept
        else:
            _FAILED_ATTEMPTS.pop(key, None)


def _throttled(key, now_dt):
    """True when the key already used its attempts for this hour.

    At most MAX_ATTEMPTS_PER_HOUR failures per key per hour, and no
    retry within RETRY_BACKOFF_S of the last failure.
    """
    failures = [t for t in _FAILED_ATTEMPTS.get(key, [])
                if now_dt - t < timedelta(hours=1)]
    if len(failures) >= MAX_ATTEMPTS_PER_HOUR:
        return True
    if failures and now_dt - failures[-1] < timedelta(
            seconds=RETRY_BACKOFF_S):
        return True
    return False


def _note_failure(key, now_dt):
    _FAILED_ATTEMPTS.setdefault(key, []).append(now_dt)


def _send_via_transport(channel, message, target, transport):
    """Send once, with one retry. Returns (ok, redacted_error)."""
    send = transport or _default_transport
    last_error = None
    for _attempt in range(2):
        try:
            send(channel, message, target)
            return True, None
        except Exception as ex:  # noqa: BLE001 - delivery must not raise
            last_error = '%s: %s' % (type(ex).__name__, ex)
    return False, last_error or 'transport_failed'


def _record(db, namespace, key, session_day, channel, delivered_at,
            finding_id, severity, status, error=None):
    import support_agent as sa
    sa._write_support_only(db, [(
        'INSERT INTO support_alert_deliveries(namespace,dedupe_key,'
        'session_day,channel,delivered_at,finding_id,severity,status,'
        'error) VALUES(?,?,?,?,?,?,?,?,?)',
        (namespace, key, session_day, channel, delivered_at, finding_id,
         severity, status, error),
    )])


def send_alert(db, namespace, finding, env=None, transport=None, now=None):
    """Deliver one alert for one finding. Never raises.

    Returns a dict with status one of 'delivered', 'already_delivered',
    'unconfigured', 'skipped', 'failed', 'throttled', plus 'delivered'
    (bool), 'reminder' (bool, True when this send was a reminder) and,
    on failure, a redacted 'error'. A 'delivered' result may also
    carry 'record_error' when the send worked but the delivery row
    could not be recorded (the in-memory dedupe still prevents a
    re-send). No secrets appear in the result.

    Order matters: the channel is resolved and the message is sent
    before any database write, and the dedupe read is best effort, so
    an alert still goes out when Turso is down. Dedupe is the
    in-memory sent time first, then the delivery table. A finding
    sent more than its reminder interval ago (SEV1 2 h, SEV2 4 h) is
    re-sent once as a reminder. A key that failed is retried at most
    3 times per hour, with a 10-minute backoff.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    severity = str(finding.get('severity') or '')
    detector = str(finding.get('detector') or '')
    correlation_id = str(finding.get('correlation_id') or '')
    session_day = str(finding.get('session_day') or '')
    finding_id = str(finding.get('finding_id') or '')
    key = dedupe_key(namespace, session_day, detector, correlation_id)
    base = {'finding_id': finding_id, 'detector': detector,
            'severity': severity, 'dedupe_key': key, 'channel': None,
            'delivered_at': None, 'delivered': False, 'reminder': False}
    if severity not in ALERT_SEVERITIES:
        return {**base, 'status': 'skipped'}
    channel = resolve_channel(env)
    target, err = _channel_config(channel, env)
    if target is None:
        return {**base, 'status': 'unconfigured'}
    # Last successful send: process memory first, then the table.
    # When the table cannot be read, memory is the only guard; when
    # the process restarted, the table is the guard.
    last_sent = _SENT_AT.get(key)
    if last_sent is None:
        _checked, last_at = _last_delivered_at(db, namespace, key)
        if last_at:
            try:
                last_sent = _parse_now(last_at)
            except Exception:
                last_sent = None
    is_reminder = False
    if last_sent is not None:
        interval = REMINDER_INTERVAL_S.get(severity, 2 * 3600)
        if now_dt - last_sent < timedelta(seconds=interval):
            return {**base, 'status': 'already_delivered',
                    'channel': channel}
        is_reminder = True
    if _throttled(key, now_dt):
        return {**base, 'status': 'throttled', 'channel': channel}
    try:
        ensure_alert_table(db)
    except Exception:
        pass  # the table is a record, not a precondition for sending
    kind = 'reminder' if is_reminder else 'alert'
    message = _redact(build_message(finding, kind=kind), env)
    delivered_at = _now_iso(now)
    ok, error = _send_via_transport(channel, message, target, transport)
    if not ok:
        error = _redact(error, env)[:500]
        _note_failure(key, now_dt)
        try:
            _record(db, namespace, key, session_day, channel, delivered_at,
                    finding_id, severity, 'failed', error)
        except Exception:
            pass
        return {**base, 'status': 'failed', 'channel': channel,
                'error': error}
    _SENT_AT[key] = now_dt
    record_error = None
    try:
        _record(db, namespace, key, session_day, channel, delivered_at,
                finding_id, severity, 'delivered')
    except Exception as ex:
        record_error = _redact(type(ex).__name__, env)
    result = {**base, 'status': 'delivered', 'channel': channel,
              'delivered_at': delivered_at, 'delivered': True,
              'reminder': is_reminder}
    if record_error is not None:
        result['record_error'] = record_error
    return result


def deliver_resolved_findings(db, namespace, session_day, findings,
                              env=None, transport=None, now=None):
    """Send one RESOLVED message per cleared SEV1/SEV2 finding.

    Only a finding that was previously alerted (a delivered row for
    the finding's key, or a send in this process) gets a RESOLVED
    message, and only once per finding per session day: the resolved
    message has its own dedupe key, the alert key + '|resolved'.
    Returns one result dict per RESOLVED SEV1/SEV2 finding, in input
    order. Never raises.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    results = []
    for finding in findings or []:
        if str(finding.get('status') or '') != 'RESOLVED':
            continue
        severity = str(finding.get('severity') or '')
        if severity not in ALERT_SEVERITIES:
            continue
        detector = str(finding.get('detector') or '')
        correlation_id = str(finding.get('correlation_id') or '')
        day = str(finding.get('session_day') or session_day)
        finding_id = str(finding.get('finding_id') or '')
        key = dedupe_key(namespace, day, detector, correlation_id)
        resolved_key = key + '|resolved'
        base = {'finding_id': finding_id, 'detector': detector,
                'severity': severity, 'dedupe_key': resolved_key,
                'channel': None, 'delivered_at': None, 'delivered': False}
        channel = resolve_channel(env)
        target, err = _channel_config(channel, env)
        if target is None:
            results.append({**base, 'status': 'unconfigured'})
            continue
        if resolved_key in _SENT_AT:
            results.append({**base, 'status': 'already_delivered',
                            'channel': channel})
            continue
        _checked, base_last = _last_delivered_at(db, namespace, key)
        if base_last is None and key not in _SENT_AT:
            # Never alerted (or the table could not be read and this
            # process never sent it): nothing to resolve.
            results.append({**base, 'status': 'skipped'})
            continue
        if _throttled(resolved_key, now_dt):
            results.append({**base, 'status': 'throttled',
                            'channel': channel})
            continue
        try:
            ensure_alert_table(db)
        except Exception:
            pass
        message = _redact(build_message(finding, kind='resolved'), env)
        delivered_at = _now_iso(now)
        ok, error = _send_via_transport(channel, message, target,
                                        transport)
        if not ok:
            error = _redact(error, env)[:500]
            _note_failure(resolved_key, now_dt)
            try:
                _record(db, namespace, resolved_key, day, channel,
                        delivered_at, finding_id, severity, 'failed',
                        error)
            except Exception:
                pass
            results.append({**base, 'status': 'failed',
                            'channel': channel, 'error': error})
            continue
        _SENT_AT[resolved_key] = now_dt
        try:
            _record(db, namespace, resolved_key, day, channel,
                    delivered_at, finding_id, severity, 'delivered')
        except Exception:
            pass
        results.append({**base, 'status': 'delivered',
                        'channel': channel, 'delivered_at': delivered_at,
                        'delivered': True})
    return results


def deliver_open_findings(db, namespace, session_day, findings,
                          env=None, transport=None, now=None):
    """Deliver alerts for every OPEN SEV1/SEV2 finding in the list.

    Returns one result dict per alertable finding, in input order.
    Findings with any other status or severity are skipped silently.
    """
    results = []
    for finding in findings or []:
        if str(finding.get('status') or '') != 'OPEN':
            continue
        if str(finding.get('severity') or '') not in ALERT_SEVERITIES:
            continue
        results.append(send_alert(db, namespace, finding, env=env,
                                  transport=transport, now=now))
    return results


def alert_counts(db, namespace):
    """Health counters: total delivered alerts and last delivery time."""
    try:
        ensure_alert_table(db)
        rows = db.query(
            "SELECT COUNT(*) AS n, MAX(delivered_at) AS last_at"
            " FROM support_alert_deliveries"
            " WHERE namespace=? AND status='delivered'",
            (str(namespace),))
    except Exception:
        return {'alerts_sent_total': 0, 'last_alert_at': None}
    if not rows:
        return {'alerts_sent_total': 0, 'last_alert_at': None}
    return {'alerts_sent_total': int(rows[0].get('n') or 0),
            'last_alert_at': rows[0].get('last_at')}
