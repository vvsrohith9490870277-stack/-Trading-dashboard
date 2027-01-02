"""Read-only Support Agent for paper trading (Production Plan v3).

The Support Agent is strictly read-only on trading state (paper_signals, paper_positions,
paper_fills, paper_fill_costs, paper_decisions, etc.) and only writes to support tables
(or out/support/support.sqlite).
Findings are append-only and SHA-256 hash-chained; status transitions (OPEN, ACKNOWLEDGED,
RESOLVED, WONT_FIX, VERIFIED) insert new rows with incrementing status_seq and actor attribution,
and never update or delete prior rows.
"""
import csv, hashlib, json, math, os, re, sqlite3
import urllib.error
import urllib.parse
import urllib.request
from datetime import date, datetime, time as dt_time, timedelta, timezone
from pathlib import Path
import reconciliation as rec
import capital
import support_monitor
import support_taxonomy as taxonomy
import support_severity as sev

ROOT = Path(__file__).resolve().parent
CFG = json.loads((ROOT / 'config.json').read_text(encoding='utf8'))
CAP_POLICY = json.loads((ROOT / 'capital_policy.json').read_text(encoding='utf8'))
POLICY_FILE = ROOT / 'support_policy.json'
POLICY_LOCK_FILE = ROOT / 'support_policy_lock.json'
SUPPORT_POLICY = json.loads(POLICY_FILE.read_text(encoding='utf8'))

IST = timezone(timedelta(minutes=int(SUPPORT_POLICY['utc_offset_minutes'])), name=SUPPORT_POLICY['timezone'])

VALID_STATUSES = ('OPEN', 'ACKNOWLEDGED', 'RESOLVED', 'WONT_FIX', 'VERIFIED')
VALID_SEVERITIES = ('SEV1', 'SEV2', 'SEV3', 'SEV4', 'INFO', 'WARN', 'ERROR', 'CRITICAL')
INCOMPLETE_LIFECYCLE_MINUTES = SUPPORT_POLICY['thresholds']['incomplete_lifecycle_timeout_minutes']

EXPECTED_SKIP_CAUSES = rec.NAMED_CAUSES | frozenset({
    'not_pending',
    'position_guard',
    'missing_or_failed_current_prefilter_proof',
    'position_identity_guard',
    'same_bar_reentry_guard',
    'not_yet_eligible',
    'expired_entry_signal',
    'nonpositive_price',
    'stale_or_future_quote',
    'market_closed_or_unverified',
    'provider_quote_error',
    'nonpositive_or_missing_price',
    'missing_exchange_timestamp',
    'quote_outside_verified_session',
})

# Note (v3): unclassified_condition is NOT placeholder text; it is classified by error_taxonomy_gap.
PLACEHOLDER_PATTERN = re.compile(r'(\bTODO\b|\bFIXME\b|\bTBD\b|\bPLACEHOLDER_TEXT\b|\[redacted\])', re.IGNORECASE)
ERROR_TAXONOMY_PATTERN = re.compile(r'(\bunclassified_condition\b|\bunclassified_error\b|\bunknown_worker_error\b)', re.IGNORECASE)
GENESIS = '0' * 64


def _stable_json(v):
    if isinstance(v, list):
        return '[' + ','.join(_stable_json(x) for x in v) + ']'
    if isinstance(v, dict):
        return '{' + ','.join(json.dumps(k) + ':' + _stable_json(v[k]) for k in sorted(v.keys())) + '}'
    return json.dumps(None if v is None else v)


def canonical_policy_json(obj):
    return json.dumps(obj, sort_keys=True, separators=(',', ':'), ensure_ascii=False, allow_nan=False)


def policy_digest(obj):
    return hashlib.sha256(canonical_policy_json(obj).encode('utf-8')).hexdigest()


def assert_support_policy_lock(policy=None, lock=None):
    """Verify support_policy.json matches support_policy_lock.json and satisfies the v3 Null rule."""
    p = SUPPORT_POLICY if policy is None else policy
    lk = json.loads(POLICY_LOCK_FILE.read_text(encoding='utf8')) if lock is None else lock
    expected_hash = lk.get('files', {}).get('support_policy.json')
    if policy_digest(p) != expected_hash:
        raise ValueError('support_policy_lock_mismatch')
    if p.get('version') != lk.get('support_policy_version'):
        raise ValueError('support_policy_version_mismatch')
    # Null rule (v3): No null SEV1/SEV2 threshold before P2.
    thresh = p.get('thresholds', {})
    sevs = p.get('threshold_severities', {})
    for k, sev in sevs.items():
        if sev in ('SEV1', 'SEV2') and thresh.get(k) is None:
            raise ValueError(f'null_sev1_or_sev2_threshold:{k}')
    # Delivery rule (H5): Grok Bot chat only, except the one I22 channel
    # the user chose on 5 Dec 2026 (i22_alert / i22_ntfy, backed by
    # i22_alert.py over ntfy/Telegram). Email, Slack and arbitrary
    # webhooks are still forbidden; allow_external_webhooks may be true
    # only as the flag that the I22 module may post to ntfy/Telegram.
    deliv = p.get('delivery', {})
    channel = deliv.get('channel')
    if channel == 'grok_bot_chat_only':
        if deliv.get('allow_email') or deliv.get('allow_slack') or deliv.get('allow_external_webhooks'):
            raise ValueError('external_delivery_channel_forbidden_by_H5')
    elif channel in ('i22_alert', 'i22_ntfy'):
        if deliv.get('allow_email') or deliv.get('allow_slack'):
            raise ValueError('external_delivery_channel_forbidden_by_H5')
        if not isinstance(deliv.get('allow_external_webhooks'), bool):
            raise ValueError('external_delivery_channel_forbidden_by_H5')
    else:
        raise ValueError('external_delivery_channel_forbidden_by_H5')
    return p


def missing_policy_values(policy=None):
    """Return undecided (null) SEV3/SEV4 threshold keys to emit policy_value_missing at 08:30."""
    p = SUPPORT_POLICY if policy is None else policy
    thresh = p.get('thresholds', {})
    sevs = p.get('threshold_severities', {})
    missing = []
    for k in sorted(thresh.keys()):
        if thresh[k] is None:
            missing.append({'key': f'thresholds.{k}', 'target_severity': sevs.get(k, 'SEV4')})
    return missing


def derived_counts(root=None):
    """Compute universe size and strategy cells dynamically from repository files."""
    base = Path(root) if root is not None else ROOT
    src = SUPPORT_POLICY['derived_counts_sources']
    with (base / src['universe_csv']).open('r', encoding='utf8', newline='') as f:
        reader = csv.DictReader(f)
        universe_syms = [r['db_symbol'].strip() for r in reader if r.get('db_symbol')]
    exclusions = json.loads((base / src['exclusions_json']).read_text(encoding='utf8'))
    rules = json.loads((base / src['strategy_rules_json']).read_text(encoding='utf8'))
    u_count = len(universe_syms)
    e_count = len(exclusions)
    expected_symbols = u_count + e_count
    strategy_count = len(rules)
    return {
        'universe_symbols': u_count,
        'excluded_symbols': e_count,
        'expected_symbols': expected_symbols,
        'strategy_count': strategy_count,
        'expected_strategy_cells': expected_symbols * strategy_count,
    }


from support_exit_evidence import (  # noqa: E402
    EXIT_SELFTEST_NS_PREFIX, combine_selftest_evidence, exit_selftest_evidence,
    is_exit_selftest_namespace, load_durable_evidence,
)

def ist_now():
    """Return current timezone-aware timestamp in Asia/Kolkata."""
    return datetime.now(IST)


def _utc_now():
    return ist_now().isoformat()


def parse_ist(value):
    """Parse an ISO timestamp or datetime into Asia/Kolkata timezone-aware datetime."""
    if isinstance(value, datetime):
        if value.tzinfo is None:
            return value.replace(tzinfo=IST)
        return value.astimezone(IST)
    s = str(value).strip()
    if s.endswith('Z'):
        s = s[:-1] + '+00:00'
    dt = datetime.fromisoformat(s)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def ist_session_day(value):
    """Return YYYY-MM-DD session day in Asia/Kolkata."""
    if isinstance(value, date) and not isinstance(value, datetime):
        return value.isoformat()
    s = str(value).strip()
    if len(s) == 10 and s[4] == '-' and s[7] == '-':
        return s
    return parse_ist(s).date().isoformat()


def is_trading_day(day_val, cfg=None):
    """True if day_val is a weekday not in NSE holidays or a special session day."""
    c = CFG if cfg is None else cfg
    d = date.fromisoformat(str(day_val)[:10]) if not isinstance(day_val, date) else (day_val.date() if isinstance(day_val, datetime) else day_val)
    ds = d.isoformat()
    if ds in c.get('special_sessions', {}):
        return True
    if d.weekday() >= 5:
        return False
    if ds in set(c.get('holidays', [])):
        return False
    return True


def next_trading_day(day_val, cfg=None):
    """Return next NSE trading day strictly after day_val."""
    d = date.fromisoformat(str(day_val)[:10]) if not isinstance(day_val, date) else (day_val.date() if isinstance(day_val, datetime) else day_val)
    cur = d + timedelta(days=1)
    while not is_trading_day(cur, cfg=cfg):
        cur += timedelta(days=1)
    return cur


SCHEMA = """CREATE TABLE IF NOT EXISTS support_findings(namespace TEXT NOT NULL,finding_id TEXT NOT NULL,status_seq INTEGER NOT NULL,detector TEXT NOT NULL,correlation_id TEXT NOT NULL,first_event_at TEXT NOT NULL,session_day TEXT NOT NULL,severity TEXT NOT NULL CHECK(severity IN('SEV1','SEV2','SEV3','SEV4','INFO','WARN','ERROR','CRITICAL')),status TEXT NOT NULL CHECK(status IN('OPEN','ACKNOWLEDGED','RESOLVED','WONT_FIX','VERIFIED')),observation_only INTEGER NOT NULL DEFAULT 1,notified INTEGER NOT NULL DEFAULT 0,details_json TEXT NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,finding_id,status_seq));
CREATE INDEX IF NOT EXISTS support_findings_session_idx ON support_findings(namespace,session_day,finding_id,status_seq);
CREATE INDEX IF NOT EXISTS support_findings_recorded_idx ON support_findings(namespace,recorded_at);
CREATE TABLE IF NOT EXISTS support_checkpoints(namespace TEXT PRIMARY KEY,last_recorded_at TEXT NOT NULL,last_event_id TEXT NOT NULL,last_decision_seq INTEGER NOT NULL DEFAULT 0,updated_at TEXT NOT NULL);"""

LEGACY_SEV_TO_SQL = {
    'SEV1': 'CRITICAL',
    'SEV2': 'ERROR',
    'SEV3': 'WARN',
    'SEV4': 'INFO',
}

EXTENDED_SUPPORT_SCHEMA = """CREATE TABLE IF NOT EXISTS support_episodes(namespace TEXT NOT NULL,episode_id TEXT NOT NULL,session_day TEXT NOT NULL,expectation TEXT NOT NULL,detector TEXT NOT NULL,finding_id TEXT NOT NULL,base_severity TEXT NOT NULL,current_severity TEXT NOT NULL,occurrence_count INTEGER NOT NULL DEFAULT 1,cumulative_blind_seconds REAL NOT NULL DEFAULT 0,escalated INTEGER NOT NULL DEFAULT 0,informed_escalation INTEGER NOT NULL DEFAULT 0,status TEXT NOT NULL CHECK(status IN('OPEN','CLOSED')),opened_at TEXT NOT NULL,updated_at TEXT NOT NULL,closed_at TEXT,details_json TEXT NOT NULL DEFAULT '{}',PRIMARY KEY(namespace,episode_id));
CREATE TABLE IF NOT EXISTS support_detector_runs(run_id TEXT PRIMARY KEY,namespace TEXT NOT NULL,session_day TEXT NOT NULL,ran_at TEXT NOT NULL,findings_evaluated INTEGER NOT NULL,findings_created INTEGER NOT NULL,details_json TEXT NOT NULL);
CREATE INDEX IF NOT EXISTS support_detector_runs_namespace_ran_idx ON support_detector_runs(namespace,ran_at);
CREATE TABLE IF NOT EXISTS support_exports(export_id TEXT PRIMARY KEY,namespace TEXT NOT NULL,session_day TEXT NOT NULL,exported_at TEXT NOT NULL,json_path TEXT NOT NULL,markdown_path TEXT,sha256_hash TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS support_heartbeats(heartbeat_id INTEGER PRIMARY KEY AUTOINCREMENT,namespace TEXT NOT NULL,session_day TEXT NOT NULL,heartbeat_at TEXT NOT NULL,source TEXT NOT NULL DEFAULT 'systemd_timer',status TEXT NOT NULL DEFAULT 'ok');
CREATE TABLE IF NOT EXISTS support_approvals(batch_id TEXT PRIMARY KEY,session_day TEXT NOT NULL,decision TEXT NOT NULL CHECK(decision IN('APPROVE','DECLINE','HOLD')),approved_changes_json TEXT NOT NULL,commit_shas_json TEXT NOT NULL,subset_tree_sha TEXT,actor TEXT NOT NULL,chat_turn_verified INTEGER NOT NULL DEFAULT 1,recorded_at TEXT NOT NULL,voided INTEGER NOT NULL DEFAULT 0,void_reason TEXT);\nCREATE TABLE IF NOT EXISTS support_alert_deliveries(id INTEGER PRIMARY KEY AUTOINCREMENT,namespace TEXT NOT NULL,dedupe_key TEXT NOT NULL,session_day TEXT NOT NULL,channel TEXT NOT NULL,delivered_at TEXT NOT NULL,finding_id TEXT NOT NULL,severity TEXT NOT NULL,status TEXT NOT NULL,error TEXT);
CREATE INDEX IF NOT EXISTS support_alert_deliveries_dedupe_idx ON support_alert_deliveries(namespace,dedupe_key,status);"""


ALLOWED_WRITE_TABLES = (
    'support_findings',
    'support_checkpoints',
    'support_episodes',
    'support_detector_runs',
    'support_exports',
    'support_heartbeats',
    'support_approvals',
    'support_alert_deliveries',
)


APPEND_ONLY_TABLES = ('support_findings',)


def _write_support_only(db, statements):
    """Enforce that the Support Agent never mutates trading tables (H2)."""
    for sql, _ in statements:
        norm = ' '.join(str(sql).strip().split()).upper()
        for t in APPEND_ONLY_TABLES:
            if norm.startswith(f'UPDATE {t.upper()} ') or norm.startswith(f'INSERT OR REPLACE INTO {t.upper()}'):
                raise PermissionError(f'support_findings_append_only_violation:{sql}')
        if not any(
            norm.startswith(f'INSERT INTO {t.upper()}')
            or norm.startswith(f'INSERT OR REPLACE INTO {t.upper()}')
            or norm.startswith(f'UPDATE {t.upper()} ')
            or norm.startswith(f'CREATE TABLE IF NOT EXISTS {t.upper()}')
            or (norm.startswith('CREATE INDEX IF NOT EXISTS ') and f' ON {t.upper()}(' in norm)
            for t in ALLOWED_WRITE_TABLES
        ):
            raise PermissionError(f'support_agent_write_violation:{sql}')
    return db.batch(statements)


def init(db, include_extended=False):
    stmts = [(s.strip(), ()) for s in SCHEMA.split(';') if s.strip()]
    if include_extended:
        stmts.extend((s.strip(), ()) for s in EXTENDED_SUPPORT_SCHEMA.split(';') if s.strip())
    _write_support_only(db, stmts)


class ReadOnlyTradingDB:
    """Opens a local SQLite trading database with mode=ro and blocks any write batch."""
    def __init__(self, sqlite_path):
        self.path = Path(sqlite_path).resolve()
        uri = f'file:{self.path.as_posix()}?mode=ro'
        self.c = sqlite3.connect(uri, uri=True)
        self.c.row_factory = sqlite3.Row

    def query(self, sql, args=()):
        norm = ' '.join(str(sql).strip().split()).upper()
        if not norm.startswith('SELECT ') and not norm.startswith('PRAGMA '):
            raise PermissionError(f'readonly_trading_db_query_violation:{sql}')
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def batch(self, stm):
        raise PermissionError('readonly_trading_db_write_forbidden')

    def close(self):
        self.c.close()


class SupportStore:
    """Local append-only, hash-chained out/support/support.sqlite store."""
    def __init__(self, sqlite_path=None):
        if sqlite_path is None:
            sqlite_path = ROOT / 'out' / 'support' / 'support.sqlite'
        self.path = None if str(sqlite_path) == ':memory:' else Path(sqlite_path)
        if self.path is not None:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            self.c = sqlite3.connect(str(self.path))
        else:
            self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row
        init(self, include_extended=True)

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def close(self):
        self.c.close()


def audit_spool_status(only_in_audit, only_in_turso, session_ended):
    """A2 condition 6: audit spool not replayed (SEV1) when only_in_audit > 0 after the session ended.

    ``only_in_turso`` is intentionally ignored: engine-log events merged into
    Turso make it large on a normal day (1209 on 19 Nov) and it is harmless.
    Returns a finding dict, or None when there is nothing to report.
    """
    if not session_ended:
        return None
    try:
        pending = int(only_in_audit or 0)
    except Exception:
        return None
    if pending <= 0:
        return None
    rule = sev.rule_for('audit_spool_unreplayed')
    return {
        'detector': 'audit_spool_unreplayed',
        'severity': 'SEV1',
        'details': {
            'only_in_audit': pending,
            'only_in_turso': int(only_in_turso or 0),
            'reason': 'audit spool events never replayed to Turso after session end',
            'action': rule['action'] if rule else '',
        },
    }


def read_audit_spool(spool_dir=None):
    """Read logs/audit-spool/ as files without modifying or unlinking any spool file."""
    target = Path(spool_dir) if spool_dir is not None else (ROOT / 'logs' / 'audit-spool')
    if not target.exists():
        return []
    events = []
    for p in sorted(target.iterdir()):
        if not p.is_file():
            continue
        try:
            text = p.read_text(encoding='utf8').strip()
            if not text:
                continue
            for line in text.splitlines():
                line = line.strip()
                if line:
                    events.append(json.loads(line))
        except Exception:
            continue
    return events


def finding_id(detector, correlation_id, first_event_at):
    """Stable SHA-256 hash of detector + correlation_id + first_event_at."""
    if not detector or not correlation_id or not first_event_at:
        raise ValueError('finding_identity_required')
    raw = f'{detector}|{correlation_id}|{first_event_at}'
    return hashlib.sha256(raw.encode('utf8')).hexdigest()


def _supports_v3_severity(db):
    try:
        rows = db.query("SELECT sql FROM sqlite_master WHERE type='table' AND name='support_findings'")
        if rows and 'SEV1' in str(rows[0].get('sql') or ''):
            return True
    except Exception:
        pass
    return False


def _finding_hashes(db, namespace, fid, seq, detector, correlation_id, first_event_at, session_day, severity, status, obs_flag, notif_flag, user_details, stamp, actor):
    clean_payload = json.dumps(user_details or {}, sort_keys=True, separators=(',', ':'), default=str)
    evidence_hash = hashlib.sha256(clean_payload.encode('utf8')).hexdigest()
    prev_rows = db.query(
        'SELECT details_json FROM support_findings WHERE namespace=? ORDER BY rowid DESC LIMIT 1',
        (namespace,),
    )
    prev_hash = GENESIS
    if prev_rows:
        try:
            prev_chain = json.loads(prev_rows[0]['details_json']).get('_chain', {})
            prev_hash = str(prev_chain.get('entry_hash') or GENESIS)
        except Exception:
            prev_hash = GENESIS
    body = {
        'namespace': str(namespace),
        'finding_id': str(fid),
        'status_seq': int(seq),
        'detector': str(detector),
        'correlation_id': str(correlation_id),
        'first_event_at': str(first_event_at),
        'session_day': str(session_day),
        'severity': str(severity),
        'status': str(status),
        'observation_only': int(obs_flag),
        'notified': int(notif_flag),
        'evidence_hash': evidence_hash,
        'recorded_at': str(stamp),
        'actor': str(actor),
    }
    entry_hash = hashlib.sha256((prev_hash + '\n' + _stable_json(body)).encode('utf8')).hexdigest()
    enriched = {
        **(user_details or {}),
        '_chain': {
            'actor': str(actor),
            'evidence_hash': evidence_hash,
            'prev_hash': prev_hash,
            'entry_hash': entry_hash,
            'severity': str(severity),
            'status': str(status),
        },
    }
    payload = json.dumps(enriched, sort_keys=True, separators=(',', ':'), default=str)
    return evidence_hash, prev_hash, entry_hash, payload


def verify_findings_chain(db, namespace):
    """Verify hash-chain integrity and evidence_hash of support_findings rows."""
    prev = GENESIS
    failures = []
    last_rowid = 0
    while True:
        rows = db.query(
            'SELECT rowid AS _rb_rowid, * FROM support_findings '
            'WHERE namespace=? AND rowid>? ORDER BY rowid LIMIT ?',
            (namespace, last_rowid, SUPPORT_CHAIN_PAGE_ROWS))
        if not rows:
            break
        last_rowid = max(int(r['_rb_rowid']) for r in rows)
        for r in rows:
            raw_det = json.loads(r.get('details_json') or '{}')
            chain = raw_det.get('_chain', {})
            user_det = {k: v for k, v in raw_det.items() if k != '_chain'}
            clean_payload = json.dumps(user_det, sort_keys=True, separators=(',', ':'), default=str)
            ev_hash = hashlib.sha256(clean_payload.encode('utf8')).hexdigest()
            sev = str(chain.get('severity') or r['severity'])
            st = str(chain.get('status') or r['status'])
            actor = str(chain.get('actor') or 'support_agent')
            body = {
                'namespace': str(r['namespace']),
                'finding_id': str(r['finding_id']),
                'status_seq': int(r['status_seq']),
                'detector': str(r['detector']),
                'correlation_id': str(r['correlation_id']),
                'first_event_at': str(r['first_event_at']),
                'session_day': str(r['session_day']),
                'severity': sev,
                'status': st,
                'observation_only': int(r['observation_only']),
                'notified': int(r['notified']),
                'evidence_hash': ev_hash,
                'recorded_at': str(r['recorded_at']),
                'actor': actor,
            }
            expected = hashlib.sha256((prev + '\n' + _stable_json(body)).encode('utf8')).hexdigest()
            if chain.get('evidence_hash') != ev_hash or chain.get('prev_hash') != prev or chain.get('entry_hash') != expected:
                failures.append({
                    'finding_id': r['finding_id'],
                    'status_seq': int(r['status_seq']),
                    'reason': 'support_finding_hash_chain_mismatch',
                })
            prev = str(chain.get('entry_hash') or '')
    return failures


