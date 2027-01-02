"""Full daily schedule for Render (brief 23 Nov 2026).

One Render service runs the whole NSE day on schedule for the resolved
namespace, with no outside trigger. This module is the scheduler's
state and catch-up logic; the Supervisor (render_app) drives it from
its tick. It builds on the existing schedule (render_schedule.json,
render_schedule.due_jobs with its 30-minute catch-up window) and the
existing job runner (render_jobs.run_job, paper_job_runs).

- Idempotency: every job the scheduler runs is recorded in
  render_job_runs (namespace, job, trade_date, status, started_at,
  finished_at, error_code), one row per (namespace, job, trade_date).
  A job that already completed for a trade_date is never run again.
  paper_job_runs is also consulted, so a job that finished today
  through the older path (before this change, or via run-once) is not
  re-run after a restart.
- Catch-up after a restart: the normal 30-minute window is too short
  for a restart mid-morning, so on top of due_jobs the scheduler also
  runs a missed scan (if it is before 15:30) and a missed EOD (if it
  is after 16:10), each exactly once per trade_date. A scan retry runs
  at most once per 15 minutes (I23 on Render), so a crash loop can
  never fire a burst of attempts back to back. A missed 17:30
  sync_history is caught up once before 19:00, a 'partial' sync is
  retried once (at most two attempts, 15 minutes apart), and
  adaptive_eod is caught up before 19:00 once sync_history finished
  ok (sync-partial brief, P3-03). Other jobs are not caught up; they
  run at their next slot.
- Single writer: jobs only run when this supervisor holds the Turso
  lease (the tick gates on it); a job that would run without the
  lease is skipped and recorded, and /health.schedule reports the
  lease holder.
- /health.schedule: per-job last status, last run time, next run
  time and last error code, plus lease_holder and namespace. Times
  are IST. Next run is the next scheduled slot (catch-up runs are
  not reflected in it; a job that already completed today shows
  tomorrow's slot).

No engine import here: the trading-day check reads config.json only,
so this module stays fast and importable in bare test environments.
No orders, no credentials, no Fyers calls.
"""
import json
import time
from datetime import datetime, time as dtime, timedelta, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')

# Catch-up deadlines (IST) for the jobs the scheduler catches up after
# a restart. scan: run if missed and now is before 15:30 (config
# scan_retry_until — I23 rework, Grok review 2026-11-29; it used to
# stop at the EOD 16:20, but after the 16:00 completed-bar cutoff a
# scan targets today's bar, which is not loaded until sync_history
# at 17:30, so every symbol is skipped and all watermarks move).
# eod: run if missed and now is at/after 16:10 (no upper bound today
# — EOD is the day's close-out and must run whenever the service
# comes back).
DEFAULT_CATCH_UP_SCAN_BEFORE = dtime(15, 30)
CATCH_UP_EOD_AFTER = dtime(16, 10)

# Evening catch-up deadline (IST) for sync_history (sync-partial
# brief Task 3, P3-03): a missed 17:30 sync, or a 'partial' 17:30
# run, can still be retried once before 19:00, leaving time for
# adaptive_eod after a late ok sync. 19:00 matches the Senior S4
# "wake before 19:00" desired behaviour.
CATCH_UP_SYNC_HISTORY_UNTIL = dtime(19, 0)

# Minimum gap between two scan attempts (I23 on Render): retries are
# spaced like sessiond's 900 s interval, so a crash loop can never
# fire a burst of attempts back to back — even when the breaker
# reopens, the next attempt still waits out the gap.
SCAN_RETRY_MIN_SPACING = timedelta(minutes=15)
MAX_SCAN_CATCH_UP_ATTEMPTS = 4

# Jobs the scheduler catches up after a restart. Every other job runs
# at its next slot only. sync_history (missed 17:30, or one retry
# after a 'partial' run, before 19:00) and adaptive_eod (after a late
# ok sync, before 19:00) joined in the sync-partial brief (P3-03).
# adaptive_archive (17:35) and revalue (18:00) joined 2026-12-22:
# they only had the normal 30-minute due window, so a busy evening
# queue (sync/adaptive retries, one job at a time) silently expired
# them for the day. Both are idempotent and bounded by the crash-loop
# breaker (archive also by its max_retries cap in render_app); both
# catch up only before the 19:00 db_sync. NOTE for Grok review:
# this reverses P3-10 for revalue; B08 likewise adds the evening
# digest, audit_export and surveillance_snapshot (deadlines below).
CATCH_UP_JOBS = frozenset({'scan', 'eod', 'sync_history',
                           'adaptive_archive', 'adaptive_eod',
                           'revalue', 'surveillance_snapshot',
                           'evening_action_digest', 'audit_export'})
