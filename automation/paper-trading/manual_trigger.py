"""Manual trigger for missed scheduled routines (Grok-approved spec).

POST /admin/run-job on Render runs one missed routine by hand, for
recovery only (a routine that was missed), never for routine use.

Safety rules (all from the brief):

1. Missed is decided from the database job-run record (render_job_runs
   and paper_job_runs) plus the in-process running state, NEVER from
   /health. A run counts as missed only when its slot has passed, there
   is no ok row and no live running row for today. A 'running' row with
   nothing running in this process and a start older than
   STALE_RUNNING_MINUTES is stale (its process died without finishing)
   and does not block recovery; a recent 'running' row fails closed to
   'already_running'. For routines other than scan, the slot's catch-up
   window must also have passed. Scan is the one exception: its hard
   trigger window closes at 09:10, before its slot+catch-up (09:15),
   so for scan the missed test is slot + the scheduler's own
   scan-retry spacing (15 minutes, SCAN_RETRY_MIN_SPACING) — the
   scheduler starts the scan on its 60-second tick at 08:45, so a
   trigger at 08:45 would pre-empt a run about to start. The scan
   therefore counts as missed only from 09:00. After 09:10 a scan is
   refused with no override.
2. The run is claimed on the scheduler's own job-slot key
   (namespace, job, trade_date) in render_job_runs, as one atomic
   conditional upsert: it wins only when no row exists or the row is
   not 'running'/'ok'. If the claim fails, 409 and nothing runs.
   A manual run and a late scheduled run can never both run: they share
   the process-wide JOB_LOCK, and the scheduler's _manage_jobs takes
   the same lock before starting a job.
3. One job at a time across the service (JOB_LOCK). While any job is
   running, 409.
4. Dependencies first: scan needs sync_history ok for the previous
   trading day; adaptive_eod and revalue need today's EOD ok. A
   missing dependency is refused and named.
5. Refuse on non-trading days (the calendar), when Turso reads are
   blocked (one cheap SELECT 1 probe), or when this process does not
   hold the lease.
6. At most one manual trigger per routine per day (accepted triggers
   are counted from the audit table).
7. dry_run=true returns what would run and why, without running it,
   claiming, or consuming the day's trigger.
8. 202 with a run id at once; the job runs in a background thread.
9. The audit row (routine, time, reason, caller label, result) goes
   to the database and the same line to the Render logs. Never the
   secret in either. Only authenticated decisions are audited: a
   wrong-secret request is refused with 403 and logged to the Render
   logs only, so an unauthenticated request from the internet cannot
   fill the audit table.

Never triggered by hand in v1: retention (deletes data), the Fyers
token refresh/login (429 lockout risk), record_outages (runs on its
own). Scan and preflight only 08:15-09:10. No triggers 09:15-15:30,
and none 08:25-08:35 (token refresh). EOD and later jobs only after
15:30 and before 23:59 the same trading day (same-day recovery only).
Slots and catch-up windows come from the scheduler's own config
(render_schedule.json), never from new hard-coded times — except the
hard windows above, which are Grok's spec.

The secret is the ADMIN_TRIGGER_SECRET env var, set by VVS on Render
only, compared in constant time. When it is not set the endpoint
returns 404 for everyone (fail closed). It is read from the env only,
never from a default in code.

Audit table: paper_manual_trigger_audit, added to schema.sql
(CREATE TABLE IF NOT EXISTS, additive only). It is created on the
live copy DB when `engine.py init` is run against that DB — the
engine worker does NOT run init on start, and the supervisor's
migrate() applies render_schema.sql only, so the table does not
appear by itself on deploy. Until it exists, an accepted trigger
fails closed (503, job not run). Nobody runs anything on the live DB
without VVS's yes; see the report for the creation step.

Tests run only against a local/temp SQLite store and a fake clock.
Never the live Turso DB, Render, or Fyers.
"""
import fcntl
import hashlib
import hmac
import json
import os
from pathlib import Path
import secrets
import threading
import time
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

import render_full_schedule as rfs
import render_jobs as rj
import runtime_mode as rm
import render_schedule as rsch

IST = ZoneInfo('Asia/Kolkata')

SECRET_ENV = 'ADMIN_TRIGGER_SECRET'
SECRET_HEADER = 'X-Admin-Trigger-Secret'

# One-day market-hours override (env-guarded, fail-closed).
# Active ONLY when today's IST date equals MANUAL_TRIGGER_OVERRIDE_DATE
# and the routine is in MANUAL_TRIGGER_OVERRIDE_ROUTINES (intersected
# with ALLOWED_ROUTINES). Still enforces auth, audit, 1/day limit,
# trading-day check, token-refresh block, lease, and dependencies.
OVERRIDE_DATE_ENV = 'MANUAL_TRIGGER_OVERRIDE_DATE'
OVERRIDE_ROUTINES_ENV = 'MANUAL_TRIGGER_OVERRIDE_ROUTINES'
DEFAULT_OVERRIDE_ROUTINES = 'sync_history,scan'
OVERRIDE_LOCK_WAIT_SECONDS = 45.0
OVERRIDE_LOCK_POLL_SECONDS = 1.0
OVERRIDE_LOCK_MAX_RETRIES = 2

# One job at a time across the service (rule 3): the scheduler's
# _manage_jobs and the manual trigger both take this lock before
# starting a job. Process-wide, so it also covers Supervisors built
# without __init__ (tests).
JOB_LOCK = threading.Lock()