def _redact_details(details):
    """Redact finding detail before it is stored or shown.

    Runs every string through i22_alert._redact (lazy import: that
    module imports this one lazily, so a top-level import would be a
    cycle) so no DB URL, token, ntfy topic, Fyers ID or credential
    pattern is ever written to support_findings. Non-string values
    pass through unchanged. Redaction happens BEFORE hashing, so the
    stored payload and the chain hash always agree, and redacting an
    already-redacted value is a no-op.
    """
    import os

    import i22_alert
    if details is None:
        return None
    if isinstance(details, str):
        return i22_alert._redact(details, os.environ)
    if isinstance(details, dict):
        return {k: _redact_details(v) for k, v in details.items()}
    if isinstance(details, (list, tuple)):
        return [_redact_details(v) for v in details]
    return details


def append_finding(db, namespace, detector, correlation_id, first_event_at, session_day, severity='WARN', status='OPEN', details=None, observation_only=True, notified=False, recorded_at=None, actor='support_agent'):
    """Append an initial OPEN finding idempotently without mutating existing rows."""
    if status not in VALID_STATUSES:
        raise ValueError('invalid_finding_status')
    if severity not in VALID_SEVERITIES:
        raise ValueError('invalid_finding_severity')
    details = _redact_details(details)
    session_day = ist_session_day(session_day)
    # Reruns and repeated events must not mint a second finding_id just because first_event_at differs
    # (finding_id hashes detector + correlation_id + first_event_at).
    prior = db.query(
        'SELECT finding_id, first_event_at FROM support_findings '
        'WHERE namespace=? AND session_day=? AND detector=? AND correlation_id=? '
        'ORDER BY first_event_at, status_seq LIMIT 1',
        (namespace, session_day, detector, correlation_id),
    )
    if prior:
        first_event_at = prior[0]['first_event_at']
    fid = finding_id(detector, correlation_id, first_event_at)
    existing = db.query(
        'SELECT status_seq,status,severity,details_json FROM support_findings WHERE namespace=? AND finding_id=? ORDER BY status_seq DESC LIMIT 1',
        (namespace, fid),
    )
    if existing and status == 'OPEN':
        ex_det = json.loads(existing[0]['details_json'] or '{}')
        ex_sev = ex_det.get('_chain', {}).get('severity', existing[0]['severity'])
        return {'created': False, 'finding_id': fid, 'status_seq': int(existing[0]['status_seq']), 'status': existing[0]['status'], 'severity': ex_sev}
    seq = (int(existing[0]['status_seq']) + 1) if existing else 1
    stamp = recorded_at or _utc_now()
    obs_flag = 1 if observation_only else 0
    notif_flag = 0 if observation_only else (1 if notified else 0)
    ev_hash, prev_hash, entry_hash, payload = _finding_hashes(
        db, namespace, fid, seq, detector, correlation_id, first_event_at, session_day,
        severity, status, obs_flag, notif_flag, details or {}, stamp, actor,
    )
    sql_sev = severity if _supports_v3_severity(db) else LEGACY_SEV_TO_SQL.get(severity, severity)
    sql_status = status if (status != 'VERIFIED' or _supports_v3_severity(db)) else 'RESOLVED'
    _write_support_only(db, [(
        'INSERT INTO support_findings(namespace,finding_id,status_seq,detector,correlation_id,first_event_at,session_day,severity,status,observation_only,notified,details_json,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (namespace, fid, seq, str(detector), str(correlation_id), str(first_event_at), str(session_day), sql_sev, sql_status, obs_flag, notif_flag, payload, stamp),
    )])
    return {'created': True, 'finding_id': fid, 'status_seq': seq, 'status': status, 'severity': severity, 'entry_hash': entry_hash, 'evidence_hash': ev_hash, 'prev_hash': prev_hash}


def transition_finding(db, namespace, fid, new_status, note=None, recorded_at=None, actor='support_agent', new_severity=None, extra_details=None):
    """Record an immutable status (or severity escalation) transition as a new append-only row."""
    if new_status not in VALID_STATUSES:
        raise ValueError('invalid_finding_status')
    if new_severity is not None and new_severity not in VALID_SEVERITIES:
        raise ValueError('invalid_finding_severity')
    rows = db.query(
        'SELECT * FROM support_findings WHERE namespace=? AND finding_id=? ORDER BY status_seq DESC LIMIT 1',
        (namespace, fid),
    )
    if not rows:
        raise KeyError('finding_not_found')
    latest = rows[0]
    seq = int(latest['status_seq']) + 1
    raw_latest = json.loads(latest['details_json'])
    latest_chain = raw_latest.get('_chain', {})
    prev_status = latest_chain.get('status', latest['status'])
    prev_sev = latest_chain.get('severity', latest['severity'])
    user_details = {k: v for k, v in raw_latest.items() if k != '_chain'}
    user_details = {**user_details, 'previous_status': prev_status, 'status_actor': str(actor)}
    if note is not None:
        user_details['status_note'] = str(note)
    if extra_details:
        user_details.update(extra_details)
    user_details = _redact_details(user_details)
    sev = new_severity or prev_sev
    stamp = recorded_at or _utc_now()
    obs_flag = int(latest['observation_only'])
    notif_flag = 0
    ev_hash, prev_hash, entry_hash, payload = _finding_hashes(
        db, namespace, fid, seq, latest['detector'], latest['correlation_id'],
        latest['first_event_at'], latest['session_day'], sev, new_status,
        obs_flag, notif_flag, user_details, stamp, actor,
    )
    sql_sev = sev if _supports_v3_severity(db) else LEGACY_SEV_TO_SQL.get(sev, sev)
    sql_status = new_status if (new_status != 'VERIFIED' or _supports_v3_severity(db)) else 'RESOLVED'
    _write_support_only(db, [(
        'INSERT INTO support_findings(namespace,finding_id,status_seq,detector,correlation_id,first_event_at,session_day,severity,status,observation_only,notified,details_json,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
        (
            namespace,
            fid,
            seq,
            latest['detector'],
            latest['correlation_id'],
            latest['first_event_at'],
            latest['session_day'],
            sql_sev,
            sql_status,
            obs_flag,
            notif_flag,
            payload,
            stamp,
        ),
    )])
    return {'finding_id': fid, 'status_seq': seq, 'status': new_status, 'severity': sev, 'actor': actor, 'entry_hash': entry_hash}


_EVIDENCE_BOOKKEEPING_KEYS = frozenset({'previous_status', 'status_actor', 'status_note'})


def update_finding_evidence(db, namespace, fid, details, recorded_at=None, actor='support_agent', as_of=None):
    """Append an OPEN->OPEN evidence row when an aggregate finding's evidence grew (append-only, idempotent).

    Aggregate per-session findings (counts, samples, last_check) are first written at the first tick that
    sees the problem. Later ticks must not lose the rest of the session's evidence, but an unchanged
    re-run must not add any row (zero duplicates).
    """
    rows = db.query(
        'SELECT details_json FROM support_findings WHERE namespace=? AND finding_id=? ORDER BY status_seq DESC LIMIT 1',
        (namespace, fid),
    )
    if not rows:
        return None
    raw = json.loads(rows[0]['details_json'] or '{}')
    chain = raw.get('_chain', {})
    if chain.get('status', 'OPEN') != 'OPEN':
        return None
    cur = {k: v for k, v in raw.items() if k != '_chain'}
    if as_of is not None and cur.get('evidence_as_of') and parse_ist(cur['evidence_as_of']) >= parse_ist(as_of):
        # A replay or late re-run of an earlier tick must never roll evidence back.
        return None
    new = json.loads(json.dumps(details or {}, sort_keys=True, default=str))
    if all(k in cur and _stable_json(cur[k]) == _stable_json(v) for k, v in new.items()):
        return None
    if as_of is not None:
        new['evidence_as_of'] = parse_ist(as_of).isoformat()
    return transition_finding(db, namespace, fid, 'OPEN', note='evidence_updated', recorded_at=recorded_at, actor=actor, extra_details=new)


def record_episode(db, namespace, session_day, expectation, detector, event_at, blind_seconds=0.0, base_severity='SEV3', details=None, observation_only=True, recorded_at=None, event_id=None):
    """Deduplicate absence/degradation findings into an open episode keyed on session_day + expectation.

    Escalation (v3): episodes count occurrence_count and cumulative_blind_seconds; crossing policy
    limits (episode.escalate_blind_seconds or episode.escalate_occurrences) lifts SEV3 to SEV2 and informs once.
    """
    session_day = ist_session_day(session_day)
    ep_key = f'{session_day}:{expectation}'
    cid = f'episode:{ep_key}'
    ev_token = str(event_id or f'{ep_key}:{event_at}')
    stamp = recorded_at or _utc_now()
    ep_cfg = SUPPORT_POLICY['episode']
    max_blind = float(ep_cfg['escalate_blind_seconds'])
    max_occ = int(ep_cfg['escalate_occurrences'])

    has_ep_table = bool(db.query("SELECT name FROM sqlite_master WHERE type='table' AND name='support_episodes'"))
    all_ep_findings = [
        f for f in current_findings(db, namespace, session_day)
        if f['detector'] == detector and f['correlation_id'] == cid
    ]
    for f in all_ep_findings:
        if ev_token in set(f['details'].get('seen_event_ids', [])):
            return {
                'created': False,
                'finding_id': f['finding_id'],
                'status_seq': f['status_seq'],
                'status': f['status'],
                'severity': f['severity'],
                'episode_id': ep_key,
                'occurrence_count': f['details'].get('occurrence_count', 1),
                'cumulative_blind_seconds': f['details'].get('cumulative_blind_seconds', 0.0),
                'escalated': f['details'].get('escalated', False),
                'inform_immediately': False,
            }

    existing_findings = [f for f in all_ep_findings if f['status'] == 'OPEN']
    if not existing_findings:
        occ = 1
        cum_blind = float(blind_seconds or 0.0)
        escalated = (base_severity == 'SEV3') and (cum_blind >= max_blind or occ >= max_occ)
        cur_sev = 'SEV2' if escalated else base_severity
        ep_details = {
            **(details or {}),
            'expectation': expectation,
            'occurrence_count': occ,
            'cumulative_blind_seconds': cum_blind,
            'escalated': escalated,
            'episode_status': 'OPEN',
            'seen_event_ids': [ev_token],
        }
        # A2: every finding carries its one-line action from the severity table.
        _rule = sev.rule_for(detector)
        if _rule is not None:
            ep_details['action'] = _rule['action']
        res = append_finding(
            db, namespace, detector, cid, str(event_at), session_day,
            severity=cur_sev, status='OPEN', details=ep_details,
            observation_only=observation_only, notified=False, recorded_at=stamp,
        )
        if has_ep_table:
            _write_support_only(db, [(
                'INSERT OR REPLACE INTO support_episodes(namespace,episode_id,session_day,expectation,detector,finding_id,base_severity,current_severity,occurrence_count,cumulative_blind_seconds,escalated,informed_escalation,status,opened_at,updated_at,closed_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (namespace, ep_key, session_day, expectation, detector, res['finding_id'], base_severity, cur_sev, occ, cum_blind, int(escalated), int(escalated and not observation_only), 'OPEN', str(event_at), stamp, None, json.dumps(ep_details, sort_keys=True)),
            )])
        return {**res, 'episode_id': ep_key, 'occurrence_count': occ, 'cumulative_blind_seconds': cum_blind, 'escalated': escalated, 'inform_immediately': cur_sev in ('SEV1', 'SEV2')}

    latest = existing_findings[0]
    fid = latest['finding_id']
    prev_det = latest['details']
    seen_ids = list(prev_det.get('seen_event_ids', []))
    if ev_token not in seen_ids:
        seen_ids.append(ev_token)
    occ = int(prev_det.get('occurrence_count', 1)) + 1
    cum_blind = float(prev_det.get('cumulative_blind_seconds', 0.0)) + float(blind_seconds or 0.0)
    was_escalated = bool(prev_det.get('escalated', False))
    should_escalate = (base_severity == 'SEV3') and (cum_blind >= max_blind or occ >= max_occ)
    escalated = was_escalated or should_escalate
    cur_sev = 'SEV2' if escalated else latest['severity']
    newly_escalated = escalated and not was_escalated
    merged_details = {
        **prev_det,
        **(details or {}),
        'expectation': expectation,
        'occurrence_count': occ,
        'cumulative_blind_seconds': cum_blind,
        'escalated': escalated,
        'last_event_at': str(event_at),
        'episode_status': 'OPEN',
        'seen_event_ids': seen_ids,
    }
    tr = transition_finding(
        db, namespace, fid, 'OPEN',
        note='escalated_to_SEV2' if newly_escalated else 'episode_repeat',
        recorded_at=stamp,
        new_severity=cur_sev,
        extra_details=merged_details,
    )
    if has_ep_table:
        _write_support_only(db, [(
            'INSERT OR REPLACE INTO support_episodes(namespace,episode_id,session_day,expectation,detector,finding_id,base_severity,current_severity,occurrence_count,cumulative_blind_seconds,escalated,informed_escalation,status,opened_at,updated_at,closed_at,details_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (namespace, ep_key, session_day, expectation, detector, fid, base_severity, cur_sev, occ, cum_blind, int(escalated), int(newly_escalated and not observation_only), 'OPEN', latest['first_event_at'], stamp, None, json.dumps(merged_details, sort_keys=True)),
        )])
    return {'created': False, 'finding_id': fid, 'status_seq': tr['status_seq'], 'status': 'OPEN', 'severity': cur_sev, 'episode_id': ep_key, 'occurrence_count': occ, 'cumulative_blind_seconds': cum_blind, 'escalated': escalated, 'newly_escalated': newly_escalated, 'inform_immediately': newly_escalated}


def close_episode(db, namespace, session_day, expectation, detector, recovered_at, recovery_details=None, recorded_at=None):
    """Close an open episode on recovery without deleting the finding history."""
    session_day = ist_session_day(session_day)
    ep_key = f'{session_day}:{expectation}'
    cid = f'episode:{ep_key}'
    stamp = recorded_at or _utc_now()
    existing_findings = [
        f for f in current_findings(db, namespace, session_day)
        if f['detector'] == detector and f['correlation_id'] == cid and f['status'] == 'OPEN'
    ]
    if not existing_findings:
        return None
    latest = existing_findings[0]
    fid = latest['finding_id']
    extra = {
        **(recovery_details or {}),
        'recovered': True,
        'recovered_at': str(recovered_at),
        'episode_status': 'CLOSED',
    }
    tr = transition_finding(
        db, namespace, fid, 'RESOLVED',
        note='episode_recovered',
        recorded_at=stamp,
        extra_details=extra,
    )
    has_ep_table = bool(db.query("SELECT name FROM sqlite_master WHERE type='table' AND name='support_episodes'"))
    if has_ep_table:
        _write_support_only(db, [(
            'UPDATE support_episodes SET status=?,closed_at=?,updated_at=? WHERE namespace=? AND episode_id=?',
            ('CLOSED', str(recovered_at), stamp, namespace, ep_key),
        )])
    return tr


def current_findings(db, namespace, session_day=None):
    """Return latest status per finding_id and full append-only history count."""
    if session_day:
        rows = db.query(
            'SELECT * FROM support_findings WHERE namespace=? AND session_day=? ORDER BY finding_id,status_seq',
            (namespace, ist_session_day(session_day)),
        )
    else:
        rows = db.query(
            'SELECT * FROM support_findings WHERE namespace=? ORDER BY finding_id,status_seq',
            (namespace,),
        )
    grouped = {}
    for r in rows:
        grouped.setdefault(r['finding_id'], []).append(r)
    out = []
    for fid, hist in grouped.items():
        latest = dict(hist[-1])
        latest['history_count'] = len(hist)
        raw_det = json.loads(latest['details_json'] or '{}')
        chain = raw_det.get('_chain', {})
        latest['details'] = {k: v for k, v in raw_det.items() if k != '_chain'}
        if chain:
            latest['severity'] = chain.get('severity', latest['severity'])
            latest['status'] = chain.get('status', latest['status'])
            latest['actor'] = chain.get('actor', 'support_agent')
            latest['evidence_hash'] = chain.get('evidence_hash', '')
            latest['prev_hash'] = chain.get('prev_hash', '')
            latest['entry_hash'] = chain.get('entry_hash', '')
        statuses = []
        for h in hist:
            hc = json.loads(h.get('details_json') or '{}').get('_chain', {})
            statuses.append(hc.get('status', h['status']))
        latest['statuses'] = statuses
        out.append(latest)
    return out


def get_checkpoint(db, namespace):
    rows = db.query('SELECT * FROM support_checkpoints WHERE namespace=?', (namespace,))
    if not rows:
        return {'namespace': namespace, 'last_recorded_at': '', 'last_event_id': '', 'last_decision_seq': 0}
    r = rows[0]
    return {
        'namespace': namespace,
        'last_recorded_at': str(r['last_recorded_at']),
        'last_event_id': str(r['last_event_id']),
        'last_decision_seq': int(r['last_decision_seq']),
    }


def event_correlation_id(event_row):
    try:
        payload = json.loads(event_row.get('data_json') or '{}')
    except Exception:
        payload = {}
    return str(payload.get('correlation_id') or event_row.get('signal_id') or event_row.get('run_id') or event_row.get('event_id'))


def consume_checkpoint(db, namespace, batch_limit=500, recorded_at=None, trading_db=None):
    """Consume new paper_events and paper_decisions after the stored checkpoint (read-only on trading tables)."""
    reader = trading_db if trading_db is not None else db
    cp = get_checkpoint(db, namespace)
    # B27 read burn: tuple comparison seeks
    # paper_events_ns_recorded_idx (namespace,recorded_at,event_id)
    # straight to the checkpoint. The old
    # (recorded_at>? OR (recorded_at=? AND event_id>?)) form only
    # seeks namespace=? and walks every event of the namespace
    # (~400K) in index order, filtering, on every cycle.
    events = reader.query(
        'SELECT * FROM paper_events WHERE namespace=? AND (recorded_at,event_id)>(?,?) ORDER BY recorded_at,event_id LIMIT ?',
        (namespace, cp['last_recorded_at'], cp['last_event_id'], int(batch_limit)),
    )
    try:
        decisions = reader.query(
            'SELECT * FROM paper_decisions WHERE namespace=? AND seq>? ORDER BY seq LIMIT ?',
            (namespace, cp['last_decision_seq'], int(batch_limit)),
        )
    except Exception:
        decisions = []
    next_rec = cp['last_recorded_at']
    next_eid = cp['last_event_id']
    if events:
        next_rec = str(events[-1]['recorded_at'])
        next_eid = str(events[-1]['event_id'])
    next_seq = int(decisions[-1]['seq']) if decisions else cp['last_decision_seq']
    stamp = recorded_at or _utc_now()
    if events or decisions:
        _write_support_only(db, [(
            'INSERT INTO support_checkpoints(namespace,last_recorded_at,last_event_id,last_decision_seq,updated_at) VALUES(?,?,?,?,?) ON CONFLICT(namespace) DO UPDATE SET last_recorded_at=excluded.last_recorded_at,last_event_id=excluded.last_event_id,last_decision_seq=excluded.last_decision_seq,updated_at=excluded.updated_at',
            (namespace, next_rec, next_eid, next_seq, stamp),
        )])
    by_correlation = {}
    for ev in events:
        cid = event_correlation_id(ev)
        slot = by_correlation.setdefault(cid, {'events': [], 'decisions': []})
        slot['events'].append(ev)
    for dec in decisions:
        cid = str(dec['correlation_id'])
        slot = by_correlation.setdefault(cid, {'events': [], 'decisions': []})
        slot['decisions'].append(dec)
    return {
        'namespace': namespace,
        'events_consumed': len(events),
        'decisions_consumed': len(decisions),
        'events': events,
        'decisions': decisions,
        'by_correlation': by_correlation,
        'checkpoint': {
            'last_recorded_at': next_rec,
            'last_event_id': next_eid,
            'last_decision_seq': next_seq,
        },
    }


def verify_decision_reconstruction(decisions):
    """Verify hash-chain integrity and reconstructability of paper_decisions rows."""
    return verify_decision_chain(decisions, GENESIS)[0]


def verify_decision_chain(decisions, prev):
    """verify_decision_reconstruction from a given previous entry hash.

    Returns (failures, last_prev). Verifying rows 1..n in one call or in
    consecutive slices (each slice starting from the previous slice's
    last_prev) gives the same failures: the check of a row only depends
    on the row and the entry hash of the row before it."""
    failures = []
    for row in sorted(decisions, key=lambda r: int(r['seq'])):
        seq = int(row['seq'])
        try:
            payload = json.loads(row['payload_json'])
        except Exception:
            failures.append({'seq': seq, 'correlation_id': row.get('correlation_id'), 'source_at': row.get('source_at'), 'reason': 'invalid_payload_json'})
            prev = str(row.get('entry_hash') or '')
            continue
        body = {
            'namespace': row['namespace'],
            'seq': seq,
            'correlation_id': row['correlation_id'],
            'decision_type': row['decision_type'],
            'strategy': row.get('strategy'),
            'symbol': row.get('symbol'),
            'signal_id': row.get('signal_id'),
            'cause': row.get('cause'),
            'rule': row.get('rule'),
            'execution_path': row.get('execution_path'),
            'source_at': row['source_at'],
            'recorded_at': row['recorded_at'],
            'payload': payload,
        }
        expected = hashlib.sha256((prev + '\n' + _stable_json(body)).encode('utf8')).hexdigest()
        if row.get('prev_hash') != prev or row.get('entry_hash') != expected:
            failures.append({'seq': seq, 'correlation_id': row.get('correlation_id'), 'source_at': row.get('source_at'), 'reason': 'hash_chain_mismatch'})
        missing = [k for k in ('correlation_id', 'decision_type', 'cause', 'rule', 'execution_path', 'source_at') if not row.get(k)]
        if row.get('decision_type') in ('ENTRY', 'EXIT') and ('price' not in payload or 'quantity' not in payload):
            missing.append('entry_exit_price_or_quantity')
        if missing:
            failures.append({'seq': seq, 'correlation_id': row.get('correlation_id'), 'source_at': row.get('source_at'), 'reason': 'missing_reconstruction_fields', 'fields': missing})
        prev = str(row.get('entry_hash') or '')
    return failures, prev


# Rows per page when verifying a whole hash chain. The support child
# runs under a per-job RSS cap (render_app.job_rss_cap_mb, default
# 350 MB); loading every paper_decisions/support_findings row of the
# namespace in one query grows without bound as the book ages and
# memory-capped the 16:45 support job (child_exit_-9, 2027-01-01).
# Chain verification only needs the previous entry hash, so it pages
# by seq/rowid cursor and holds one page at a time.
SUPPORT_CHAIN_PAGE_ROWS = 500


def paged_decision_chain_failures(reader, namespace, after_seq=0,
                                  prev=GENESIS,
                                  page_rows=SUPPORT_CHAIN_PAGE_ROWS):
    """verify_decision_chain over all rows after after_seq, paged.

    Returns (failures, last_seq, prev): same failures as verifying
    every row in one list, peak rows held = page_rows."""
    if page_rows is None or int(page_rows) <= 0:
        raise ValueError('support_chain_page_rows_invalid')
    failures, seq = [], int(after_seq)
    while True:
        rows = reader.query(
            'SELECT * FROM paper_decisions WHERE namespace=? AND seq>? '
            'ORDER BY seq LIMIT ?', (namespace, seq, int(page_rows)))
        if not rows:
            return failures, seq, prev
        fails, prev = verify_decision_chain(rows, prev)
        failures.extend(fails)
        seq = max(int(r['seq']) for r in rows)
        if len(rows) < int(page_rows):
            return failures, seq, prev

