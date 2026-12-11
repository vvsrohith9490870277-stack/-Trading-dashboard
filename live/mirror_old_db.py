"""Nightly one-way mirror: NEW Turso DB trading-paper-v2-copy -> OLD DB trading-paper-v2.

Runs once a night at 19:00 IST (scheduler job ``mirror_old_db``), after the
18:40 retention job. Reads rows that changed today from the NEW database
(the source of truth) and writes them to the OLD database with
``INSERT OR REPLACE`` on the full primary key, so a re-run is idempotent and
no read on the target is ever needed during a normal run.

Hard rules (from the brief):
- One way only. The new DB is never written except its own small
  ``mirror_state`` table (plus the support-path finding/alert rows the
  support agent itself owns). The old DB is never read during a normal run
  (it is read-blocked; reads also cost quota). ``--verify`` is the only
  target-read path and is manual only, never scheduled.
- The ONLY allowed target is trading-paper-v2. The guard refuses to run if
  the target equals the source, if the target is the copy DB itself, or if
  the target name/host contains ``rohithvvs``, ``tradinghistory`` or
  ``paper_v1``.
- Credentials are the env vars ``MIRROR_TARGET_DATABASE_URL`` and
  ``MIRROR_TARGET_AUTH_TOKEN`` (VVS sets them on Render). If either is
  unset the job is a no-op that logs "mirror disabled". DB URLs and tokens
  never appear in logs, summaries or error text (see :func:`redact`).
- Runs only 18:45-23:59 IST, in its own child process with a timeout and the
  existing JOB_LOCK, so it never overlaps another job.
- v1 does NOT copy deletes. Retention deletes (paper_quote_audit/paper_runs
  older than 60 days), history-repair deletes (daily_ohlcv) and the
  paper_price_bands / paper_corporate_actions deletes stay on the old DB.
  The old DB therefore keeps rows the new DB no longer has; that is a
  documented limitation, not a bug.
- First run: watermarks start NULL, so every table copies from the beginning
  (the copy DB was made from the old DB on 8 Dec 2026, so re-copying is safe
  — the values are identical). The per-run caps (200,000 rows read/written)
  bound the first catch-up to a few nights; the archive alone is ~1.89M
  rows, so it may take ~10 nights at the default cap.

Copy strategies (see :data:`TABLES`):
- ``full``: small mutable tables (< ~5,000 rows) copied whole each night.
- ``id``: append-only tables with a monotonic integer key; ``key > watermark``.
- ``date``: tables keyed by a trade/bar date; dates are enumerated with a
  skip-scan (one index seek per date), each date copied whole, and the
  watermark advances per date. The boundary date is re-copied every night
  (late rows for it are picked up) and ``tail_days`` re-copies the last N
  days for tables whose rows mutate after insert (paper_signals: 10 days,
  paper_qualifier_states: 2 days).
- ``ts``: append-only tables keyed by an ISO timestamp; ``(ts, pk...) >``
  cursor, boundary timestamp re-copied (INSERT OR REPLACE makes it safe).

Watermarks live in ``mirror_state`` on the NEW DB (additive
``CREATE TABLE IF NOT EXISTS``). A table's watermark advances only after its
batch write succeeded (per date for ``date`` tables, per table otherwise),
so a crash mid-table resumes from the last completed date/table.

Exit codes: 0 ok (including "mirror disabled" and a window refusal),
1 failed (including a guard refusal and a blocked target), 2 incomplete
(cap hit or soft deadline). ``--verify`` exits 0 on match, 1 on mismatch.
"""
import argparse
import json
import os
import re
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))  # live/ for turso_write
sys.path.insert(0, str(Path(__file__).resolve().parents[1]
                       / 'automation' / 'paper-trading'))  # LIB for support path

from turso_write import TursoWrite  # noqa: E402

ROOT = Path(__file__).resolve().parents[1]
SCHEMA_PATH = ROOT / 'automation' / 'paper-trading' / 'schema.sql'

IST = timezone(timedelta(hours=5, minutes=30))
WINDOW_START_MIN = 18 * 60 + 45  # 18:45 IST
WINDOW_END_MIN = 23 * 60 + 59    # 23:59 IST
DEFAULT_MAX_READ = 200000
DEFAULT_MAX_WRITE = 200000
DEFAULT_BATCH_SIZE = 500
DEFAULT_DEADLINE_MINUTES = 18
MAX_RETRIES = 2
RETRY_BACKOFF_SECONDS = (5, 15)
TARGET_HOST_MUST_CONTAIN = 'trading-paper-v2'
SOURCE_HOST_MUST_CONTAIN = 'trading-paper-v2-copy'
DENYLIST_SUBSTRINGS = ('rohithvvs', 'tradinghistory', 'paper_v1')
RUN_ROW = '__run__'
DETECTOR = 'mirror_old_db'

MIRROR_STATE_DDL = (
    'CREATE TABLE IF NOT EXISTS mirror_state('
    'table_name TEXT PRIMARY KEY, watermark TEXT, last_ok_at TEXT,'
    ' last_error TEXT, rows_copied_last INTEGER)')

_URL_RE = re.compile(r'(libsql|https?)://[^\s\'"<>]+', re.I)
_TOKEN_RE = re.compile(r'(eyJ[A-Za-z0-9_-]+(?:\.[A-Za-z0-9_-]+)+)')
_SECRET_KEY_RE = re.compile(r'(?i)(token|secret|password|auth)[=:\s]*[^\s\'",}]+')


def redact(text, env=None):
    """Remove anything that looks like a DB URL or a token from ``text``.

    Fixed strings only: the mirror never puts a URL or token into an error
    in the first place; this is the safety net for unexpected messages.
    """
    out = str(text or '')
    out = _URL_RE.sub('[REDACTED_URL]', out)
    out = _TOKEN_RE.sub('[REDACTED_TOKEN]', out)
    out = _SECRET_KEY_RE.sub(r'\1=[REDACTED]', out)
    return out