# B08: tonight's surveillance snapshot is next session's ASM/GSM
# fallback, so a busy/down supervisor past its 30-minute window
# still catches it up the same evening. The deadline stays before
# midnight: after the trade date rolls over the snapshot would be
# captured for the wrong session.
CATCH_UP_SURVEILLANCE_SNAPSHOT_UNTIL = dtime(23, 30)
# B08: the busy one-at-a-time evening queue starved the 18:15
# evening_action_digest and 18:20 audit_export past their
# 30-minute windows on 1 Jan; both stayed null in /health (no run,
# no skip record). The digest is tonight's action sheet, so it
# catches up until 21:00; the audit export is idempotent and
# catches up until 23:30, before the trade date rolls over.
CATCH_UP_EVENING_DIGEST_UNTIL = dtime(21, 0)
CATCH_UP_AUDIT_EXPORT_UNTIL = dtime(23, 30)

_JOB_RUNS_DDL = (
    'CREATE TABLE IF NOT EXISTS render_job_runs('
    'namespace TEXT NOT NULL, job TEXT NOT NULL,'
    ' trade_date TEXT NOT NULL, status TEXT NOT NULL,'
    ' started_at TEXT, finished_at TEXT, error_code TEXT,'
    ' PRIMARY KEY(namespace, job, trade_date))')


def _now_iso():
    """UTC ISO timestamp (the render store's convention for job rows)."""
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def _parse_ts(value):
    """Parse an ISO timestamp to an aware IST datetime, or None.

    Same rule as render_health._parse_ts: naive values are UTC (the
    render store's convention); aware values convert from their own
    offset. Kept local so this module never imports render_health.
    """
    if not value or not isinstance(value, str):
        return None
    try:
        dt = datetime.fromisoformat(value)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


def is_trading_day_config(day, config):
    """True when `day` has a session, from config.json alone.

    Mirrors render_app.session_window's trading-day rule without
    importing the engine: inside the calendar range, a special
    session counts, otherwise weekends and holidays are closed.
    """
    key = day.isoformat()
    if not (config.get('calendar_valid_from', '')
            <= key <= config.get('calendar_valid_through', '')):
        return False
    if key in (config.get('special_sessions') or {}):
        return True
    if day.weekday() >= 5 or key in (config.get('holidays') or []):
        return False
    return True


def _slot_times(job):
    """A job's slot times as sorted datetime.time objects (or [])."""
    times = job.get('times') or ([job['time']] if job.get('time') else [])
    out = []
    for t in times:
        try:
            h, m = str(t).split(':')
            out.append(dtime(int(h), int(m)))
        except (ValueError, AttributeError):
            continue
    return sorted(out)


def next_slot(job, start, config):
    """Next scheduled datetime (>= start, IST) for a job, searching up
    to 10 days ahead over trading days only. None when no slot found."""
    slots = _slot_times(job)
    if not slots:
        return None
    start = start.astimezone(IST)
    day = start.date()
    for _ in range(10):
        if is_trading_day_config(day, config):
            for t in slots:
                slot = datetime.combine(day, t, tzinfo=IST)
                if slot >= start:
                    return slot
        day += timedelta(days=1)
    return None


def _slot_today(job, day):
    """The job's first slot today as an aware IST datetime, or None."""
    slots = _slot_times(job)
    if not slots:
        return None
    return datetime.combine(day, slots[0], tzinfo=IST)


# -- render_job_runs ------------------------------------------------------

def ensure_job_runs_table(store):
    """Create render_job_runs if missing. Idempotent; migrate() (which
    reads render_schema.sql) is the normal path — this is for callers
    with a bare store."""
    store.execute(_JOB_RUNS_DDL)
    return True


def _job_run_row(store, namespace, job, trade_date):
    try:
        rows = store.execute(
            'SELECT namespace, job, trade_date, status, started_at,'
            ' finished_at, error_code FROM render_job_runs'
            ' WHERE namespace=? AND job=? AND trade_date=?',
            (namespace, job, trade_date))
    except Exception:
        return None
    return rows[0] if rows else None