class DetectorReadCache:
    """Incremental trading-table reads for run_v3_production_detectors
    (Turso read budget, 30 Nov 2026).

    The Render support agent runs the detector suite every 30 minutes
    with the same reader. Without a cache each cycle re-reads every
    paper_decisions row of the namespace (to re-verify the hash chain),
    every fill and every signal, and the whole day's paper_events. With
    it, a cycle reads only what was appended since the previous cycle:

    * paper_events of the session day: rows with a rowid above the
      highest seen (an INTEGER PRIMARY KEY range; inserts, including
      spool replays with an old recorded_at, always get a higher
      rowid), de-duplicated by event_id;
    * paper_decisions: rows with seq above the last verified seq, the
      chain continued from the last entry hash; the whole chain is
      re-verified from GENESIS on the first cycle of each session day,
      so an edited old row is still reported within a day;
    * the day's decisions and fills by an index range on
      recorded_at / filled_at (a superset of the day rule, which is
      then applied unchanged in Python);
    * signals only for the day's fills (by primary key).

    Both tables are append-only, so the detector inputs are the same
    rows as a full read. The cache is in-process only (lost on restart,
    which simply means one full read)."""

    def __init__(self):
        self._events = {}
        self._chains = {}

    def full_verify_day(self, namespace):
        state = self._chains.get(namespace)
        return state['day'] if state else None

    def day_events(self, reader, namespace, session_day):
        key = (namespace, session_day)
        state = self._events.get(key)
        if state is None:
            # A new day: drop older days of this namespace.
            for k in [k for k in self._events if k[0] == namespace]:
                del self._events[k]
            rows = reader.query('SELECT rowid AS rb_rowid, * FROM paper_events WHERE namespace=? AND session_day=? ORDER BY source_at,event_id', (namespace, session_day))
            state = {'rows': {}, 'rowid': 0}
            self._events[key] = state
        else:
            # paper_events is a rowid table and append-only: every insert
            # (including a spool replay that carries an old recorded_at)
            # gets a rowid above the last one seen.
            rows = reader.query('SELECT rowid AS rb_rowid, * FROM paper_events WHERE rowid>? AND namespace=? AND session_day=? ORDER BY source_at,event_id', (state['rowid'], namespace, session_day))
        for r in rows:
            rid = r.pop('rb_rowid', None)
            if isinstance(rid, int) and rid > state['rowid']:
                state['rowid'] = rid
            state['rows'][str(r.get('event_id'))] = r
        return sorted(state['rows'].values(), key=lambda ev: (str(ev.get('source_at')), str(ev.get('event_id'))))

    def chain_failures(self, reader, namespace, session_day):
        state = self._chains.get(namespace)
        if state is None or state['day'] != session_day:
            state = {'day': session_day, 'seq': 0, 'prev': GENESIS, 'failures': []}
            self._chains[namespace] = state
        fails, seq, prev = paged_decision_chain_failures(
            reader, namespace, after_seq=state['seq'], prev=state['prev'])
        state['failures'].extend(fails)
        state['prev'] = prev
        state['seq'] = seq
        return list(state['failures'])

    @staticmethod
    def day_decisions(reader, namespace, session_day):
        # recorded_at >= source_at, so a decision whose source_at or
        # recorded_at falls on the IST session day has recorded_at at
        # or after the previous calendar day's string prefix.
        lo = (date.fromisoformat(session_day) - timedelta(days=1)).isoformat()
        return reader.query('SELECT * FROM paper_decisions WHERE namespace=? AND recorded_at>=? ORDER BY seq', (namespace, lo))

    @staticmethod
    def day_fills(reader, namespace, session_day):
        d = date.fromisoformat(session_day)
        lo, hi = (d - timedelta(days=1)).isoformat(), (d + timedelta(days=1)).isoformat()
        return reader.query('SELECT * FROM paper_fills WHERE namespace=? AND filled_at>=? AND filled_at<? ORDER BY filled_at,id', (namespace, lo, hi))

    @staticmethod
    def signals_for(reader, namespace, ids):
        out = []
        ids = sorted({str(i) for i in ids if i})
        for i in range(0, len(ids), 200):
            chunk = ids[i:i + 200]
            out.extend(reader.query('SELECT * FROM paper_signals WHERE namespace=? AND id IN (%s)' % ','.join('?' * len(chunk)), (namespace, *chunk)))
        return out


def run_detectors(db, namespace, session_day, observation_only=True, stale_threshold_seconds=None, recorded_at=None, trading_db=None):
    """Run the deterministic support detectors (read-only on trading tables)."""
    # The timeout lives in support_policy.json (null until the user decides). Setting it must enable the
    # timeout, not crash every support pass.
    lifecycle_minutes = INCOMPLETE_LIFECYCLE_MINUTES
    if lifecycle_minutes is not None and (isinstance(lifecycle_minutes, bool) or not isinstance(lifecycle_minutes, (int, float)) or lifecycle_minutes <= 0):
        raise ValueError('incomplete_lifecycle_timeout_minutes_invalid')
    lifecycle_now = parse_ist(recorded_at) if recorded_at else ist_now()
    reader = trading_db if trading_db is not None else db
    session_day = ist_session_day(session_day)
    if stale_threshold_seconds is None:
        stale_threshold_seconds = int(CFG['worker_stale_seconds'])
    counts = derived_counts()
    expected_symbols = counts['expected_symbols']
    expected_cells = counts['expected_strategy_cells']

    events = reader.query('SELECT * FROM paper_events WHERE namespace=? AND session_day=? ORDER BY recorded_at,event_id', (namespace, session_day))
    # Day decisions by recorded_at range (superset, filtered below);
    # the whole-history chain check pages instead of loading all rows.
    decision_rows = DetectorReadCache.day_decisions(reader, namespace, session_day)
    # IST session_day matching without all-days fallback
    day_decisions = [
        d for d in decision_rows
        if (d.get('source_at') and ist_session_day(d['source_at']) == session_day)
        or (d.get('recorded_at') and ist_session_day(d['recorded_at']) == session_day)
    ]
    created = []

    def record(detector, cid, first_at, severity, details):
        res = append_finding(
            db, namespace, detector, cid, first_at, session_day,
            severity=severity, status='OPEN', details=details,
            observation_only=observation_only, notified=False, recorded_at=recorded_at,
        )
        created.append({**res, 'detector': detector, 'correlation_id': cid})

    # 1. coverage_gap (derived counts from files, replacing hardcoded 751 and 5257)
    scan_runs = {}
    for ev in events:
        rid = ev['run_id']
        sr = scan_runs.setdefault(rid, {'first_at': ev['source_at'], 'prefilter': set(), 'strategy_cells': 0, 'completed': False})
        if ev['event_type'] == 'prefilter_decision' and ev.get('symbol'):
            sr['prefilter'].add(ev['symbol'])
        elif ev['event_type'] == 'strategy_decisions':
            try:
                sr['strategy_cells'] += len(json.loads(ev.get('data_json') or '{}').get('decisions', []))
            except Exception:
                pass
        elif ev['event_type'] == 'scan_completed':
            sr['completed'] = True
    for rid, sr in scan_runs.items():
        if sr['completed'] and (len(sr['prefilter']) < expected_symbols or sr['strategy_cells'] < expected_cells):
            record('coverage_gap', rid, sr['first_at'], 'WARN', {
                'run_id': rid,
                'prefilter_symbols': len(sr['prefilter']),
                'expected_symbols': expected_symbols,
                'strategy_cells': sr['strategy_cells'],
                'expected_strategy_cells': expected_cells,
            })

    # 2. incomplete_lifecycle (no numeric minute timeout invented)
    attempts = {}
    resolved_orders = set()
    runs_started = {}
    runs_finished = set()
    for ev in events:
        cid = event_correlation_id(ev)
        et = ev['event_type']
        if et == 'paper_order_attempt':
            attempts.setdefault(cid, ev['source_at'])
        elif et in ('paper_order_result', 'paper_order_executed', 'paper_order_blocked'):
            resolved_orders.add(cid)
        elif et == 'run_started':
            runs_started.setdefault(ev['run_id'], ev['source_at'])
        elif et in ('run_completed', 'run_failed'):
            runs_finished.add(ev['run_id'])
    for dec in day_decisions:
        resolved_orders.add(str(dec['correlation_id']))
    for cid, first_at in attempts.items():
        if lifecycle_minutes is not None and (lifecycle_now - parse_ist(first_at)).total_seconds() < float(lifecycle_minutes) * 60:
            continue
        if cid not in resolved_orders:
            record('incomplete_lifecycle', cid, first_at, 'ERROR', {
                'kind': 'order_attempt_without_decision_or_result',
                'incomplete_lifecycle_timeout_minutes': lifecycle_minutes,
                'timeout_source': 'support_policy.json' if lifecycle_minutes is not None else 'not_numeric_in_plan_not_invented',
            })
    for rid, first_at in runs_started.items():
        if lifecycle_minutes is not None and (lifecycle_now - parse_ist(first_at)).total_seconds() < float(lifecycle_minutes) * 60:
            continue
        if rid not in runs_finished:
            record('incomplete_lifecycle', rid, first_at, 'WARN', {
                'kind': 'run_started_without_completion',
                'incomplete_lifecycle_timeout_minutes': lifecycle_minutes,
                'timeout_source': 'support_policy.json' if lifecycle_minutes is not None else 'not_numeric_in_plan_not_invented',
            })

    # 3. unexpected_skip
    for dec in day_decisions:
        if dec.get('decision_type') == 'SKIP' and dec.get('cause') not in EXPECTED_SKIP_CAUSES:
            record('unexpected_skip', str(dec['correlation_id']), str(dec['source_at']), 'WARN', {
                'cause': dec.get('cause'),
                'rule': dec.get('rule'),
                'symbol': dec.get('symbol'),
                'strategy': dec.get('strategy'),
            })
    for ev in events:
        if ev['event_type'] == 'paper_order_blocked' and ev.get('outcome') not in EXPECTED_SKIP_CAUSES:
            record('unexpected_skip', event_correlation_id(ev), str(ev['source_at']), 'WARN', {
                'outcome': ev.get('outcome'),
                'event_id': ev['event_id'],
            })

    # 4. placeholder_text (unclassified_condition moved to error_taxonomy_gap in v3)
    for dec in day_decisions:
        raw = str(dec.get('payload_json') or '')
        m = PLACEHOLDER_PATTERN.search(raw)
        if m:
            record('placeholder_text', str(dec['correlation_id']), str(dec['source_at']), 'WARN', {
                'source': 'paper_decisions',
                'matched': m.group(0),
                'seq': int(dec['seq']),
            })
    for ev in events:
        raw = str(ev.get('data_json') or '')
        m = PLACEHOLDER_PATTERN.search(raw)
        if m:
            record('placeholder_text', event_correlation_id(ev), str(ev['source_at']), 'WARN', {
                'source': 'paper_events',
                'matched': m.group(0),
                'event_id': ev['event_id'],
            })

    # 5. reconstruction_failure
    for fail in paged_decision_chain_failures(reader, namespace)[0]:
        cid = str(fail.get('correlation_id') or f"seq:{fail['seq']}")
        first_at = str(fail.get('source_at') or f'{session_day}T00:00:00+05:30')
        record('reconstruction_failure', cid, first_at, 'CRITICAL', fail)

    # 6. monitor_staleness
    check_times = []
    for ev in events:
        if ev['event_type'] == 'monitor_completed':
            try:
                check_times.append((parse_ist(ev['source_at']), ev))
            except Exception:
                pass
        elif ev['event_type'] == 'guardian_check':
            try:
                lag = json.loads(ev.get('data_json') or '{}').get('heartbeat_lag_seconds')
                if isinstance(lag, (int, float)) and lag > stale_threshold_seconds:
                    record('monitor_staleness', ev['run_id'], str(ev['source_at']), 'WARN', {
                        'heartbeat_lag_seconds': lag,
                        'threshold_seconds': stale_threshold_seconds,
                    })
            except Exception:
                pass
    check_times.sort(key=lambda x: x[0])
    for (t1, _), (t2, ev2) in zip(check_times, check_times[1:]):
        gap = (t2 - t1).total_seconds()
        if gap > stale_threshold_seconds:
            record('monitor_staleness', ev2['run_id'], str(ev2['source_at']), 'WARN', {
                'gap_seconds': gap,
                'threshold_seconds': stale_threshold_seconds,
            })

    # 7. named_cause_dump
    cause_counts = {}
    unmapped_causes = []
    for dec in day_decisions:
        c = str(dec.get('cause') or 'NONE')
        cause_counts[c] = cause_counts.get(c, 0) + 1
        if c != 'filled' and c != 'reinstated' and c not in EXPECTED_SKIP_CAUSES:
            unmapped_causes.append(c)
    if day_decisions or events:
        first_at = (day_decisions[0]['source_at'] if day_decisions else events[0]['source_at'])
        record('named_cause_dump', f'named_cause_dump:{session_day}', str(first_at), 'INFO', {
            'session_day': session_day,
            'cause_counts': cause_counts,
            'unmapped_causes': sorted(set(unmapped_causes)),
            'total_decisions': len(day_decisions),
        })

    return {
        'namespace': namespace,
        'session_day': session_day,
        'findings_evaluated': len(created),
        'findings_created': sum(1 for x in created if x['created']),
        'results': created,
    }



def reference_feed_403_hits(event):
    """Extract HTTP 403 feed failures from reference_feed_error or reference_feeds payloads.

    The live engine often logs kind=reference_feeds on the engine.jsonl spool (sources.<feed>.error
    like 'http_403') rather than a paper_events row typed reference_feed_error. Both shapes count.
    """
    et = str(event.get('event_type') or '')
    try:
        data = json.loads(event.get('data_json') or '{}') if not isinstance(event.get('data_json'), dict) else event['data_json']
    except Exception:
        data = event.get('data') or {}
    if not isinstance(data, dict):
        data = {}
    hits = []

    def is_403(info):
        if not isinstance(info, dict):
            return '403' in str(info)
        err = str(info.get('error') or '')
        status = info.get('http_status')
        return status == 403 or '403' in err or str(info.get('status') or '') in ('http_403',)

    if et == 'reference_feed_error' or (data.get('http_status') == 403 or '403' in str(data.get('error', '')) and et.startswith('reference_feed')):
        if is_403(data) or data.get('http_status') == 403 or '403' in str(data.get('error', '')):
            hits.append({
                'feed': data.get('feed') or data.get('name') or 'nse',
                'error': data.get('error'),
                'http_status': data.get('http_status') or 403,
            })
    sources = data.get('sources') if isinstance(data.get('sources'), dict) else {}
    if et in ('reference_feeds', 'reference_feed') or sources:
        for feed, info in sources.items():
            if is_403(info):
                err = info.get('error') if isinstance(info, dict) else info
                hits.append({'feed': feed, 'error': err, 'http_status': 403, 'status': (info or {}).get('status') if isinstance(info, dict) else None})
    # de-dupe by feed
    out, seen = [], set()
    for h in hits:
        k = str(h.get('feed') or 'nse')
        if k not in seen:
            seen.add(k); out.append(h)
    return out


def latency_clock_start(created_dt, session_start):
    """Official-open fills wait until 09:15. Measure signal-to-fill from max(created_at, session open)."""
    if created_dt is None:
        return session_start
    return created_dt if created_dt >= session_start else session_start


def reference_feed_ok(info):
    """True when a sources.<feed> entry is a successful fetch (not 403 / unavailable)."""
    if not isinstance(info, dict):
        return str(info).lower() in ('ok', 'success', 'available')
    err = str(info.get('error') or '')
    if info.get('http_status') == 403 or '403' in err:
        return False
    st = str(info.get('status') or 'ok').lower()
    return st in ('ok', 'success', 'available', '') and '403' not in st


def reference_feed_latest_status(events):
    """Return {feed: {at, ok, payload}} for the latest reference_feeds / reference_feed_error event per feed."""
    latest = {}
    for ev in events:
        et = ev.get('event_type')
        try:
            data = json.loads(ev.get('data_json') or '{}') if not isinstance(ev.get('data_json'), dict) else ev['data_json']
        except Exception:
            data = {}
        if not isinstance(data, dict):
            data = {}
        at = ev.get('source_at')
        sources = data.get('sources') if isinstance(data.get('sources'), dict) else {}
        if sources:
            for feed, info in sources.items():
                prev = latest.get(feed)
                if prev is None or str(at) >= str(prev['at']):
                    latest[feed] = {'at': at, 'ok': reference_feed_ok(info), 'info': info if isinstance(info, dict) else {'status': info}}
        elif et in ('reference_feed_error', 'reference_feed') or '403' in str(ev.get('data_json') or ''):
            feed = data.get('feed') or data.get('name') or 'nse'
            prev = latest.get(feed)
            if prev is None or str(at) >= str(prev['at']):
                latest[feed] = {'at': at, 'ok': reference_feed_ok(data), 'info': data}
    return latest


def collapse_duplicate_findings(db, namespace, session_day, recorded_at=None):
    """If earlier reruns minted more than one finding_id for the same correlation, keep the earliest and resolve the rest."""
    latest = current_findings(db, namespace, session_day)
    groups = {}
    for f in latest:
        groups.setdefault((f.get('detector'), f.get('correlation_id')), []).append(f)
    closed = 0
    for items in groups.values():
        if len(items) < 2:
            continue
        items.sort(key=lambda x: (str(x.get('first_event_at') or ''), str(x.get('finding_id') or '')))
        keeper = items[0]
        for dup in items[1:]:
            if dup.get('status') in ('RESOLVED', 'WONT_FIX'):
                continue
            transition_finding(
                db, namespace, dup['finding_id'], 'RESOLVED',
                note='duplicate_correlation_id',
                recorded_at=recorded_at,
                extra_details={'deduplicated': True, 'kept_finding_id': keeper['finding_id']},
            )
            closed += 1
    return closed