def in_window(now):
    """True only inside the mirror window, 18:45-23:59 IST."""
    now = now.astimezone(IST) if now.tzinfo else now.replace(tzinfo=IST)
    minutes = now.hour * 60 + now.minute
    return WINDOW_START_MIN <= minutes <= WINDOW_END_MIN


def check_guard(source_url, target_url):
    """Hard guard on the (source, target) URL pair.

    Returns ``(ok, reason)``. With no URLs (local-file test mode) the URL
    guard does not apply; the path guard in :func:`run_mirror` applies
    instead.
    """
    if source_url is None and target_url is None:
        return True, 'local-mode'
    source_url = str(source_url or '')
    target_url = str(target_url or '')
    if not target_url:
        return False, 'target_unset'
    if source_url and source_url == target_url:
        return False, 'target_equals_source'
    if SOURCE_HOST_MUST_CONTAIN in target_url:
        return False, 'target_is_source_db'
    if TARGET_HOST_MUST_CONTAIN not in target_url:
        return False, 'target_not_trading_paper_v2'
    low = target_url.lower()
    if any(bad in low for bad in DENYLIST_SUBSTRINGS):
        return False, 'target_denylisted'
    if source_url and SOURCE_HOST_MUST_CONTAIN not in source_url:
        return False, 'source_not_copy_db'
    return True, 'ok'


@dataclass(frozen=True)
class TableSpec:
    """One table's copy strategy.

    ``strategy``: 'full' (whole table nightly), 'id' (monotonic integer key),
    'date' (trade/bar date key, skip-scan enumerated), 'ts' (ISO timestamp
    key). ``key`` is the watermark column for id/date/ts. ``tail_days``
    (date only) re-copies the last N days for tables whose rows mutate after
    insert. ``needs_index`` is an index the mirror requires on the source
    before reading the table (never a full scan against the Turso read
    budget); a missing index skips the table with a per-table error.
    """
    name: str
    pk: tuple = ()
    strategy: str = 'full'
    key: str = None
    tail_days: int = 0
    needs_index: str = None