# Routines the manual trigger may run (v1). retention deletes data,
# record_outages runs on its own, and the Fyers token refresh/login
# is not a scheduled job at all — none of them is in this set.
ALLOWED_ROUTINES = frozenset({
    'preflight', 'scan', 'scan_finalise', 'eod', 'support',
    'sync_history', 'adaptive_archive', 'adaptive_eod', 'revalue',
    'audit_export', 'realmoney_report',
})

# Weekend catch-up (2 Jan 2027): under the same env-guarded one-day
# override, ONLY these data-completion routines may run on a
# non-trading day, in this order. They load/publish completed-session
# data (sync_history targets the last completed bar, archive_topup
# fills missing archive dates, adaptive_eod dispatches catch-up
# through the last trading day); none of them can fill a trade.
# Scan/eod/preflight etc. stay refused on non-trading days.
WEEKEND_CATCHUP_ROUTINES = frozenset({
    'sync_history', 'adaptive_archive', 'adaptive_eod',
})

# Hard windows from Grok's spec (IST). Scan and preflight share the
# 08:15-09:10 window; everything else follows its slot + catch-up.
SCAN_WINDOW = (dtime(8, 15), dtime(9, 10))
MARKET_BLOCK = (dtime(9, 15), dtime(15, 30))
TOKEN_REFRESH_BLOCK = (dtime(8, 25), dtime(8, 35))
EVENING_FLOOR = dtime(15, 30)
DAY_END = dtime(23, 59)

# A 'running' job row older than this, with nothing running in this
# process, is stale (its process died without finishing) and does
# not block recovery. Younger than this it fails closed to
# 'already_running': the longest job timeout is 20 minutes
# (adaptive_eod), so 30 minutes covers even a full run.
STALE_RUNNING_MINUTES = 30

AUDIT_TABLE = 'paper_manual_trigger_audit'
# Bounds for operator-supplied audit text (authenticated rows only;
# bad-secret requests write no audit row at all). Keeps one request
# from storing unbounded reason/caller text in the audit table.
REASON_MAX_CHARS = 500
CALLER_MAX_CHARS = 100
AUDIT_DDL = (
    'CREATE TABLE IF NOT EXISTS paper_manual_trigger_audit('
    'id INTEGER PRIMARY KEY AUTOINCREMENT,'
    'namespace TEXT NOT NULL,routine TEXT NOT NULL,'
    'trigger_day TEXT NOT NULL,run_id TEXT NOT NULL,'
    'triggered_at TEXT NOT NULL,reason TEXT NOT NULL DEFAULT \'\','
    'caller TEXT NOT NULL DEFAULT \'\',result TEXT NOT NULL,'
    'detail_json TEXT NOT NULL DEFAULT \'{}\')')
AUDIT_INDEX_DDL = (
    'CREATE INDEX IF NOT EXISTS paper_manual_trigger_audit_day_idx '
    'ON paper_manual_trigger_audit(namespace,routine,trigger_day)')


def ensure_audit_table(store):
    """Create the audit table (and index) if missing. Tests use this
    on a temp store; production creation is via schema.sql and
    `engine.py init` (see the module docstring)."""
    store.execute(AUDIT_DDL)
    store.execute(AUDIT_INDEX_DDL)
    return True



def _is_missing_table_error(exc):
    """True when an exception indicates a missing SQLite/Turso table."""
    return 'no such table' in str(exc or '').lower()


def _override_active(routine, day, env=None):
    """True only when today's IST date matches MANUAL_TRIGGER_OVERRIDE_DATE
    and the routine is permitted by MANUAL_TRIGGER_OVERRIDE_ROUTINES
    (default 'sync_history,scan'), intersected with ALLOWED_ROUTINES.
    Unset, empty, or mismatched env fails closed (False)."""
    env = os.environ if env is None else env
    raw_date = (env.get(OVERRIDE_DATE_ENV) or '').strip()
    if not raw_date or raw_date != day.isoformat():
        return False
    raw_routines = (env.get(OVERRIDE_ROUTINES_ENV) or '').strip()
    if not raw_routines:
        raw_routines = DEFAULT_OVERRIDE_ROUTINES
    allowed = {r.strip() for r in raw_routines.split(',') if r.strip()}
    allowed &= ALLOWED_ROUTINES
    return routine in allowed


def _engine_lock_path():
    return rm.state_path(Path(__file__).resolve().parent, 'engine.lock')


def _wait_for_engine_lock_free(timeout_s=OVERRIDE_LOCK_WAIT_SECONDS,
                               poll_s=OVERRIDE_LOCK_POLL_SECONDS,
                               lock_path=None, sleep=time.sleep):
    """Poll engine.lock non-blocking until free or timeout_s elapses.

    Returns True when the lock was observed free, False on timeout.
    The monitor worker holds engine.lock only during each ~2-5 s poll
    cycle and releases it between 30 s polls, so waiting up to 45 s
    lets a manual override job start cleanly without pausing or
    restarting the worker."""
    path = lock_path if lock_path is not None else _engine_lock_path()
    deadline = time.monotonic() + max(0.0, float(timeout_s))
    while True:
        try:
            with open(path, 'a+') as fh:
                try:
                    fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except BlockingIOError:
                    pass
                else:
                    try:
                        fcntl.flock(fh, fcntl.LOCK_UN)
                    except Exception:
                        pass
                    return True
        except Exception:
            return True
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return False
        sleep(min(float(poll_s), remaining))

def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def _parse_started_at(value):
    """A stored UTC ISO timestamp as an aware datetime, or None.

    Naive values are UTC (the render store's convention); aware
    values convert from their own offset. Unparseable values are
    None, never a made-up time."""
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def _running_is_live(row, now):
    """True when a 'running' job row may still be a live run.

    A row with an unparseable start fails closed to live. A row
    started within STALE_RUNNING_MINUTES is live; older is stale."""
    if not row or row.get('status') != 'running':
        return False
    started = _parse_started_at(row.get('started_at'))
    if started is None:
        return True
    return now - started < timedelta(minutes=STALE_RUNNING_MINUTES)