def run_v3_production_detectors(db, namespace, session_day, now_at=None, trading_db=None, observation_only=True, check_policy_hygiene=False, box_metrics=None, dashboard_probe=None, recorded_at=None, render_scan_completed=False, render_eod_completed=False, read_cache=None):
    """Run the full Production Action Plan v3 detector suite (SEV1-SEV4 + expectation ledger + episodes).

    ``render_scan_completed`` / ``render_eod_completed`` (A3): when Render is
    the expected runner, the scan / EOD expectation accepts a successful
    Render paper_job_runs row for the session day instead of a box
    paper_events row.
    """
    assert_support_policy_lock()
    reader = trading_db if trading_db is not None else db
    session_day = ist_session_day(session_day)
    now_ist = parse_ist(now_at) if now_at is not None else parse_ist(f'{session_day}T16:35:00+05:30')
    stamp = recorded_at or now_ist.isoformat()
    collapse_duplicate_findings(db, namespace, session_day, recorded_at=stamp)

    # read_cache (DetectorReadCache, the Render agent): incremental reads of the same rows; None keeps the full reads.
    if read_cache is not None:
        raw_events = read_cache.day_events(reader, namespace, session_day)
    else:
        raw_events = reader.query('SELECT * FROM paper_events WHERE namespace=? AND session_day=? ORDER BY source_at,event_id', (namespace, session_day))
    events = sorted(
        (ev for ev in raw_events if parse_ist(ev['source_at']) <= now_ist),
        key=lambda ev: (parse_ist(ev['source_at']), str(ev.get('event_id'))),
    )
    if read_cache is not None:
        all_decisions = None
        chain_failures = read_cache.chain_failures(reader, namespace, session_day)
        decision_rows = read_cache.day_decisions(reader, namespace, session_day)
    else:
        all_decisions = None
        chain_failures = paged_decision_chain_failures(reader, namespace)[0]
        decision_rows = DetectorReadCache.day_decisions(reader, namespace, session_day)
    day_decisions = [
        d for d in decision_rows
        if ((d.get('source_at') and ist_session_day(d['source_at']) == session_day)
            or (d.get('recorded_at') and ist_session_day(d['recorded_at']) == session_day))
        and parse_ist(d.get('source_at') or d.get('recorded_at')) <= now_ist
    ]
    if read_cache is not None:
        fills = read_cache.day_fills(reader, namespace, session_day)
    else:
        fills = reader.query('SELECT * FROM paper_fills WHERE namespace=? ORDER BY filled_at,id', (namespace,))
    day_fills = [
        f for f in fills
        if f.get('filled_at') and ist_session_day(f['filled_at']) == session_day and parse_ist(f['filled_at']) <= now_ist
    ]
    # A1: host-pause windows (from host_freeze_detected events) explain
    # monitor-staleness gaps that overlap them; computed once, used in §2 and §4.
    host_pause_windows = taxonomy.pause_windows(events)
    if read_cache is not None:
        # Only the day's fills look their signal up (signal_to_fill_latency).
        signals = read_cache.signals_for(reader, namespace, [f.get('signal_id') for f in day_fills])
    else:
        signals = reader.query('SELECT * FROM paper_signals WHERE namespace=?', (namespace,))
    sig_by_id = {str(s['id']): s for s in signals}
    try:
        bands = reader.query('SELECT * FROM paper_price_bands WHERE trade_date=?', (session_day,))
    except Exception:
        bands = []

    results = []
    not_evaluable = {}

    def emit(detector, cid, first_at, severity, details):
        # A2: every finding carries its one-line action from the severity table.
        _rule = sev.rule_for(detector)
        if _rule is not None and 'action' not in (details or {}):
            details = {**(details or {}), 'action': _rule['action']}
        res = append_finding(
            db, namespace, detector, cid, str(first_at), session_day,
            severity=severity, status='OPEN', details=details,
            observation_only=observation_only, notified=False, recorded_at=stamp,
        )
        if not res['created']:
            # Aggregate findings keep the whole session's evidence (append-only evidence row, no-op if unchanged).
            update_finding_evidence(db, namespace, res['finding_id'], details, recorded_at=stamp, as_of=now_ist)
        results.append({**res, 'detector': detector, 'correlation_id': cid})
        return res

    if not is_trading_day(session_day):
        # Holidays and weekends are silent (plan section 4 / H8), including policy hygiene.
        return {
            'namespace': namespace,
            'session_day': session_day,
            'trading_day': False,
            'results': results,
            'not_evaluable': not_evaluable,
        }

    # Policy hygiene at 08:30 (once per day and key for null SEV3/SEV4 values)
    ph_h, ph_m = [int(x) for x in SUPPORT_POLICY['schedule']['pre_open_readiness'].split(':')]
    if check_policy_hygiene or (now_ist.hour == ph_h and now_ist.minute == ph_m):
        for item in missing_policy_values():
            key = item['key']
            emit('policy_value_missing', f'policy_missing:{session_day}:{key}', f"{session_day}T{SUPPORT_POLICY['schedule']['pre_open_readiness']}:00+05:30", 'SEV4', {
                'policy_key': key,
                'target_severity': item['target_severity'],
            })

    exp = SUPPORT_POLICY['expectations']
    thresh = SUPPORT_POLICY['thresholds']
    target_notional = float(CAP_POLICY['target_notional_inr'])
    max_sleeve_slots = int(CAP_POLICY['max_positions_per_sleeve'])
    poll_sec = float(CFG['poll_seconds'])
    latency_mult = float(SUPPORT_POLICY['latency']['signal_to_fill_poll_multiple'])

    # Task F: fresh cleared evidence gathered this pass, used at
    # the end to resolve stale prior-day v3 findings. Empty =
    # fail closed, nothing resolves.
    v3_cleared = {}

    # 1. Pre-market scan expectation (08:45 + 15m grace -> 09:00 IST) -> scan_missed (SEV2)
    scan_exp = exp['premarket_scan']
    scan_h, scan_m = [int(x) for x in scan_exp['expected_at'].split(':')]
    scan_deadline = datetime(
        int(session_day[:4]), int(session_day[5:7]), int(session_day[8:10]),
        scan_h, scan_m, tzinfo=IST,
    ) + timedelta(minutes=int(scan_exp['grace_minutes']))
    premarket_scans = [
        ev for ev in events
        if ev['event_type'] == 'scan_completed' and parse_ist(ev['source_at']) <= scan_deadline
    ]
    premarket_started = [
        ev for ev in events
        if ev['event_type'] == 'scan_started' and parse_ist(ev['source_at']) <= scan_deadline
    ]
    # A scan that starts by the grace deadline and finishes within completion_overrun_minutes
    # after it is not missed (today: started 08:50 IST, completed 09:01 IST). A 09:13 finish is still a miss.
    overrun = int(scan_exp.get('completion_overrun_minutes') or 0)
    finish_by = scan_deadline + timedelta(minutes=overrun)
    started_and_finished = []
    if premarket_started:
        start_at = parse_ist(premarket_started[0]['source_at'])
        started_and_finished = [
            ev for ev in events
            if ev['event_type'] == 'scan_completed'
            and parse_ist(ev['source_at']) >= start_at
            and parse_ist(ev['source_at']) <= finish_by
        ]
    premarket_failed = [
        ev for ev in events
        if ev['event_type'] == 'scan_failed' and parse_ist(ev['source_at']) <= scan_deadline
    ]
    scan_ok = bool(premarket_scans) or bool(started_and_finished) or render_scan_completed
    if now_ist >= scan_deadline and (not scan_ok or (premarket_failed and not scan_ok)):
        first_at = premarket_failed[0]['source_at'] if premarket_failed else f"{session_day}T{scan_exp['expected_at']}:00+05:30"
        ep = record_episode(
            db, namespace, session_day, 'premarket_scan_0845', 'scan_missed',
            first_at, blind_seconds=float(scan_exp['grace_minutes']) * 60,
            base_severity='SEV1', details={
                'expected_at': scan_exp['expected_at'],
                'deadline_at': scan_deadline.isoformat(),
                'failed_events': len(premarket_failed),
                'started_on_time': len(premarket_started),
                'completed_on_time': len(premarket_scans),
                'started_and_finished_before_open': len(started_and_finished),
            },
            observation_only=observation_only, recorded_at=stamp, event_id=f'scan_missed:{session_day}',
        )
        results.append({**ep, 'detector': 'scan_missed'})
    elif now_ist >= scan_deadline and scan_ok:
        v3_cleared['scan_missed'] = {
            'basis': 'scan_completed_on_time_fresh_day',
            'completed_on_time': len(premarket_scans),
            'started_and_finished_before_open': len(started_and_finished),
            'render_scan_completed': bool(render_scan_completed),
            'deadline_at': scan_deadline.isoformat(),
        }

    # 2. Worker down & Monitor coverage staleness (09:15 - 15:30 IST)
    w_exp = exp['worker_active']
    ws_h, ws_m = [int(x) for x in w_exp['start_at'].split(':')]
    we_h, we_m = [int(x) for x in w_exp['end_at'].split(':')]
    session_start = datetime(int(session_day[:4]), int(session_day[5:7]), int(session_day[8:10]), ws_h, ws_m, tzinfo=IST)
    session_end = datetime(int(session_day[:4]), int(session_day[5:7]), int(session_day[8:10]), we_h, we_m, tzinfo=IST)
    monitor_events = [
        (parse_ist(ev['source_at']), ev)
        for ev in events
        if ev['event_type'] in ('monitor_completed', 'monitor_idle', 'monitor_check')
    ]
    monitor_events.sort(key=lambda x: x[0])
    # First liveness may be monitor_started / worker_check (today: 09:15:40 IST) even if the
    # first monitor_completed lands a few seconds past the 120s grace (09:17:08).
    liveness_events = [
        (parse_ist(ev['source_at']), ev)
        for ev in events
        if ev['event_type'] in ('monitor_started', 'monitor_completed', 'monitor_idle', 'monitor_check', 'worker_check')
    ]
    liveness_events.sort(key=lambda x: x[0])

    if now_ist >= session_start + timedelta(seconds=int(w_exp['grace_seconds'])):
        if not liveness_events and not monitor_events:
            blind = max(0.0, (min(now_ist, session_end) - session_start).total_seconds())
            ep = record_episode(
                db, namespace, session_day, 'worker_active_0915', 'worker_down',
                session_start.isoformat(), blind_seconds=blind,
                base_severity='SEV2', details={'window_start': w_exp['start_at'], 'first_check': None, 'blind_seconds': blind},
                observation_only=observation_only, recorded_at=stamp, event_id=f'worker_down:{session_day}:0915',
            )
            if now_ist >= session_end:
                # Whole session blind: record the final blind time once after the close (not one row per pass).
                update_finding_evidence(db, namespace, ep['finding_id'], {'blind_seconds': blind, 'cumulative_blind_seconds': blind}, recorded_at=stamp, as_of=now_ist)
            results.append({**ep, 'detector': 'worker_down'})
        else:
            first_live_dt, first_live_ev = (liveness_events or monitor_events)[0]
            first_check_dt, first_ev = (monitor_events[0] if monitor_events else (first_live_dt, first_live_ev))
            last_check_dt, _ = (monitor_events[-1] if monitor_events else (first_live_dt, first_live_ev))
            initial_gap = (first_live_dt - session_start).total_seconds()
            in_session = [dt for dt, _ in monitor_events if session_start <= dt <= session_end]
            max_gap = max([(b - a).total_seconds() for a, b in zip(in_session, in_session[1:])] or [0.0])
            stale_s = float(CFG['worker_stale_seconds'])
            late_last = now_ist >= session_end and monitor_events and (session_end - last_check_dt).total_seconds() > stale_s
            if initial_gap > float(w_exp['grace_seconds']):
                recovery = {
                    'window_start': w_exp['start_at'],
                    'first_check': first_check_dt.strftime('%H:%M:%S'),
                    'blind_window': f"{w_exp['start_at']}-{first_check_dt.strftime('%H:%M')}",
                    'blind_seconds': initial_gap,
                    'cumulative_blind_seconds': initial_gap,
                    'time_to_recover_seconds': initial_gap,
                }
                ep = record_episode(
                    db, namespace, session_day, 'worker_active_0915', 'worker_down',
                    session_start.isoformat(), blind_seconds=initial_gap,
                    base_severity='SEV2', details=recovery,
                    observation_only=observation_only, recorded_at=stamp, event_id=f'worker_down:{session_day}:0915',
                )
                # Plan 3.4: the episode closes on the recovery event (first monitor check) and records time-to-recover.
                close_episode(
                    db, namespace, session_day, 'worker_active_0915', 'worker_down',
                    first_ev['source_at'], recovery_details=recovery, recorded_at=stamp,
                )
                results.append({**ep, 'detector': 'worker_down'})
            gap_samples = []
            for a, b in zip(in_session, in_session[1:]):
                gap_s = (b - a).total_seconds()
                if gap_s > stale_s:
                    gap_samples.append({
                        'from_ist': a.strftime('%H:%M:%S'),
                        'to_ist': b.strftime('%H:%M:%S'),
                        'gap_seconds': gap_s,
                        # A1: a gap overlapping a host-pause window is explained
                        # by the pause (severity unchanged; unexplained gaps stay).
                        'explained_by_host_pause': taxonomy.gap_explained_by_host_pause(a, b, host_pause_windows),
                    })
            if initial_gap > float(w_exp['grace_seconds']) or max_gap > stale_s or late_last:
                ms_details = {
                    'first_check': first_check_dt.strftime('%H:%M:%S'),
                    'initial_gap_seconds': initial_gap,
                    'max_check_gap_seconds': max_gap,
                    'threshold_seconds': stale_s,
                    'gap_count': len(gap_samples),
                    'gaps': gap_samples,
                }
                if now_ist >= session_end:
                    # last check vs close is only final after the close (avoids one evidence row per pass).
                    ms_details['last_check'] = last_check_dt.strftime('%H:%M:%S')
                    ms_details['last_check_gap_to_close_seconds'] = (session_end - last_check_dt).total_seconds()
                emit('monitor_staleness', f'monitor_staleness:{session_day}', first_ev['source_at'], 'SEV1', ms_details)
            elif now_ist >= session_end:
                # Full session observed clean: first check within
                # grace, no gap over threshold, last check fresh
                # at close. Partial-day cleanliness is not enough
                # (fail closed), so this needs now >= session_end.
                v3_cleared['monitor_staleness'] = {
                    'basis': 'monitor_coverage_clean_full_session',
                    'first_check': first_check_dt.strftime('%H:%M:%S'),
                    'last_check': last_check_dt.strftime('%H:%M:%S'),
                    'initial_gap_seconds': initial_gap,
                    'max_check_gap_seconds': max_gap,
                    'threshold_seconds': stale_s,
                }

    # Position marks that stop updating during the session (worker emits position_marks_stale).
    mark_events = [ev for ev in events if ev['event_type'] == 'position_marks_stale']
    if mark_events:
        first = mark_events[0]
        try:
            data = json.loads(first.get('data_json') or '{}')
        except Exception:
            data = {}
        emit('position_marks_stale', f'position_marks_stale:{session_day}', first['source_at'], 'SEV2', {
            'threshold_seconds': data.get('threshold') or int(CFG.get('position_mark_stale_seconds', 180)),
            'count': data.get('count'),
            'occurrences': len(mark_events),
            'first_at': first['source_at'],
            'last_at': mark_events[-1]['source_at'],
            'error_code': data.get('error_code') or 'position_mark_stale',
        })

    # 3. Scan lock blocked gaps -> lock_blocked_gap (SEV3, escalates to SEV2 via episode rules)
    lock_gap_min = float(thresh['lock_blocked_gap_seconds'])
    # The engine emits worker_waiting(reason=singleton_busy) every poll while a scan holds engine.lock.
    # A streak of those, bounded by the last check before and the first check after, is one check gap.
    check_types = ('monitor_completed', 'monitor_idle', 'worker_check')
    last_check_at = None
    streak = None
    # B15: fresh evidence for resolving stale lock_blocked_gap:
    # checks flowing today and no lock gap detected today.
    lock_gap_today = False
    checks_today = 0
    for ev in events:
        et = ev['event_type']
        if et == 'worker_waiting':
            try:
                reason = json.loads(ev.get('data_json') or '{}').get('reason')
            except Exception:
                reason = None
            if reason == 'singleton_busy' and streak is None:
                streak = {'first': ev, 'gap_start': last_check_at or parse_ist(ev['source_at']), 'waits': 0}
            if reason == 'singleton_busy':
                streak['waits'] += 1
        elif et in check_types:
            checks_today += 1
            at = parse_ist(ev['source_at'])
            if streak is not None:
                gap_s = (at - streak['gap_start']).total_seconds()
                if gap_s >= lock_gap_min:
                    ep = record_episode(
                        db, namespace, session_day, 'scan_lock_contention', 'lock_blocked_gap',
                        streak['first']['source_at'], blind_seconds=gap_s, base_severity='SEV3',
                        details={'gap_seconds': gap_s, 'event_id': streak['first']['event_id'], 'worker_waiting_events': streak['waits'], 'gap_end_at': ev['source_at']},
                        observation_only=observation_only, recorded_at=stamp, event_id=streak['first']['event_id'],
                    )
                    results.append({**ep, 'detector': 'lock_blocked_gap'})
                    lock_gap_today = True
                streak = None
            last_check_at = at
    for ev in events:
        if ev['event_type'] in ('lock_blocked_gap', 'worker_lock_blocked'):
            data = json.loads(ev.get('data_json') or '{}')
            gap_s = float(data.get('gap_seconds') or data.get('blocked_seconds') or 0.0)
            if gap_s >= lock_gap_min:
                ep = record_episode(
                    db, namespace, session_day, 'scan_lock_contention', 'lock_blocked_gap',
                    ev['source_at'], blind_seconds=gap_s, base_severity='SEV3',
                    details={'gap_seconds': gap_s, 'event_id': ev['event_id']},
                    observation_only=observation_only, recorded_at=stamp, event_id=ev['event_id'],
                )
                results.append({**ep, 'detector': 'lock_blocked_gap'})
                lock_gap_today = True
    if checks_today and not lock_gap_today:
        v3_cleared['lock_blocked_gap'] = {
            'basis': 'lock_contention_absent_checks_flowing',
            'checks_today': checks_today,
            'lock_gap_today': False,
        }

    # 4. Worker errors -> error_taxonomy_gap (SEV3)
    # A1: events that classify to a known class (support_taxonomy) are no
    # longer counted as unclassified. error_taxonomy_gap fires only for truly
    # unknown ones and lists counts per (event_type, outcome).
    classified = []
    unclassified_events = []
    for ev in events:
        raw = str(ev.get('data_json') or '')
        if ev['event_type'] == 'worker_error_unclassified' or ERROR_TAXONOMY_PATTERN.search(raw) or ev.get('outcome') == 'unclassified_condition':
            cls = taxonomy.classify_event(ev)
            if cls['class'] == 'unclassified':
                unclassified_events.append(ev)
            else:
                classified.append((ev, cls))
    for dec in day_decisions:
        raw = str(dec.get('payload_json') or '')
        if ERROR_TAXONOMY_PATTERN.search(raw) or dec.get('cause') == 'unclassified_condition':
            cls = taxonomy.classify_event({'event_type': 'paper_decision', 'outcome': dec.get('cause'), 'data_json': raw})
            if cls['class'] == 'unclassified':
                unclassified_events.append(dec)
            else:
                classified.append((dec, cls))
    pause_events = [(ev, cls) for ev, cls in classified if cls['class'] == 'box_host_pause']
    resume_events = [(ev, cls) for ev, cls in classified if cls['class'] == 'box_host_resume']
    if pause_events:
        pause_rows = [ev for ev, _ in pause_events]
        windows = taxonomy.pause_windows(pause_rows)
        emit('box_host_pause', f'box_host_pause:{session_day}', pause_events[0][0]['source_at'], 'WARN', {
            'pause_count': len(pause_events),
            'resume_count': len(resume_events),
            'total_paused_seconds': taxonomy.total_paused_seconds(pause_rows),
            'pauses': [
                {'event_id': ev.get('event_id'), 'started': w['started'], 'stopped': w['stopped'], 'frozen_seconds': w['frozen_seconds']}
                for ev, w in zip(pause_rows, windows)
            ],
        })
    if unclassified_events:
        first_src = unclassified_events[0].get('source_at') or f'{session_day}T09:15:00+05:30'
        last_src = unclassified_events[-1].get('source_at') or first_src
        counts_by_type = {}
        for x in unclassified_events:
            key = f"{x.get('event_type') or 'paper_decision'}|{x.get('outcome') or x.get('cause') or ''}"
            counts_by_type[key] = counts_by_type.get(key, 0) + 1
        emit('error_taxonomy_gap', f'error_taxonomy_gap:{session_day}', first_src, 'SEV3', {
            'unclassified_count': len(unclassified_events),
            'counts_by_type': counts_by_type,
            'events': [str(x.get('event_id') or x.get('correlation_id')) for x in unclassified_events],
            'last_at': last_src,
        })
        recovered_at = None
        for ev in events:
            try:
                if parse_ist(ev.get('source_at') or last_src) <= parse_ist(last_src):
                    continue
            except Exception:
                if str(ev.get('source_at') or '') <= str(last_src):
                    continue
            if ev['event_type'] in ('eod_completed', 'eod_reconciled', 'quote_batch_recovered'):
                recovered_at = ev['source_at']
                break
            if ev['event_type'] in ('reference_feeds', 'reference_feed'):
                latest = reference_feed_latest_status([ev])
                if latest and all(v['ok'] for v in latest.values()):
                    recovered_at = ev['source_at']
                    break
        if recovered_at:
            existing = [f for f in current_findings(db, namespace, session_day)
                        if f['detector'] == 'error_taxonomy_gap' and f['status'] == 'OPEN']
            for f in existing:
                transition_finding(
                    db, namespace, f['finding_id'], 'RESOLVED',
                    note='condition_recovered',
                    recorded_at=stamp,
                    extra_details={'recovered': True, 'recovered_at': recovered_at, 'last_unclassified_at': last_src},
                )


    # 4b. Fyers auth / budget block (A2, SEV1). Real reason strings from
    # engine.py: auth_circuit_open_30min, token_refresh_failed,
    # market_data_budget_exhausted_* (engine.py:151-200); the same words
    # appear as outcomes / reasons in paper_events (audit.py REASONS).
    _AUTH_BLOCK_REASONS = {
        'token_refresh_failed', 'fyers_budget_exhausted',
        'market_data_budget_exhausted', 'market_data_budget_exhausted_second',
        'market_data_budget_exhausted_minute', 'market_data_budget_exhausted_day',
        'market_data_budget_exhausted_reserve',
    }

    def _is_auth_block(reason):
        reason = str(reason or '')
        return reason in _AUTH_BLOCK_REASONS or reason.startswith('auth_circuit_open')

    auth_block_events = []
    for ev in events:
        try:
            _data = json.loads(ev.get('data_json') or '{}')
        except Exception:
            _data = {}
        if not isinstance(_data, dict):
            _data = {}
        _matched = None
        for _field in ('reason', 'error_code', 'error'):
            if _is_auth_block(_data.get(_field)):
                _matched = str(_data[_field])
                break
        if _matched is None and _is_auth_block(ev.get('outcome')):
            _matched = str(ev.get('outcome'))
        if _matched is not None:
            auth_block_events.append((ev, _matched))
    if auth_block_events:
        emit('fyers_auth_or_budget_block', f'fyers_auth_or_budget_block:{session_day}', auth_block_events[0][0]['source_at'], 'SEV1', {
            'count': len(auth_block_events),
            'reasons': sorted({reason for _, reason in auth_block_events}),
            'first_at': auth_block_events[0][0]['source_at'],
            'last_at': auth_block_events[-1][0]['source_at'],
            'event_ids': [ev.get('event_id') for ev, _ in auth_block_events],
        })

    # 5. Quotes -> quote_batch_failed + recovery (SEV3) & quote_field_regression (SEV1)
    quote_failed_open = False
    for ev in events:
        data = json.loads(ev.get('data_json') or '{}')
        if ev['event_type'] == 'quote_batch_response' and quote_failed_open and ev.get('outcome') == 'ok':
            close_episode(
                db, namespace, session_day, 'quote_batch', 'quote_batch_failed',
                ev['source_at'], recovery_details={'recovered_at': ev['source_at'], 'recovered_by': 'quote_batch_response'}, recorded_at=stamp,
            )
            quote_failed_open = False
        if ev['event_type'] == 'quote_batch_failed':
            quote_failed_open = True
            ep = record_episode(
                db, namespace, session_day, 'quote_batch', 'quote_batch_failed',
                ev['source_at'], blind_seconds=float(data.get('timeout_seconds') or thresh['quote_timeout_seconds']),
                base_severity='SEV3', details={'timeout_seconds': data.get('timeout_seconds', thresh['quote_timeout_seconds']), 'at': ev['source_at']},
                observation_only=observation_only, recorded_at=stamp, event_id=ev['event_id'],
            )
            results.append({**ep, 'detector': 'quote_batch_failed'})
        elif ev['event_type'] == 'quote_batch_recovered':
            quote_failed_open = False
            close_episode(
                db, namespace, session_day, 'quote_batch', 'quote_batch_failed',
                ev['source_at'], recovery_details={'recovered_at': ev['source_at']}, recorded_at=stamp,
            )
        elif ev['event_type'] == 'quote_field_check' or 'quote_timestamp_field' in data:
            if data.get('quote_timestamp_field') == 'tt' and not data.get('used_depth_ltt', False):
                emit('quote_field_regression', f"quote_field_regression:{ev['event_id']}", ev['source_at'], 'SEV1', {
                    'field_used': 'tt',
                    'expected_field': 'ltt',
                })

    # Close a still-open quote episode when the stall/rate-limit class recovered even if later
    # fail-fast errors (short RuntimeError) were logged after the fix was installed.
    timeout_ms = float(thresh['quote_timeout_seconds']) * 1000.0
    last_stall_at = None
    for ev in events:
        if ev['event_type'] != 'quote_batch_failed':
            continue
        data = json.loads(ev.get('data_json') or '{}')
        dur = float(data.get('duration_ms') or 0.0)
        err = str(data.get('error_code') or data.get('error') or ev.get('outcome') or '')
        if dur >= timeout_ms or '429' in err.lower() or 'timeout' in err.lower() or data.get('timeout_seconds'):
            last_stall_at = ev['source_at']
    if last_stall_at:
        recover_at, recover_by = None, None
        for ev in events:
            try:
                if parse_ist(ev['source_at']) <= parse_ist(last_stall_at):
                    continue
            except Exception:
                if ev['source_at'] <= last_stall_at:
                    continue
            et = ev['event_type']
            if et == 'quote_batch_recovered' or (et == 'quote_batch_response' and ev.get('outcome') == 'ok'):
                recover_at, recover_by = ev['source_at'], et
                break
            if et in ('eod_completed', 'eod_reconciled'):
                recover_at, recover_by = ev['source_at'], et
                break
            if et in ('reference_feeds', 'reference_feed'):
                latest = reference_feed_latest_status([ev])
                if latest and all(v['ok'] for v in latest.values()):
                    recover_at, recover_by = ev['source_at'], et
                    break
        if recover_at:
            close_episode(
                db, namespace, session_day, 'quote_batch', 'quote_batch_failed',
                recover_at, recovery_details={'recovered_at': recover_at, 'recovered_by': recover_by,
                                              'last_timeout_or_429_at': last_stall_at},
                recorded_at=stamp,
            )

    # 6. Fill sizing -> fill_sizing_anomaly (SEV1, new v3)
    one_share_anomalies = []
    for f in day_fills:
        if str(f.get('side', 'BUY')).upper() != 'BUY':
            continue
        price = float(f.get('price') or 0.0)
        qty = int(f.get('qty') or f.get('quantity') or 0)
        if price > 0:
            try:
                expected_qty = int(capital.integer_shares(price, int(CAP_POLICY['target_notional_inr'])))
            except ValueError:
                expected_qty = int(math.floor(target_notional / price))
            if qty != expected_qty:
                one_share_anomalies.append({
                    'fill_id': f.get('id'),
                    'symbol': f.get('symbol'),
                    'strategy': f.get('strategy'),
                    'price': price,
                    'filled_qty': qty,
                    'expected_qty': expected_qty,
                    'filled_at': f.get('filled_at'),
                })
    if one_share_anomalies:
        emit('fill_sizing_anomaly', f'fill_sizing_anomaly:{session_day}', one_share_anomalies[0]['filled_at'], 'SEV1', {
            'anomaly_count': len(one_share_anomalies),
            'target_notional_inr': target_notional,
            'samples': one_share_anomalies,
        })

    # 7. Order gates -> sleeve_over_limit_new_buy (SEV1), duplicate_fill (SEV1), asm_gsm_buy (SEV1 or not_evaluable)
    buys_by_strategy = {}
    seen_strat_symbol = set()
    dup_fills = []
    for f in day_fills:
        if str(f.get('side', 'BUY')).upper() == 'BUY':
            st = int(f['strategy'])
            buys_by_strategy.setdefault(st, []).append(f)
            key = (st, f['symbol'], f.get('signal_id'))
            if key in seen_strat_symbol:
                dup_fills.append(f)
            seen_strat_symbol.add(key)
    for st, st_fills in sorted(buys_by_strategy.items()):
        if len(st_fills) > max_sleeve_slots:
            emit('sleeve_over_limit_new_buy', f'sleeve_over_limit:{session_day}:S{st}', st_fills[max_sleeve_slots]['filled_at'], 'SEV1', {
                'strategy': st,
                'buy_count': len(st_fills),
                'max_positions_per_sleeve': max_sleeve_slots,
            })
    if dup_fills:
        emit('duplicate_fill', f'duplicate_fill:{session_day}', dup_fills[0]['filled_at'], 'SEV1', {
            'duplicate_count': len(dup_fills),
            'fills': [d.get('id') for d in dup_fills],
        })

    # 7b. Fill on a stale quote (A2, SEV1). The engine already enforces a
    # maximum quote age (config.json quote_max_age_seconds, engine.py:365);
    # reuse that number, never invent one. A missing value is not_evaluable.
    max_quote_age = CFG.get('quote_max_age_seconds')
    if max_quote_age is None:
        not_evaluable['fill_on_stale_quote'] = 'policy_value_missing'
    else:
        stale_fills = []
        for f in day_fills:
            quote_at = f.get('quote_at')
            filled_at = f.get('filled_at')
            if not quote_at or not filled_at:
                continue
            try:
                age = (parse_ist(filled_at) - parse_ist(quote_at)).total_seconds()
            except Exception:
                continue
            if age > float(max_quote_age):
                stale_fills.append({
                    'signal_id': f.get('signal_id'),
                    'symbol': f.get('symbol'),
                    'side': f.get('side'),
                    'quote_age_seconds': age,
                    'quote_at': quote_at,
                    'filled_at': filled_at,
                })
        if stale_fills:
            emit('fill_on_stale_quote', f'fill_on_stale_quote:{session_day}', stale_fills[0]['filled_at'], 'SEV1', {
                'count': len(stale_fills),
                'max_quote_age_seconds': float(max_quote_age),
                'samples': stale_fills,
            })

    if not bands:
        not_evaluable['asm_gsm_buy'] = 'reference_feed_not_loaded_for_session'
    else:
        restricted = {b['symbol'] for b in bands if b.get('asm_stage') or b.get('gsm_stage') or b.get('surveillance')}
        asm_buys = [f for f in day_fills if str(f.get('side', 'BUY')).upper() == 'BUY' and f.get('symbol') in restricted]
        if asm_buys:
            emit('asm_gsm_buy', f'asm_gsm_buy:{session_day}', asm_buys[0]['filled_at'], 'SEV1', {
                'symbols': [a['symbol'] for a in asm_buys],
            })

    # 8. Execution latency -> signal_to_fill_latency (SEV3, new v3)
    max_latency_sec = poll_sec * latency_mult
    high_latency_fills = []
    for f in day_fills:
        sid = str(f.get('signal_id') or '')
        sig = sig_by_id.get(sid)
        if sig and sig.get('created_at') and f.get('filled_at'):
            created_dt = parse_ist(sig['created_at'])
            filled_dt = parse_ist(f['filled_at'])
            if created_dt.date() == filled_dt.date():
                start_dt = latency_clock_start(created_dt, session_start)
                lat_sec = (filled_dt - start_dt).total_seconds()
                if lat_sec > max_latency_sec + 1:
                    high_latency_fills.append({
                        'signal_id': sid,
                        'symbol': f.get('symbol'),
                        'created_at': sig['created_at'],
                        'filled_at': f['filled_at'],
                        'latency_start': start_dt.isoformat(),
                        'latency_seconds': lat_sec,
                        'threshold_seconds': max_latency_sec,
                        'execution_path': f.get('execution_path'),
                    })
    for ev in events:
        if ev['event_type'] == 'signal_to_fill_latency':
            data = json.loads(ev.get('data_json') or '{}')
            created_raw = data.get('scan_at') or data.get('created_at')
            filled_raw = data.get('fill_at') or ev['source_at']
            created_dt = parse_ist(created_raw) if created_raw else None
            filled_dt = parse_ist(filled_raw) if filled_raw else None
            if created_dt and filled_dt:
                start_dt = latency_clock_start(created_dt, session_start)
                lat_sec = (filled_dt - start_dt).total_seconds()
            else:
                lat_sec = float(data.get('latency_seconds') or 0.0)
                start_dt = None
            if lat_sec > max_latency_sec + 1:
                high_latency_fills.append({
                    'signal_id': ev.get('signal_id'),
                    'created_at': created_raw,
                    'filled_at': filled_raw,
                    'latency_start': start_dt.isoformat() if start_dt else None,
                    'latency_seconds': lat_sec,
                    'threshold_seconds': max_latency_sec,
                })
    if high_latency_fills:
        emit('signal_to_fill_latency', f'signal_to_fill_latency:{session_day}', high_latency_fills[0]['filled_at'], 'SEV3', {
            'count': len(high_latency_fills),
            'max_latency_seconds': max(x['latency_seconds'] for x in high_latency_fills),
            'threshold_seconds': max_latency_sec,
            'samples': high_latency_fills,
        })

    # 9. Exits -> exit_path_unexercised (SEV4) after session close.
    # A same-session paper_exit_test_* selftest that used the live monitor/fill path
    # is sufficient proof the exit path was exercised; it must not be required in paper_v1.
    if now_ist >= session_end:
        sell_fills = [f for f in day_fills if str(f.get('side', '')).upper() == 'SELL']
        stop_events = [ev for ev in events if ev['event_type'] in ('stop_hit', 'target_hit', 'trail_stop_filled')]
        selftest_rows = list(events)
        try:
            if read_cache is not None:
                # Index range on the namespace prefix instead of a LIKE scan of every paper_events row
                # (LIKE is case-insensitive, so SQLite cannot use the primary key for it).
                selftest_rows.extend(reader.query(
                    "SELECT * FROM paper_events WHERE namespace>=? AND namespace<? AND namespace LIKE ? AND session_day=? ORDER BY source_at,event_id",
                    (EXIT_SELFTEST_NS_PREFIX, EXIT_SELFTEST_NS_PREFIX + '\uffff', EXIT_SELFTEST_NS_PREFIX + '%', session_day),
                ) or [])
            else:
                selftest_rows.extend(reader.query(
                    "SELECT * FROM paper_events WHERE namespace LIKE ? AND session_day=? ORDER BY source_at,event_id",
                    (EXIT_SELFTEST_NS_PREFIX + '%', session_day),
                ) or [])
        except Exception:
            pass
        try:
            raw_fills = reader.query(
                "SELECT * FROM paper_fills WHERE namespace LIKE ? ORDER BY filled_at",
                (EXIT_SELFTEST_NS_PREFIX + '%',),
            ) or []
            for f in raw_fills:
                if f.get('filled_at') and ist_session_day(f['filled_at']) == session_day and parse_ist(f['filled_at']) <= now_ist:
                    selftest_rows.append({**f, 'event_type': 'paper_fill', 'source_at': f['filled_at']})
        except Exception:
            pass
        selftest = combine_selftest_evidence(
            exit_selftest_evidence(selftest_rows, session_day, now_ist),
            load_durable_evidence(session_day),
        )
        if not sell_fills and not stop_events and not selftest['exercised']:
            emit('exit_path_unexercised', f'exit_path_unexercised:{session_day}', session_end.isoformat(), 'SEV4', {
                'sell_fills': 0,
                'stop_or_target_hits': 0,
                'exit_selftest': selftest,
            })
        elif selftest['exercised'] or sell_fills or stop_events:
            existing = [
                f for f in current_findings(db, namespace, session_day)
                if f['detector'] == 'exit_path_unexercised' and f['status'] == 'OPEN'
            ]
            for f in existing:
                transition_finding(
                    db, namespace, f['finding_id'], 'RESOLVED',
                    note='exit_selftest_evidence',
                    recorded_at=stamp,
                    extra_details={
                        'sell_fills': len(sell_fills),
                        'stop_or_target_hits': len(stop_events),
                        'exit_selftest': selftest,
                    },
                )

    # 10. EOD expectation (16:15 + 20m grace = 16:35 IST) -> eod_missed (SEV1)
    eod_exp = exp['eod_reconciliation']
    eh, em = [int(x) for x in eod_exp['expected_at'].split(':')]
    eod_deadline = datetime(
        int(session_day[:4]), int(session_day[5:7]), int(session_day[8:10]),
        eh, em, tzinfo=IST,
    ) + timedelta(minutes=int(eod_exp['grace_minutes']))
    eod_events = [ev for ev in events if ev['event_type'] in ('eod_completed', 'eod_reconciled')]
    if now_ist >= eod_deadline and not eod_events and not render_eod_completed:
        ep = record_episode(
            db, namespace, session_day, 'eod_1615', 'eod_missed',
            eod_deadline.isoformat(), blind_seconds=float(eod_exp['grace_minutes']) * 60,
            base_severity='SEV1', details={'expected_at': eod_exp['expected_at'], 'deadline_at': eod_deadline.isoformat()},
            observation_only=observation_only, recorded_at=stamp,
        )
        results.append({**ep, 'detector': 'eod_missed'})

    # 11. Decision log reconstruction -> reconstruction_failure (SEV1)
    for fail in (chain_failures if chain_failures is not None else verify_decision_reconstruction(all_decisions)):
        cid = str(fail.get('correlation_id') or f"seq:{fail['seq']}")
        first_at = str(fail.get('source_at') or f'{session_day}T15:30:00+05:30')
        emit('reconstruction_failure', cid, first_at, 'SEV1', fail)

    # 12. Reference feeds HTTP 403 -> feed_http_403 (SEV3), one finding per feed per session.
    # A later successful fetch (for example after the 15:40 NSE session fix) marks the finding recovered.
    feed_hits = {}
    for ev in events:
        if ev['event_type'] in ('reference_feed_error', 'reference_feeds', 'reference_feed') or '403' in str(ev.get('data_json') or ''):
            for hit in reference_feed_403_hits(ev):
                feed = hit.get('feed') or 'nse'
                rec = feed_hits.setdefault(feed, {'first_at': ev['source_at'], 'last_at': ev['source_at'], 'count': 0, 'hit': hit})
                rec['count'] += 1
                rec['last_at'] = ev['source_at']
                rec['hit'] = hit
    latest_feeds = reference_feed_latest_status(events)
    for feed, rec in sorted(feed_hits.items()):
        cid = f'feed_http_403:{session_day}:{feed}'
        details = {
            **rec['hit'],
            'feed': feed,
            'occurrence_count': rec['count'],
            'first_at': rec['first_at'],
            'last_at': rec['last_at'],
        }
        emit('feed_http_403', cid, rec['first_at'], 'SEV3', details)
        later = latest_feeds.get(feed)
        if later and later['ok'] and parse_ist(later['at']) >= parse_ist(rec['last_at']):
            existing = [f for f in current_findings(db, namespace, session_day)
                        if f['detector'] == 'feed_http_403' and f['correlation_id'] == cid]
            if existing and existing[0]['status'] == 'OPEN':
                info = later.get('info') or {}
                transition_finding(
                    db, namespace, existing[0]['finding_id'], 'RESOLVED',
                    note='feed_recovered',
                    recorded_at=stamp,
                    extra_details={
                        'recovered': True,
                        'recovered_at': later['at'],
                        'recovered_status': info.get('status'),
                        'rows_written': info.get('rows_written'),
                        'kinds': info.get('kinds'),
                    },
                )


    # 13. Install pipeline events -> install_aborted_process_active, install_rolled_back (SEV2)
    for ev in events:
        if ev['event_type'] in ('install_aborted_process_active', 'install_rolled_back'):
            emit(ev['event_type'], f"{ev['event_type']}:{ev['event_id']}", ev['source_at'], 'SEV2', json.loads(ev.get('data_json') or '{}'))

    # 14. Box health & Dashboard probe if supplied
    if box_metrics:
        if box_metrics.get('disk_free_pct') is not None and float(box_metrics['disk_free_pct']) < float(thresh['box_disk_free_min_pct']):
            emit('box_health', f'box_health:disk:{session_day}', stamp, 'SEV2', {'kind': 'disk', 'disk_free_pct': box_metrics['disk_free_pct']})
        if box_metrics.get('clock_drift_seconds') is not None and abs(float(box_metrics['clock_drift_seconds'])) > float(thresh['box_clock_drift_max_seconds']):
            emit('box_health', f'box_health:clock:{session_day}', stamp, 'SEV2', {'kind': 'clock', 'clock_drift_seconds': box_metrics['clock_drift_seconds']})
        if box_metrics.get('stale_lock'):
            emit('box_health', f'box_health:stale_lock:{session_day}', stamp, 'SEV2', {'kind': 'stale_lock', 'lock': box_metrics['stale_lock']})
        if box_metrics.get('venv_broken'):
            emit('box_health', f'box_health:venv:{session_day}', stamp, 'SEV2', {'kind': 'venv'})
    if dashboard_probe and not dashboard_probe.get('ok', True):
        emit('dashboard_health', f'dashboard_health:{session_day}', stamp, 'SEV3', dashboard_probe)

    collapse_duplicate_findings(db, namespace, session_day, recorded_at=stamp)

    # Task F: resolve stale prior-day scan_missed /
    # monitor_staleness only on this pass's fresh cleared
    # evidence. ACKNOWLEDGED/human decisions untouched.
    resolved_stale, stale_errors = _resolve_stale_v3_findings(
        db, namespace, session_day, v3_cleared, stamp)
    if stale_errors:
        not_evaluable['stale_v3_resolve'] = stale_errors

    return {
        'namespace': namespace,
        'session_day': session_day,
        'trading_day': True,
        'results': results,
        'not_evaluable': not_evaluable,
        'resolved_stale_v3': resolved_stale,
    }