def record_job_start(store, namespace, job, trade_date, started_at=None):
    """Mark a job started. Returns False (and writes nothing) when the
    job already completed for this trade_date — the idempotency guard,
    so a restart can never re-run a finished job. A sync_history 'ok'
    row that finished before that day's 16:00 cutoff is a morning
    recovery of the previous bar (legacy stamping, before 1 Jan 2027
    fix) and does not block the day's own evening sync."""
    row = _job_run_row(store, namespace, job, trade_date)
    if row is not None and row.get('status') == 'ok':
        if not (job == 'sync_history'
                and sync_row_is_morning_recovery(row, trade_date)):
            return False
    started_at = started_at or _now_iso()
    store.execute(
        'INSERT INTO render_job_runs(namespace, job, trade_date, status,'
        ' started_at, finished_at, error_code)'
        ' VALUES(?, ?, ?, ?, ?, NULL, NULL)'
        ' ON CONFLICT(namespace, job, trade_date) DO UPDATE SET'
        ' status=excluded.status, started_at=excluded.started_at,'
        ' finished_at=NULL, error_code=NULL',
        (namespace, job, trade_date, 'running', started_at))
    return True


def record_job_finish(store, namespace, job, trade_date, status,
                      error_code=None, finished_at=None):
    """Mark a job finished (status 'ok', 'error' or 'blocked').
    Upserts so a finish without a recorded start still leaves a row."""
    finished_at = finished_at or _now_iso()
    store.execute(
        'INSERT INTO render_job_runs(namespace, job, trade_date, status,'
        ' started_at, finished_at, error_code)'
        ' VALUES(?, ?, ?, ?, NULL, ?, ?)'
        ' ON CONFLICT(namespace, job, trade_date) DO UPDATE SET'
        ' status=excluded.status, finished_at=excluded.finished_at,'
        ' error_code=excluded.error_code',
        (namespace, job, trade_date, status, finished_at, error_code))
    return True


def record_job_skipped(store, namespace, job, trade_date, error_code,
                       started_at=None):
    """Record a skip (e.g. the lease is held by someone else).
    Idempotent: only inserts when no row exists for this
    (namespace, job, trade_date); never overwrites a running, ok or
    error row."""
    if _job_run_row(store, namespace, job, trade_date) is not None:
        return False
    started_at = started_at or _now_iso()
    store.execute(
        'INSERT INTO render_job_runs(namespace, job, trade_date, status,'
        ' started_at, finished_at, error_code)'
        ' VALUES(?, ?, ?, ?, ?, ?, ?)',
        (namespace, job, trade_date, 'skipped', started_at, started_at,
         error_code))
    return True


def job_completed_today(store, namespace, job, trade_date):
    """True when a job finished ok for this trade_date, in either
    record: render_job_runs (the scheduler's record) or paper_job_runs
    (jobs run before this change, or via run-once). A restart must
    never re-run a job that already finished today."""
    row = _job_run_row(store, namespace, job, trade_date)
    if row is not None and row.get('status') == 'ok':
        return True
    try:
        rows = store.execute(
            'SELECT status FROM paper_job_runs'
            ' WHERE namespace=? AND job=? AND session_day=?',
            (namespace, job, trade_date))
    except Exception:
        return False
    return bool(rows) and rows[0].get('status') == 'ok'


# A daily bar counts as completed only at/after completed_bar_cutoff
# (config.json, 16:00 IST). A sync_history run that finished before
# 16:00 on its stamped trade_date therefore loaded the PREVIOUS
# trading day's bar (engine.completed_day), i.e. it was a morning
# recovery, and must not count as that trade_date's evening sync.
SYNC_EVENING_CUTOFF = dtime(16, 0)


def sync_row_is_morning_recovery(row, trade_date):
    """True when an ok sync_history row stamped `trade_date` finished
    before `trade_date` 16:00 IST (so it synced an earlier bar).

    Rows stamped before this fix's change (1 Jan 2027: the 08:18
    morning recovery was stamped trade_date 2027-01-01). An
    unparsable/missing timestamp counts as NOT a morning recovery
    (fail closed: the ok row keeps counting as done)."""
    if not row or row.get('status') != 'ok':
        return False
    at = _parse_ts(row.get('finished_at') or row.get('started_at'))
    if at is None:
        return False
    try:
        day = datetime.strptime(str(trade_date), '%Y-%m-%d').date()
    except ValueError:
        return False
    return at < datetime.combine(day, SYNC_EVENING_CUTOFF, tzinfo=IST)