# Order matters: small whole tables first, then append-only id/ts tables,
# then date tables, with the 1.89M-row archive last so a cap-hit never
# starves the small tables.
TABLES = [
    # -- whole tables (small, mutable; copied whole each night) --
    TableSpec('paper_positions', ('namespace', 'strategy', 'symbol')),
    TableSpec('paper_watermarks', ('namespace', 'strategy', 'symbol')),
    TableSpec('paper_meta', ('namespace', 'key')),
    TableSpec('paper_monitor_health', ('namespace',)),
    TableSpec('paper_guardian_health', ('namespace',)),
    TableSpec('paper_pause_state', ('namespace', 'scope', 'strategy')),
    TableSpec('paper_pause_overrides',
              ('namespace', 'scope', 'strategy', 'recorded_at')),
    TableSpec('paper_indicator_state', ('namespace', 'strategy', 'symbol')),
    TableSpec('paper_charge_policies', ('version',)),
    TableSpec('paper_prefilter_policies', ('version',)),
    TableSpec('paper_input_policies', ('version',)),
    TableSpec('paper_input_evidence', ('version',)),
    TableSpec('paper_scan_batches', ('namespace', 'bar_date')),
    TableSpec('paper_pnl', ('namespace', 'day')),
    TableSpec('paper_eod', ('namespace', 'day')),
    TableSpec('paper_equity_closes', ('namespace', 'book', 'strategy', 'day')),
    TableSpec('paper_closed_trades', ('namespace', 'book', 'trade_id')),
    TableSpec('paper_entry_cohorts',
              ('namespace', 'strategy', 'symbol', 'entry_at')),
    TableSpec('paper_dp_debits', ('namespace', 'day', 'isin')),
    TableSpec('paper_top_picks', ('namespace', 'bar_date', 'strategy', 'rank')),
    TableSpec('paper_entry_gate_proofs', ('namespace', 'signal_id')),
    TableSpec('paper_entry_input_proofs', ('namespace', 'signal_id')),
    TableSpec('paper_fill_costs', ('namespace', 'fill_id')),
    TableSpec('paper_circuit_locks',
              ('namespace', 'strategy', 'symbol', 'trade_date')),
    TableSpec('paper_upper_circuit_blocks',
              ('namespace', 'signal_id', 'trade_date')),
    TableSpec('paper_corporate_actions', ('symbol', 'ex_date', 'kind')),
    TableSpec('paper_state_scales',
              ('namespace', 'strategy', 'symbol', 'ex_date', 'kind')),
    TableSpec('paper_cash_credits',
              ('namespace', 'strategy', 'symbol', 'ex_date', 'kind')),
    TableSpec('paper_manual_reviews',
              ('namespace', 'strategy', 'symbol', 'ex_date', 'kind')),
    TableSpec('paper_untradeable_flags', ('namespace', 'symbol')),
    TableSpec('paper_sector_cap_skips', ('namespace', 'signal_id')),
    TableSpec('paper_shadow_costs', ('namespace', 'signal_id')),
    TableSpec('paper_shadow_positions', ('namespace', 'strategy', 'symbol')),
    TableSpec('paper_shadow_signals', ('namespace', 'id')),
    TableSpec('paper_data_audit', ('namespace', 'symbol', 'bar_date', 'reason')),
    TableSpec('paper_outages', ('namespace', 'session_day', 'kind')),
    TableSpec('paper_outage_checks', ('namespace', 'session_day')),
    TableSpec('paper_job_runs', ('namespace', 'job', 'session_day')),
    TableSpec('render_job_runs', ('namespace', 'job', 'trade_date')),
    TableSpec('paper_runner_lease', ('namespace',)),
    TableSpec('paper_runtime_kv', ('scope', 'key')),
    TableSpec('adaptive_tracks', ('namespace', 'track', 'strategy', 'slot_index')),
    TableSpec('adaptive_spawns', ('namespace', 'spawn_id')),
    TableSpec('adaptive_gate_evaluations', ('namespace', 'eval_id')),
    TableSpec('adaptive_calibration_runs', ('namespace', 'calibration_id')),
    TableSpec('adaptive_holdout_vault', ('namespace', 'vault_id')),
    TableSpec('adaptive_probation', ('namespace', 'probation_id')),
    TableSpec('adaptive_eod_markers', ('namespace', 'trade_date')),
    TableSpec('adaptive_parity', ('namespace', 'strategy', 'trade_date')),
    TableSpec('adaptive_live_track_a_equity',
              ('namespace', 'trade_date', 'strategy')),
    TableSpec('adaptive_sim_trades',
              ('namespace', 'spawn_id', 'symbol', 'entry_date', 'exit_date')),
    TableSpec('adaptive_candidate_trades',
              ('namespace', 'strategy', 'symbol', 'entry_date')),
    TableSpec('support_findings', ('namespace', 'finding_id', 'status_seq')),
    TableSpec('support_episodes', ('namespace', 'episode_id')),
    TableSpec('support_exports', ('export_id',)),
    TableSpec('support_approvals', ('batch_id',)),
    TableSpec('support_finding_verifications',
              ('namespace', 'finding_id', 'verifier_id')),
    TableSpec('support_monitor_findings', ()),
    # -- append-only by monotonic integer key --
    TableSpec('paper_fills', ('id',), 'id', 'id'),
    TableSpec('paper_runs', ('id',), 'id', 'id'),
    TableSpec('paper_quote_audit', ('id',), 'id', 'id'),
    TableSpec('paper_decisions', ('namespace', 'seq'), 'id', 'seq'),
    TableSpec('adaptive_decision_logs', ('namespace', 'seq'), 'id', 'seq'),
    TableSpec('support_alert_deliveries', ('id',), 'id', 'id'),
    TableSpec('support_heartbeats', ('heartbeat_id',), 'id', 'heartbeat_id'),
    # -- append-only by ISO timestamp --
    TableSpec('paper_events', ('namespace', 'event_id'), 'ts', 'recorded_at',
              needs_index='idx_paper_events_recorded_at'),
    TableSpec('support_detector_runs', ('run_id',), 'ts', 'ran_at',
              needs_index='idx_support_detector_runs_ran_at'),
    # -- incremental by trade/bar date (archive last) --
    TableSpec('paper_prefilter_states',
              ('namespace', 'bar_date', 'symbol', 'policy_version'),
              'date', 'bar_date', needs_index='idx_paper_prefilter_states_bar_date'),
    TableSpec('daily_prefilter_universe',
              ('namespace', 'trade_date', 'symbol', 'policy_version'),
              'date', 'trade_date',
              needs_index='idx_daily_prefilter_universe_trade_date'),
    TableSpec('paper_qualifier_states',
              ('namespace', 'bar_date', 'strategy', 'symbol'),
              'date', 'bar_date', tail_days=2,
              needs_index='idx_paper_qualifier_states_bar_date'),
    TableSpec('paper_signals', ('namespace', 'id'), 'date', 'bar_date',
              tail_days=10, needs_index='idx_paper_signals_bar_date'),
    TableSpec('paper_history_gap_checks', ('namespace', 'symbol', 'trade_date'),
              'date', 'trade_date',
              needs_index='idx_paper_history_gap_checks_trade_date'),
    TableSpec('adaptive_daily_returns', ('namespace', 'spawn_id', 'trade_date'),
              'date', 'trade_date',
              needs_index='idx_adaptive_daily_returns_trade_date'),
    TableSpec('adaptive_candidate_daily', ('namespace', 'strategy', 'trade_date'),
              'date', 'trade_date',
              needs_index='idx_adaptive_candidate_daily_trade_date'),
    TableSpec('nse_price_band_archive', ('trade_date', 'symbol'),
              'date', 'trade_date'),
    TableSpec('paper_price_bands', ('symbol', 'trade_date'),
              'date', 'trade_date'),
    TableSpec('index_ohlcv', ('trade_date', 'symbol'), 'date', 'trade_date'),
    TableSpec('daily_ohlcv', ('trade_date', 'symbol'), 'date', 'trade_date'),
    TableSpec('bhavcopy_series_archive', ('trade_date', 'symbol'),
              'date', 'trade_date'),
]


def _now_iso(now):
    return now.astimezone(IST).isoformat()


def _is_blocked_error(ex):
    msg = str(ex).lower()
    return 'block' in msg or 'quota' in msg


def _is_transient_error(ex):
    if isinstance(ex, (ConnectionError, TimeoutError)):
        return True
    msg = str(ex).lower()
    return any(s in msg for s in (
        'timeout', 'timed out', 'temporarily', 'try again', 'connection',
        'turso_operation_failed', 'network', 'econnreset', 'econnrefused',
        'socket', 'unavailable'))


def _split_statements(sql_text):
    """Split SQL on ';' (same as engine.py init for this file: schema.sql
    has no triggers and no semicolons inside string literals). Full-line
    ``--`` comments are stripped BEFORE splitting, because a semicolon
    inside a comment would otherwise split a statement in two and drop
    the CREATE that follows it (that is how mirror_state was lost)."""
    sql_text = '\n'.join(ln for ln in sql_text.splitlines()
                         if not ln.lstrip().startswith('--'))
    out = []
    for piece in sql_text.split(';'):
        stmt = piece.strip()
        if stmt:
            out.append(stmt)
    return out