def previous_trading_day(day, config, limit=10):
    """The latest trading day before `day`, or None.

    Walks back over the calendar (config.json via
    render_full_schedule.is_trading_day_config, no engine import).
    Bounded so a broken calendar cannot loop forever."""
    d = day - timedelta(days=1)
    for _ in range(limit):
        if rfs.is_trading_day_config(d, config):
            return d
        d -= timedelta(days=1)
    return None


def _job_row(store, namespace, job, trade_date):
    """(render_job_runs row, paper_job_runs row) for a job today.

    Read errors RAISE (fail closed): decide() turns them into a
    'job_record_unreadable' refusal. Swallowing them into
    (None, None) would make an unreadable record look like a missed
    run and could re-run a job that already ran."""
    rows = store.execute(
        'SELECT namespace, job, trade_date, status, started_at,'
        ' finished_at, error_code FROM render_job_runs'
        ' WHERE namespace=? AND job=? AND trade_date=?',
        (namespace, job, trade_date))
    render_row = rows[0] if rows else None
    rows = store.execute(
        'SELECT status, started_at, finished_at, exit_code'
        ' FROM paper_job_runs'
        ' WHERE namespace=? AND job=? AND session_day=?',
        (namespace, job, trade_date))
    paper_row = rows[0] if rows else None
    return render_row, paper_row


def _routine_window(job, catch_up_minutes, now):
    """(opens_at, closes_at) for a routine's manual trigger window.

    Slots come from the scheduler's own config: the job's slot today
    plus catch_up_minutes, except scan/preflight whose hard window
    is 08:15-09:10. EOD and later jobs open at their slot + catch-up
    (never before 15:30) and close at 23:59 the same trading day.
    None when the job has no slot today."""
    slot = rfs._slot_today(job, now.date())
    if slot is None:
        return None
    if job.get('name') in ('scan', 'preflight'):
        opens = datetime.combine(now.date(), SCAN_WINDOW[0], tzinfo=IST)
        closes = datetime.combine(now.date(), SCAN_WINDOW[1], tzinfo=IST)
        return opens, closes
    if job.get('name') == 'scan_finalise':
        # WP-3: manual finalise recovery only before market open;
        # the market-hours block still applies from 09:15.
        return slot, datetime.combine(
            now.date(), MARKET_BLOCK[0], tzinfo=IST)
    opens = slot + timedelta(minutes=catch_up_minutes)
    floor = datetime.combine(now.date(), EVENING_FLOOR, tzinfo=IST)
    if opens < floor:
        opens = floor
    closes = datetime.combine(now.date(), DAY_END, tzinfo=IST)
    return opens, closes


def _in_window(now, window):
    opens, closes = window
    return opens <= now <= closes


def _turso_blocked(store):
    """True when Turso reads are blocked: one cheap SELECT 1 probe.

    A probe failure (any exception) means blocked. A missing store
    (bare test supervisor without one) also fails closed."""
    if store is None:
        return True
    try:
        store.execute('SELECT 1 AS x')
    except Exception:
        return True
    return False


def _sync_settled_today(store, namespace, day, now):
    """True when today's sync_history finished ok or partial and is
    not still running (weekend catch-up sequence gate). A partial
    sync still loaded most bars; the adaptive freshness gate, not
    this check, decides whether the data is complete enough."""
    try:
        r_row, p_row = _job_row(store, namespace, 'sync_history',
                                day.isoformat())
    except Exception:
        return False
    if _running_is_live(r_row, now) or _running_is_live(p_row, now):
        return False
    return any(row and row.get('status') in ('ok', 'partial')
               for row in (r_row, p_row))


def _missing_dependency(store, namespace, routine, day, config, now,
                        override_active=False, weekend_catchup=False):
    """The missing dependency's name, or None when all are met.

    Scan needs sync_history ok for the previous trading day;
    adaptive_eod and revalue need today's EOD ok. Checked in both
    job tables (a job that finished through either path counts).
    WP-3/JM-3: a sync_history that completed ok TODAY also satisfies
    the scan dependency — in the morning that can only be a manual
    recovery sync (it syncs the previous completed bar), and the
    manual scan after it must not be refused."""
    if routine in ('scan', 'scan_finalise'):
        prev = previous_trading_day(day, config)
        if prev is None:
            return 'no_previous_trading_day'
        if rfs.job_completed_today(
                store, namespace, 'sync_history', prev.isoformat()):
            return None
        if rfs.job_completed_today(
                store, namespace, 'sync_history', day.isoformat()):
            return None
        if override_active:
            try:
                r_row, p_row = _job_row(
                    store, namespace, 'sync_history', day.isoformat())
            except Exception:
                r_row, p_row = None, None
            if not (_running_is_live(r_row, now)
                    or _running_is_live(p_row, now)):
                if (r_row and r_row.get('status') == 'partial') or \
                        (p_row and p_row.get('status') == 'partial'):
                    return None
        return 'sync_history_not_ok_for_%s' % prev.isoformat()
    if weekend_catchup and routine in ('adaptive_archive',
                                        'adaptive_eod'):
        # No EOD runs on a non-trading day; the sequence gate is
        # today's catch-up sync_history instead (W1 before W2/W3).
        if not _sync_settled_today(store, namespace, day, now):
            return 'sync_history_not_settled_today'
        return None
    if routine in ('adaptive_eod', 'revalue'):
        if not rfs.job_completed_today(
                store, namespace, 'eod', day.isoformat()):
            return 'eod_not_ok_today'
        return None
    return None