def sync_history_done_for_day(store, namespace, trade_date):
    """True when sync_history finished ok for `trade_date`'s OWN bar,
    in either job table. Unlike job_completed_today, an ok row that is
    a legacy morning recovery (finished before 16:00 that day) does
    not count. Read errors raise (callers fail closed)."""
    rows = store.execute(
        'SELECT status, started_at, finished_at FROM render_job_runs'
        ' WHERE namespace=? AND job=? AND trade_date=?',
        (namespace, 'sync_history', trade_date))
    if rows and rows[0].get('status') == 'ok' and \
            not sync_row_is_morning_recovery(rows[0], trade_date):
        return True
    try:
        rows = store.execute(
            'SELECT status, started_at, finished_at FROM paper_job_runs'
            ' WHERE namespace=? AND job=? AND session_day=?',
            (namespace, 'sync_history', trade_date))
    except Exception:
        return False
    return bool(rows) and rows[0].get('status') == 'ok' and \
        not sync_row_is_morning_recovery(rows[0], trade_date)


def last_stored_bar(store):
    """Latest trade_date in daily_ohlcv (ISO string), or None when the
    table is missing, empty or unreadable. One indexed MAX read."""
    try:
        rows = store.execute(
            'SELECT MAX(trade_date) AS d FROM daily_ohlcv')
    except Exception:
        return None
    if not rows:
        return None
    d = rows[0].get('d')
    return str(d)[:10] if d else None


def completed_jobs_today(store, namespace, trade_date):
    """{job names completed ok today}, from both job tables.

    sync_history counts only when its ok row is the day's own evening
    sync, not a legacy morning recovery stamped on this date (see
    sync_row_is_morning_recovery)."""
    out = set()
    sync_rows = []
    for table, day_col in (('render_job_runs', 'trade_date'),
                           ('paper_job_runs', 'session_day')):
        try:
            rows = store.execute(
                'SELECT job, status, started_at, finished_at FROM %s'
                ' WHERE namespace=? AND %s=? AND status=?'
                % (table, day_col),
                (namespace, trade_date, 'ok'))
        except Exception:
            continue
        for r in rows:
            if r['job'] == 'sync_history':
                sync_rows.append(r)
                continue
            out.add(r['job'])
    if any(not sync_row_is_morning_recovery(r, trade_date)
           for r in sync_rows):
        out.add('sync_history')
    return out


# -- catch-up --------------------------------------------------------------

def _parse_hhmm(raw):
    """An "HH:MM" value as a datetime.time, or None when it is missing
    or unparsable. Shared by the deadline reader and the startup
    validator so both agree on what counts as a time."""
    try:
        h, m = str(raw).split(':')
        return dtime(int(h), int(m))
    except (ValueError, AttributeError, TypeError):
        return None


def scan_retry_deadline(config):
    """The scan-retry deadline as an IST time: config scan_retry_until
    ("15:30"), else 15:30. A missing or unparsable value fails closed
    to 15:30 — never to the old EOD 16:20, which let a scan run after
    the 16:00 completed-bar cutoff and move every watermark."""
    parsed = _parse_hhmm((config or {}).get('scan_retry_until'))
    return parsed if parsed is not None else DEFAULT_CATCH_UP_SCAN_BEFORE


def validate_scan_retry_config(config):
    """Startup check (I23 rework, Grok review): the scan-retry
    deadline must be strictly before completed_bar_cutoff (16:00).
    Raises ValueError with a clear message when scan_retry_until is
    present but unparsable, or at/after the cutoff — the supervisor
    refuses to start rather than ever offering a scan that targets
    a bar that cannot be loaded yet. A missing key is fine: the
    15:30 default applies. Returns the (deadline, cutoff) pair."""
    config = config or {}
    raw = config.get('scan_retry_until')
    if raw is not None and _parse_hhmm(raw) is None:
        raise ValueError(
            'scan_retry_until %r is not an "HH:MM" time' % (raw,))
    deadline = scan_retry_deadline(config)
    cutoff = _parse_hhmm(config.get('completed_bar_cutoff'))
    if cutoff is None:
        cutoff = dtime(16, 0)
    if deadline >= cutoff:
        raise ValueError(
            'scan_retry_until %s must be before completed_bar_cutoff'
            ' %s: a scan at or after the cutoff targets today\'s bar,'
            ' which is not loaded until sync_history' % (
                deadline.strftime('%H:%M'),
                cutoff.strftime('%H:%M')))
    return deadline, cutoff


def _catch_up_scan_before(config):
    """The scan catch-up deadline as an IST time (see
    scan_retry_deadline). Kept as the single call site inside
    catch_up_due_jobs."""
    return scan_retry_deadline(config)