# ---------------------------------------------------------------------------
# Ops pass (Good Support Agent, Phase 1).
#
# A light 15-minute pass that runs on weekdays 07:45-18:00 IST (NOT
# the calendar: it must keep watching even on a holiday, when the
# heavy v3 suite does not run). It evaluates snapshot-only detectors
# against the in-process /health snapshot the Render supervisor
# already holds: zero Turso reads in the normal case. Detection reads
# are capped at 300 rows / 5 statements by read_budget.OpsPassBudget;
# finding recording is the standard append_finding path and is not
# charged against the detection cap. The pass records one
# support_detector_runs row per run (run_id 'ops:...') and never
# writes any trading table: every write goes through
# _write_support_only. It never auto-fixes, auto-trades,
# auto-deploys, auto-restarts, or changes any setting.
# ---------------------------------------------------------------------------

OPS_PASS_INTERVAL_S = 900
OPS_WINDOW_START = (7, 45)
OPS_WINDOW_END = (18, 0)
OPS_FYERS_BUDGET_WARN = 2500
OPS_FYERS_BUDGET_LIMIT = 4000
OPS_RENDER_MEMORY_LIMIT_MB = 450
OPS_HEARTBEAT_STALE_S = 600
OPS_JOB_SLOT_GRACE_MIN = 30
# Cleared-finding resolution lookback: an OPEN ops finding left
# behind on an earlier session day resolves on a later clean pass.
# Within this many previous session days any severity may resolve;
# older (stale) findings resolve only for SEV1/SEV2 and only on
# fresh cleared evidence from this pass (their detector ran
# successfully today and did not re-detect that correlation).
# Age alone never resolves anything.
OPS_RESOLVE_LOOKBACK_SESSION_DAYS = 7
STALE_RESOLVE_SEVERITIES = ('SEV1', 'SEV2', 'CRITICAL', 'ERROR')
# Task F: v3 inline day-scoped detectors have no ops/post-sync
# resolver, so a historical scan_missed / monitor_staleness stayed
# OPEN forever. They resolve only on fresh evidence from a later
# trading day (scan completed on time / full-session monitor
# coverage clean); age alone never resolves. Bounded per pass.
V3_STALE_RESOLVE_DETECTORS = ('scan_missed', 'monitor_staleness',
                              'lock_blocked_gap')
V3_STALE_RESOLVE_LIMIT = 100
# I13 year-end warning: warn from 16 days before an end date, so a
# calendar / charge policy still ending 31 Dec 2026 warns from
# 15 Dec 2026 IST. The dates themselves are frozen and never edited
# here; updating them (real 2027 NSE list, re-checked charge rates)
# is a later human task, and the warning goes silent once they move.
OPS_CALENDAR_EXPIRY_DAYS = 16

# Vercel dashboard probe (Good Support Agent, Phase 2). The
# production dashboard URL comes from the DASHBOARD_URL env var
# only; when it is unset the detector is off. overview + positions
# are probed every ops pass in market hours; toppicks +
# toppicks-performance at most twice a day (one probe per window),
# because the uncached toppicks-performance read can cost ~7,780
# rows. A cached 200 can hide a 503 for up to 5 minutes, so the
# probe never sends refresh=1 and checks readAt is recent.
VERCEL_PROBE_VIEWS_MARKET = ('overview', 'positions')
VERCEL_PROBE_VIEWS_TOPPICKS = ('toppicks', 'toppicks-performance')
VERCEL_PROBE_READAT_MAX_AGE_S = 600
VERCEL_PROBE_TIMEOUT_S = 5
# Daily toppicks windows (IST): ~08:50 and after 15:35.
VERCEL_TOPPICKS_WINDOWS = (((8, 45), (9, 0)), ((15, 35), (15, 50)))

# Once-a-day post-sync pass (Good Support Agent, Phase 2). Runs
# once per trading day after 18:10 IST — cleanly after
# sync_history (17:30) and adaptive_eod (17:45, up to 20 min)
# finish — under its own read budget (read_budget.PostSyncBudget:
# 3,000 rows, 10 statements), NOT the 300-row ops-pass cap, which
# the daily-bars check alone would break (~692 rows per date).
POST_SYNC_WINDOW_START = (18, 10)
POST_SYNC_ARCHIVE_DATES = 5
POST_SYNC_BARS_DATES = 2
# Daily bars are checked for today and the previous session; a date
# is complete when it holds the full 692-symbol universe.
DAILY_BARS_EXPECTED = 692

# Substrings that mark a Turso read as BLOCKED (quota), not merely
# failed. A bare TURSO_OPERATION_FAILED is a generic transient
# bucket and does not match on its own.
TURSO_BLOCK_SIGNALS = (
    'blocked', 'quota', 'rate limit', 'ratelimit', 'too many requests',
    '429', 'read limit', 'limit exceeded',
)


def in_ops_pass_window(now):
    """True on a weekday between 07:45 and 18:00 IST (not the calendar)."""
    if now is None:
        return False
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) else now.replace(tzinfo=IST)
    if local.weekday() >= 5:
        return False
    start = dt_time(*OPS_WINDOW_START)
    end = dt_time(*OPS_WINDOW_END)
    return start <= local.time() < end


def _ops_finding(detector, correlation_id, severity, details):
    return {'detector': detector, 'correlation_id': correlation_id,
            'severity': severity, 'details': details}


def detect_turso_read_blocked(error_text, session_day):
    """SEV1 finding when a Turso read was BLOCKED (quota).

    Matches the exception text of any failing query against
    TURSO_BLOCK_SIGNALS. Returns a finding dict or None. The error
    text is redacted and truncated before it is stored.
    """
    text = str(error_text or '')
    lowered = text.lower()
    if not any(signal in lowered for signal in TURSO_BLOCK_SIGNALS):
        return None
    details = _redact_details({
        'reason': 'turso_read_blocked',
        'error': text[:500],
    })
    return _ops_finding('turso_read_blocked',
                        f'turso_read_blocked:{session_day}', 'SEV1', details)


def _worker_window_opened_at(config, now):
    """When today's worker window opened (IST datetime), or None.

    The worker runs only from 2 minutes before the session open to
    the session close (render_app._worker_window_open); outside
    that window a stale heartbeat is expected, not a fault. The
    session window itself comes from
    support_monitor.session_window_for, the light mirror of
    render_app.session_window (a cross-check test pins the two to
    agree); importing render_app here would be circular
    (render_app -> support_agent_render -> support_agent) and
    would pull the whole supervisor stack into the support agent.
    None on a non-trading day or outside the verified calendar.
    """
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) \
        else now.replace(tzinfo=IST)
    window = support_monitor.session_window_for(
        config or CFG, local.date())
    if not window:
        return None
    opened = datetime.combine(local.date(), window[0], tzinfo=IST) \
        - timedelta(minutes=2)
    closes = datetime.combine(local.date(), window[1], tzinfo=IST)
    if not opened <= local < closes:
        return None
    return opened