def _triggers_today(store, namespace, routine, trade_date,
                    evening_sync=False):
    """Accepted manual triggers for a routine today (count).

    Rows with result 'dry_run' or 'refused:*' do not count: a probe
    or a refusal never consumes the day's trigger. An accepted row
    counts even before its job finishes (its result is updated to
    the job outcome when the run settles). A missing audit table
    raises — the caller turns that into a refusal, never a run."""
    rows = store.execute(
        'SELECT COUNT(*) AS n FROM %s'
        ' WHERE namespace=? AND routine=? AND trigger_day=?'
        ' AND result != ? AND result NOT LIKE ?'
        % AUDIT_TABLE,
        (namespace, routine, trade_date, 'dry_run', 'refused%'))
    n = int(rows[0]['n']) if rows else 0
    if n and evening_sync:
        # A morning recovery sync recovers the PREVIOUS trading day;
        # it must not use up the evening sync's one manual trigger.
        n -= _morning_recovery_triggers(store, namespace, routine,
                                        trade_date)
    return max(n, 0)


def _morning_recovery_triggers(store, namespace, routine, trade_date):
    """Accepted triggers today that were morning recovery syncs:
    detail_json.morning_recovery_sync true (written since the 1 Jan
    2027 fix), or triggered before 16:00 IST that day (a sync before
    the completed-bar cutoff can only load the previous bar)."""
    rows = store.execute(
        'SELECT triggered_at, detail_json FROM %s'
        ' WHERE namespace=? AND routine=? AND trigger_day=?'
        ' AND result != ? AND result NOT LIKE ?'
        % AUDIT_TABLE,
        (namespace, routine, trade_date, 'dry_run', 'refused%'))
    count = 0
    for r in rows or []:
        try:
            d = json.loads(r.get('detail_json') or '{}')
        except Exception:
            d = {}
        if isinstance(d, dict) and d.get('morning_recovery_sync'):
            count += 1
            continue
        at = rfs._parse_ts(r.get('triggered_at'))
        try:
            day = datetime.strptime(str(trade_date), '%Y-%m-%d').date()
        except ValueError:
            continue
        if at is not None and at.date() == day and \
                at.time() < rfs.SYNC_EVENING_CUTOFF:
            count += 1
    return count