def catch_up_due_jobs(schedule, now, completed, config, last_attempt=None,
                      last_outcome=None):
    """Jobs needing a startup catch-up run at `now`.

    `completed` is the set of job names already finished today.
    Only scan, eod, sync_history and adaptive_eod are caught up, and
    only on trading days:
    scan when its 08:45 slot has passed and it is before the retry
    deadline (config scan_retry_until, 15:30);
    eod when its 16:10 slot has passed and it is at/after 16:10;
    sync_history when its 17:30 slot has passed and it is before
    19:00 — once when it never ran, or one retry when its last
    outcome was 'partial'/'retry' (attempt < 2) and the last attempt
    was at least 15 minutes ago;
    adaptive_eod when its 17:45 slot has passed, it is before 19:00
    and sync_history is in `completed` (an ok sync), so a late ok
    sync is still followed by adaptive the same evening.
    `last_attempt` maps job names to the aware datetime of their
    last attempt start: a scan catch-up is due only when the last
    attempt was at least 15 minutes ago, so retries never burst.
    `last_outcome` maps job names to {'status', 'attempt'} of their
    latest attempt today (from paper_job_runs): a failed/error sync
    is never retried by catch-up, and a partial/retry sync gets
    exactly one more attempt.
    Returns the jobs in schedule order. A job inside the normal
    30-minute due window is also returned here (the caller dedups),
    so a restart at 09:00 and a restart at 10:00 both run the scan.
    """
    now = now.astimezone(IST)
    if not is_trading_day_config(now.date(), config):
        return []
    deadline = _catch_up_scan_before(config)
    last_attempt = last_attempt or {}
    last_outcome = last_outcome or {}
    due = []
    for job in schedule.get('jobs', []):
        name = job.get('name')
        if name not in CATCH_UP_JOBS or name in completed:
            continue
        slot = _slot_today(job, now.date())
        if slot is None or slot > now:
            continue
        if name == 'scan':
            if now.time() >= deadline:
                continue
            outcome = last_outcome.get('scan') or {}
            if (outcome.get('attempt') or 0) >= MAX_SCAN_CATCH_UP_ATTEMPTS:
                continue
            last = last_attempt.get('scan')
            if last is not None:
                if last.tzinfo is None:
                    last = last.replace(tzinfo=timezone.utc)
                if now - last.astimezone(IST) < SCAN_RETRY_MIN_SPACING:
                    continue
            due.append(job)
        elif name == 'eod' and now.time() >= CATCH_UP_EOD_AFTER:
            due.append(job)
        elif name == 'sync_history':
            # Evening window [17:30, 19:00): one catch-up when the
            # slot was missed, one retry after a partial/retry.
            if now.time() >= CATCH_UP_SYNC_HISTORY_UNTIL:
                continue
            outcome = last_outcome.get('sync_history') or {}
            status = outcome.get('status')
            if status in ('partial', 'retry'):
                if (outcome.get('attempt') or 0) >= 2:
                    continue
                last = last_attempt.get('sync_history')
                if last is not None:
                    if last.tzinfo is None:
                        last = last.replace(tzinfo=timezone.utc)
                    if now - last.astimezone(IST) < SCAN_RETRY_MIN_SPACING:
                        continue
            elif status is not None:
                # failed / error / blocked / running: catch-up does
                # not re-run a crash; the breaker and in-window
                # behaviour own those.
                continue
            due.append(job)
        elif name == 'adaptive_eod':
            # Only after an ok sync today, before 19:00.
            if now.time() >= CATCH_UP_SYNC_HISTORY_UNTIL:
                continue
            if 'sync_history' not in completed:
                continue
            due.append(job)
        elif name == 'surveillance_snapshot':
            if now.time() >= CATCH_UP_SURVEILLANCE_SNAPSHOT_UNTIL:
                continue
            due.append(job)
        elif name == 'evening_action_digest':
            if now.time() >= CATCH_UP_EVENING_DIGEST_UNTIL:
                continue
            due.append(job)
        elif name == 'audit_export':
            if now.time() >= CATCH_UP_AUDIT_EXPORT_UNTIL:
                continue
            due.append(job)
        elif name in ('adaptive_archive', 'revalue'):
            # Evening queue catch-up (2026-12-22): missed 17:35 /
            # 18:00 slots are retried before the 19:00 db_sync
            # instead of expiring with the 30-minute due window.
            # Schedule order keeps archive ahead of adaptive_eod
            # and revalue behind it when several are due together.
            if now.time() >= CATCH_UP_SYNC_HISTORY_UNTIL:
                continue
            due.append(job)
    return due