def ensure_target_schema(target):
    """Apply schema.sql CREATE TABLE/INDEX IF NOT EXISTS to the target.

    CREATEs only — never DROP, ALTER or rebuild. Tables the old DB already
    has (the 16 code-created ones not in schema.sql, plus the render_schema
    tables) are a no-op here; if one is missing on the target its copy fails
    per-table instead of being created. Two code-created tables
    (adaptive_candidate_daily, support_detector_runs) ARE in schema.sql,
    because the mirror's new indexes reference them and schema.sql is
    applied as one batch elsewhere.

    Three batches: the tables batch must succeed (a failure means the target
    is unusable and the run stops). The indexes are split by whether their
    table is in schema.sql: indexes on schema tables must succeed; indexes
    on code-created tables are best-effort, because on a target that lacks
    them the batch fails — and a missing target index never blocks a copy
    (the mirror never reads the target; the per-table index check runs on
    the source). A blocked/quota error in either index batch is still a hard
    failure.
    Returns ``(n_tables, skipped_index_names)``.
    """
    stmts = _split_statements(SCHEMA_PATH.read_text())
    tables = [s for s in stmts if s.upper().startswith('CREATE TABLE')]
    indexes = [s for s in stmts if s.upper().startswith('CREATE INDEX')]
    table_names = set()
    for s in tables:
        m = re.search(r'CREATE TABLE IF NOT EXISTS\s+(\w+)', s, re.I)
        if m:
            table_names.add(m.group(1))
    known, unknown = [], []
    for s in indexes:
        m = re.search(r'CREATE INDEX IF NOT EXISTS\s+\w+\s+ON\s+(\w+)', s, re.I)
        (known if m and m.group(1) in table_names else unknown).append(s)
    if tables:
        target.batch([(s, ()) for s in tables])
    skipped = []

    def _index_name(sql):
        m = re.search(r'CREATE INDEX IF NOT EXISTS\s+(\w+)', sql, re.I)
        return m.group(1) if m else sql[:60]

    if known:
        try:
            target.batch([(s, ()) for s in known])
        except Exception as ex:  # noqa: BLE001 - one bad index, not a bad run
            if _is_blocked_error(ex):
                raise
            # One bad index (e.g. its table is missing a column on this
            # target) must not fail the run: apply them one at a time,
            # skipping the failures. The copy still works; the per-table
            # index check (on the source) decides readability.
            for s in known:
                try:
                    target.batch([(s, ())])
                except Exception as inner:  # noqa: BLE001 - skip this index
                    if _is_blocked_error(inner):
                        raise
                    skipped.append(_index_name(s))
    if unknown:
        try:
            target.batch([(s, ()) for s in unknown])
        except Exception as ex:  # noqa: BLE001 - best-effort indexes
            if _is_blocked_error(ex):
                raise
            skipped.extend(_index_name(s) for s in unknown)
    return len(tables), skipped


def list_dates(db, table, key, start):
    """Distinct ``key`` values >= ``start`` via a skip-scan (one seek per date).

    Same recursive-CTE pattern as the backfill resume-fast skip-scan: no full
    index scan even on the 1.89M-row archive.
    """
    sql = (
        'WITH RECURSIVE d(t) AS ('
        ' SELECT MIN(%s) FROM %s WHERE %s >= ?'
        ' UNION ALL'
        ' SELECT (SELECT MIN(%s) FROM %s WHERE %s > d.t) FROM d'
        ' WHERE d.t IS NOT NULL'
        ') SELECT t FROM d WHERE t IS NOT NULL' % (key, table, key, key, table, key))
    return [r['t'] for r in db.query(sql, (start or '',))]


def _has_index(db, name):
    rows = db.query("SELECT name FROM sqlite_master"
                    " WHERE type='index' AND name=?", (name,))
    return bool(rows)


def ensure_mirror_state(source):
    source.batch([(MIRROR_STATE_DDL, ())])


def read_watermark(source, table_name):
    try:
        rows = source.query('SELECT watermark FROM mirror_state'
                            ' WHERE table_name=?', (table_name,))
    except Exception:
        return None
    return rows[0]['watermark'] if rows else None


def _write_watermark(source, table_name, watermark, rows_copied, now):
    """Advance a table's watermark (source write; only after a successful
    batch/date). ``watermark`` is None for whole tables."""
    source.batch([(
        'INSERT OR REPLACE INTO mirror_state'
        '(table_name, watermark, last_ok_at, last_error, rows_copied_last)'
        ' VALUES(?,?,?,?,?)',
        (table_name, watermark, _now_iso(now), None, rows_copied))])


def _read_run_row(source):
    try:
        rows = source.query("SELECT last_ok_at, last_error FROM mirror_state"
                            " WHERE table_name=?", (RUN_ROW,))
    except Exception:
        return None
    return rows[0] if rows else None


def _write_run_row(source, session_day, status, last_error, rows_written, now):
    prev = _read_run_row(source)
    last_ok = _now_iso(now) if status == 'ok' else (
        prev['last_ok_at'] if prev else None)
    source.batch([(
        'INSERT OR REPLACE INTO mirror_state'
        '(table_name, watermark, last_ok_at, last_error, rows_copied_last)'
        ' VALUES(?,?,?,?,?)',
        (RUN_ROW, session_day, last_ok, last_error, rows_written))])


class _Caps:
    """Per-run read/write caps and the soft deadline."""

    def __init__(self, max_read, max_write, batch_size, deadline_minutes,
                 started):
        self.max_read = max_read
        self.max_write = max_write
        self.batch_size = batch_size
        self.deadline = started + timedelta(minutes=deadline_minutes)
        self.rows_read = 0
        self.rows_written = 0

    def remaining(self):
        return (max(0, self.max_read - self.rows_read),
                max(0, self.max_write - self.rows_written))

    def hit(self):
        return self.rows_read >= self.max_read or self.rows_written >= self.max_write

    def expired(self, now):
        return now >= self.deadline