def _detect_render_health(snapshot, day, now, config=None):
    """SEV1 when Render memory is over the 450 MB cap; SEV2 when the
    worker heartbeat is stale by more than 10 minutes.

    The cap covers the whole service: supervisor RSS (memory_mb;
    rss_mb is the same value in the snapshot) plus job children
    (children_rss_mb), which are separate processes. Comparing the
    supervisor alone misses a fat job child (should-fix, Grok review
    2.1 item 6).

    The heartbeat check only applies while the worker window is
    open and at least OPS_HEARTBEAT_STALE_S has passed since it
    opened, so the 07:45 ops pass, the minutes after the close and
    holidays no longer flag a worker that is meant to be stopped,
    and a normal start is not flagged either."""
    findings = []
    memory = snapshot.get('memory_mb')
    if memory is None:
        memory = snapshot.get('rss_mb')
    children = snapshot.get('children_rss_mb')
    try:
        memory = float(memory) if memory is not None else None
    except (TypeError, ValueError):
        memory = None
    try:
        children = float(children) if children is not None else 0.0
    except (TypeError, ValueError):
        children = 0.0
    rss = (memory + children) if memory is not None else None
    if rss is not None and rss > OPS_RENDER_MEMORY_LIMIT_MB:
        findings.append(_ops_finding(
            'render_health', f'render_health:memory:{day}', 'SEV1',
            {'reason': 'memory_over_cap', 'rss_mb': rss,
             'memory_mb': memory, 'children_rss_mb': children,
             'memory_limit_mb': OPS_RENDER_MEMORY_LIMIT_MB}))
    worker = snapshot.get('worker') or {}
    heartbeat_age = worker.get('last_heartbeat_age_s')
    if heartbeat_age is not None:
        try:
            heartbeat_age = float(heartbeat_age)
        except (TypeError, ValueError):
            heartbeat_age = None
    if heartbeat_age is not None and heartbeat_age > OPS_HEARTBEAT_STALE_S:
        opened = _worker_window_opened_at(config, now)
        local = now.astimezone(IST) if getattr(now, 'tzinfo', None) \
            else now.replace(tzinfo=IST)
        if opened is not None and local >= opened + timedelta(
                seconds=OPS_HEARTBEAT_STALE_S):
            findings.append(_ops_finding(
                'render_health', f'render_health:heartbeat:{day}',
                'SEV2',
                {'reason': 'worker_heartbeat_stale',
                 'last_heartbeat_age_s': heartbeat_age,
                 'heartbeat_stale_seconds': OPS_HEARTBEAT_STALE_S}))
    return findings


def _detect_job_slots(snapshot, day, now, config=None):
    """SEV2 for each fixed-time job whose slot today passed (30 min
    grace) without an ok or running run.

    Uses the snapshot's schedule.jobs (last_status, last_run_at,
    next_run_at). A job whose next run is still today has not missed
    its slot; a job with no next_run_at has no fixed slot
    (record_outages) and is skipped. The scan job is excluded: the
    v3 scan_missed detector already covers it. On a non-trading day
    (NSE holiday) no job is expected to run, so nothing is flagged
    (fix round 1, gap 3). `config` carries the calendar (holidays,
    special_sessions); when it is None, is_trading_day falls back to
    the repo config.json.
    """
    findings = []
    jobs = (snapshot.get('schedule') or {}).get('jobs') or {}
    today = now.astimezone(IST).date() if getattr(now, 'tzinfo', None) else now.date()
    # Fix round 1, gap 3: on a non-trading day (NSE holiday) no job
    # is expected to run, so a slot that "passed" is not a miss.
    # Without this, every fixed job flags a false SEV2 on a holiday.
    if not is_trading_day(today, cfg=config):
        return []
    for name, job in jobs.items():
        if name == 'scan':
            continue
        if not isinstance(job, dict):
            continue
        # A disabled job is not expected to run (Senior should-fix):
        # its slot passing is not a miss.
        if job.get('enabled', True) is False or job.get('enabled') == 0:
            continue
        next_run_at = job.get('next_run_at')
        if not next_run_at:
            continue
        try:
            nxt = parse_ist(str(next_run_at))
        except Exception:
            continue
        if nxt.date() <= today:
            continue
        slot_time = datetime.combine(today, nxt.time(), tzinfo=IST)
        if now.astimezone(IST) < slot_time + timedelta(minutes=OPS_JOB_SLOT_GRACE_MIN):
            continue
        last_status = job.get('last_status')
        if last_status in ('ok', 'running'):
            continue
        findings.append(_ops_finding(
            'job_slots', f'job_slots:{day}:{name}', 'SEV2',
            {'reason': 'job_slot_missed', 'job': name,
             'slot_at': slot_time.isoformat(),
             'last_status': last_status,
             'last_run_at': job.get('last_run_at'),
             'next_run_at': next_run_at}))
    return findings


def _detect_fyers_budget(snapshot, day, now):
    """SEV2 at 2,500 Fyers calls/day, SEV1 at the 4,000/day limit."""
    fb = snapshot.get('fyers_budget') or {}
    used = fb.get('day_used')
    if used is None:
        return []
    try:
        used = float(used)
    except (TypeError, ValueError):
        return []
    limit = fb.get('per_day_limit') or OPS_FYERS_BUDGET_LIMIT
    try:
        limit = float(limit)
    except (TypeError, ValueError):
        limit = float(OPS_FYERS_BUDGET_LIMIT)
    if used >= limit:
        severity, reason = 'SEV1', 'fyers_budget_over_limit'
    elif used >= OPS_FYERS_BUDGET_WARN:
        severity, reason = 'SEV2', 'fyers_budget_high'
    else:
        return []
    return [_ops_finding('fyers_budget_alert', f'fyers_budget_alert:{day}',
                         severity, {'reason': reason, 'day_used': used,
                                    'per_day_limit': limit})]


def _detect_adaptive_blocked(snapshot, day, now):
    """SEV1 when the adaptive EOD simulation is BLOCKED.

    Primary signal: the adaptive_eod schedule entry's last_status is
    'blocked' (its last_error_code names the BLOCKED_* cause).
    Fallback, only when the schedule entry carries no status at all:
    any 'blocked' run in today's job counts.
    """
    jobs = (snapshot.get('schedule') or {}).get('jobs') or {}
    adaptive = jobs.get('adaptive_eod') or {}
    if isinstance(adaptive, dict) and adaptive.get('last_status'):
        if adaptive.get('last_status') != 'blocked':
            return []
        return [_ops_finding(
            'adaptive_blocked', f'adaptive_blocked:{day}', 'SEV1',
            {'reason': 'adaptive_blocked',
             'simulation_status': adaptive.get('last_error_code'),
             'last_run_at': adaptive.get('last_run_at')})]
    blocked = (snapshot.get('jobs_today') or {}).get('blocked') or 0
    try:
        blocked = int(blocked)
    except (TypeError, ValueError):
        blocked = 0
    if blocked <= 0:
        return []
    return [_ops_finding('adaptive_blocked', f'adaptive_blocked:{day}',
                         'SEV1', {'reason': 'adaptive_blocked',
                                  'blocked_jobs_today': blocked})]


def _charge_policy_valid_through(config):
    """Charge policy end date: config override, else the frozen file.

    Read-only. charge_policy.json is a frozen file; this only reads
    its valid_through so the year-end warning can name it. A missing
    or unreadable file yields None (no charge-policy finding) rather
    than breaking the ops pass.
    """
    override = (config or {}).get('charge_policy_valid_through')
    if override:
        return override
    try:
        policy = json.loads(
            (ROOT / 'charge_policy.json').read_text(encoding='utf8'))
    except Exception:
        return None
    if not isinstance(policy, dict):
        # Valid JSON but not an object (list, string, number):
        # same as unreadable, never an AttributeError in the pass.
        return None
    return policy.get('valid_through')


def _detect_calendar_expiry(config, day, now):
    """SEV2 from 15 Dec when calendar/charge policy still end 31 Dec.

    I13 year-end warning. The NSE calendar (config
    calendar_valid_through) and the charge policy (charge_policy.json
    valid_through) are checked independently; each expiring item is
    its own finding naming which one it is, so it resolves on its
    own once that date is updated past year-end. SEV2 within
    OPS_CALENDAR_EXPIRY_DAYS (16) of the end date — 15 Dec 2026 for
    a 31 Dec 2026 end — and SEV1 once it has passed. Silent before
    the window and once a date moves beyond it. Findings flow
    through the existing support path: recorded finding (insights
    dashboard) plus SEV1/SEV2 alert delivery. Reads config/file
    values only; the frozen calendar and charge dates are never
    edited by this detector.
    """
    today = now.astimezone(IST).date() if getattr(now, 'tzinfo', None) else now.date()
    checks = (
        # (expiring, correlation suffix, valid_through, detail key)
        ('calendar', '', (config or {}).get('calendar_valid_through'),
         'calendar_valid_through'),
        ('charge_policy', ':charge_policy',
         _charge_policy_valid_through(config),
         'charge_policy_valid_through'),
    )
    findings = []
    for expiring, suffix, valid_through, detail_key in checks:
        if not valid_through:
            continue
        try:
            end = date.fromisoformat(str(valid_through))
        except ValueError:
            continue
        days_left = (end - today).days
        if days_left < 0:
            severity, reason = 'SEV1', f'{expiring}_expired'
        elif days_left <= OPS_CALENDAR_EXPIRY_DAYS:
            severity, reason = 'SEV2', f'{expiring}_expiring'
        else:
            continue
        findings.append(_ops_finding(
            'calendar_expiry', f'calendar_expiry:{day}{suffix}',
            severity, {'reason': reason, 'expiring': expiring,
                       detail_key: valid_through,
                       'days_left': days_left}))
    return findings


def _ops_detector_render_health(snapshot, config, day, now, budget):
    return _detect_render_health(snapshot, day, now, config=config)


def _ops_detector_job_slots(snapshot, config, day, now, budget):
    return _detect_job_slots(snapshot, day, now, config=config)


def _ops_detector_fyers_budget(snapshot, config, day, now, budget):
    return _detect_fyers_budget(snapshot, day, now)


def _ops_detector_adaptive_blocked(snapshot, config, day, now, budget):
    return _detect_adaptive_blocked(snapshot, day, now)


def _ops_detector_calendar_expiry(snapshot, config, day, now, budget):
    return _detect_calendar_expiry(config, day, now)


# ---------------------------------------------------------------------------
# Vercel dashboard probe (Good Support Agent, Phase 2).
#
# Probes the live Vercel dashboard API from the Render supervisor:
# overview + positions every ops pass in market hours, toppicks +
# toppicks-performance at most twice a day (one probe per window).
# Never sends refresh=1: a cached 200 can hide a 503 for up to 5
# minutes, so the probe checks the JSON namespace (paper_v2) and
# that readAt is recent, and reports the error.code on a 503.
# Each probe charges one statement against the ops-pass budget (the
# Render side cannot measure the Vercel side's rows; the dashboard's
# own 60 s CDN cache bounds the cost, and toppicks-performance is
# capped at two probes a day because one uncached call can read
# ~7,780 rows). The production URL comes from DASHBOARD_URL only;
# when it is unset the detector is off.
# ---------------------------------------------------------------------------

def vercel_probe_url(env=None):
    """Production dashboard URL, or None when it is not configured."""
    env = os.environ if env is None else env
    url = str(env.get('DASHBOARD_URL') or '').strip().rstrip('/')
    return url or None


def _probe_dashboard_view(url, view, timeout_s=VERCEL_PROBE_TIMEOUT_S):
    """GET {url}/api/dashboard?view={view} (never refresh=1).

    Returns (status, payload_dict_or_None, error_or_None). The
    payload is parsed JSON when the body is JSON, else None. Never
    raises.
    """
    target = '%s/api/dashboard?view=%s' % (
        url, urllib.parse.quote(str(view), safe=''))
    try:
        req = urllib.request.Request(target, method='GET',
                                     headers={'Accept': 'application/json'})
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            status = int(getattr(resp, 'status', 200) or 200)
            body = resp.read()
    except urllib.error.HTTPError as ex:
        try:
            body = ex.read()
        except Exception:
            body = b''
        return int(ex.code), _probe_json(body), None
    except Exception as ex:  # noqa: BLE001 - a failed probe is a finding
        return None, None, '%s: %s' % (type(ex).__name__, ex)
    return status, _probe_json(body), None


def _probe_json(body):
    try:
        data = json.loads(body.decode('utf-8') if isinstance(body, bytes)
                          else str(body))
    except Exception:
        return None
    return data if isinstance(data, dict) else None


def _in_market_hours(config, now):
    """True on a weekday inside the regular session (09:15-15:30 IST)."""
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) else now
    if local.weekday() >= 5:
        return False
    session = (config or {}).get('regular_session') or ['09:15', '15:30']
    try:
        start = dt_time(*[int(p) for p in str(session[0]).split(':')])
        end = dt_time(*[int(p) for p in str(session[1]).split(':')])
    except Exception:
        start, end = dt_time(9, 15), dt_time(15, 30)
    return start <= local.time() < end


def _toppicks_window_now(now):
    """Which daily toppicks window `now` is in (0, 1), or None."""
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) else now
    if local.weekday() >= 5:
        return None
    for index, ((sh, sm), (eh, em)) in enumerate(VERCEL_TOPPICKS_WINDOWS):
        if dt_time(sh, sm) <= local.time() < dt_time(eh, em):
            return index
    return None


# Toppicks windows already probed, per session day: {(day, window)}.
# In-process only (like the Agent's blocked-report set); a restart
# may re-probe the same window once, which stays within the
# twice-a-day cap.
_TOPPICKS_PROBED = set()

# Views actually probed in the current ops pass. An open
# vercel_dashboard_health alert may auto-resolve only when its own
# view was probed this pass and came back healthy; a pass that did
# not probe the view (after the close, window already probed,
# DASHBOARD_URL unset) must leave the alert unchanged.
_VERCEL_PROBED_THIS_PASS = set()


def _reset_vercel_probe_state():
    """Clear the toppicks probe state (tests only)."""
    _TOPPICKS_PROBED.clear()
    _VERCEL_PROBED_THIS_PASS.clear()


def _evaluate_probe(view, status, payload, error, day, now):
    """One finding dict for a probe outcome, or None when it is fine."""
    cid = f'vercel_dashboard_health:{day}:{view}'
    if error is not None:
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV1',
            {'reason': 'dashboard_unreachable', 'view': view,
             'error': _redact_details(str(error))[:200]})
    if status == 503:
        code = None
        if isinstance(payload, dict):
            err = payload.get('error')
            if isinstance(err, dict):
                code = err.get('code')
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV1',
            {'reason': 'dashboard_503', 'view': view,
             'error_code': code})
    if status != 200:
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV2',
            {'reason': 'dashboard_http_error', 'view': view,
             'status': status})
    if not isinstance(payload, dict):
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV2',
            {'reason': 'dashboard_bad_response', 'view': view})
    namespace = payload.get('namespace')
    if namespace is not None and namespace != 'paper_v2':
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV1',
            {'reason': 'dashboard_wrong_namespace', 'view': view,
             'namespace': str(namespace)})
    read_at = payload.get('readAt')
    if read_at is None:
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV2',
            {'reason': 'dashboard_stale_read', 'view': view,
             'read_at': None})
    try:
        read_dt = datetime.fromisoformat(str(read_at))
        if getattr(read_dt, 'tzinfo', None) is None:
            read_dt = read_dt.replace(tzinfo=timezone.utc)
        age = (now.astimezone(timezone.utc)
               - read_dt.astimezone(timezone.utc)).total_seconds()
    except Exception:
        age = None
    if age is None or age < 0 or age > VERCEL_PROBE_READAT_MAX_AGE_S:
        return _ops_finding(
            'vercel_dashboard_health', cid, 'SEV2',
            {'reason': 'dashboard_stale_read', 'view': view,
             'read_at': str(read_at)[:40]})
    return None


def _detect_vercel_dashboard(snapshot, config, day, now, budget,
                             probe_fn=None, env=None):
    """Probe the live Vercel dashboard API (see the section header).

    `probe_fn(url, view)` is injectable for tests; the default is
    the urllib probe above. Each view probed charges one statement
    against the ops-pass budget. Returns finding dicts (possibly
    empty). Never raises for a probe failure: a failed probe is a
    finding, not an exception.
    """
    _VERCEL_PROBED_THIS_PASS.clear()
    url = vercel_probe_url(env)
    if not url:
        return []
    probe = probe_fn or _probe_dashboard_view
    views = []
    if _in_market_hours(config, now):
        views.extend(VERCEL_PROBE_VIEWS_MARKET)
    window = _toppicks_window_now(now)
    window_key = None
    if window is not None:
        window_key = (day, window)
        if window_key not in _TOPPICKS_PROBED:
            views.extend(VERCEL_PROBE_VIEWS_TOPPICKS)
    findings = []
    for view in views:
        budget.charge(0)
        try:
            status, payload, error = probe(url, view)
        except Exception as ex:  # noqa: BLE001 - probe is a finding
            status, payload, error = None, None, (
                '%s: %s' % (type(ex).__name__, ex))
        _VERCEL_PROBED_THIS_PASS.add(view)
        found = _evaluate_probe(view, status, payload, error, day, now)
        if found is not None:
            findings.append(found)
    # Mark the toppicks window probed only after the probes ran, so
    # a budget stop retries the window on the next pass.
    if window_key is not None and views:
        _TOPPICKS_PROBED.add(window_key)
    return findings


def _ops_detector_vercel_dashboard(snapshot, config, day, now, budget):
    return _detect_vercel_dashboard(snapshot, config, day, now, budget)


OPS_PASS_DETECTORS = (
    _ops_detector_render_health,
    _ops_detector_job_slots,
    _ops_detector_fyers_budget,
    _ops_detector_adaptive_blocked,
    _ops_detector_calendar_expiry,
    _ops_detector_vercel_dashboard,
)

# Finding detector names the ops pass owns. At the end of a pass,
# OPEN findings from today and the previous 7 session days, from a
# detector that ran successfully but were not re-detected, are
# resolved (should-fix, Grok review 2.1 item 4). turso_read_blocked
# is deliberately not here: it is
# reported from cycle errors, and a quiet ops pass does not prove
# the block cleared.
OPS_DETECTOR_NAMES = (
    'render_health', 'job_slots', 'fyers_budget_alert',
    'adaptive_blocked', 'calendar_expiry', 'vercel_dashboard_health',
)
_OPS_WRAPPER_DETECTOR = {
    '_ops_detector_render_health': 'render_health',
    '_ops_detector_job_slots': 'job_slots',
    '_ops_detector_fyers_budget': 'fyers_budget_alert',
    '_ops_detector_adaptive_blocked': 'adaptive_blocked',
    '_ops_detector_calendar_expiry': 'calendar_expiry',
    '_ops_detector_vercel_dashboard': 'vercel_dashboard_health',
}


def _store_rows_read(db):
    """(total, source) from the store's rows_read counter, or
    (None, reason). Never raises: measuring must not break the pass."""
    import read_budget
    try:
        return read_budget.store_rows_read(db)
    except Exception:
        return None, 'rows_read_unavailable'


def _ops_resolve_earliest_day(day, config=None):
    """Earliest session_day the resolver may touch: the
    OPS_RESOLVE_LOOKBACK_SESSION_DAYS-th previous session day
    before `day` (today itself is always included by the caller).
    Walks the calendar with is_trading_day, capped so a broken
    config cannot loop forever."""
    try:
        cur = date.fromisoformat(str(day)[:10])
    except ValueError:
        return str(day)
    remaining = OPS_RESOLVE_LOOKBACK_SESSION_DAYS
    earliest = cur
    for _ in range(31):
        if remaining <= 0:
            break
        cur -= timedelta(days=1)
        if is_trading_day(cur, cfg=config):
            remaining -= 1
            earliest = cur
    return earliest.isoformat()


def _stale_resolve_gate(row, chain, earliest, day, stamp, resolved_by):
    """Audit details for resolving `row`, or None to leave it OPEN.

    Recent findings (within the lookback) keep the existing
    behaviour. A stale finding (session_day before `earliest`)
    additionally requires SEV1/SEV2 severity; the caller has
    already established fresh cleared evidence (the detector ran
    successfully this pass and did not re-detect this exact
    correlation, and for vercel views the view was probed), so
    age is never the reason. The returned details are appended
    to the RESOLVED row as the audit trail.
    """
    if str(row.get('session_day') or '') >= earliest:
        return {'resolved_by': resolved_by}
    severity = chain.get('severity', row.get('severity'))
    if severity not in STALE_RESOLVE_SEVERITIES:
        return None
    return {
        'resolved_by': resolved_by,
        'stale_auto_resolved': True,
        'cleared_evidence': {
            'detector': row.get('detector'),
            'correlation_id': row.get('correlation_id'),
            'evidence_day': str(day),
            'observed_at': str(stamp),
            'basis': 'detector_ran_clean_not_redetected',
        },
    }


def _resolve_stale_v3_findings(db, namespace, day, cleared, stamp):
    """Resolve stale prior-day v3 findings on fresh evidence.

    `cleared` maps detector -> evidence dict gathered this pass
    (scan completed on time today / full-session monitor
    coverage clean today). Only OPEN SEV1/SEV2 findings from
    session days before `day` for a cleared detector resolve;
    age alone never resolves, an empty `cleared` resolves
    nothing (fail closed), and ACKNOWLEDGED/WONT_FIX human
    decisions are untouched. Yesterday's never-notified finding
    stays OPEN for its first alert (same guard as the ops
    resolver). Append-only RESOLVED via transition_finding with
    the cleared evidence as audit trail; rerunning resolves 0
    (idempotent). One bounded SELECT, newest first.
    Returns (resolved_count, errors)."""
    cleared = {d: cleared[d] for d in V3_STALE_RESOLVE_DETECTORS
               if d in (cleared or {})}
    # B15: monitor_staleness is always considered so an older OPEN
    # finding superseded by a newer OPEN one resolves even when no
    # clean day has occurred since; the newer finding itself (the
    # live alert) stays OPEN. Fresh evidence is the newer finding,
    # never age alone.
    detectors = sorted(set(cleared) | {'monitor_staleness'})
    placeholders = ','.join('?' * len(detectors))
    try:
        rows = db.query(
            'SELECT finding_id,detector,correlation_id,status,'
            'status_seq,session_day,severity,details_json'
            ' FROM support_findings f'
            ' WHERE namespace=? AND session_day<?'
            f' AND detector IN ({placeholders})'
            ' AND status_seq=(SELECT MAX(status_seq)'
            ' FROM support_findings'
            ' WHERE namespace=f.namespace'
            ' AND finding_id=f.finding_id)'
            ' ORDER BY session_day DESC, finding_id LIMIT ?',
            (namespace, day, *detectors, V3_STALE_RESOLVE_LIMIT))
        monitor_rows = db.query(
            'SELECT finding_id,status,session_day,details_json'
            ' FROM support_findings f'
            ' WHERE namespace=? AND session_day<=?'
            " AND detector='monitor_staleness'"
            ' AND status_seq=(SELECT MAX(status_seq)'
            ' FROM support_findings'
            ' WHERE namespace=f.namespace'
            ' AND finding_id=f.finding_id)'
            ' ORDER BY session_day DESC LIMIT ?',
            (namespace, day, V3_STALE_RESOLVE_LIMIT))
    except Exception as ex:  # noqa: BLE001 - resolve is best effort
        return 0, [f'stale_v3_resolve_error:{type(ex).__name__}']
    newest_open_monitor_day = None
    for mrow in monitor_rows:
        try:
            mdetails = json.loads(mrow.get('details_json') or '{}')
        except Exception:
            mdetails = {}
        if mdetails.get('_chain', {}).get(
                'status', mrow.get('status')) == 'OPEN':
            newest_open_monitor_day = mrow.get('session_day')
            break
    try:
        yesterday = (date.fromisoformat(str(day)[:10])
                     - timedelta(days=1)).isoformat()
    except ValueError:
        yesterday = None
    resolved = 0
    errors = []
    for row in rows:
        try:
            details = json.loads(row.get('details_json') or '{}')
        except Exception:
            details = {}
        chain = details.get('_chain', {})
        if chain.get('status', row.get('status')) != 'OPEN':
            continue
        # lock_blocked_gap's base severity is SEV3 (escalates to
        # SEV2); both may resolve on fresh cleared evidence.
        allowed = STALE_RESOLVE_SEVERITIES + (
            ('SEV3',) if row.get('detector') == 'lock_blocked_gap'
            else ())
        if chain.get('severity', row.get('severity')) not in allowed:
            continue
        if (yesterday is not None
                and row.get('session_day') == yesterday
                and not details.get('i22_notified_at')):
            continue
        if row.get('detector') in cleared:
            evidence = cleared[row['detector']]
        elif (row.get('detector') == 'monitor_staleness'
              and newest_open_monitor_day
              and str(row.get('session_day') or '')
              < str(newest_open_monitor_day)):
            evidence = {
                'basis': 'superseded_by_newer_monitor_staleness',
                'superseded_by_day': str(newest_open_monitor_day),
            }
        else:
            continue
        audit = {
            'resolved_by': 'v3_pass',
            'stale_auto_resolved': True,
            'cleared_evidence': {
                'detector': row.get('detector'),
                'correlation_id': row.get('correlation_id'),
                'evidence_day': str(day),
                'observed_at': str(stamp),
                **evidence,
            },
        }
        try:
            transition_finding(
                db, namespace, row['finding_id'], 'RESOLVED',
                note='v3_condition_cleared_fresh_day',
                recorded_at=stamp, extra_details=audit)
            resolved += 1
        except Exception as ex:  # noqa: BLE001
            errors.append(
                f'stale_v3_resolve_error:{type(ex).__name__}')
    return resolved, errors