# -- /health.schedule -------------------------------------------------------

def _last_job_status(store, namespace, job, trade_date):
    """{status, last_run_at (IST ISO), error_code} for a job today,
    preferring render_job_runs, falling back to paper_job_runs.
    Never raises; unknown jobs report all None."""
    row = _job_run_row(store, namespace, job, trade_date)
    if row is not None:
        at = _parse_ts(row.get('finished_at') or row.get('started_at'))
        return {'status': row.get('status'),
                'last_run_at': at.isoformat() if at is not None else None,
                'error_code': row.get('error_code')}
    try:
        rows = store.execute(
            'SELECT status, started_at, finished_at, exit_code,'
            ' result_json FROM paper_job_runs'
            ' WHERE namespace=? AND job=? AND session_day=?',
            (namespace, job, trade_date))
    except Exception:
        rows = []
    if rows:
        r = rows[0]
        err = None
        try:
            res = json.loads(r.get('result_json') or '{}')
            err = res.get('error') or res.get('killed_reason')
            # A blocked run carries no error: its reason is the
            # simulation_status (e.g. BLOCKED_STALE_INPUT), shown as
            # the error code so /health.schedule names the cause.
            if r.get('status') == 'blocked':
                err = res.get('simulation_status') or err
            # A partial sync_history run carries its stop reason in
            # the report merged into result_json (sync-partial brief,
            # P5-01), so /health.schedule names the cause even when
            # only the paper_job_runs row exists.
            if r.get('status') == 'partial' and err is None:
                rep = res.get('report') or {}
                sync = rep.get('sync') or {}
                err = (sync.get('stopped')
                       or rep.get('benchmark_sync_error')
                       or res.get('report_error'))
        except Exception:
            err = None
        if err is None and r.get('exit_code') not in (None, 0):
            err = 'exit_%s' % r.get('exit_code')
        at = _parse_ts(r.get('finished_at') or r.get('started_at'))
        return {'status': r.get('status'),
                'last_run_at': at.isoformat() if at is not None else None,
                'error_code': err}
    return {'status': None, 'last_run_at': None, 'error_code': None}


def _lease_holder(store, namespace):
    """The current lease holder's owner_id, or None.

    The lease row's owner only counts while the lease is live
    (expires_unix in the future by server time); an expired row
    names the last holder, not the current one."""
    try:
        import render_lease as rl
        row = rl.get_lease(store, namespace)
        if not row:
            return None
        try:
            now_unix = store.server_time()
        except Exception:
            now_unix = int(time.time())
        if int(row.get('expires_unix') or 0) <= now_unix:
            return None
        return row.get('owner_id')
    except Exception:
        return None


def schedule_state(store, namespace, trade_date, schedule, config,
                   now=None):
    """The /health.schedule dict for `trade_date`.

    Per job (in schedule order): last_status, last_run_at, next_run_at
    and last_error_code; plus lease_holder and namespace. next_run_at
    is the next scheduled slot: for a job that already completed
    today it is tomorrow's slot, otherwise the next slot from now.
    Never raises: a store failure leaves every job unknown with the
    lease holder None, never a made-up value."""
    now = (now or datetime.now(IST)).astimezone(IST)
    jobs = {}
    for job in schedule.get('jobs', []):
        name = job.get('name')
        if not name:
            continue
        last = _last_job_status(store, namespace, name, trade_date)
        done = last.get('status') == 'ok'
        if done and name == 'sync_history':
            # A legacy morning recovery stamped on today is not
            # today's evening sync: keep showing today's slot.
            try:
                done = sync_history_done_for_day(
                    store, namespace, trade_date)
            except Exception:
                done = True
        if done:
            start = datetime.combine(now.date() + timedelta(days=1),
                                     dtime(0, 0), tzinfo=IST)
            nxt = next_slot(job, start, config)
        else:
            nxt = next_slot(job, now, config)
        jobs[name] = {
            'enabled': bool(job.get('enabled', True)),
            'last_status': last.get('status'),
            'last_run_at': last.get('last_run_at'),
            'next_run_at': nxt.isoformat() if nxt is not None else None,
            'last_error_code': last.get('error_code'),
        }
    return {'jobs': jobs, 'lease_holder': _lease_holder(store, namespace),
            'namespace': namespace}