def _batch_write(target, statements, sleep):
    """Write one batch to the target with at most 2 transient retries.

    Returns (kind, message): kind is 'ok', 'blocked', or 'error'.
    A blocked/quota error is never retried (no retry storm); a transient
    error is retried twice with backoff; anything else fails at once.
    """
    last = None
    for attempt in range(MAX_RETRIES + 1):
        try:
            target.batch(statements)
            return 'ok', None
        except Exception as ex:  # noqa: BLE001 - error kind drives the run
            last = ex
            if _is_blocked_error(ex):
                return 'blocked', 'target_blocked'
            if _is_transient_error(ex) and attempt < MAX_RETRIES:
                sleep(RETRY_BACKOFF_SECONDS[attempt])
                continue
            return 'error', redact('%s: %s' % (type(ex).__name__, ex))[:200]
    return 'error', redact(str(last))[:200]


def _insert_sql(table, columns):
    cols = ', '.join(columns)
    placeholders = ', '.join('?' * len(columns))
    return ('INSERT OR REPLACE INTO %s(%s) VALUES(%s)'
            % (table, cols, placeholders))


def _write_rows(target, table, rows, caps, sleep):
    """Write ``rows`` to the target in batches, honouring the caps.

    Returns (written, kind, message). Stops cleanly at the cap (kind
    'capped') without writing a partial batch.
    """
    written = 0
    if not rows:
        return 0, 'ok', None
    columns = list(rows[0].keys())
    sql = _insert_sql(table, columns)
    i = 0
    while i < len(rows):
        read_left, write_left = caps.remaining()
        n = min(caps.batch_size, write_left, len(rows) - i)
        if n <= 0:
            return written, 'capped', None
        chunk = rows[i:i + n]
        kind, msg = _batch_write(
            target, [(sql, tuple(r[c] for c in columns)) for r in chunk], sleep)
        if kind != 'ok':
            return written, kind, msg
        written += len(chunk)
        caps.rows_written += len(chunk)
        i += n
    return written, 'ok', None


def _copy_full(source, target, spec, caps, sleep, now):
    """Copy a small mutable table whole."""
    rows = source.query('SELECT * FROM %s ORDER BY %s'
                        % (spec.name, ', '.join(spec.pk)) if spec.pk
                        else 'SELECT * FROM %s' % spec.name)
    caps.rows_read += len(rows)
    written, kind, msg = _write_rows(target, spec.name, rows, caps, sleep)
    if kind != 'ok':
        return written, kind, msg
    _write_watermark(source, spec.name, None, written, now)
    return written, 'ok', None


def _copy_id(source, target, spec, caps, sleep, now):
    """Copy append-only rows with ``key > watermark`` (exact, no ties)."""
    wm = read_watermark(source, spec.name)
    last = int(wm) if wm is not None else 0
    written_total = 0
    while True:
        read_left, write_left = caps.remaining()
        if read_left <= 0 or write_left <= 0:
            return written_total, 'capped', None
        n = min(caps.batch_size, read_left, write_left)
        rows = source.query(
            'SELECT * FROM %s WHERE %s > ? ORDER BY %s LIMIT ?'
            % (spec.name, spec.key, spec.key), (last, n))
        caps.rows_read += len(rows)
        if not rows:
            break
        written, kind, msg = _write_rows(target, spec.name, rows, caps, sleep)
        written_total += written
        if kind != 'ok':
            return written_total, kind, msg
        last = int(rows[-1][spec.key])
        if len(rows) < n:
            break
    _write_watermark(source, spec.name, str(last), written_total, now)
    return written_total, 'ok', None


def _copy_ts(source, target, spec, caps, sleep, now):
    """Copy append-only rows by ISO timestamp with a (ts, pk) cursor."""
    wm = read_watermark(source, spec.name)
    cursor = (wm or '',) + tuple('' for _ in spec.pk)
    order = ', '.join([spec.key] + list(spec.pk))
    cmp_cols = ', '.join([spec.key] + list(spec.pk))
    written_total = 0
    last_ts = wm or ''
    while True:
        read_left, write_left = caps.remaining()
        if read_left <= 0 or write_left <= 0:
            return written_total, 'capped', None
        n = min(caps.batch_size, read_left, write_left)
        placeholders = ', '.join('?' * len(cursor))
        rows = source.query(
            'SELECT * FROM %s WHERE (%s) > (%s) ORDER BY %s LIMIT ?'
            % (spec.name, cmp_cols, placeholders, order),
            tuple(cursor) + (n,))
        caps.rows_read += len(rows)
        if not rows:
            break
        written, kind, msg = _write_rows(target, spec.name, rows, caps, sleep)
        written_total += written
        if kind != 'ok':
            return written_total, kind, msg
        last = rows[-1]
        last_ts = str(last[spec.key])
        cursor = tuple([str(last[spec.key])] + [str(last[c]) for c in spec.pk])
        if len(rows) < n:
            break
    _write_watermark(source, spec.name, last_ts or None, written_total, now)
    return written_total, 'ok', None