def _resolve_cleared_ops_findings(db, namespace, day, covered, detected,
                                  stamp, probed_views=None,
                                  budget=None, config=None):
    """Resolve OPEN ops findings not re-detected this pass.

    Covers today, the previous
    OPS_RESOLVE_LOOKBACK_SESSION_DAYS session days, and stale
    SEV1/SEV2 findings older than that, so a finding left OPEN
    does not stay OPEN forever. Stale findings resolve only on
    fresh cleared evidence from this pass (see
    _stale_resolve_gate); age alone never resolves. Only
    detectors in `covered` (ran
    successfully this pass) are considered, so a failing detector
    never resolves its findings. A vercel_dashboard_health finding
    resolves only when its own view is in `probed_views` (really
    probed this pass and not re-detected, i.e. healthy); unprobed
    views stay unchanged. A SEV1/SEV2 finding from yesterday that
    was never notified (no i22_notified_at evidence) is not
    resolved yet: delivery scans today and yesterday, so resolving
    it here would suppress its first alert; a later clean pass
    resolves it once delivered. Older unnotified findings do
    resolve, because delivery never scans them again.
    Transitions go through transition_finding (append-only,
    support tables only).

    The one SELECT is charged against the ops-pass read budget
    (300 rows / 5 statements) when `budget` is given: its LIMIT is
    the rows the budget has left, newest session_day first, so
    today's findings are never starved by stale ones and whatever
    does not fit stays OPEN for the next pass. With no budget the
    LIMIT is the 300-row cap and nothing is charged.
    Returns (resolved_count, errors)."""
    covered = [d for d in OPS_DETECTOR_NAMES if d in covered]
    if not covered:
        return 0, []
    if budget is not None:
        limit = budget.max_rows - budget.rows
        if budget.max_statements - budget.statements < 1 or limit < 1:
            # No read budget left this pass: leave every finding
            # for the next pass rather than break the cap.
            return 0, []
    else:
        limit = 300
    placeholders = ','.join('?' * len(covered))
    earliest = _ops_resolve_earliest_day(day, config=config)
    try:
        rows = db.query(
            'SELECT finding_id,detector,correlation_id,status,'
            'status_seq,session_day,severity,details_json'
            ' FROM support_findings f'
            ' WHERE namespace=? AND session_day<=?'
            f' AND detector IN ({placeholders})'
            ' AND status_seq=(SELECT MAX(status_seq)'
            ' FROM support_findings'
            ' WHERE namespace=f.namespace'
            ' AND finding_id=f.finding_id)'
            # Recent findings first so stale backlog never starves
            # today's; stale rows drain on later passes within
            # the same bounded LIMIT.
            ' ORDER BY (session_day<?) ASC, session_day DESC,'
            ' finding_id LIMIT ?',
            (namespace, day, *covered, earliest, limit))
    except Exception as ex:  # noqa: BLE001 - resolve is best effort
        return 0, [f'resolve_error:{type(ex).__name__}']
    if budget is not None:
        # len(rows) <= limit = rows the budget had left, and one
        # statement was reserved above, so this cannot raise.
        budget.charge(rows=len(rows))
    try:
        yesterday = (date.fromisoformat(str(day)[:10])
                     - timedelta(days=1)).isoformat()
    except ValueError:
        yesterday = None
    resolved = 0
    errors = []
    for row in rows:
        try:
            details = json.loads(row.get('details_json') or '{}')
        except Exception:
            details = {}
        chain = details.get('_chain', {})
        status = chain.get('status', row.get('status'))
        if status != 'OPEN':
            continue
        if (row.get('detector'), row.get('correlation_id')) in detected:
            continue
        if (yesterday is not None
                and row.get('session_day') == yesterday
                and chain.get('severity', row.get('severity'))
                in ('SEV1', 'SEV2')
                and not details.get('i22_notified_at')):
            # Yesterday's never-notified alert: delivery still
            # scans yesterday, so leave it OPEN for its first
            # alert instead of resolving it away.
            continue
        if row.get('detector') == 'vercel_dashboard_health':
            view = str(row.get('correlation_id') or '').rsplit(
                ':', 1)[-1]
            if view not in (probed_views or set()):
                continue
        audit = _stale_resolve_gate(
            row, chain, earliest, day, stamp, 'ops_pass')
        if audit is None:
            continue
        try:
            transition_finding(
                db, namespace, row['finding_id'], 'RESOLVED',
                note='ops_condition_cleared', recorded_at=stamp,
                extra_details=audit)
            resolved += 1
        except Exception as ex:  # noqa: BLE001
            errors.append(f'resolve_error:{type(ex).__name__}')
    return resolved, errors


def run_ops_pass(db, namespace, snapshot, config, now=None, detectors=None,
                 budget=None):
    """Run one ops pass: evaluate snapshot detectors, record findings.

    `detectors` is the list of detector callables, each taking
    (snapshot, config, day, now, budget) and returning finding dicts;
    it defaults to OPS_PASS_DETECTORS. A detector may charge its
    Turso reads against `budget` (OpsPassBudget, 300 rows / 5
    statements); charging past the cap raises OpsPassBudgetExceeded
    and stops the pass. Findings already recorded stand, and the
    pass's support_detector_runs row records the error.

    At the end of the pass, OPEN ops findings (today, the
    previous 7 session days, and stale SEV1/SEV2 older than that
    on fresh cleared evidence), from detectors that ran
    successfully but were not re-detected, are transitioned to
    RESOLVED (so
    reminders stop and the RESOLVED message fires);
    a resolved finding that recurs is transitioned back to OPEN.
    The store's real rows_read delta around the whole pass (detector
    reads, finding recording and resolve reads) is measured and
    reported in budget['rows_read_delta'] when the store exposes a
    counter (should-fix, Grok review 2.1 item 5).

    Returns {'ran', 'session_day', 'evaluated', 'created', 'resolved',
    'reopened', 'error', 'budget'}. Never raises for a detector
    error: a failing detector is recorded in the run row and the
    others still run.
    """
    import uuid

    import read_budget
    now = now or datetime.now(IST)
    if getattr(now, 'tzinfo', None) is None:
        now = now.replace(tzinfo=IST)
    day = ist_session_day(now)
    stamp = now.isoformat() if isinstance(now, datetime) else str(now)
    if snapshot is None:
        return {'ran': False, 'session_day': day, 'evaluated': 0,
                'created': 0, 'resolved': 0, 'reopened': 0,
                'error': 'no_snapshot', 'budget': None}
    budget = budget if budget is not None else read_budget.OpsPassBudget()
    detectors = detectors if detectors is not None else OPS_PASS_DETECTORS
    evaluated = 0
    created = 0
    reopened = 0
    errors = []
    ran_detectors = []
    covered = set()
    detected = set()
    _VERCEL_PROBED_THIS_PASS.clear()
    rows_read_before, rows_read_source = _store_rows_read(db)
    for detector in detectors:
        name = getattr(detector, '__name__', str(detector))
        ran_detectors.append(name)
        try:
            findings = detector(snapshot, config, day, now, budget) or []
        except read_budget.OpsPassBudgetExceeded as ex:
            errors.append(str(ex))
            break
        except Exception as ex:  # noqa: BLE001 - one bad detector must not stop the pass
            errors.append(f'detector_error:{name}:{type(ex).__name__}')
            continue
        covered_name = _OPS_WRAPPER_DETECTOR.get(name)
        if covered_name:
            covered.add(covered_name)
        for finding in findings:
            evaluated += 1
            det_name = finding.get('detector') or name
            corr_id = finding.get('correlation_id') or f'{name}:{day}'
            detected.add((det_name, corr_id))
            if det_name in OPS_DETECTOR_NAMES:
                covered.add(det_name)
            try:
                result = append_finding(
                    db, namespace, det_name, corr_id,
                    stamp, day, severity=finding.get('severity') or 'SEV3',
                    status='OPEN', details=finding.get('details') or {},
                    observation_only=True, notified=False,
                    recorded_at=stamp)
                if result.get('created'):
                    created += 1
                elif result.get('status') == 'RESOLVED':
                    # Cleared earlier today and now recurring: reopen
                    # so reminders/delivery see it as open again. An
                    # ACKNOWLEDGED/WONT_FIX human decision is left
                    # alone.
                    transition_finding(
                        db, namespace, result['finding_id'], 'OPEN',
                        note='ops_condition_recurred',
                        recorded_at=stamp,
                        extra_details={'reopened_by': 'ops_pass'})
                    reopened += 1
            except Exception as ex:  # noqa: BLE001 - recording must not stop the pass
                errors.append(
                    f'record_error:{name}:{type(ex).__name__}')
    resolved, resolve_errors = _resolve_cleared_ops_findings(
        db, namespace, day, covered, detected, stamp,
        probed_views=set(_VERCEL_PROBED_THIS_PASS),
        budget=budget, config=config)
    errors.extend(resolve_errors)
    error = '; '.join(errors) if errors else None
    run_id = f'ops:{day}:{uuid.uuid4().hex[:12]}'
    try:
        _write_support_only(db, [(
            'INSERT INTO support_detector_runs(run_id,namespace,session_day,'
            'ran_at,findings_evaluated,findings_created,details_json)'
            ' VALUES(?,?,?,?,?,?,?)',
            (run_id, namespace, day, stamp, evaluated, created,
             json.dumps({'detectors': ran_detectors,
                         'budget': budget.summary(), 'error': error,
                         'resolved': resolved, 'reopened': reopened},
                        sort_keys=True, separators=(',', ':'))),
        )])
    except Exception as ex:  # noqa: BLE001 - the run row is bookkeeping, not the pass
        if error is None:
            error = f'run_row_error:{type(ex).__name__}'
        else:
            error = f'{error}; run_row_error:{type(ex).__name__}'
    rows_read_after, _source = _store_rows_read(db)
    budget_summary = budget.summary()
    if rows_read_before is not None and rows_read_after is not None:
        budget_summary['rows_read_delta'] = max(
            0, rows_read_after - rows_read_before)
        budget_summary['rows_read_source'] = rows_read_source
    else:
        budget_summary['rows_read_delta'] = None
        budget_summary['rows_read_source'] = rows_read_source
    return {'ran': True, 'session_day': day, 'evaluated': evaluated,
            'created': created, 'resolved': resolved,
            'reopened': reopened, 'error': error,
            'budget': budget_summary}


def last_ops_pass_at(db, namespace):
    """Newest ops-pass run time (ISO) from support_detector_runs, or
    None when no ops pass has run yet or the read fails.

    Bounded read (should-fix, Grok review 2.1 item 5): the
    (namespace, ran_at) index seeks this namespace's newest runs and
    LIMIT 1 stops at the first ops row, instead of a MAX() scan of
    the whole table once per process."""
    try:
        rows = db.query(
            'SELECT ran_at AS last_at FROM support_detector_runs'
            " WHERE namespace=? AND run_id LIKE 'ops:%'"
            ' ORDER BY ran_at DESC LIMIT 1',
            (namespace,))
    except Exception:
        return None
    if not rows:
        return None
    return rows[0].get('last_at')


# ---------------------------------------------------------------------------
# Once-a-day post-sync pass (Good Support Agent, Phase 2).
#
# Runs once per trading day after 18:10 IST (due-gated on the
# support_detector_runs row, run_id 'postsync:...'), under its own
# read budget (read_budget.PostSyncBudget: 3,000 rows, 10
# statements). Its detectors read Turso directly — unlike the
# snapshot-only ops pass — but each read is one indexed seek per
# date. Findings are recorded exactly like ops-pass findings, and
# the pass's run row carries the same shape. It never auto-fixes,
# auto-trades, auto-deploys, auto-restarts, or changes any setting.
# ---------------------------------------------------------------------------

def in_post_sync_window(now, config=None):
    """True on a trading day at or after 18:10 IST.

    No upper bound: the pass is due-gated once per day, so a late
    run (after a restart, say) is still the day's only run. Uses
    is_trading_day (weekdays minus NSE holidays), not the calendar,
    so it does not go silent when the calendar expires — but after
    the calendar expires an unlisted holiday would read as a session
    day, so a missing-bars finding then needs a human check.
    """
    if now is None:
        return False
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) else now
    if local.weekday() >= 5:
        return False
    if local.time() < dt_time(*POST_SYNC_WINDOW_START):
        return False
    return is_trading_day(local.date(), cfg=config)


def _recent_session_days(config, today, count):
    """The last `count` trading days up to and including `today`.

    Walks back with is_trading_day (weekdays minus NSE holidays).
    Returns newest-first ISO date strings; fewer than `count` when
    the walk hits the 14-day lookback (a long holiday stretch).
    """
    days = []
    cur = today
    for _ in range(14):
        if is_trading_day(cur, cfg=config):
            days.append(cur.isoformat())
            if len(days) >= count:
                break
        cur = cur - timedelta(days=1)
    return days


def _detect_archive_coverage(db, config, day, now, budget):
    """SEV1 when the bhavcopy archive is empty or the latest session
    date has no rows; SEV2 when only an older checked date is missing.

    One indexed presence probe per date (SELECT 1 ... WHERE
    trade_date=? LIMIT 1 on the (trade_date, symbol) primary key)
    over the last POST_SYNC_ARCHIVE_DATES session dates — never
    COUNT(DISTINCT trade_date) over the whole archive. Each probe
    charges the rows it returns (0 or 1).
    """
    today = (now.astimezone(IST).date()
             if getattr(now, 'tzinfo', None) else now.date())
    dates = _recent_session_days(config, today, POST_SYNC_ARCHIVE_DATES)
    if not dates:
        return []
    missing = []
    for d in dates:
        rows = db.query(
            'SELECT 1 AS present FROM bhavcopy_series_archive'
            ' WHERE trade_date=? LIMIT 1', (d,))
        budget.charge(len(rows))
        if not rows:
            missing.append(d)
    if not missing:
        return []
    if len(missing) == len(dates):
        # WP-A (SM-9): distinguish a truly empty archive from the
        # known-incomplete backfill (archive exists, max date far
        # behind the checked window). The latter is one stable
        # SEV2 known-blocked finding naming the archive max date,
        # not a fresh SEV1 every evening. MAX on the (trade_date,
        # symbol) primary key; charges the 1 row returned.
        rows = db.query(
            'SELECT MAX(trade_date) AS max_date'
            ' FROM bhavcopy_series_archive')
        budget.charge(len(rows))
        max_date = rows[0].get('max_date') if rows else None
        if max_date and str(max_date) < dates[-1]:
            return [_ops_finding(
                'archive_coverage',
                'archive_coverage:backfill_incomplete', 'SEV2',
                {'reason': 'archive_backfill_incomplete',
                 'known_blocked': True,
                 'archive_max_date': str(max_date),
                 'checked_dates': dates,
                 'missing_dates': missing})]
        severity, reason = 'SEV1', 'archive_empty'
    elif dates[0] in missing:
        severity, reason = 'SEV1', 'archive_stalled'
    else:
        severity, reason = 'SEV2', 'archive_date_missing'
    return [_ops_finding('archive_coverage', f'archive_coverage:{day}',
                         severity, {'reason': reason,
                                    'checked_dates': dates,
                                    'missing_dates': missing})]


def _detect_daily_bars_present(db, config, day, now, budget):
    """SEV1 when a checked date has no daily bars at all; SEV2 when
    it holds fewer than the full 692-symbol universe.

    One COUNT(*) per date (WHERE trade_date=? on the (trade_date,
    symbol) primary key) for today and the previous session only —
    never GROUP BY trade_date over the table. Each COUNT charges the
    date's row count (the rows the statement scans), so two full
    dates charge ~1,384 of the 3,000-row cap.

    W53 diagnostics ride on those same counts (zero extra reads):
    actual/shortfall/coverage_pct, the checked dates' counts, and
    universe_drift_suspected when every checked date is partial by
    the same count (a stable shortfall points at universe-size
    drift from DAILY_BARS_EXPECTED; the other date full means a
    one-day hole). Naming the missing symbols would need a symbol
    list read per date (~692 rows + 1 statement), which would push
    the pass past its 10-statement cap and starve the auto-resolve
    SELECT, so it is deliberately not done here.
    """
    today = (now.astimezone(IST).date()
             if getattr(now, 'tzinfo', None) else now.date())
    dates = _recent_session_days(config, today, POST_SYNC_BARS_DATES)
    if not dates:
        return []
    counts = {}
    for d in dates:
        rows = db.query(
            'SELECT COUNT(*) AS n FROM daily_ohlcv WHERE trade_date=?',
            (d,))
        n = int(rows[0].get('n') or 0) if rows else 0
        budget.charge(n)
        counts[d] = n
    drift = (len(counts) > 1
             and len(set(counts.values())) == 1
             and 0 < next(iter(counts.values())) < DAILY_BARS_EXPECTED)
    findings = []
    for d in dates:
        n = counts[d]
        if n == 0:
            findings.append(_ops_finding(
                'daily_bars_present', f'daily_bars_present:{day}:{d}',
                'SEV1', {'reason': 'bars_missing', 'trade_date': d,
                         'bars': 0, 'actual': 0,
                         'expected': DAILY_BARS_EXPECTED,
                         'shortfall': DAILY_BARS_EXPECTED,
                         'coverage_pct': 0.0,
                         'checked_bars': dict(counts),
                         'universe_drift_suspected': False}))
        elif n < DAILY_BARS_EXPECTED:
            findings.append(_ops_finding(
                'daily_bars_present', f'daily_bars_present:{day}:{d}',
                'SEV2', {'reason': 'bars_partial', 'trade_date': d,
                         'bars': n, 'actual': n,
                         'expected': DAILY_BARS_EXPECTED,
                         'shortfall': DAILY_BARS_EXPECTED - n,
                         'coverage_pct': round(
                             100.0 * n / DAILY_BARS_EXPECTED, 2),
                         'checked_bars': dict(counts),
                         'universe_drift_suspected': drift}))
    return findings


def _detect_adaptive_blocked_job(db, config, day, now, budget):
    """SEV1 when a recorded adaptive_eod run is 'blocked' (JM-8).

    adaptive_eod starts 17:45 and can run 20 minutes, so it often
    finishes after the 18:00 ops-pass window closes; the snapshot
    detector then never sees it, and the next morning the schedule
    snapshot only carries today's status. The 18:10 post-sync pass
    therefore checks the recorded job rows for today and the
    previous session directly. One indexed probe (namespace, job,
    trade_date primary key); a missing table is quiet, never a
    made-up finding. Correlation id names the blocked day, so it
    dedupes with the ops-pass finding for the same day.
    """
    today = (now.astimezone(IST).date()
             if getattr(now, 'tzinfo', None) else now.date())
    dates = _recent_session_days(config, today, 2)
    if not dates:
        return []
    namespace = (config or {}).get('namespace') or 'paper_v2'
    try:
        rows = db.query(
            'SELECT trade_date, error_code, finished_at'
            ' FROM render_job_runs WHERE namespace=?'
            " AND job='adaptive_eod' AND status='blocked'"
            ' AND trade_date IN (%s) ORDER BY trade_date'
            % ','.join('?' * len(dates)),
            tuple([namespace] + dates))
    except Exception:
        rows = []
    budget.charge(len(rows))
    return [_ops_finding(
        'adaptive_blocked', f"adaptive_blocked:{r['trade_date']}",
        'SEV1', {'reason': 'adaptive_blocked',
                 'simulation_status': r.get('error_code'),
                 'blocked_day': r['trade_date'],
                 'last_run_at': r.get('finished_at')})
        for r in rows]


def _post_sync_detector_adaptive_blocked(db, config, day, now, budget):
    return _detect_adaptive_blocked_job(db, config, day, now, budget)


def _post_sync_detector_archive_coverage(db, config, day, now, budget):
    return _detect_archive_coverage(db, config, day, now, budget)


def _post_sync_detector_daily_bars_present(db, config, day, now, budget):
    return _detect_daily_bars_present(db, config, day, now, budget)


POST_SYNC_DETECTORS = (
    _post_sync_detector_archive_coverage,
    _post_sync_detector_daily_bars_present,
    _post_sync_detector_adaptive_blocked,
)

# Post-sync findings auto-resolve like ops findings (W53): an OPEN
# finding from today, the previous OPS_RESOLVE_LOOKBACK_SESSION_DAYS
# session days, or stale SEV1/SEV2 older than that on fresh
# cleared evidence, from a detector that ran successfully this
# pass but did not re-emit it, is superseded/cleared and
# transitions to RESOLVED instead of staying OPEN forever (e.g.
# the Dec 15-18
# archive_coverage:<day> SEV1 rows once the detector switched to the
# stable archive_coverage:backfill_incomplete SEV2). A detector that
# raised, or never ran because the read budget stopped the pass,
# never resolves its prior findings.
POST_SYNC_DETECTOR_NAMES = (
    'archive_coverage', 'daily_bars_present', 'adaptive_blocked',
)
_POST_SYNC_WRAPPER_DETECTOR = {
    '_post_sync_detector_archive_coverage': 'archive_coverage',
    '_post_sync_detector_daily_bars_present': 'daily_bars_present',
    '_post_sync_detector_adaptive_blocked': 'adaptive_blocked',
}


