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
Dedupe is the table, not memory: at most one successful send per
(namespace, session_day, detector, correlation_id) per session day.
A delivery failure is recorded and never raises; a later cycle may
retry until one success is stored.

The transport is injectable (transport=...) so tests never touch the
network. Production uses urllib with a ~5 s timeout and one retry.
"""
import json
import os
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

ALERT_SEVERITIES = ('SEV1', 'SEV2')
DEFAULT_NTFY_URL = 'https://ntfy.sh'
DEFAULT_TIMEOUT_S = 5
MAX_MESSAGE_LEN = 280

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


def _secret_values(env):
    """Env values that must never appear in a message, log, or error."""
    return [str(env.get(k)) for k in
            ('NTFY_TOPIC', 'TELEGRAM_BOT_TOKEN', 'TELEGRAM_CHAT_ID')
            if env.get(k)]


def _redact(text, env):
    """Replace every secret env value in text with '[redacted]'."""
    out = str(text or '')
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


def build_message(finding):
    """Short alert body: severity, detector, session day, one-line detail.

    Built only from the finding's own fields; never includes env values.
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


def ensure_alert_table(db):
    """CREATE TABLE IF NOT EXISTS support_alert_deliveries, via the
    support agent's write guard so only support tables are ever written."""
    import support_agent as sa
    sa._write_support_only(db, [(DELIVERIES_SCHEMA, ())])


def _already_delivered(db, namespace, key):
    try:
        rows = db.query(
            "SELECT 1 AS one FROM support_alert_deliveries"
            " WHERE namespace=? AND dedupe_key=? AND status='delivered'"
            " LIMIT 1",
            (namespace, key))
    except Exception:
        return False
    return bool(rows)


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
    'unconfigured', 'skipped', 'failed', plus 'delivered' (bool) and,
    on failure, a redacted 'error'. No secrets appear in the result.
    """
    env = os.environ if env is None else env
    namespace = str(namespace)
    severity = str(finding.get('severity') or '')
    detector = str(finding.get('detector') or '')
    correlation_id = str(finding.get('correlation_id') or '')
    session_day = str(finding.get('session_day') or '')
    finding_id = str(finding.get('finding_id') or '')
    key = dedupe_key(namespace, session_day, detector, correlation_id)
    base = {'finding_id': finding_id, 'detector': detector,
            'severity': severity, 'dedupe_key': key, 'channel': None,
            'delivered_at': None, 'delivered': False}
    if severity not in ALERT_SEVERITIES:
        return {**base, 'status': 'skipped'}
    channel = resolve_channel(env)
    target, err = _channel_config(channel, env)
    if target is None:
        return {**base, 'status': 'unconfigured'}
    try:
        ensure_alert_table(db)
    except Exception as ex:
        return {**base, 'status': 'failed',
                'error': _redact(type(ex).__name__, env)}
    if _already_delivered(db, namespace, key):
        return {**base, 'status': 'already_delivered', 'channel': channel}
    message = _redact(build_message(finding), env)
    send = transport or _default_transport
    delivered_at = _now_iso(now)
    last_error = None
    for _attempt in range(2):  # one retry on network error
        try:
            send(channel, message, target)
            last_error = None
            break
        except Exception as ex:  # noqa: BLE001 - delivery must not raise
            last_error = _redact(
                '%s: %s' % (type(ex).__name__, ex), env)[:500]
    else:
        last_error = last_error or 'transport_failed'
    if last_error is None:
        try:
            _record(db, namespace, key, session_day, channel, delivered_at,
                    finding_id, severity, 'delivered')
        except Exception as ex:
            return {**base, 'status': 'failed',
                    'error': _redact(type(ex).__name__, env)}
        return {**base, 'status': 'delivered', 'channel': channel,
                'delivered_at': delivered_at, 'delivered': True}
    try:
        _record(db, namespace, key, session_day, channel, delivered_at,
                finding_id, severity, 'failed', last_error)
    except Exception:
        pass
    return {**base, 'status': 'failed', 'channel': channel,
            'error': last_error}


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