def _copy_date(source, target, spec, caps, sleep, now):
    """Copy rows date by date (skip-scan enumerated), watermark per date."""
    wm = read_watermark(source, spec.name)
    max_row = source.query('SELECT MAX(%s) AS m FROM %s' % (spec.key, spec.name))
    caps.rows_read += 1
    max_date = max_row[0]['m'] if max_row else None
    if max_date is None:
        _write_watermark(source, spec.name, wm, 0, now)
        return 0, 'ok', None
    start = wm
    if spec.tail_days and wm:
        tail_start = (datetime.strptime(max_date, '%Y-%m-%d').date()
                      - timedelta(days=spec.tail_days)).isoformat()
        start = min(wm, tail_start)
    dates = list_dates(source, spec.name, spec.key, start)
    written_total = 0
    for day in dates:
        if caps.hit():
            return written_total, 'capped', None
        order = ', '.join(spec.pk) if spec.pk else spec.key
        rows = source.query('SELECT * FROM %s WHERE %s = ? ORDER BY %s'
                            % (spec.name, spec.key, order), (day,))
        caps.rows_read += len(rows)
        written, kind, msg = _write_rows(target, spec.name, rows, caps, sleep)
        written_total += written
        if kind != 'ok':
            return written_total, kind, msg
        # Advance the watermark only after this date's batches succeeded.
        _write_watermark(source, spec.name, day, written, now)
    return written_total, 'ok', None


def _count_table(source, spec):
    """Dry-run: how many rows a real copy would take. Counts only."""
    if spec.strategy == 'full':
        rows = source.query('SELECT COUNT(*) AS n FROM %s' % spec.name)
        return int(rows[0]['n'])
    wm = read_watermark(source, spec.name)
    if spec.strategy == 'id':
        rows = source.query('SELECT COUNT(*) AS n FROM %s WHERE %s > ?'
                            % (spec.name, spec.key), (int(wm) if wm else 0,))
    elif spec.strategy == 'ts':
        rows = source.query('SELECT COUNT(*) AS n FROM %s WHERE %s >= ?'
                            % (spec.name, spec.key), (wm or '',))
    else:  # date: same start as the real copy (watermark or tail start)
        max_row = source.query('SELECT MAX(%s) AS m FROM %s'
                               % (spec.key, spec.name))
        max_date = max_row[0]['m'] if max_row else None
        if max_date is None:
            return 0
        start = wm
        if spec.tail_days and wm:
            tail_start = (datetime.strptime(max_date, '%Y-%m-%d').date()
                          - timedelta(days=spec.tail_days)).isoformat()
            start = min(wm, tail_start)
        rows = source.query('SELECT COUNT(*) AS n FROM %s WHERE %s >= ?'
                            % (spec.name, spec.key), (start or '',))
    return int(rows[0]['n'])


def _copy_table(source, target, spec, caps, sleep, now, dry_run=False):
    """Copy one table. Returns (rows, kind, message); kind is
    'ok' | 'capped' | 'blocked' | 'error'. Dry-run counts only.

    A per-table failure (including a table missing from the source, in
    either the count or the copy) is reported for that table and the
    run continues; only a blocked target stops the run."""
    if spec.needs_index and not _has_index(source, spec.needs_index):
        return 0, 'error', 'missing_index'
    try:
        if dry_run:
            return _count_table(source, spec), 'ok', None
        if spec.strategy == 'full':
            return _copy_full(source, target, spec, caps, sleep, now)
        if spec.strategy == 'id':
            return _copy_id(source, target, spec, caps, sleep, now)
        if spec.strategy == 'ts':
            return _copy_ts(source, target, spec, caps, sleep, now)
        return _copy_date(source, target, spec, caps, sleep, now)
    except Exception as ex:  # noqa: BLE001 - per-table error, run continues
        if _is_blocked_error(ex):
            return 0, 'blocked', 'target_blocked'
        return 0, 'error', redact('%s: %s' % (type(ex).__name__, ex))[:200]


def _raise_alert(source, namespace, session_day, severity, details, now,
                 transport, env):
    """Record a mirror finding on the source and deliver it via the support
    path. Never raises. Returns the send_alert result (or a failure dict).

    SEV3 is recorded but not delivered (the support path only delivers
    SEV1/SEV2); SEV2 is delivered when a channel is configured.
    """
    try:
        from support_agent import append_finding
        from i22_alert import send_alert
    except Exception as ex:  # noqa: BLE001 - alerting must not fail the run
        return {'status': 'alert_import_failed',
                'error': redact(type(ex).__name__)}
    try:
        clean_details = {k: redact(v) if isinstance(v, str) else v
                         for k, v in details.items()}
        res = append_finding(
            source, namespace, DETECTOR, 'mirror-%s' % session_day,
            _now_iso(now), session_day, severity=severity,
            details=clean_details, observation_only=True)
        # append_finding returns only the ids; send_alert needs the full
        # finding (same enrichment the support agent does itself).
        finding = {**res, 'detector': DETECTOR,
                   'correlation_id': 'mirror-%s' % session_day,
                   'session_day': session_day, 'details': clean_details}
        return send_alert(source, namespace, finding, env=env,
                          transport=transport, now=now)
    except Exception as ex:  # noqa: BLE001 - alerting must not fail the run
        return {'status': 'alert_failed',
                'error': redact('%s: %s' % (type(ex).__name__, ex))[:200]}


