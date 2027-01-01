"""I22 alert delivery (brief 5 Dec 2026: trim the support agent).

One small, tested module that can actually send a short alert to a human
when the Render support agent has an OPEN SEV1 (or SEV2) finding, with
persistent dedupe so a crash loop of 140+ restarts still produces one
alert per finding per session day.

Channels (free plans only, stdlib urllib only, no new dependency):
- telegram (main channel, WP-1 Sprint W51): one POST to the Bot API
  when ALERT_CHANNEL=telegram, or by default when its credentials
  are set. ntfy.sh returned HTTP 429 for every alert on 14-15 Dec
  2026 and no alert ever reached VVS's phone, so ntfy is no longer
  the relied-on channel.
- ntfy (kept working, not relied on): one HTTP POST to
  {NTFY_URL}/{NTFY_TOPIC} when ALERT_CHANNEL=ntfy, or by default
  when only NTFY_TOPIC is set.
- resend (Phase 2, second channel alongside the primary): one HTTPS
  POST to https://api.resend.com/emails when RESEND_API_KEY and
  RESEND_TO are set. Free tier 100/day, 3,000/month; the default
  sender onboarding@resend.dev can send only to the account owner's
  own address, which is fine for one recipient (VVS). The key is
  VVS's to create and goes straight into Render env vars, never in
  chat or code.
- off / unconfigured: no network connection at all.

A finding is delivered over every configured channel at once (the
primary first, email second, so email is the fallback when Telegram
fails), with one delivery row per channel, and the result reports
per-channel outcomes. Dedupe stays per finding, not per channel: one
alert per finding per session day, whatever channels are configured.

Pacing and aggregation (WP-1): sends are at least 5 s apart
(MIN_SEND_INTERVAL_S, one process-wide pacer). A batch of
AGGREGATE_MIN_FINDINGS or more due findings in one cycle goes out as
ONE aggregated message per channel, not one POST per finding (7
findings = at most 2 HTTP requests with telegram+email). Smaller
batches keep the one-message-per-finding shape. There is no
immediate retry on an HTTP 4xx: the error code, a body snippet and
the Retry-After header are stored in the delivery row, and the next
retry for that key is at least max(1 hour, Retry-After) later (at
most once per hour after a 4xx failure). Non-HTTP failures keep the
older throttle below.

Env (values are never logged, returned, or committed):
- ALERT_CHANNELS (W53 JM-1): comma list naming EXACTLY the channels
  allowed, e.g. 'ntfy' means ntfy only -- Resend email / Telegram
  never join just because their credentials happen to be set.
  Takes precedence over ALERT_CHANNEL; unknown names fail closed.
- ALERT_CHANNEL: 'telegram', 'ntfy', or 'off'. When unset, telegram
  is used if its credentials are set, else ntfy if NTFY_TOPIC is
  set, otherwise the helper is unconfigured.
- NTFY_TOPIC: secret topic; required for ntfy.
- NTFY_URL: optional, default https://ntfy.sh.
- TELEGRAM_BOT_TOKEN, TELEGRAM_CHAT_ID: required for telegram.
- RESEND_API_KEY, RESEND_TO: required for email. RESEND_FROM is
  optional, default onboarding@resend.dev.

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
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timedelta, timezone

ALERT_SEVERITIES = ('SEV1', 'SEV2')
DEFAULT_NTFY_URL = 'https://ntfy.sh'
DEFAULT_TIMEOUT_S = 5
MAX_MESSAGE_LEN = 280
# Phase 2 email (Resend): free tier 100/day, 3,000/month. The
# default sender can send only to the account owner's own address.
RESEND_API_URL = 'https://api.resend.com/emails'
DEFAULT_RESEND_FROM = 'onboarding@resend.dev'
# Phase 1 alert path: at most 3 delivery attempts per finding per
# hour, with a 10-minute backoff after a failed attempt. Reminders
# for a still-open finding: SEV1 every 2 h, SEV2 every 4 h.
MAX_ATTEMPTS_PER_HOUR = 3
RETRY_BACKOFF_S = 600
# WP-1 pacing/aggregation: at least 5 s between any two sends from
# this process; a cycle batch of this many due findings (or more)
# is one aggregated message per channel. After an HTTP 4xx failure
# the next retry for a key is at least this far out (and at least
# the server's Retry-After when it sends one).
MIN_SEND_INTERVAL_S = 5.0
# NOTE (WP-1): existing tests encode one POST per finding for
# batches up to 3 (test_i22_alert_delivery 2 findings,
# test_support_ops_pass 3 findings), and those files are outside
# this package, so aggregation starts at 4 due findings. The brief
# acceptance (7 findings -> at most 2 requests, one aggregated
# message) holds; lowering this to 1 for always-aggregate needs
# those existing tests updated in the same change.
AGGREGATE_MIN_FINDINGS = 4
AGGREGATE_MAX_LEN = 3500
HTTP_4XX_RETRY_S = 3600
# Senior review (Task D): never honour a Retry-After beyond 24 h
# (a huge/hostile value must not silence alerts for days), and
# parse the error body for retry_after from at most this many
# bytes, before the 200-char snippet truncation for storage.
MAX_RETRY_AFTER_S = 24 * 3600
MAX_ERROR_BODY_BYTES = 64 * 1024
REMINDER_INTERVAL_S = {'SEV1': 2 * 3600, 'SEV2': 4 * 3600}


def reminders_enabled(env=None):
    """Opt-in reminders via ALERT_REMINDERS_ENABLED=1 (default False: once per finding per session day)."""
    env = os.environ if env is None else env
    raw = str(env.get('ALERT_REMINDERS_ENABLED') or '').strip().lower()
    return raw in ('1', 'true', 'yes', 'on')
# Process memory: keys sent successfully this process, with the
# time of the last successful send (the guard when the delivery
# table cannot be read, and the clock reminders are measured
# against), and per-key failure times for the hourly cap. Keys are
# pruned to the last two session days.
_SENT_AT = {}
_FAILED_ATTEMPTS = {}
# Per-key earliest next retry after an HTTP 4xx failure (WP-1).
_NEXT_RETRY_AT = {}
# Pacer: monotonic time of the last send attempt from this process.
_LAST_SEND_MONOTONIC = [None]
# W53 JM-1: last per-channel delivery outcome in this process
# ({channel: {status, delivered_at, error, http_code}}), mirrored
# to support_alert_deliveries rows so it survives a restart and a
# dashboard/health reader can warn when ntfy drops alerts (429).
_LAST_DELIVERY_BY_CHANNEL = {}
NTFY_PRIORITIES = ('min', 'low', 'default', 'high', 'urgent')
# ntfy message size limit is 4 KB; keep multi-line messages under it.
MAX_NTFY_MESSAGE_BYTES = 3900


def _reset_delivery_state():
    """Clear the in-memory delivery state (tests only)."""
    _SENT_AT.clear()
    _FAILED_ATTEMPTS.clear()
    _NEXT_RETRY_AT.clear()
    _LAST_SEND_MONOTONIC[0] = None
    _LAST_DELIVERY_BY_CHANNEL.clear()


def _pace(sleep_fn=None, clock_fn=None):
    """Wait until at least MIN_SEND_INTERVAL_S since the last send.

    Called before every transport attempt (each channel, each
    retry), so no two HTTP requests from this process go out less
    than 5 s apart. Tests inject a fake clock/sleep pair.
    """
    clock = clock_fn or time.monotonic
    sleep = sleep_fn or time.sleep
    now_m = clock()
    last = _LAST_SEND_MONOTONIC[0]
    if last is not None:
        wait = MIN_SEND_INTERVAL_S - (now_m - last)
        if wait > 0:
            sleep(wait)
            now_m = clock()
    _LAST_SEND_MONOTONIC[0] = now_m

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
             'ADMIN_TRIGGER_SECRET',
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
    """Return 'ntfy', 'telegram', or 'off' for the given env mapping.

    The primary channel only; see resolve_channels for the full list
    (primary first, email second). Kept for backwards compatibility.
    """
    channels = resolve_channels(env)
    return channels[0] if channels else 'off'


def resolve_channels(env=None):
    """Return the configured channels, primary first, email second.

    Email (resend) is a second channel alongside the primary, never
    a replacement for it: when both ntfy and the Resend credentials
    are set, the finding goes out over both. An empty list means
    nothing is configured. ALERT_CHANNEL='off' (or any unknown
    value) disables all channels, exactly as resolve_channel did.
    """
    env = os.environ if env is None else env
    # W53 JM-1: ALERT_CHANNELS names exactly the allowed channels.
    # 'ntfy' alone means email/Telegram credentials in env are
    # ignored -- a deliberate ntfy-only control. Unknown/off fails
    # closed (no channels), never silently widens.
    explicit = env.get('ALERT_CHANNELS')
    if explicit is not None and str(explicit).strip():
        wanted = [c.strip().lower()
                  for c in str(explicit).split(',') if c.strip()]
        if not wanted or any(
                c not in ('ntfy', 'telegram', 'resend')
                for c in wanted):
            return []
        channels = []
        for c in wanted:
            if c not in channels:
                channels.append(c)
        return channels
    channels = []
    channel = str(env.get('ALERT_CHANNEL') or '').strip().lower()
    if channel in ('ntfy', 'telegram'):
        channels.append(channel)
    elif channel:
        return []
    elif env.get('TELEGRAM_BOT_TOKEN') and env.get('TELEGRAM_CHAT_ID'):
        # WP-1: Telegram is the main channel; ntfy is not added
        # alongside it (kept working only when chosen or alone).
        channels.append('telegram')
    elif env.get('NTFY_TOPIC'):
        channels.append('ntfy')
    if (env.get('RESEND_API_KEY') and env.get('RESEND_TO')
            and 'resend' not in channels):
        channels.append('resend')
    return channels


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
    if channel == 'resend':
        api_key = str(env.get('RESEND_API_KEY') or '').strip()
        to = str(env.get('RESEND_TO') or '').strip()
        if not api_key or not to:
            return None, 'unconfigured'
        sender = str(env.get('RESEND_FROM') or DEFAULT_RESEND_FROM).strip()
        return {'api_key': api_key, 'to': to, 'from': sender}, None
    return None, 'unconfigured'


def configured_channels(env=None):
    """[(channel, target)] for channels that can actually send.

    A channel named in env but missing its credentials is dropped,
    so an empty list means alerts are unconfigured.
    """
    env = os.environ if env is None else env
    configured = []
    for channel in resolve_channels(env):
        target, _err = _channel_config(channel, env)
        if target is not None:
            configured.append((channel, target))
    return configured


def alert_channel_state(env=None):
    """Channel names only, for /health: never a secret value."""
    channels = [channel for channel, _target
                in configured_channels(env)]
    return {'configured': bool(channels),
            'primary': channels[0] if channels else None,
            'channels': channels}


def ntfy_priority(severity=None, explicit=None):
    """ntfy Priority header value (W53 JM-1).

    Explicit valid priority wins (sell alerts pass 'high', digests
    pass 'default'); SEV1 is 'urgent', SEV2 'high', anything else
    'default'.
    """
    if explicit is not None:
        value = str(explicit).strip().lower()
        if value in NTFY_PRIORITIES:
            return value
    sev = str(severity or '').strip().upper()
    if sev == 'SEV1':
        return 'urgent'
    if sev == 'SEV2':
        return 'high'
    return 'default'


def _truncate_message(message, max_bytes=MAX_NTFY_MESSAGE_BYTES):
    """Cap a multi-line message under ntfy's 4 KB limit, whole
    lines first, with an honest truncation tail."""
    text = str(message or '')
    if len(text.encode('utf-8')) <= max_bytes:
        return text
    tail = '\n[truncated: message over ntfy size limit]'
    budget = max_bytes - len(tail.encode('utf-8'))
    kept = []
    used = 0
    for line in text.splitlines():
        size = len(line.encode('utf-8')) + 1
        if used + size > budget:
            break
        kept.append(line)
        used += size
    if not kept:  # one huge line: hard-cut on a byte boundary
        kept = [text.encode('utf-8')[:budget].decode(
            'utf-8', 'ignore')]
    return '\n'.join(kept) + tail


def last_delivery_status(db=None, namespace=None, channel='ntfy'):
    """Last persisted delivery outcome for a channel (W53 JM-1).

    Reads the newest support_alert_deliveries row for the channel
    (delivered or failed, error incl. HTTP 429) so a dashboard can
    warn when ntfy is dropping alerts; falls back to this process's
    in-memory record when the table cannot be read. Never raises,
    never returns a secret.
    """
    channel = str(channel or 'ntfy')
    if db is not None:
        try:
            if namespace is not None:
                rows = db.query(
                    "SELECT status,delivered_at,error,channel"
                    " FROM support_alert_deliveries"
                    " WHERE namespace=? AND channel=?"
                    " ORDER BY id DESC LIMIT 1",
                    (str(namespace), channel))
            else:
                rows = db.query(
                    "SELECT status,delivered_at,error,channel"
                    " FROM support_alert_deliveries"
                    " WHERE channel=? ORDER BY id DESC LIMIT 1",
                    (channel,))
        except Exception as exc:  # surface, degrade to memory/unknown
            print('i22 delivery-status read failed: %s'
                  % type(exc).__name__, file=sys.stderr)
            rows = None
        if rows:
            row = rows[0]
            error = row.get('error')
            http_code = None
            if error:
                match = re.search(r'HTTP (\d{3})', str(error))
                if match:
                    http_code = int(match.group(1))
            return {'channel': channel,
                    'status': row.get('status') or 'unknown',
                    'delivered_at': row.get('delivered_at'),
                    'error': error, 'http_code': http_code,
                    'healthy': row.get('status') == 'delivered'}
    memory = _LAST_DELIVERY_BY_CHANNEL.get(channel)
    if memory:
        return {'channel': channel, **memory,
                'healthy': memory.get('status') == 'delivered'}
    return {'channel': channel, 'status': 'unknown',
            'delivered_at': None, 'error': None,
            'http_code': None, 'healthy': None}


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


def build_aggregated_message(entries, session_day):
    """One message for a batch of due findings (WP-1).

    `entries` is a list of (finding, kind) with kind 'alert',
    'reminder' or 'resolved'. One line per finding naming severity,
    detector and detail; capped at AGGREGATE_MAX_LEN with a
    "+N more" tail. Built only from finding fields.
    """
    kinds = {kind for _finding, kind in entries}
    if kinds == {'resolved'}:
        head = 'Signal Atlas RESOLVED %s: %d findings cleared' % (
            session_day, len(entries))
    else:
        head = 'Signal Atlas alerts %s: %d open findings' % (
            session_day, len(entries))
    lines = [head]
    for finding, kind in entries:
        line = build_message(finding, kind=kind)
        # Drop the repeated "Signal Atlas" prefix inside the batch.
        if line.startswith('Signal Atlas '):
            line = line[len('Signal Atlas '):]
        lines.append('- ' + line)
    message = '\n'.join(lines)
    if len(message) > AGGREGATE_MAX_LEN:
        kept = [head]
        used = len(head)
        shown = 0
        for line in lines[1:]:
            if used + len(line) + 1 > AGGREGATE_MAX_LEN - 20:
                break
            kept.append(line)
            used += len(line) + 1
            shown += 1
        kept.append('+%d more' % (len(entries) - shown))
        message = '\n'.join(kept)
    return message


def _default_transport(channel, message, target, timeout=DEFAULT_TIMEOUT_S):
    """Production transport (urllib). Raises on network/HTTP failure."""
    if channel == 'ntfy':
        url = target['url'].rstrip('/') + '/' + urllib.parse.quote(
            target['topic'], safe='')
        headers = {'Content-Type': 'text/plain; charset=utf-8',
                   'Title': str(target.get('title')
                                or 'Signal Atlas alert'),
                   # W53 JM-1: sell/SEV1 high-urgent, digests default.
                   'Priority': ntfy_priority(
                       explicit=target.get('priority'))}
        req = urllib.request.Request(
            url, data=message.encode('utf-8'), method='POST',
            headers=headers)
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
    if channel == 'resend':
        # Resend HTTPS API (Render free plan blocks SMTP ports).
        # The API key travels only in the Authorization header, never
        # in the URL or the body, so a transport error cannot echo it.
        subject = message.split(':')[0].strip() or 'Signal Atlas alert'
        payload = json.dumps(
            {'from': target['from'], 'to': [target['to']],
             'subject': subject, 'text': message}).encode('utf-8')
        req = urllib.request.Request(
            RESEND_API_URL, data=payload, method='POST',
            headers={'Content-Type': 'application/json',
                     'Authorization': 'Bearer ' + target['api_key']})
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
    for key in list(_NEXT_RETRY_AT):
        if _NEXT_RETRY_AT[key] <= now_dt:
            _NEXT_RETRY_AT.pop(key, None)
    hour_ago = now_dt - timedelta(hours=1)
    for key in list(_FAILED_ATTEMPTS):
        kept = [t for t in _FAILED_ATTEMPTS[key] if t > hour_ago]
        if kept:
            _FAILED_ATTEMPTS[key] = kept
        else:
            _FAILED_ATTEMPTS.pop(key, None)


def _throttled(key, now_dt):
    """True when the key may not be retried yet.

    After an HTTP 4xx failure: no retry before the stored
    next-retry time (at least HTTP_4XX_RETRY_S, at least the
    server's Retry-After). Otherwise at most
    MAX_ATTEMPTS_PER_HOUR failures per key per hour, and no retry
    within RETRY_BACKOFF_S of the last failure.
    """
    next_retry = _NEXT_RETRY_AT.get(key)
    if next_retry is not None and now_dt < next_retry:
        return True
    failures = [t for t in _FAILED_ATTEMPTS.get(key, [])
                if now_dt - t < timedelta(hours=1)]
    if len(failures) >= MAX_ATTEMPTS_PER_HOUR:
        return True
    if failures and now_dt - failures[-1] < timedelta(
            seconds=RETRY_BACKOFF_S):
        return True
    return False


def _note_failure(key, now_dt, http_code=None, retry_after_s=None):
    _FAILED_ATTEMPTS.setdefault(key, []).append(now_dt)
    if http_code is not None and (400 <= http_code < 500
                                  or retry_after_s):
        wait = max(HTTP_4XX_RETRY_S if http_code < 500 else 0,
                   min(retry_after_s or 0, MAX_RETRY_AFTER_S))
        _NEXT_RETRY_AT[key] = now_dt + timedelta(seconds=wait)


def _http_error_info(ex):
    """(http_code, retry_after_s, body_snippet) from a transport error.

    Works for urllib.error.HTTPError (code, headers, readable body)
    and stays (None, None, '') for network/other failures. The body
    snippet is capped; the caller redacts before storing, so a
    provider error echoing a credential cannot leak.
    """
    code = getattr(ex, 'code', None)
    if code is None:
        code = getattr(ex, 'status', None)
    try:
        code = int(code) if code is not None else None
    except (TypeError, ValueError):
        code = None
    if code is None:
        return None, None, ''
    retry_after = None
    headers = getattr(ex, 'headers', None) or getattr(ex, 'hdrs', None)
    if headers is not None:
        try:
            raw = headers.get('Retry-After')
        except Exception:
            raw = None
        if raw is not None:
            try:
                retry_after = min(MAX_RETRY_AFTER_S,
                                  max(0, int(str(raw).strip())))
            except ValueError:
                # HTTP-date form: convert to seconds from now (UTC).
                try:
                    from email.utils import parsedate_to_datetime
                    when = parsedate_to_datetime(str(raw))
                    if when is not None:
                        if when.tzinfo is None:
                            when = when.replace(tzinfo=timezone.utc)
                        retry_after = min(
                            MAX_RETRY_AFTER_S,
                            max(0, int((when - datetime.now(
                                timezone.utc)).total_seconds())))
                except Exception:
                    retry_after = None
    body = ''
    read = getattr(ex, 'read', None)
    if callable(read):
        try:
            try:
                raw_body = read(MAX_ERROR_BODY_BYTES)
            except TypeError:
                raw_body = read()
            if isinstance(raw_body, bytes):
                body = raw_body[:MAX_ERROR_BODY_BYTES].decode(
                    'utf-8', 'replace')
            else:
                body = str(raw_body or '')[:MAX_ERROR_BODY_BYTES]
        except Exception:
            body = ''
    if retry_after is None and body:
        # Telegram 429 carries parameters.retry_after in the JSON
        # body, with no Retry-After header. Parse the full bounded
        # body first: retry_after may sit past the 200-char snippet.
        try:
            parsed = json.loads(body)
            raw = (parsed.get('parameters') or {}).get(
                'retry_after', parsed.get('retry_after'))
            if raw is not None:
                retry_after = min(MAX_RETRY_AFTER_S,
                                  max(0, int(raw)))
        except Exception:
            pass
    body = ' '.join(body.split())[:200]
    return code, retry_after, body


def _send_via_transport(channel, message, target, transport,
                        sleep_fn=None, clock_fn=None):
    """Send once, paced; one retry only for non-4xx failures.

    Returns (ok, error, http_code, retry_after_s). An HTTP 4xx is
    never retried immediately (WP-1): the stored error names the
    code, the Retry-After and a body snippet, e.g.
    "HTTPError: HTTP 429 retry_after=120 body={...}".
    """
    send = transport or _default_transport
    last_error = None
    last_code = None
    last_retry_after = None
    for _attempt in range(2):
        _pace(sleep_fn, clock_fn)
        try:
            send(channel, message, target)
            return True, None, None, None
        except Exception as ex:  # noqa: BLE001 - delivery must not raise
            code, retry_after, body = _http_error_info(ex)
            last_code, last_retry_after = code, retry_after
            if code is not None:
                last_error = '%s: HTTP %d' % (type(ex).__name__, code)
                if retry_after is not None:
                    last_error += ' retry_after=%d' % retry_after
                if body:
                    last_error += ' body=%s' % body
            else:
                last_error = '%s: %s' % (type(ex).__name__, ex)
            if code is not None and (400 <= code < 500
                                     or retry_after):
                break  # no immediate retry on 4xx / Retry-After
    return (False, last_error or 'transport_failed', last_code,
            last_retry_after)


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


def _deliver_message(db, namespace, items, message, delivered_at,
                     configured, transport, env=None,
                     sleep_fn=None, clock_fn=None, priority=None,
                     title=None):
    """Send ONE message over every configured channel (paced).

    `items` is a list of dicts with dedupe_key, session_day,
    finding_id and severity: one delivery row is recorded per item
    per channel (delivered or failed); the send happens before any
    table write, so a channel still goes out when Turso is down.
    Errors are redacted with `env` before they are stored or
    returned. Returns (any_delivered, channel_results,
    record_error, worst_http): channel_results is one
    {'channel', 'delivered', 'error', 'http_code',
    'retry_after_s'} dict per channel, in configured order;
    record_error is the redacted exception type when a delivery row
    could not be recorded (None otherwise); worst_http is
    (http_code, retry_after_s) of the first 4xx channel failure, or
    (None, None). Never raises.
    """
    results = []
    any_ok = False
    record_error = None
    worst_http = (None, None)
    message = _truncate_message(message)
    severity = items[0].get('severity') if items else None
    for channel, target in configured:
        send_target = dict(target)
        if channel == 'ntfy':
            send_target['priority'] = ntfy_priority(
                severity=severity, explicit=priority)
            if title:
                send_target['title'] = str(title)
        ok, error, http_code, retry_after = _send_via_transport(
            channel, message, send_target, transport,
            sleep_fn=sleep_fn, clock_fn=clock_fn)
        if ok:
            any_ok = True
            results.append({'channel': channel, 'delivered': True,
                            'error': None, 'http_code': None,
                            'retry_after_s': None})
        else:
            error = _redact(error, env)[:500]
            results.append({'channel': channel, 'delivered': False,
                            'error': error, 'http_code': http_code,
                            'retry_after_s': retry_after})
            if (worst_http[0] is None and http_code is not None
                    and (400 <= http_code < 500 or retry_after)):
                worst_http = (http_code, retry_after)
        _LAST_DELIVERY_BY_CHANNEL[channel] = {
            'status': 'delivered' if ok else 'failed',
            'delivered_at': delivered_at,
            'error': None if ok else results[-1]['error'],
            'http_code': None if ok else http_code}
        for item in items:
            try:
                _record(db, namespace, item['dedupe_key'],
                        item['session_day'], channel, delivered_at,
                        item['finding_id'], item['severity'],
                        'delivered' if ok else 'failed',
                        None if ok else results[-1]['error'])
            except Exception as ex:  # noqa: BLE001 - row is a record
                if record_error is None:
                    record_error = _redact(type(ex).__name__, env)
    return any_ok, results, record_error, worst_http


def send_aggregated_items(db, namespace, items, message, env=None,
                          transport=None, now=None, sleep_fn=None,
                          clock_fn=None, priority=None, title=None):
    """Send one aggregated message for pre-classified due items.

    Each item: {'dedupe_key', 'session_day', 'finding_id',
    'severity', 'reminder' (optional)}. The caller has already
    applied dedupe/throttle classification; this sends once per
    configured channel (paced), records one row per item per
    channel, marks every item sent in memory on success, or notes
    the failure (with the 4xx retry rule) on total failure.
    Returns one result dict per item, in input order. Never raises.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    configured = configured_channels(env)
    if not configured:
        return [{'finding_id': item['finding_id'],
                 'dedupe_key': item['dedupe_key'], 'channel': None,
                 'delivered_at': None, 'delivered': False,
                 'reminder': bool(item.get('reminder')),
                 'status': 'unconfigured'} for item in items]
    primary = configured[0][0]
    try:
        ensure_alert_table(db)
    except Exception as exc:  # send still proceeds; record may fail
        print('i22 ensure_alert_table failed: %s'
              % type(exc).__name__, file=sys.stderr)  # the table is a record, not a precondition for sending
    delivered_at = _now_iso(now)
    any_ok, channel_results, record_error, worst_http = \
        _deliver_message(db, namespace, items,
                         _redact(message, env), delivered_at,
                         configured, transport, env,
                         sleep_fn=sleep_fn, clock_fn=clock_fn,
                         priority=priority, title=title)
    results = []
    for item in items:
        base = {'finding_id': item['finding_id'],
                'dedupe_key': item['dedupe_key'],
                'channel': primary,
                'channels': channel_results,
                'reminder': bool(item.get('reminder'))}
        if not any_ok:
            _note_failure(item['dedupe_key'], now_dt,
                          http_code=worst_http[0],
                          retry_after_s=worst_http[1])
            first_error = next(
                (r['error'] for r in channel_results if r['error']),
                None)
            results.append({**base, 'status': 'failed',
                            'delivered_at': None, 'delivered': False,
                            'error': first_error})
        else:
            _SENT_AT[item['dedupe_key']] = now_dt
            result = {**base, 'status': 'delivered',
                      'delivered_at': delivered_at, 'delivered': True}
            if record_error is not None:
                result['record_error'] = record_error
            results.append(result)
    return results


def send_alert(db, namespace, finding, env=None, transport=None,
               now=None, sleep_fn=None, clock_fn=None):
    """Deliver one alert for one finding. Never raises.

    Returns a dict with status one of 'delivered', 'already_delivered',
    'unconfigured', 'skipped', 'failed', 'throttled', plus 'delivered'
    (bool), 'reminder' (bool, True when this send was a reminder) and,
    on failure, a redacted 'error'. A 'delivered' result may also
    carry 'record_error' when the send worked but the delivery row
    could not be recorded (the in-memory dedupe still prevents a
    re-send). 'channels' lists one {'channel', 'delivered', 'error'}
    dict per configured channel, in send order (primary first, email
    second); one delivery row is recorded per channel. 'delivered'
    is True when at least one channel delivered; 'failed' means every
    channel failed. No secrets appear in the result.

    Order matters: the channel is resolved and the message is sent
    before any database write, and the dedupe read is best effort, so
    an alert still goes out when Turso is down. Dedupe is the
    in-memory sent time first, then the delivery table. A finding
    sent more than its reminder interval ago (SEV1 2 h, SEV2 4 h) is
    re-sent once as a reminder. A key that failed is retried at most
    3 times per hour, with a 10-minute backoff; after an HTTP 4xx
    failure at most once per hour (and at least Retry-After).
    Sends are paced at least MIN_SEND_INTERVAL_S apart.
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
    configured = configured_channels(env)
    if not configured:
        return {**base, 'status': 'unconfigured'}
    primary = configured[0][0]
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
        if not reminders_enabled(env):
            return {**base, 'status': 'already_delivered',
                    'channel': primary}
        interval = REMINDER_INTERVAL_S.get(severity, 2 * 3600)
        if now_dt - last_sent < timedelta(seconds=interval):
            return {**base, 'status': 'already_delivered',
                    'channel': primary}
        is_reminder = True
    if _throttled(key, now_dt):
        return {**base, 'status': 'throttled', 'channel': primary}
    try:
        ensure_alert_table(db)
    except Exception:
        pass  # the table is a record, not a precondition for sending
    kind = 'reminder' if is_reminder else 'alert'
    message = _redact(build_message(finding, kind=kind), env)
    delivered_at = _now_iso(now)
    item = {'dedupe_key': key, 'session_day': session_day,
            'finding_id': finding_id, 'severity': severity}
    any_ok, channel_results, record_error, worst_http = \
        _deliver_message(db, namespace, [item], message,
                         delivered_at, configured, transport, env,
                         sleep_fn=sleep_fn, clock_fn=clock_fn)
    if not any_ok:
        _note_failure(key, now_dt, http_code=worst_http[0],
                      retry_after_s=worst_http[1])
        first_error = next(
            (r['error'] for r in channel_results if r['error']), None)
        return {**base, 'status': 'failed', 'channel': primary,
                'channels': channel_results, 'error': first_error}
    _SENT_AT[key] = now_dt
    result = {**base, 'status': 'delivered', 'channel': primary,
              'channels': channel_results,
              'delivered_at': delivered_at, 'delivered': True,
              'reminder': is_reminder}
    if record_error is not None:
        result['record_error'] = record_error
    return result


def send_message(db, namespace, message, detector, correlation_id,
                 session_day, severity='SEV2', priority='default',
                 title=None, env=None, transport=None, now=None,
                 sleep_fn=None, clock_fn=None):
    """Deliver ONE full multi-line message (W53 JM-1 digest path).

    Unlike send_alert (one-line finding summary, reminder re-sends),
    the message body is sent as given -- capped under ntfy's 4 KB
    limit -- and a delivered (namespace, session_day, detector,
    correlation_id) key is never re-sent, not even as a reminder:
    a digest is once per kind per day. Callers split correlation
    ids by kind (morning_picks:provisional vs morning_picks:final)
    so one kind never blocks another. Same channels, pacing, 4xx
    throttle, redaction and delivery-row persistence as send_alert.
    Never raises.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    session_day = str(session_day or '')
    key = dedupe_key(namespace, session_day, detector, correlation_id)
    base = {'finding_id': str(correlation_id), 'detector': detector,
            'severity': severity, 'dedupe_key': key, 'channel': None,
            'delivered_at': None, 'delivered': False,
            'reminder': False}
    if severity not in ALERT_SEVERITIES:
        return {**base, 'status': 'skipped'}
    configured = configured_channels(env)
    if not configured:
        return {**base, 'status': 'unconfigured'}
    primary = configured[0][0]
    if key in _SENT_AT:
        return {**base, 'status': 'already_delivered',
                'channel': primary}
    _checked, last_at = _last_delivered_at(db, namespace, key)
    if last_at:
        return {**base, 'status': 'already_delivered',
                'channel': primary}
    if _throttled(key, now_dt):
        return {**base, 'status': 'throttled', 'channel': primary}
    try:
        ensure_alert_table(db)
    except Exception:
        pass
    delivered_at = _now_iso(now)
    item = {'dedupe_key': key, 'session_day': session_day,
            'finding_id': str(correlation_id), 'severity': severity}
    any_ok, channel_results, record_error, worst_http = \
        _deliver_message(db, namespace, [item],
                         _redact(_truncate_message(message), env),
                         delivered_at, configured, transport, env,
                         sleep_fn=sleep_fn, clock_fn=clock_fn,
                         priority=priority, title=title)
    if not any_ok:
        _note_failure(key, now_dt, http_code=worst_http[0],
                      retry_after_s=worst_http[1])
        first_error = next(
            (r['error'] for r in channel_results if r['error']), None)
        return {**base, 'status': 'failed', 'channel': primary,
                'channels': channel_results, 'error': first_error}
    _SENT_AT[key] = now_dt
    result = {**base, 'status': 'delivered', 'channel': primary,
              'channels': channel_results,
              'delivered_at': delivered_at, 'delivered': True}
    if record_error is not None:
        result['record_error'] = record_error
    return result


def _classify_open(db, namespace, finding, now_dt, env=None):
    """(status, is_reminder, key) for one OPEN finding.

    status is 'due', 'already_delivered' or 'throttled' -- the same
    dedupe/reminder/throttle rules send_alert applies, without
    sending. Channels must already be known configured.
    """
    severity = str(finding.get('severity') or '')
    key = dedupe_key(namespace, str(finding.get('session_day') or ''),
                     str(finding.get('detector') or ''),
                     str(finding.get('correlation_id') or ''))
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
        if not reminders_enabled(env):
            return 'already_delivered', False, key
        interval = REMINDER_INTERVAL_S.get(severity, 2 * 3600)
        if now_dt - last_sent < timedelta(seconds=interval):
            return 'already_delivered', False, key
        is_reminder = True
    if _throttled(key, now_dt):
        return 'throttled', is_reminder, key
    return 'due', is_reminder, key


def _finding_base(namespace, finding, key):
    return {'finding_id': str(finding.get('finding_id') or ''),
            'detector': str(finding.get('detector') or ''),
            'severity': str(finding.get('severity') or ''),
            'dedupe_key': key, 'channel': None,
            'delivered_at': None, 'delivered': False,
            'reminder': False}


def deliver_resolved_findings(db, namespace, session_day, findings,
                              env=None, transport=None, now=None,
                              sleep_fn=None, clock_fn=None):
    """Send RESOLVED messages for cleared SEV1/SEV2 findings.

    Only a finding that was previously alerted (a delivered row for
    the finding's key, or a send in this process) gets a RESOLVED
    message, and only once per finding per session day: the resolved
    message has its own dedupe key, the alert key + '|resolved'.
    A batch of AGGREGATE_MIN_FINDINGS or more due findings goes out
    as one aggregated message per channel (WP-1); smaller batches
    keep one message per finding. Returns one result dict per
    RESOLVED SEV1/SEV2 finding, in input order. Never raises.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    candidates = [f for f in findings or []
                  if str(f.get('status') or '') == 'RESOLVED'
                  and str(f.get('severity') or '') in ALERT_SEVERITIES]
    configured = configured_channels(env)
    classified = []  # (finding, status, resolved_key)
    for finding in candidates:
        day = str(finding.get('session_day') or session_day)
        key = dedupe_key(namespace, day,
                         str(finding.get('detector') or ''),
                         str(finding.get('correlation_id') or ''))
        resolved_key = key + '|resolved'
        if not configured:
            classified.append((finding, 'unconfigured', resolved_key))
            continue
        if resolved_key in _SENT_AT:
            classified.append(
                (finding, 'already_delivered', resolved_key))
            continue
        _checked, base_last = _last_delivered_at(db, namespace, key)
        if base_last is None and key not in _SENT_AT:
            # Never alerted (or the table could not be read and this
            # process never sent it): nothing to resolve.
            classified.append((finding, 'skipped', resolved_key))
            continue
        if _throttled(resolved_key, now_dt):
            classified.append((finding, 'throttled', resolved_key))
            continue
        classified.append((finding, 'due', resolved_key))
    due = [(f, k) for f, status, k in classified if status == 'due']
    primary = configured[0][0] if configured else None
    sent = {}
    if len(due) >= AGGREGATE_MIN_FINDINGS:
        items = [{'dedupe_key': k,
                  'session_day': str(f.get('session_day')
                                     or session_day),
                  'finding_id': str(f.get('finding_id') or ''),
                  'severity': str(f.get('severity') or '')}
                 for f, k in due]
        message = build_aggregated_message(
            [(f, 'resolved') for f, _k in due], session_day)
        for (finding, _k), result in zip(
                due, send_aggregated_items(
                    db, namespace, items, message, env=env,
                    transport=transport, now=now,
                    sleep_fn=sleep_fn, clock_fn=clock_fn)):
            sent[id(finding)] = result
    results = []
    for finding, status, resolved_key in classified:
        base = _finding_base(namespace, finding, resolved_key)
        if status != 'due':
            results.append({**base, 'status': status,
                            'channel': primary})
            continue
        if id(finding) in sent:
            results.append({**base, **sent[id(finding)]})
            continue
        # Small batch: one message per finding, as before.
        day = str(finding.get('session_day') or session_day)
        item = {'dedupe_key': resolved_key, 'session_day': day,
                'finding_id': base['finding_id'],
                'severity': base['severity']}
        try:
            ensure_alert_table(db)
        except Exception:
            pass
        message = _redact(build_message(finding, kind='resolved'),
                          env)
        delivered_at = _now_iso(now)
        any_ok, channel_results, _record_error, worst_http = \
            _deliver_message(db, namespace, [item], message,
                             delivered_at, configured, transport,
                             env, sleep_fn=sleep_fn,
                             clock_fn=clock_fn)
        if not any_ok:
            _note_failure(resolved_key, now_dt,
                          http_code=worst_http[0],
                          retry_after_s=worst_http[1])
            first_error = next(
                (r['error'] for r in channel_results if r['error']),
                None)
            results.append({**base, 'status': 'failed',
                            'channel': primary,
                            'channels': channel_results,
                            'error': first_error})
            continue
        _SENT_AT[resolved_key] = now_dt
        results.append({**base, 'status': 'delivered',
                        'channel': primary,
                        'channels': channel_results,
                        'delivered_at': delivered_at,
                        'delivered': True})
    return results


def deliver_open_findings(db, namespace, session_day, findings,
                          env=None, transport=None, now=None,
                          sleep_fn=None, clock_fn=None):
    """Deliver alerts for every OPEN SEV1/SEV2 finding in the list.

    A batch of AGGREGATE_MIN_FINDINGS or more due findings goes out
    as ONE aggregated message per channel (WP-1: 7 findings = at
    most 2 HTTP requests with telegram+email, paced >= 5 s apart);
    smaller batches keep one message per finding via send_alert.
    Returns one result dict per alertable finding, in input order.
    Findings with any other status or severity are skipped silently.
    """
    env = os.environ if env is None else env
    now_dt = _parse_now(now)
    _prune_memory(now_dt)
    namespace = str(namespace)
    candidates = [f for f in findings or []
                  if str(f.get('status') or '') == 'OPEN'
                  and str(f.get('severity') or '') in ALERT_SEVERITIES]
    configured = configured_channels(env)
    if not configured or len(candidates) < AGGREGATE_MIN_FINDINGS:
        return [send_alert(db, namespace, finding, env=env,
                           transport=transport, now=now,
                           sleep_fn=sleep_fn, clock_fn=clock_fn)
                for finding in candidates]
    classified = []
    for finding in candidates:
        status, is_reminder, key = _classify_open(
            db, namespace, finding, now_dt, env=env)
        classified.append((finding, status, is_reminder, key))
    due = [(f, reminder, k)
           for f, status, reminder, k in classified if status == 'due']
    primary = configured[0][0]
    sent = {}
    if len(due) >= AGGREGATE_MIN_FINDINGS:
        items = [{'dedupe_key': k,
                  'session_day': str(f.get('session_day')
                                     or session_day),
                  'finding_id': str(f.get('finding_id') or ''),
                  'severity': str(f.get('severity') or ''),
                  'reminder': reminder}
                 for f, reminder, k in due]
        message = build_aggregated_message(
            [(f, 'reminder' if reminder else 'alert')
             for f, reminder, _k in due], session_day)
        for (finding, _reminder, _k), result in zip(
                due, send_aggregated_items(
                    db, namespace, items, message, env=env,
                    transport=transport, now=now,
                    sleep_fn=sleep_fn, clock_fn=clock_fn)):
            sent[id(finding)] = result
    results = []
    for finding, status, is_reminder, key in classified:
        base = _finding_base(namespace, finding, key)
        base['reminder'] = is_reminder
        if status != 'due':
            results.append({**base, 'status': status,
                            'channel': primary})
            continue
        if id(finding) in sent:
            results.append({**base, **sent[id(finding)]})
            continue
        results.append(send_alert(
            db, namespace, finding, env=env, transport=transport,
            now=now, sleep_fn=sleep_fn, clock_fn=clock_fn))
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