def _resolve_cleared_post_sync_findings(db, namespace, day, covered,
                                        detected, stamp, budget=None,
                                        config=None):
    """Resolve OPEN post-sync findings not re-detected this pass.

    Mirrors _resolve_cleared_ops_findings for the post-sync
    detectors: covers today, the previous
    OPS_RESOLVE_LOOKBACK_SESSION_DAYS session days, and stale
    SEV1/SEV2 older than that only on fresh cleared evidence
    (age alone never resolves). Only detectors in `covered`
    (ran without error
    this pass) are considered, so a failing or budget-skipped
    detector never resolves its findings, and ops-pass detectors
    (calendar_expiry etc.) are never touched here. As in the ops
    resolver, yesterday's never-notified SEV1/SEV2 is left OPEN:
    delivery scans today+yesterday and a RESOLVED message is only
    sent for previously alerted findings, so resolving it here
    would suppress its first alert; a later clean pass resolves
    it. Transitions go through transition_finding (append-only,
    support tables only).

    The one SELECT is charged against the post-sync read budget
    (3,000 rows / 10 statements) when `budget` is given: its LIMIT
    is the rows the budget has left, newest session_day first, so
    whatever does not fit stays OPEN for the next pass. Worst-case
    detector reads are 9 statements (5 archive probes + 1 archive
    MAX + 2 bars counts + 1 adaptive probe), so this SELECT is the
    10th and fits the cap without raising it; when the budget is
    already exhausted the resolver reads nothing. With no budget
    the LIMIT is 300 rows and nothing is charged. Finding
    recording (transition_finding) is not charged, matching the
    ops pass. Returns (resolved_count, errors)."""
    covered = [d for d in POST_SYNC_DETECTOR_NAMES if d in covered]
    if not covered:
        return 0, []
    if budget is not None:
        limit = budget.max_rows - budget.rows
        if budget.max_statements - budget.statements < 1 or limit < 1:
            # No read budget left this pass: leave every finding
            # for the next pass rather than break the cap.
            return 0, []
    else:
        limit = 300
    placeholders = ','.join('?' * len(covered))
    earliest = _ops_resolve_earliest_day(day, config=config)
    try:
        rows = db.query(
            'SELECT finding_id,detector,correlation_id,status,'
            'status_seq,session_day,severity,details_json'
            ' FROM support_findings f'
            ' WHERE namespace=? AND session_day<=?'
            f' AND detector IN ({placeholders})'
            ' AND status_seq=(SELECT MAX(status_seq)'
            ' FROM support_findings'
            ' WHERE namespace=f.namespace'
            ' AND finding_id=f.finding_id)'
            ' ORDER BY (session_day<?) ASC, session_day DESC,'
            ' finding_id LIMIT ?',
            (namespace, day, *covered, earliest, limit))
    except Exception as ex:  # noqa: BLE001 - resolve is best effort
        return 0, [f'resolve_error:{type(ex).__name__}']
    if budget is not None:
        # len(rows) <= limit = rows the budget had left, and one
        # statement was reserved above, so this cannot raise.
        budget.charge(rows=len(rows))
    try:
        yesterday = (date.fromisoformat(str(day)[:10])
                     - timedelta(days=1)).isoformat()
    except ValueError:
        yesterday = None
    resolved = 0
    errors = []
    for row in rows:
        try:
            details = json.loads(row.get('details_json') or '{}')
        except Exception:
            details = {}
        chain = details.get('_chain', {})
        status = chain.get('status', row.get('status'))
        if status != 'OPEN':
            continue
        if (row.get('detector'), row.get('correlation_id')) in detected:
            continue
        if (yesterday is not None
                and row.get('session_day') == yesterday
                and chain.get('severity', row.get('severity'))
                in ('SEV1', 'SEV2')
                and not details.get('i22_notified_at')):
            # Yesterday's never-notified alert: delivery still
            # scans yesterday, so leave it OPEN for its first
            # alert instead of resolving it away.
            continue
        audit = _stale_resolve_gate(
            row, chain, earliest, day, stamp, 'post_sync_pass')
        if audit is None:
            continue
        try:
            transition_finding(
                db, namespace, row['finding_id'], 'RESOLVED',
                note='cleared_on_post_sync_pass', recorded_at=stamp,
                extra_details=audit)
            resolved += 1
        except Exception as ex:  # noqa: BLE001
            errors.append(f'resolve_error:{type(ex).__name__}')
    return resolved, errors


def run_post_sync_pass(db, namespace, config, now=None, detectors=None,
                       budget=None):
    """Run one post-sync pass: evaluate the archive/bars detectors,
    record findings.

    `detectors` is the list of detector callables, each taking
    (db, config, day, now, budget) and returning finding dicts; it
    defaults to POST_SYNC_DETECTORS. A detector may charge its Turso
    reads against `budget` (PostSyncBudget, 3,000 rows / 10
    statements); charging past the cap raises PostSyncBudgetExceeded
    and stops the pass. Findings already recorded stand, and the
    pass's support_detector_runs row records the error.

    At the end of the pass, OPEN post-sync findings (today, the
    previous 7 session days, and stale SEV1/SEV2 older than that
    on fresh cleared evidence), from detectors that ran
    successfully but were not re-detected, are transitioned to
    RESOLVED (append-only), so superseded findings do not stay OPEN
    forever holding the dashboard banner red.

    Returns {'ran', 'session_day', 'evaluated', 'created',
    'resolved', 'error', 'budget'}. Never raises for a detector
    error: a failing detector is recorded in the run row and the
    others still run.
    """
    import uuid

    import read_budget
    now = now or datetime.now(IST)
    if getattr(now, 'tzinfo', None) is None:
        now = now.replace(tzinfo=IST)
    day = ist_session_day(now)
    stamp = now.isoformat() if isinstance(now, datetime) else str(now)
    budget = budget if budget is not None else read_budget.PostSyncBudget()
    detectors = detectors if detectors is not None else POST_SYNC_DETECTORS
    evaluated = 0
    created = 0
    errors = []
    ran_detectors = []
    covered = set()
    detected = set()
    for detector in detectors:
        name = getattr(detector, '__name__', str(detector))
        ran_detectors.append(name)
        try:
            findings = detector(db, config, day, now, budget) or []
        except read_budget.PostSyncBudgetExceeded as ex:
            errors.append(str(ex))
            break
        except Exception as ex:  # noqa: BLE001 - one bad detector must not stop the pass
            errors.append(f'detector_error:{name}:{type(ex).__name__}')
            continue
        covered_name = _POST_SYNC_WRAPPER_DETECTOR.get(name)
        if covered_name:
            covered.add(covered_name)
        for finding in findings:
            evaluated += 1
            det_name = finding.get('detector') or name
            corr_id = finding.get('correlation_id') or f'{name}:{day}'
            detected.add((det_name, corr_id))
            if det_name in POST_SYNC_DETECTOR_NAMES:
                covered.add(det_name)
            try:
                result = append_finding(
                    db, namespace, det_name, corr_id,
                    stamp, day, severity=finding.get('severity') or 'SEV3',
                    status='OPEN', details=finding.get('details') or {},
                    observation_only=True, notified=False,
                    recorded_at=stamp)
                if result.get('created'):
                    created += 1
            except Exception as ex:  # noqa: BLE001 - recording must not stop the pass
                errors.append(
                    f'record_error:{name}:{type(ex).__name__}')
    resolved, resolve_errors = _resolve_cleared_post_sync_findings(
        db, namespace, day, covered, detected, stamp,
        budget=budget, config=config)
    errors.extend(resolve_errors)
    error = '; '.join(errors) if errors else None
    run_id = f'postsync:{day}:{uuid.uuid4().hex[:12]}'
    try:
        _write_support_only(db, [(
            'INSERT INTO support_detector_runs(run_id,namespace,session_day,'
            'ran_at,findings_evaluated,findings_created,details_json)'
            ' VALUES(?,?,?,?,?,?,?)',
            (run_id, namespace, day, stamp, evaluated, created,
             json.dumps({'detectors': ran_detectors,
                         'budget': budget.summary(), 'error': error,
                         'resolved': resolved},
                        sort_keys=True, separators=(',', ':'))),
        )])
    except Exception as ex:  # noqa: BLE001 - the run row is bookkeeping, not the pass
        if error is None:
            error = f'run_row_error:{type(ex).__name__}'
        else:
            error = f'{error}; run_row_error:{type(ex).__name__}'
    return {'ran': True, 'session_day': day, 'evaluated': evaluated,
            'created': created, 'resolved': resolved, 'error': error,
            'budget': budget.summary()}


def last_post_sync_pass_at(db, namespace):
    """Newest post-sync pass run time (ISO) from support_detector_runs,
    or None when no post-sync pass has run yet or the read fails."""
    try:
        rows = db.query(
            'SELECT MAX(ran_at) AS last_at FROM support_detector_runs'
            " WHERE namespace=? AND run_id LIKE 'postsync:%'",
            (namespace,))
    except Exception:
        return None
    if not rows:
        return None
    return rows[0].get('last_at')


def build_nov9_replay_fixture(db, namespace=None):
    """Populate a deterministic 2026-11-09 session fixture matching the 9 Nov evidence table in Plan v3."""
    namespace = CFG['namespace'] if namespace is None else namespace
    day = '2026-11-09'
    stmts = [
        # 1. Monitor coverage: first check at 12:27:44, last check at 15:29:58 (no checks 09:15-12:27 -> worker_down + monitor_staleness)
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-mon-first', 'mon-1227', day, '2026-11-09T12:27:44+05:30', '2026-11-09T12:27:44+05:30', 'monitor_completed', 'INFO', 'ok', '{"check":"first"}')),
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-mon-last', 'mon-1529', day, '2026-11-09T15:29:58+05:30', '2026-11-09T15:29:58+05:30', 'monitor_completed', 'INFO', 'ok', '{"check":"last"}')),
        # 2. Scan lock blocked gaps of ~8 min (480s) and ~16 min (960s) -> cumulative 1440s >= 600s -> escalates SEV3 to SEV2
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-lock-1', 'lock-1', day, '2026-11-09T12:50:00+05:30', '2026-11-09T12:50:00+05:30', 'lock_blocked_gap', 'WARN', 'blocked', '{"gap_seconds":480}')),
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-lock-2', 'lock-2', day, '2026-11-09T13:30:00+05:30', '2026-11-09T13:30:00+05:30', 'lock_blocked_gap', 'WARN', 'blocked', '{"gap_seconds":960}')),
        # 3. Quotes: 30s timeout at 14:09 + recovery at 14:10 -> quote_batch_failed (recovered, SEV3)
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-quote-fail', 'q-1409', day, '2026-11-09T14:09:00+05:30', '2026-11-09T14:09:00+05:30', 'quote_batch_failed', 'WARN', 'timeout', '{"timeout_seconds":30}')),
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-quote-rec', 'q-1410', day, '2026-11-09T14:10:00+05:30', '2026-11-09T14:10:00+05:30', 'quote_batch_recovered', 'INFO', 'ok', '{}')),
        # 4. EOD completed at 16:17 IST (within 16:15 + 20m grace)
        ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
         (namespace, 'nov9-eod-ok', 'eod-1617', day, '2026-11-09T16:17:00+05:30', '2026-11-09T16:17:00+05:30', 'eod_completed', 'INFO', 'ok', '{}')),
    ]
    # 5. 6 unclassified worker failures -> error_taxonomy_gap x6 (SEV3)
    for i in range(1, 7):
        stmts.append((
            'INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (namespace, f'nov9-unclass-{i}', f'w-err-{i}', day, f'2026-11-09T13:0{i}:00+05:30', f'2026-11-09T13:0{i}:00+05:30', 'worker_error_unclassified', 'WARN', 'unclassified_condition', '{"reason":"unclassified_condition"}'),
        ))
    # 6. 17 fills at 1 share (12 in Strategy 7 -> sleeve_over_limit_new_buy; MAHABANK at 86.49 implies 578 shares -> fill_sizing_anomaly; first signal created at 12:57:47 and filled at 13:17:58 -> signal_to_fill_latency)
    for idx in range(1, 18):
        strat = 7 if idx <= 12 else 1
        sym = 'MAHABANK-EQ' if idx == 1 else f'SYM{idx:02d}-EQ'
        price = 86.49 if idx == 1 else 250.0
        sig_id = f'nov9-sig-{idx:02d}'
        created_at = '2026-11-09T12:57:47+05:30'
        filled_at = '2026-11-09T13:17:58+05:30' if idx == 1 else '2026-11-09T12:58:10+05:30'
        stmts.append((
            'INSERT INTO paper_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (namespace, sig_id, strat, sym, '2026-11-08', 'BUY', 'filled', 'fixture', created_at, day),
        ))
        stmts.append((
            'INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow,execution_path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            (namespace, sig_id, strat, sym, 'BUY', 1, price, filled_at, filled_at, 'fixture_fill', 0.0, -price, 'LTP_LEGACY'),
        ))
    db.batch(stmts)


def run_virtual_clock_replay(support_db, trading_db, namespace=None, session_day='2026-11-09', ticks=None, observation_only=True, render_scan_completed=False, render_eod_completed=False):
    """Run virtual-clock replay across a session day and verify zero duplicate findings on repeat ticks."""
    namespace = CFG['namespace'] if namespace is None else namespace
    session_day = ist_session_day(session_day)
    if ticks is None:
        ticks = [
            f'{session_day}T09:05:00+05:30',
            f'{session_day}T12:30:00+05:30',
            f'{session_day}T14:20:00+05:30',
            f'{session_day}T15:40:00+05:30',
            f'{session_day}T16:35:00+05:30',
        ]
    last_out = None
    for tick in ticks:
        last_out = run_v3_production_detectors(
            support_db, namespace, session_day,
            now_at=tick, trading_db=trading_db,
            observation_only=observation_only,
            check_policy_hygiene=False,
            recorded_at=tick,
            render_scan_completed=render_scan_completed,
            render_eod_completed=render_eod_completed,
        )
    findings = current_findings(support_db, namespace, session_day)
    by_sev = {'SEV1': [], 'SEV2': [], 'SEV3': [], 'SEV4': []}
    for f in findings:
        if f['severity'] in by_sev:
            by_sev[f['severity']].append(f['detector'])
    for k in by_sev:
        by_sev[k].sort()
    return {
        'namespace': namespace,
        'session_day': session_day,
        'findings': findings,
        'by_severity': by_sev,
        'not_evaluable': last_out['not_evaluable'] if last_out else {},
        'chain_failures': verify_findings_chain(support_db, namespace),
    }



def session_ledger_fills(reader, namespace, session_day, now_ist=None):
    """Today's paper_fills rows with the ledger fill price (paper_fills.price).

    Never falls back to paper_order_executed / quote prices, which can differ
    from the slippage-adjusted ledger price. Missing fills are omitted, not invented.
    """
    session_day = ist_session_day(session_day)
    try:
        rows = reader.query(
            'SELECT symbol, strategy, side, qty, price, filled_at, execution_path, signal_id '
            'FROM paper_fills WHERE namespace=? ORDER BY filled_at',
            (namespace,),
        ) or []
    except Exception:
        return []
    out = []
    for f in rows:
        at = f.get('filled_at')
        if not at:
            continue
        try:
            if ist_session_day(at) != session_day:
                continue
            if now_ist is not None and parse_ist(at) > parse_ist(now_ist):
                continue
        except Exception:
            continue
        price = f.get('price')
        if price is None:
            continue
        out.append({
            'symbol': f.get('symbol'),
            'strategy': f.get('strategy'),
            'side': f.get('side'),
            'qty': f.get('qty'),
            'fill_price': price,
            'filled_at': at,
            'execution_path': f.get('execution_path'),
            'signal_id': f.get('signal_id'),
        })
    return out


def session_report(db, namespace, session_day, out_dir=None, write_markdown=False):
    """Build a deterministic support session report from append-only findings."""
    session_day = ist_session_day(session_day)
    findings = current_findings(db, namespace, session_day)
    by_detector = {}
    by_status = {s: 0 for s in VALID_STATUSES}
    by_severity = {s: 0 for s in VALID_SEVERITIES}
    named_causes = {}
    for f in findings:
        det = f['detector']
        by_detector[det] = by_detector.get(det, 0) + 1
        by_status[f['status']] = by_status.get(f['status'], 0) + 1
        by_severity[f['severity']] = by_severity.get(f['severity'], 0) + 1
        if det == 'named_cause_dump':
            named_causes = f.get('details', {}).get('cause_counts', {})
    report = {
        'namespace': namespace,
        'session_day': session_day,
        'total_findings': len(findings),
        'open_findings': by_status['OPEN'],
        'by_detector': by_detector,
        'by_status': by_status,
        'by_severity': by_severity,
        'named_causes': named_causes,
        'decision_chain_intact': by_detector.get('reconstruction_failure', 0) == 0,
        'support_findings_chain_intact': len(verify_findings_chain(db, namespace)) == 0,
        'incomplete_lifecycle_timeout_minutes': INCOMPLETE_LIFECYCLE_MINUTES,
        'checkpoint': get_checkpoint(db, namespace),
        'findings': findings,
    }
    if out_dir is not None:
        target = Path(out_dir) / f'support-{session_day}.json'
        target.parent.mkdir(parents=True, exist_ok=True)
        json_text = json.dumps(report, indent=2, sort_keys=True, default=str)
        target.write_text(json_text, encoding='utf8')
        report['report_path'] = str(target)
        report['report_sha256'] = hashlib.sha256(json_text.encode('utf8')).hexdigest()
        if write_markdown:
            md_target = Path(out_dir) / f'support-{session_day}.md'
            lines = [
                f'# Support Session Report — {session_day}',
                '',
                f"- **Namespace:** `{namespace}`",
                f"- **Total Findings:** {report['total_findings']} (Open: {report['open_findings']})",
                f"- **Decision Chain Intact:** `{report['decision_chain_intact']}`",
                f"- **Support Chain Intact:** `{report['support_findings_chain_intact']}`",
                '',
                '## Findings by Detector',
            ]
            for det, cnt in sorted(by_detector.items()):
                lines.append(f'- `{det}`: {cnt}')
            md_target.write_text('\n'.join(lines) + '\n', encoding='utf8')
            report['markdown_path'] = str(md_target)
    return report


SCHEDULE_SPEC = {
    'intraday_interval_seconds': int(SUPPORT_POLICY['schedule']['intraday_interval_seconds']),
    'post_close_offset_minutes': int(SUPPORT_POLICY['schedule']['post_close_offset_minutes']),
    'locks_engine': False,
    'mutates_trading_state': False,
}


def schedule_window(t, session_bounds):
    """Determine whether a scheduled support pass is due and which phase applies."""
    if not session_bounds:
        return {'due': False, 'phase': 'closed', 'schedule': SCHEDULE_SPEC}
    start_t, end_t = session_bounds
    wall = t.time().replace(tzinfo=None)
    sched_cfg = SUPPORT_POLICY['schedule']
    post_end = (datetime.combine(t.date(), end_t, tzinfo=IST).timestamp() + int(sched_cfg['post_close_window_seconds']))
    now_ts = datetime.combine(t.date(), wall, tzinfo=IST).timestamp()
    start_ts = datetime.combine(t.date(), start_t, tzinfo=IST).timestamp() - int(sched_cfg['pre_open_lead_seconds'])
    end_ts = datetime.combine(t.date(), end_t, tzinfo=IST).timestamp()
    if start_ts <= now_ts <= end_ts:
        return {'due': True, 'phase': 'intraday', 'schedule': SCHEDULE_SPEC}
    if end_ts < now_ts <= post_end:
        return {'due': True, 'phase': 'post_eod', 'schedule': SCHEDULE_SPEC}
    return {'due': False, 'phase': 'off_hours', 'schedule': SCHEDULE_SPEC}


def reminder_schedule_for_batch(batch_session_day, cfg=None):
    """Compute the at-most-3 reminder timestamps (19:30, 21:30 same day, and 07:30 on next trading day).

    Never schedules on weekends or NSE holidays (Monday after a Friday batch, or day after a holiday).
    """
    c = CFG if cfg is None else cfg
    d = date.fromisoformat(ist_session_day(batch_session_day))
    if not is_trading_day(d, cfg=c):
        return []
    next_td = next_trading_day(d, cfg=c)
    rem_times = SUPPORT_POLICY['schedule']['reminders']
    return [
        f'{d.isoformat()}T{rem_times[0]}:00+05:30',
        f'{d.isoformat()}T{rem_times[1]}:00+05:30',
        f'{next_td.isoformat()}T{rem_times[2]}:00+05:30',
    ][:int(SUPPORT_POLICY['schedule']['max_reminders'])]


def write_heartbeat(store_or_dir, namespace=None, now_at=None, source='systemd_timer'):
    """Write local sidecar heartbeat so reports can detect blind windows even when routines pause."""
    namespace = CFG['namespace'] if namespace is None else namespace
    t = parse_ist(now_at) if now_at is not None else ist_now()
    day = t.date().isoformat()
    stamp = t.isoformat()
    if hasattr(store_or_dir, 'query') and hasattr(store_or_dir, 'batch'):
        has_hb = bool(store_or_dir.query("SELECT name FROM sqlite_master WHERE type='table' AND name='support_heartbeats'"))
        if has_hb:
            _write_support_only(store_or_dir, [(
                'INSERT INTO support_heartbeats(namespace,session_day,heartbeat_at,source,status) VALUES(?,?,?,?,?)',
                (namespace, day, stamp, source, 'ok'),
            )])
        return {'namespace': namespace, 'session_day': day, 'heartbeat_at': stamp, 'source': source}
    target = Path(store_or_dir) / 'heartbeat.json'
    target.parent.mkdir(parents=True, exist_ok=True)
    payload = {'namespace': namespace, 'session_day': day, 'heartbeat_at': stamp, 'source': source, 'status': 'ok'}
    target.write_text(json.dumps(payload, indent=2, sort_keys=True), encoding='utf8')
    return payload


def run_scheduled_pass(db, namespace, session_day, session_bounds=None, now_at=None, observation_only=True, out_dir=None, notify_fn=None):
    """Execute one non-blocking support pass (checkpoint -> detectors -> report) without engine.lock."""
    session_day = ist_session_day(session_day)
    # Plan 3.1: the agent refuses to run when support_policy.json does not match its lock.
    assert_support_policy_lock()
    obs = bool(observation_only)
    window = schedule_window(now_at, session_bounds) if now_at is not None else {'due': True, 'phase': 'manual', 'schedule': SCHEDULE_SPEC}
    cp_res = consume_checkpoint(db, namespace)
    det_res = run_detectors(db, namespace, session_day=session_day, observation_only=obs)
    rep = session_report(db, namespace, session_day=session_day, out_dir=out_dir)
    notifications_sent = 0
    if not obs and notify_fn is not None and det_res['findings_created'] > 0:
        notify_fn(rep)
        notifications_sent = det_res['findings_created']
    return {
        'status': 'ok',
        'namespace': namespace,
        'session_day': session_day,
        'window': window,
        'observation_only': obs,
        'notifications_sent': notifications_sent,
        'checkpoint': cp_res,
        'detectors': det_res,
        'report': rep,
    }


def run_cli(e, db, session_day=None):
    """CLI entrypoint invoked from engine.py supervision branch without taking engine.lock."""
    t = e.now()
    day = str(session_day or t.date())
    obs = bool(e.CFG.get('support_observation_only', True))
    return run_scheduled_pass(
        db, e.NS, day,
        session_bounds=e.session(t.date()),
        now_at=t,
        observation_only=obs,
        out_dir=e.ROOT / 'out',
    )