def run_mirror(source, target, *, now=None, session_day=None,
               source_url=None, target_url=None, source_path=None,
               target_path=None, max_read=DEFAULT_MAX_READ,
               max_write=DEFAULT_MAX_WRITE, batch_size=DEFAULT_BATCH_SIZE,
               deadline_minutes=DEFAULT_DEADLINE_MINUTES, dry_run=False,
               verify=False, tables=None, namespace='paper_v2',
               transport=None, env=None, sleep=time.sleep, alert=True):
    """Run one mirror pass. Returns the summary dict and prints it as one
    JSON line (no secrets). ``source``/``target`` are TursoWrite-like
    objects with ``.query(sql, args)`` and ``.batch([(sql, args)])``.
    """
    now = now or datetime.now(IST)
    if now.tzinfo is None:
        now = now.replace(tzinfo=IST)
    session_day = session_day or now.astimezone(IST).strftime('%Y-%m-%d')
    specs = list(tables) if tables is not None else TABLES
    summary = {'status': 'ok', 'session_day': session_day, 'tables': {},
               'rows_read': 0, 'rows_written': 0, 'capped': False,
               'deadline_hit': False, 'errors': [], 'alert': None,
               'started_at': _now_iso(now), 'finished_at': None,
               'dry_run': bool(dry_run), 'verify': bool(verify)}
    # The deadline measures real elapsed time from the run's start; ``now``
    # is the logical (session) time used for the window and timestamps.
    caps = _Caps(max_read, max_write, batch_size, deadline_minutes,
                 datetime.now(IST))

    def finish():
        summary['finished_at'] = _now_iso(datetime.now(IST))
        summary['rows_read'] = caps.rows_read
        summary['rows_written'] = caps.rows_written
        print(json.dumps(summary))
        return summary

    # -- guards (before any read or write) --
    if source_path is not None and target_path is not None \
            and str(source_path) == str(target_path):
        summary.update(status='refused', reason='source_equals_target')
        return finish()
    ok, reason = check_guard(source_url, target_url)
    if not ok:
        summary.update(status='refused', reason=reason)
        return finish()
    if verify:
        result = verify_mirror(source, target, tables=specs, namespace=namespace)
        summary.update(status=result['status'], tables=result['tables'])
        return finish()
    # The window guards the WRITE job (never copy during market hours,
    # never around 08:30/08:45). A dry run writes nothing anywhere and
    # only issues COUNT(*) reads, so it is exempt: it is the manual
    # diagnostic (and the gate's G7), and must work at any hour.
    if not dry_run and not in_window(now):
        summary.update(status='refused', reason='outside_window')
        return finish()

    # -- source bookkeeping (mirror_state is the mirror's own table).
    # A dry run is side-effect free: it never creates the table either
    # (watermark reads tolerate a missing table and return None).
    if not dry_run:
        try:
            ensure_mirror_state(source)
        except Exception as ex:  # noqa: BLE001 - source unusable, fail the run
            summary.update(status='failed', reason='source_unavailable',
                           errors=[redact(type(ex).__name__)])
            return finish()
    prev = _read_run_row(source)
    prev_failed = bool(prev and prev.get('last_error'))

    # -- target schema (CREATEs only; a blocked target stops the run here) --
    if not dry_run:
        try:
            _, skipped_indexes = ensure_target_schema(target)
            if skipped_indexes:
                summary['ensure_skipped_indexes'] = skipped_indexes
        except Exception as ex:  # noqa: BLE001 - target unusable, fail the run
            if _is_blocked_error(ex):
                summary.update(status='failed', reason='target_blocked',
                               errors=['target_blocked'])
            else:
                summary.update(status='failed', reason='ensure_failed',
                               errors=[redact(
                                   '%s: %s' % (type(ex).__name__, ex))[:200]])
            _write_run_row(source, session_day, 'failed',
                           summary['errors'][0], 0, now)
            if alert:
                summary['alert'] = _raise_alert(
                    source, namespace, session_day,
                    'SEV2' if prev_failed else 'SEV3',
                    {'status': summary['status'], 'reason': summary['reason'],
                     'errors': summary['errors']}, now, transport, env)
            return finish()

    # -- per-table copy --
    def _mark_skipped_from(start):
        for s in specs[start:]:
            summary['tables'].setdefault(
                s.name, {'status': 'skipped', 'rows': 0, 'error': None})

    for idx, spec in enumerate(specs):
        if caps.expired(datetime.now(IST)):
            summary.update(status='incomplete', reason='deadline')
            summary['deadline_hit'] = True
            _mark_skipped_from(idx)
            break
        if caps.hit():
            summary.update(status='incomplete', reason='cap_hit')
            summary['capped'] = True
            _mark_skipped_from(idx)
            break
        rows, kind, msg = _copy_table(source, target, spec, caps, sleep, now,
                                      dry_run=dry_run)
        entry = {'status': 'ok' if kind == 'ok' else
                 ('skipped' if kind == 'capped' else 'error'),
                 'rows': rows, 'error': msg}
        if dry_run:
            entry['would_copy'] = rows
            entry['rows'] = 0
        summary['tables'][spec.name] = entry
        if kind == 'blocked':
            summary.update(status='failed', reason='target_blocked',
                           errors=['target_blocked'])
            _mark_skipped_from(idx + 1)
            break
        if kind == 'error':
            summary['errors'].append('%s: %s' % (spec.name, msg or 'error'))
        if kind == 'capped':
            summary.update(status='incomplete', reason='cap_hit')
            summary['capped'] = True
            _mark_skipped_from(idx + 1)
            break

    if summary['status'] == 'ok' and summary['errors']:
        summary['status'] = 'failed'
        summary['reason'] = 'table_errors'
    # A dry run writes nothing anywhere, not even the __run__ row.
    if not dry_run:
        if summary['status'] == 'ok':
            _write_run_row(source, session_day, 'ok', None,
                           caps.rows_written, now)
        elif summary['status'] == 'incomplete':
            _write_run_row(source, session_day, 'incomplete',
                           summary.get('reason', 'incomplete'),
                           caps.rows_written, now)
        else:  # failed (including a blocked target mid-run)
            _write_run_row(source, session_day, 'failed',
                           summary['errors'][0] if summary['errors']
                           else summary.get('reason', 'failed'),
                           caps.rows_written, now)

    if alert and not dry_run and summary['status'] in ('failed', 'incomplete'):
        summary['alert'] = _raise_alert(
            source, namespace, session_day,
            'SEV2' if prev_failed else 'SEV3',
            {'status': summary['status'], 'reason': summary.get('reason'),
             'errors': summary['errors'][:5],
             'rows_read': caps.rows_read, 'rows_written': caps.rows_written,
             'capped': summary['capped']},
            now, transport, env)
    return finish()