def decide(sup, routine, now=None, lock_held=False,
           auto_create_audit=False):
    """Would a manual trigger for `routine` run now?

    Pure decision (only reads): the same checks the real trigger
    runs, in order, so dry_run and the real path can never disagree.
    `lock_held` True means the caller already holds JOB_LOCK (the
    real path, which acquires it before deciding); otherwise a held
    lock is reported as 'already_running'. Returns {ok, reason,
    detail, job, slot, window}. `reason` is 'missed' when ok. Never
    raises: a store failure is a refusal, never a run."""
    now = (now or datetime.now(IST)).astimezone(IST)
    day = now.date()
    store = getattr(sup, 'store', None)
    namespace = getattr(sup, 'namespace', None)
    config = getattr(sup, 'config', None) or {}
    detail = {}
    try:
        schedule = rsch.load_schedule(mode=getattr(sup, 'mode', 'live'))
    except Exception:
        return {'ok': False, 'reason': 'schedule_unavailable',
                'detail': detail, 'job': None, 'slot': None,
                'window': None}
    catch_up = schedule.get('catch_up_minutes',
                            rsch.DEFAULT_CATCH_UP_MINUTES)
    job = next((j for j in schedule.get('jobs', [])
                if j.get('name') == routine), None)
    if job is None or routine not in ALLOWED_ROUTINES:
        return {'ok': False, 'reason': 'routine_not_allowed',
                'detail': detail, 'job': None, 'slot': None,
                'window': None}
    if not job.get('enabled', True):
        # A disabled job never runs by hand either. Checked here,
        # not left to the schedule loader's filtering, so decide()
        # stays correct whatever schedule shape it is handed.
        return {'ok': False, 'reason': 'job_disabled',
                'detail': detail, 'job': job, 'slot': None,
                'window': None}
    detail['slot'] = None
    slot = rfs._slot_today(job, day)
    if slot is not None:
        detail['slot'] = slot.isoformat()
    window = _routine_window(job, catch_up, now)
    # WP-3/JM-3: morning recovery sync. When yesterday's sync_history
    # did not finish ok, it may be triggered by hand in the scan
    # window (08:15-09:10) so the scan dependency can be met; the
    # evening slot/missed rules below are bypassed for that case
    # only. Every other gate (market/token/lease/audit/1-per-day)
    # still applies.
    morning_recovery_sync = False
    recovery_day = None
    stale_bars_fallback = False
    if routine == 'sync_history' and \
            SCAN_WINDOW[0] <= now.time() <= SCAN_WINDOW[1]:
        prev = previous_trading_day(day, config)
        if prev is not None:
            try:
                prev_done = rfs.sync_history_done_for_day(
                    store, namespace, prev.isoformat())
            except Exception:
                prev_done = True  # fail closed: no recovery on bad read
            if not prev_done:
                morning_recovery_sync = True
            else:
                # Any-morning fallback: the previous trading day's
                # sync record says ok, but the stored bars stop before
                # that day, so its bar was never stored.
                last_bar = rfs.last_stored_bar(store)
                if last_bar is not None and last_bar < prev.isoformat():
                    morning_recovery_sync = True
                    stale_bars_fallback = True
            if morning_recovery_sync:
                recovery_day = prev.isoformat()
                window = (datetime.combine(day, SCAN_WINDOW[0], tzinfo=IST),
                          datetime.combine(day, SCAN_WINDOW[1], tzinfo=IST))
    override_active = _override_active(routine, day)
    if override_active:
        detail['market_hours_override'] = True
        detail['override_date'] = day.isoformat()
        window = (datetime.combine(day, dtime(0, 0), tzinfo=IST),
                  datetime.combine(day, DAY_END, tzinfo=IST))
    detail['window_open'] = window[0].isoformat() if window else None
    detail['window_close'] = window[1].isoformat() if window else None
    # The decision result is JSON (HTTP payload, audit detail_json),
    # so slot/window travel as ISO strings, never datetimes.
    window_iso = ([window[0].isoformat(), window[1].isoformat()]
                  if window else None)
    trading_day = rfs.is_trading_day_config(day, config)
    weekend_catchup = bool(override_active and not trading_day
                           and routine in WEEKEND_CATCHUP_ROUTINES)
    if weekend_catchup:
        detail['weekend_catchup'] = True
        prev = previous_trading_day(day, config)
        detail['catchup_through'] = prev.isoformat() if prev else None
        if prev is None:
            return {'ok': False, 'reason': 'no_previous_trading_day',
                    'detail': detail, 'job': job,
                    'slot': detail['slot'], 'window': window_iso}
    if not trading_day and not weekend_catchup:
        return {'ok': False, 'reason': 'non_trading_day',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    t = now.time()
    if not override_active and MARKET_BLOCK[0] <= t < MARKET_BLOCK[1]:
        return {'ok': False, 'reason': 'market_hours',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if TOKEN_REFRESH_BLOCK[0] <= t < TOKEN_REFRESH_BLOCK[1]:
        return {'ok': False, 'reason': 'token_refresh_window',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if not override_active and (window is None or not _in_window(now, window)):
        return {'ok': False, 'reason': 'wrong_window',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if not lock_held and JOB_LOCK.locked():
        # A job is running in this process (the scheduler's run or
        # another manual trigger). The real path holds the lock
        # already when it calls decide(), so it passes lock_held
        # and skips this check; a dry run peeks instead.
        return {'ok': False, 'reason': 'already_running',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if _turso_blocked(store):
        return {'ok': False, 'reason': 'turso_blocked',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if not getattr(sup, 'lease_held', False):
        return {'ok': False, 'reason': 'no_lease',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    # Missed: slot passed, no ok row, no live running row. The
    # catch-up window must also have passed, except for scan (its
    # hard window closes at 09:10, before slot+catch-up at 09:15).
    # Scan instead waits out the scheduler's own scan-retry spacing
    # (SCAN_RETRY_MIN_SPACING, 15 minutes, from render_full_schedule):
    # the scheduler starts the scan on its 60-second tick at 08:45,
    # so a trigger at 08:45 would pre-empt a run that is about to
    # start. The scan therefore counts as missed only from 09:00,
    # leaving a real 09:00-09:10 recovery window. `slot` here is the
    # datetime from above; detail['slot'] is the same value as an
    # ISO string for the JSON result.
    if not override_active:
        if not morning_recovery_sync and (slot is None or now < slot):
            return {'ok': False, 'reason': 'not_missed',
                    'detail': detail, 'job': job, 'slot': detail['slot'],
                    'window': window_iso}
        if morning_recovery_sync:
            detail['morning_recovery_sync'] = True
            detail['recovery_day'] = recovery_day
            if stale_bars_fallback:
                detail['stale_bars_fallback'] = True
        elif routine == 'scan_finalise':
            pass  # missed from its 09:10 slot; window closes 09:15
        elif routine == 'scan':
            missed_after = slot + rfs.SCAN_RETRY_MIN_SPACING
            detail['missed_after'] = missed_after.isoformat()
            if now < missed_after:
                return {'ok': False, 'reason': 'not_missed',
                        'detail': detail, 'job': job,
                        'slot': detail['slot'], 'window': window_iso}
        elif now < slot + timedelta(minutes=catch_up):
            return {'ok': False, 'reason': 'not_missed',
                    'detail': detail, 'job': job, 'slot': detail['slot'],
                    'window': window_iso}
    trade_date = day.isoformat()
    try:
        render_row, paper_row = _job_row(store, namespace, routine,
                                         trade_date)
    except Exception:
        return {'ok': False, 'reason': 'job_record_unreadable',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    ran_render = bool(render_row and render_row.get('status') == 'ok')
    ran_paper = bool(paper_row and paper_row.get('status') == 'ok')
    if routine == 'sync_history' and not morning_recovery_sync:
        # A legacy morning recovery stamped on today (ok, finished
        # before 16:00) did not load today's bar: today's evening
        # sync has not run.
        if ran_render and rfs.sync_row_is_morning_recovery(
                render_row, trade_date):
            ran_render = False
        if ran_paper and rfs.sync_row_is_morning_recovery(
                paper_row, trade_date):
            ran_paper = False
    if ran_render or ran_paper:
        return {'ok': False, 'reason': 'already_ran',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    if _running_is_live(render_row, now) or \
            _running_is_live(paper_row, now):
        return {'ok': False, 'reason': 'already_running',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    missing = _missing_dependency(store, namespace, routine, day,
                                  config, now,
                                  override_active=override_active,
                                  weekend_catchup=weekend_catchup)
    if missing is not None:
        detail['missing_dependency'] = missing
        return {'ok': False, 'reason': 'missing_dependency',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    evening_sync = routine == 'sync_history' and not morning_recovery_sync
    try:
        used = _triggers_today(store, namespace, routine, trade_date,
                               evening_sync=evening_sync)
    except Exception as ex:
        if auto_create_audit and _is_missing_table_error(ex):
            try:
                ensure_audit_table(store)
                print('manual_trigger audit_table=created table=%s'
                      % AUDIT_TABLE, flush=True)
                detail['audit_table_created'] = True
                used = _triggers_today(
                    store, namespace, routine, trade_date,
                    evening_sync=evening_sync)
            except Exception:
                return {'ok': False, 'reason': 'audit_unavailable',
                        'detail': detail, 'job': job,
                        'slot': detail['slot'], 'window': window_iso}
        else:
            return {'ok': False, 'reason': 'audit_unavailable',
                    'detail': detail, 'job': job,
                    'slot': detail['slot'], 'window': window_iso}
    if used >= 1:
        return {'ok': False, 'reason': 'already_triggered_today',
                'detail': detail, 'job': job, 'slot': detail['slot'],
                'window': window_iso}
    effective_job = job
    if override_active and routine == 'scan':
        # During the one-day market-hours override, sync_history runs
        # first; strip --sync so scan reads stored bars directly
        # (0 Fyers calls, preserves 08:15 reference feeds).
        effective_job = dict(job)
        effective_job['args'] = [a for a in (job.get('args') or [])
                                 if a != '--sync']
        detail['override_scan_no_sync'] = True
    detail['missing_dependency'] = None
    return {'ok': True,
            'reason': 'market_hours_override' if override_active else 'missed',
            'detail': detail,
            'job': effective_job, 'slot': detail['slot'],
            'window': window_iso}


def claim_slot(store, namespace, job_name, trade_date, now,
               allow_ok=False, allow_legacy_morning=False):
    """Atomically claim the scheduler's job-slot key for a manual run.

    One conditional upsert on render_job_runs: it wins only when no
    row exists or the row is not 'running'/'ok'. A stale 'running'
    row (started over STALE_RUNNING_MINUTES ago, nothing running in
    this process — the caller holds JOB_LOCK) is first reset to
    'error' so the claim can take it over. Returns (claimed,
    prior_status). prior_status is None when no row existed; the
    caller needs it to roll the claim back if the audit write fails.
    Never raises: a store failure is (False, None)."""
    prior = None
    try:
        rows = store.execute(
            'SELECT status, started_at, finished_at FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            (namespace, job_name, trade_date))
        if rows:
            prior = rows[0].get('status')
    except Exception:
        return False, None
    try:
        cutoff = (datetime.now(timezone.utc)
                  - timedelta(minutes=STALE_RUNNING_MINUTES)).strftime(
                      '%Y-%m-%dT%H:%M:%S')
        store.execute(
            'UPDATE render_job_runs SET status=?, error_code=?'
            ' WHERE namespace=? AND job=? AND trade_date=?'
            " AND status='running' AND started_at IS NOT NULL"
            ' AND started_at < ?',
            ('error', 'stale_running_takeover', namespace, job_name,
             trade_date, cutoff))
        condition = (
            " WHERE render_job_runs.status != 'running'" if allow_ok
            else " WHERE render_job_runs.status NOT IN ('running', 'ok')")
        extra = ()
        if (allow_legacy_morning and not allow_ok
                and job_name == 'sync_history' and rows
                and rfs.sync_row_is_morning_recovery(rows[0], trade_date)):
            # Same legacy-row predicate as decide(): a pre-fix morning
            # recovery ok row did not load this day's bar. Match the
            # exact row read above so the upsert stays atomic and
            # never takes a running row or a genuine evening ok row.
            seen = rows[0]
            parts = ["render_job_runs.status='ok'"]
            args = []
            for col in ('started_at', 'finished_at'):
                if seen.get(col) is None:
                    parts.append('render_job_runs.%s IS NULL' % col)
                else:
                    parts.append('render_job_runs.%s=?' % col)
                    args.append(seen.get(col))
            condition += " OR (" + " AND ".join(parts) + ")"
            extra = tuple(args)
        n = store.affected_rows(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            ' status, started_at, finished_at, error_code)'
            ' VALUES(?, ?, ?, ?, ?, NULL, NULL)'
            ' ON CONFLICT(namespace, job, trade_date) DO UPDATE SET'
            " status='running', started_at=excluded.started_at,"
            ' finished_at=NULL, error_code=NULL'
            + condition,
            (namespace, job_name, trade_date, 'running', _now_iso())
            + extra)
    except Exception:
        return False, prior
    return n == 1, prior


def rollback_claim(store, namespace, job_name, trade_date,
                   prior_status):
    """Undo a claim (the audit write failed after claiming).

    Restores the prior status, or deletes the row when none existed.
    Best-effort: never raises."""
    try:
        if prior_status is None:
            store.execute(
                'DELETE FROM render_job_runs'
                ' WHERE namespace=? AND job=? AND trade_date=?',
                (namespace, job_name, trade_date))
        else:
            store.execute(
                'UPDATE render_job_runs SET status=?'
                ' WHERE namespace=? AND job=? AND trade_date=?',
                (prior_status, namespace, job_name, trade_date))
    except Exception:
        pass


def write_audit(store, namespace, routine, trade_date, run_id,
                reason, caller, result, detail=None):
    """Write one audit row. Returns the row id.

    Raises when the table is missing or the store fails: the caller
    turns that into a refusal (accepted path) or ignores it
    (best-effort refusal/dry-run rows). Never includes the secret.
    reason/caller are truncated to REASON_MAX_CHARS /
    CALLER_MAX_CHARS so authenticated rows stay bounded."""
    reason = str(reason or '')[:REASON_MAX_CHARS]
    caller = str(caller or '')[:CALLER_MAX_CHARS]
    rows = store.execute(
        'INSERT INTO %s(namespace, routine, trigger_day, run_id,'
        ' triggered_at, reason, caller, result, detail_json)'
        ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?)'
        ' RETURNING id' % AUDIT_TABLE,
        (namespace, routine, trade_date, run_id, _now_iso(), reason,
         caller, result, json.dumps(detail or {})))
    if rows:
        return rows[0].get('id')
    got = store.execute('SELECT MAX(id) AS m FROM %s' % AUDIT_TABLE)
    return got[0]['m'] if got else None


def update_audit_result(store, audit_id, result, detail=None):
    """Set an audit row's result (the job outcome, when it settles).

    Best-effort: never raises."""
    try:
        store.execute(
            'UPDATE %s SET result=?, detail_json=? WHERE id=?'
            % AUDIT_TABLE,
            (result, json.dumps(detail or {}), audit_id))
    except Exception:
        pass


def _audit_best_effort(store, namespace, routine, trade_date, run_id,
                       reason, caller, result, detail=None):
    """An audit row that must never break the response."""
    if store is None:
        return None
    try:
        return write_audit(store, namespace, routine, trade_date,
                           run_id, reason, caller, result, detail)
    except Exception:
        return None


def new_run_id(routine, trade_date):
    """A run id for the 202 response and the audit row."""
    return 'manual-%s-%s-%s' % (
        routine, trade_date.replace('-', ''), secrets.token_hex(4))


def _background_run(sup, job, routine, trade_date, run_id, audit_id,
                    now, override_active=False, record_day=None,
                    audit_detail=None):
    """Run the job the way the scheduler runs it, then settle up.

    Calls the supervisor's _run_job_sync — the same function the
    scheduler calls — with the trigger's own `now`, so the run is
    recorded for the trigger's day (not the clock time when the
    thread happens to start), exactly like a scheduled run. Updates
    the audit row with the job outcome, releases JOB_LOCK, and logs
    one line (never the secret). Always releases the lock, even on
    error."""
    try:
        max_tries = (1 + OVERRIDE_LOCK_MAX_RETRIES) if override_active else 1
        outcome = 'ok'
        for attempt in range(max_tries):
            if override_active:
                _wait_for_engine_lock_free()
            if record_day and record_day != trade_date:
                sup._run_job_sync(job, now, record_day=record_day)
            else:
                sup._run_job_sync(job, now)
            try:
                last = rfs._last_job_status(
                    sup.store, sup.namespace, routine,
                    record_day or trade_date)
                outcome = (last or {}).get('status') or 'ok'
            except Exception:
                outcome = 'ok'
            if not override_active or outcome != 'retry':
                break
            if attempt + 1 < max_tries:
                print('manual_trigger routine=%s run_id=%s'
                      ' lock_retry=%d' % (routine, run_id, attempt + 1),
                      flush=True)
        if audit_id is not None:
            settled = {'run_id': run_id}
            settled.update(audit_detail or {})
            update_audit_result(sup.store, audit_id, outcome, settled)
        print('manual_trigger routine=%s run_id=%s result=%s'
              % (routine, run_id, outcome), flush=True)
    except Exception as ex:
        if audit_id is not None:
            update_audit_result(sup.store, audit_id, 'error',
                                {'run_id': run_id,
                                 'error': type(ex).__name__})
        print('manual_trigger routine=%s run_id=%s result=error %s'
              % (routine, run_id, type(ex).__name__), flush=True)
    finally:
        try:
            JOB_LOCK.release()
        except Exception:
            pass


def trigger(sup, routine, reason='', caller='manual', dry_run=False,
            now=None):
    """Handle one manual trigger request (after authentication).

    Returns {http_status, payload, thread}: thread is the background
    job thread for an accepted trigger (tests join it), else None.
    Never raises: every failure is a status + reason."""
    now = (now or datetime.now(IST)).astimezone(IST)
    day = now.date()
    trade_date = day.isoformat()
    store = getattr(sup, 'store', None)
    namespace = getattr(sup, 'namespace', None)
    run_id = new_run_id(routine, trade_date)
    # Bound operator text once, here, so audit rows and the log
    # line below both stay bounded (write_audit truncates too).
    reason = str(reason or '')[:REASON_MAX_CHARS]
    caller = str(caller or '')[:CALLER_MAX_CHARS]
    if dry_run:
        decision = decide(sup, routine, now=now)
        _audit_best_effort(store, namespace, routine, trade_date,
                           run_id, reason, caller, 'dry_run',
                           {'would_run': decision['ok'],
                            'reason': decision['reason']})
        return {'http_status': 200,
                'payload': {'status': 'dry_run', 'routine': routine,
                            'would_run': decision['ok'],
                            'reason': decision['reason'],
                            'detail': decision['detail']},
                'thread': None}
    # One job at a time: take the lock before deciding, so the
    # decision and the claim are serialised against the scheduler.
    # `started` tracks whether the background thread owns the lock
    # now: the finally below releases it on every path except the
    # accepted one, where _background_run releases it when the job
    # settles.
    started = False
    if not JOB_LOCK.acquire(blocking=False):
        _audit_best_effort(store, namespace, routine, trade_date,
                           run_id, reason, caller,
                           'refused:already_running', {})
        return {'http_status': 409,
                'payload': {'status': 'refused',
                            'reason': 'already_running',
                            'routine': routine},
                'thread': None}
    try:
        decision = decide(sup, routine, now=now, lock_held=True,
                          auto_create_audit=True)
        if not decision['ok']:
            _audit_best_effort(store, namespace, routine, trade_date,
                               run_id, reason, caller,
                               'refused:' + decision['reason'],
                               decision['detail'])
            # A missing audit table is a service failure (503), not
            # a state conflict: the trigger cannot be audited.
            status = 503 if decision['reason'] == 'audit_unavailable' \
                else 409
            return {'http_status': status,
                    'payload': {'status': 'refused',
                                'reason': decision['reason'],
                                'routine': routine,
                                'detail': decision['detail']},
                    'thread': None}
        job = decision['job']
        ddetail = decision.get('detail') or {}
        # A morning recovery sync is recorded and claimed on the
        # previous trading day whose bar it loads, so it never
        # satisfies today's evening sync_history slot.
        record_day = trade_date
        if routine == 'sync_history' and \
                ddetail.get('morning_recovery_sync') and \
                ddetail.get('recovery_day'):
            record_day = ddetail['recovery_day']
        claimed, prior = claim_slot(
            store, namespace, routine, record_day, now,
            allow_ok=bool(ddetail.get('stale_bars_fallback')),
            allow_legacy_morning=(routine == 'sync_history'))
        if not claimed:
            _audit_best_effort(store, namespace, routine, trade_date,
                               run_id, reason, caller,
                               'refused:claim_failed', {})
            return {'http_status': 409,
                    'payload': {'status': 'refused',
                                'reason': 'claim_failed',
                                'routine': routine},
                    'thread': None}
        try:
            accepted_detail = {'reason': decision['reason']}
            if record_day != trade_date:
                accepted_detail['morning_recovery_sync'] = True
                accepted_detail['recovery_day'] = record_day
            audit_id = write_audit(store, namespace, routine,
                                   trade_date, run_id, reason, caller,
                                   'accepted', accepted_detail)
        except Exception:
            # The accepted trigger has no audit marker: roll the
            # claim back and refuse rather than run unaudited.
            rollback_claim(store, namespace, routine, record_day,
                           prior)
            return {'http_status': 503,
                    'payload': {'status': 'error',
                                'reason': 'audit_unavailable',
                                'routine': routine},
                    'thread': None}
        print('manual_trigger routine=%s run_id=%s result=accepted'
              ' caller=%s' % (routine, run_id, caller), flush=True)
        override_active = bool(
            (decision.get('detail') or {}).get('market_hours_override'))
        thread = threading.Thread(
            target=_background_run,
            args=(sup, job, routine, trade_date, run_id, audit_id,
                  now, override_active),
            kwargs={'record_day': record_day,
                    'audit_detail': (accepted_detail
                                     if record_day != trade_date
                                     else None)},
            daemon=True)
        try:
            sup._job_thread = thread
        except Exception:
            pass
        try:
            thread.start()
        except Exception:
            # The thread never started: roll everything back.
            rollback_claim(store, namespace, routine, record_day,
                           prior)
            update_audit_result(store, audit_id, 'error',
                                {'run_id': run_id,
                                 'error': 'thread_start_failed'})
            return {'http_status': 503,
                    'payload': {'status': 'error',
                                'reason': 'thread_start_failed',
                                'routine': routine},
                    'thread': None}
        started = True
        return {'http_status': 202,
                'payload': {'status': 'accepted', 'run_id': run_id,
                            'routine': routine,
                            'trigger_day': trade_date,
                            'dry_run': False},
                'thread': thread}
    finally:
        if not started:
            try:
                JOB_LOCK.release()
            except Exception:
                pass


def check_secret(provided):
    """True when the request carries the admin trigger secret.

    The secret comes from the ADMIN_TRIGGER_SECRET env var only.
    When it is not set, nothing is accepted (fail closed) — the
    caller returns 404 instead. Constant-time comparison."""
    expected = os.environ.get(SECRET_ENV) or ''
    if not expected:
        return False
    if not provided:
        return False
    try:
        return hmac.compare_digest(provided, expected)
    except Exception:
        return False


def secret_configured():
    """True when ADMIN_TRIGGER_SECRET is set (non-empty)."""
    return bool(os.environ.get(SECRET_ENV))


def handle_run_job(sup, body, secret_header):
    """The POST /admin/run-job handler (after routing).

    Returns (http_status, payload). Never raises. When the secret
    env var is not set the endpoint returns 404 for everyone (fail
    closed); a wrong secret is 403. The secret is never logged or
    stored."""
    try:
        if not secret_configured():
            return 404, {'status': 'not_found'}
        if not check_secret(secret_header):
            # A wrong secret is refused with 403 and logged to the
            # Render logs ONLY — never an audit row. An
            # unauthenticated request from the internet must not be
            # able to fill the audit table. The log line is a fixed
            # string: the routine and caller come from the request
            # body, so they are never written anywhere (no secret,
            # no attacker-controlled text in the log or the DB).
            print('manual_trigger result=refused reason=bad_secret',
                  flush=True)
            return 403, {'status': 'forbidden',
                         'reason': 'bad_secret'}
        if not isinstance(body, dict):
            return 400, {'status': 'error', 'reason': 'bad_request'}
        routine = body.get('routine')
        if not routine or not isinstance(routine, str):
            return 400, {'status': 'error', 'reason': 'bad_request'}
        result = trigger(
            sup, routine,
            reason=str(body.get('reason') or ''),
            caller=str(body.get('caller') or 'manual'),
            dry_run=bool(body.get('dry_run', False)))
        return result['http_status'], result['payload']
    except Exception:
        return 500, {'status': 'error', 'reason': 'internal'}