def verify_mirror(source, target, *, tables=None, namespace='paper_v2'):
    """Compare source vs target (manual only, never scheduled).

    Small (``full``) tables compare COUNT(*); large incremental tables
    compare max(key) only, so the check costs one index seek per table
    instead of a full scan. Returns {'status': 'ok'|'mismatch', 'tables': ...}.
    """
    specs = list(tables) if tables is not None else TABLES
    out = {'status': 'ok', 'tables': {}}
    for spec in specs:
        try:
            if spec.strategy == 'full':
                s = source.query('SELECT COUNT(*) AS n FROM %s' % spec.name)
                t = target.query('SELECT COUNT(*) AS n FROM %s' % spec.name)
                match = int(s[0]['n']) == int(t[0]['n'])
                out['tables'][spec.name] = {
                    'status': 'match' if match else 'mismatch',
                    'source_count': int(s[0]['n']),
                    'target_count': int(t[0]['n'])}
            else:
                s = source.query('SELECT MAX(%s) AS m FROM %s'
                                 % (spec.key, spec.name))
                t = target.query('SELECT MAX(%s) AS m FROM %s'
                                 % (spec.key, spec.name))
                match = (s[0]['m'] if s else None) == (t[0]['m'] if t else None)
                out['tables'][spec.name] = {
                    'status': 'match' if match else 'mismatch',
                    'source_max': s[0]['m'] if s else None,
                    'target_max': t[0]['m'] if t else None}
        except Exception as ex:  # noqa: BLE001 - a missing table is a mismatch
            out['tables'][spec.name] = {
                'status': 'mismatch',
                'error': redact(type(ex).__name__)}
        if out['tables'][spec.name]['status'] != 'match':
            out['status'] = 'mismatch'
    return out


def _env_file():
    """The env file db.mjs would read (PAPER_ENV_FILE or the box default)."""
    return Path(os.environ.get('PAPER_ENV_FILE')
                or '/workspace/sahil-fyers-turso/.env')


def _read_env_file(path):
    out = {}
    try:
        for line in Path(path).read_text().splitlines():
            line = line.strip()
            if not line or line.startswith('#') or '=' not in line:
                continue
            key, _, value = line.partition('=')
            out[key.strip()] = value.strip().strip('\'"')
    except OSError:
        pass
    return out


def _effective_source_url(env):
    """The source DB URL the way db.mjs resolves it (env file, else env)."""
    file_vars = _read_env_file(_env_file())
    return (file_vars.get('TURSO_DATABASE_URL')
            or (env or {}).get('TURSO_DATABASE_URL'))


def main(argv=None, env=None):
    """CLI entry point. Returns a process exit code."""
    parser = argparse.ArgumentParser(
        description='Nightly one-way mirror: new DB -> old DB.')
    parser.add_argument('--dry-run', action='store_true',
                        help='print per-table counts, write nothing')
    parser.add_argument('--verify', action='store_true',
                        help='manual only: compare source vs target, no writes')
    parser.add_argument('--source-db', default=None,
                        help='local libSQL file as the source (test/gate only)')
    parser.add_argument('--target-db', default=None,
                        help='local libSQL file as the target (test/gate only)')
    parser.add_argument('--max-read', type=int, default=DEFAULT_MAX_READ)
    parser.add_argument('--max-write', type=int, default=DEFAULT_MAX_WRITE)
    parser.add_argument('--batch-size', type=int, default=DEFAULT_BATCH_SIZE)
    parser.add_argument('--timeout-minutes', type=int,
                        default=DEFAULT_DEADLINE_MINUTES)
    parser.add_argument('--session-day', default=None)
    parser.add_argument('--no-alert', action='store_true',
                        help='do not raise a finding/alert on failure')
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    target_url = env.get('MIRROR_TARGET_DATABASE_URL')
    target_token = env.get('MIRROR_TARGET_AUTH_TOKEN')

    if args.verify:
        if args.target_db:
            target = TursoWrite(test_database=Path(args.target_db))
            target_url = None
        elif target_url and target_token:
            target = TursoWrite(database_url=target_url, auth_token=target_token)
        else:
            print('mirror disabled')
            print(json.dumps({'status': 'disabled',
                              'reason': 'mirror_disabled'}))
            return 0
        source = (TursoWrite(test_database=Path(args.source_db))
                  if args.source_db else TursoWrite())
        result = verify_mirror(source, target)
        print(json.dumps(result))
        return 0 if result['status'] == 'ok' else 1

    if not args.target_db and not (target_url and target_token):
        # Fail closed, no alert spam: the job is a no-op until VVS sets the
        # target credentials on Render.
        print('mirror disabled')
        print(json.dumps({'status': 'disabled', 'reason': 'mirror_disabled'}))
        return 0

    source = (TursoWrite(test_database=Path(args.source_db))
              if args.source_db else TursoWrite())
    target = (TursoWrite(test_database=Path(args.target_db))
              if args.target_db else TursoWrite(
                  database_url=target_url, auth_token=target_token))
    source_url = None if args.source_db else _effective_source_url(env)
    target_url_for_guard = None if args.target_db else target_url
    source_path = Path(args.source_db) if args.source_db else None
    target_path = Path(args.target_db) if args.target_db else None
    summary = run_mirror(
        source, target, session_day=args.session_day,
        source_url=source_url, target_url=target_url_for_guard,
        source_path=source_path, target_path=target_path,
        max_read=args.max_read, max_write=args.max_write,
        batch_size=args.batch_size, deadline_minutes=args.timeout_minutes,
        dry_run=args.dry_run, alert=not args.no_alert, env=env)
    if summary['status'] == 'ok':
        return 0
    if summary['status'] in ('disabled', 'refused'):
        return 0
    if summary['status'] == 'incomplete':
        return 2
    return 1


if __name__ == '__main__':
    raise SystemExit(main())
