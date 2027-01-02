"""Job runner: run a scheduled job once, record it in paper_job_runs (Task 5).

The runner is injected: the supervisor passes the real engine runner, tests
pass a fake. Every attempt is recorded with its attempt number for the
(namespace, job, session_day) triple, so a re-run after a crash is visible
and never double-counted as a first attempt.

Crash-loop breaker (render-deploy-03 Task 2): the attempt start times
are kept in the row's result_json 'starts' list (one row per
(namespace, job, session_day), so no new table). A job that starts
RENDER_JOB_MAX_STARTS (default 3) times inside RENDER_JOB_WINDOW_MIN
(default 30) minutes has its breaker open: the supervisor stops
scheduling it while the breaker is open — until the oldest start
ages out of the rolling window, when it may be scheduled again
(I23 on Render: the docstring used to say "for the rest of the IST
day", but the code is a rolling 30-minute window, and a breaker
that locked out the rest of the day would undo the retry-until-EOD
fix). The count comes from the store, so it survives a supervisor
restart. `clear_breaker` drops the stored starts after the cause is
fixed.
"""
import json
import os
import time
from datetime import datetime, timedelta, timezone


def _now_iso():
    return datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%S')


def job_max_starts():
    try:
        return max(1, int(os.environ.get('RENDER_JOB_MAX_STARTS', '3')))
    except ValueError:
        return 3


def job_window_min():
    try:
        return max(1, int(os.environ.get('RENDER_JOB_WINDOW_MIN', '30')))
    except ValueError:
        return 30


def _starts_in_window(result_json, window_min, now_unix):
    """Start timestamps inside the window, from a row's result_json."""
    try:
        data = json.loads(result_json or '{}')
    except Exception:
        data = {}
    cutoff = now_unix - window_min * 60
    return [s for s in (data.get('starts') or [])
            if isinstance(s, (int, float)) and s >= cutoff]


def _job_row(store, namespace, job, session_day):
    rows = store.execute(
        'SELECT * FROM paper_job_runs'
        ' WHERE namespace=? AND job=? AND session_day=?',
        (namespace, job, session_day))
    return rows[0] if rows else None


def job_starts(store, namespace, job, session_day, window_min=None,
               now_unix=None):
    """This job's start timestamps inside the window (default 30 min)."""
    if window_min is None:
        window_min = job_window_min()
    if now_unix is None:
        now_unix = int(time.time())
    row = _job_row(store, namespace, job, session_day)
    if not row:
        return []
    return _starts_in_window(row.get('result_json'), window_min, now_unix)


def last_job_start(store, namespace, job, session_day):
    """Aware IST datetime of this job's most recent attempt start
    today, or None when it never started.

    From the result_json 'starts' list (every run_job attempt records
    its start there, so the latest attempt survives a supervisor
    restart). The supervisor uses it to space scan retries at least
    15 minutes apart (I23 on Render). Never raises: a missing row or
    an unparseable list means None, not a made-up time."""
    try:
        row = _job_row(store, namespace, job, session_day)
        if not row:
            return None
        try:
            data = json.loads(row.get('result_json') or '{}')
        except Exception:
            return None
        starts = [s for s in (data.get('starts') or [])
                  if isinstance(s, (int, float))]
        if not starts:
            return None
        from datetime import timezone
        from zoneinfo import ZoneInfo
        return datetime.fromtimestamp(
            max(starts), tz=timezone.utc).astimezone(
                ZoneInfo('Asia/Kolkata'))
    except Exception:
        return None


def breaker_open(store, namespace, job, session_day, max_starts=None,
                 window_min=None, now_unix=None):
    """True when the job started max_starts times inside the window."""
    if max_starts is None:
        max_starts = job_max_starts()
    if window_min is None:
        window_min = job_window_min()
    if now_unix is None:
        now_unix = int(time.time())
    return len(job_starts(store, namespace, job, session_day, window_min,
                          now_unix)) >= max_starts


def open_breakers(store, namespace, session_day, max_starts=None,
                  window_min=None, now_unix=None):
    """{job: {'starts', 'window_min', 'max_starts'}} for every open
    breaker today. One SELECT for the whole namespace+day."""
    if max_starts is None:
        max_starts = job_max_starts()
    if window_min is None:
        window_min = job_window_min()
    if now_unix is None:
        now_unix = int(time.time())
    out = {}
    rows = store.execute(
        'SELECT job, result_json FROM paper_job_runs'
        ' WHERE namespace=? AND session_day=?',
        (namespace, session_day))
    for r in rows:
        starts = _starts_in_window(r.get('result_json'), window_min,
                                   now_unix)
        if len(starts) >= max_starts:
            out[r['job']] = {'starts': len(starts),
                             'window_min': window_min,
                             'max_starts': max_starts}
    return out


def clear_breaker(store, namespace, job, session_day):
    """Clear a job's breaker after the cause is fixed: drops the stored
    start list so the job may be scheduled again. Returns True when a
    row was found and cleared."""
    row = _job_row(store, namespace, job, session_day)
    if not row:
        return False
    try:
        data = json.loads(row.get('result_json') or '{}')
    except Exception:
        data = {}
    data.pop('starts', None)
    store.execute(
        'UPDATE paper_job_runs SET result_json=?'
        ' WHERE namespace=? AND job=? AND session_day=?',
        (json.dumps(data), namespace, job, session_day))
    return True


def _next_attempt(store, namespace, job, session_day):
    rows = store.execute(
        'SELECT COALESCE(MAX(attempt), 0) AS m FROM paper_job_runs'
        ' WHERE namespace=? AND job=? AND session_day=?',
        (namespace, job, session_day))
    return int(rows[0]['m']) + 1 if rows else 1


def last_job_outcome(store, namespace, job, session_day):
    """(status, attempt, last-start datetime) of this job's latest
    attempt today, or None when it never started.

    The scheduler uses it to space sync_history retries and cap
    them (sync-partial brief Task 3): a 'partial'/'retry' sync is
    retried at most once, at least 15 minutes after its last start.
    Never raises: a missing row or an unparseable list means None,
    not a made-up outcome."""
    try:
        row = _job_row(store, namespace, job, session_day)
        if not row:
            return None
        try:
            data = json.loads(row.get('result_json') or '{}')
        except Exception:
            data = {}
        starts = [s for s in (data.get('starts') or [])
                  if isinstance(s, (int, float))]
        last_start = None
        if starts:
            from datetime import timezone
            from zoneinfo import ZoneInfo
            last_start = datetime.fromtimestamp(
                max(starts), tz=timezone.utc).astimezone(
                    ZoneInfo('Asia/Kolkata'))
        return {'status': row.get('status'),
                'attempt': int(row.get('attempt') or 0),
                'last_start': last_start}
    except Exception:
        return None


def run_job(store, namespace, job, session_day, owner_id, runner):
    """Run `job` once via `runner(job)` and record the attempt.

    Returns the runner's result. On error the attempt is recorded with
    status 'error' and the exception is re-raised. When the runner
    reports the child was killed (e.g. the memory guard's
    killed_reason), the attempt is recorded 'failed' with the reason.
    When the runner reports a BLOCKED simulation (a result dict with
    simulation_status BLOCKED_*, from the adaptive EOD: the day's
    snapshot was stale, so nothing was simulated), the attempt is
    recorded 'blocked' — not 'ok' — so /health.schedule shows it and
    the day is not counted as done (a blocked day is re-run by a
    later catch-up). When the runner reports a nonzero exit_code
    (the child failed, e.g. the engine's adaptive-eod command
    exited 1), the attempt is recorded 'failed' with that exit code
    — not 'ok' — for the same reason. A result without an exit_code
    (older runners) keeps the previous behaviour. When the runner
    reports report_status 'partial' for sync_history (the engine
    child's report said 'partial' on an exit 0 — e.g. a 0/N sync
    on the budget reserve), the attempt is recorded 'partial'
    with exit_code 0 and the report fields merged into result_json
    (sync-partial brief Task 2, P5-01) — so the day is not counted
    as done and one bounded evening retry stays possible. WP-3/JM-2:
    scan and scan_finalise get the same treatment — a partial scan
    is never recorded 'ok'/done; bounded retries (attempt cap in
    render_app) plus the 09:10 finalise replace the old behaviour. The runner's returned dict is never modified; the
    stored result_json merges in this attempt's start (the breaker
    count).
    """
    attempt = _next_attempt(store, namespace, job, session_day)
    claimed = int(time.time())
    # This attempt's start goes in the row's result_json 'starts' list
    # (today's starts only; the row is per-day, so the list stays
    # tiny). A hard kill mid-run still leaves the start recorded, so
    # the breaker count survives a supervisor restart.
    row = _job_row(store, namespace, job, session_day)
    try:
        prior = json.loads((row or {}).get('result_json') or '{}')
    except Exception:
        prior = {}
    starts = [s for s in (prior.get('starts') or [])
              if isinstance(s, (int, float))]
    starts.append(claimed)
    starts_json = json.dumps({'starts': starts})
    # One row per (namespace, job, session_day): a re-run after a crash
    # updates the same row with attempt+1, never a second row.
    store.execute(
        'INSERT INTO paper_job_runs(namespace, job, session_day, attempt,'
        ' status, owner_id, claimed_unix, lease_until_unix, started_at,'
        ' result_json)'
        ' VALUES(?, ?, ?, ?, ?, ?, ?, ?, ?, ?)'
        ' ON CONFLICT(namespace, job, session_day) DO UPDATE SET'
        ' attempt=excluded.attempt, status=excluded.status,'
        ' owner_id=excluded.owner_id, claimed_unix=excluded.claimed_unix,'
        ' lease_until_unix=excluded.lease_until_unix,'
        ' started_at=excluded.started_at, finished_at=NULL,'
        ' exit_code=NULL, result_json=excluded.result_json',
        (namespace, job, session_day, attempt, 'running', owner_id,
         claimed, claimed + 90, _now_iso(), starts_json))
    try:
        result = runner(job)
    except Exception as ex:
        store.execute(
            'UPDATE paper_job_runs SET status=?, finished_at=?,'
            ' exit_code=?, result_json=?'
            ' WHERE namespace=? AND job=? AND session_day=?',
            ('error', _now_iso(), 1,
             json.dumps({'error': type(ex).__name__, 'message': str(ex),
                         'starts': starts}),
             namespace, job, session_day))
        raise
    if isinstance(result, dict) and result.get('killed_reason'):
        store.execute(
            'UPDATE paper_job_runs SET status=?, finished_at=?,'
            ' exit_code=?, result_json=?'
            ' WHERE namespace=? AND job=? AND session_day=?',
            ('failed', _now_iso(), 1,
             json.dumps({**result, 'starts': starts}),
             namespace, job, session_day))
        return result
    sim = result.get('simulation_status') if isinstance(result, dict) \
        else None
    exit_code = result.get('exit_code') if isinstance(result, dict) \
        else None
    if isinstance(exit_code, int) and exit_code == 75:
        # EX_TEMPFAIL: the child could not run because the engine
        # lock was held by another engine command (e.g. the
        # intraday worker, which takes it every 30 s). A transient
        # "retry later", not a failure: record 'retry' so the day
        # is not counted as done and the job is due again next
        # tick, and so /health shows it instead of hiding it as
        # 'ok'. (The breaker counts starts, so a persistently busy
        # lock still trips it after 3 starts in the window.)
        store.execute(
            'UPDATE paper_job_runs SET status=?, finished_at=?,'
            ' exit_code=?, result_json=?'
            ' WHERE namespace=? AND job=? AND session_day=?',
            ('retry', _now_iso(), exit_code,
             json.dumps({**result, 'starts': starts}),
             namespace, job, session_day))
        return result
    if isinstance(exit_code, int) and exit_code != 0:
        # The child exited nonzero: it failed, whatever its stdout
        # said. (Before this, a failed adaptive_eod child — e.g. the
        # runner file missing — was recorded 'ok' with exit_code 0,
        # so the day counted as done and /health showed nothing.)
        store.execute(
            'UPDATE paper_job_runs SET status=?, finished_at=?,'
            ' exit_code=?, result_json=?'
            ' WHERE namespace=? AND job=? AND session_day=?',
            ('failed', _now_iso(), exit_code,
             json.dumps({**result, 'starts': starts}),
             namespace, job, session_day))
        return result
    status = ('partial' if job in ('sync_history', 'scan',
                                   'scan_finalise')
              and isinstance(result, dict)
              and result.get('report_status') == 'partial' else
              ('blocked' if isinstance(sim, str)
               and sim.startswith('BLOCKED') else 'ok'))
    store.execute(
        'UPDATE paper_job_runs SET status=?, finished_at=?, exit_code=?,'
        ' result_json=?'
        ' WHERE namespace=? AND job=? AND session_day=?',
        (status, _now_iso(), 0,
         json.dumps({**result, 'starts': starts})
         if isinstance(result, dict) else
         json.dumps({'result': result, 'starts': starts}),
         namespace, job, session_day))
    return result


def last_run_times(store, namespace, since_day=None, now=None, days=1):
    """{job name: aware datetime of its last completed (status ok) run}.

    finished_at is stored in UTC by _now_iso(); parse it as UTC and convert
    to IST. (Parsing it as IST directly puts last_run 5.5 h behind the real
    run, so due_jobs() would report the job due again for the rest of its
    catch-up window and the supervisor would re-run it every tick.)

    Turso read budget: only runs with session_day >= since_day are read
    (an index range on paper_job_runs_day_idx) instead of every ok row
    the namespace ever had. The default bound is `days` (1) before
    today's IST date, which is all due_jobs() needs: it only compares
    the last run with today's slots. /health and render_ctl pass a
    longer window.
    """
    from zoneinfo import ZoneInfo
    from datetime import timezone
    ist = ZoneInfo('Asia/Kolkata')
    if since_day is None:
        today = (now or datetime.now(ist)).astimezone(ist).date()
        since_day = (today - timedelta(days=days)).isoformat()
    rows = store.execute(
        'SELECT job, MAX(finished_at) AS f FROM paper_job_runs'
        ' WHERE namespace=? AND session_day>=? AND status=? GROUP BY job',
        (namespace, since_day, 'ok'))
    out = {}
    for r in rows:
        if r['f']:
            out[r['job']] = datetime.strptime(
                r['f'], '%Y-%m-%dT%H:%M:%S').replace(
                    tzinfo=timezone.utc).astimezone(ist)
    return out


# WP-A remaining schedule (overnight 16 Dec 2026): the adaptive archive
# top-up runs at 17:35 IST, after sync_history (17:30, the evening
# Bhavcopy path) and before adaptive_eod (17:45), never overlapping the
# 19:00 db_sync. Fail-closed: live/archive_topup.py only writes with
# an explicit --live, passed only when the schedule entry sets
# dry_run explicitly false (live schedule does since 2026-12-25;
# trial stays dry-run/disabled). The top-up command itself lands
# with WP-B (feat/archive-fill-w51); until then the job is registered
# and the runner returns an explicit dry-run stub result instead of
# pretending a fill happened.
ARCHIVE_TOPUP_JOB = 'adaptive_archive'
ARCHIVE_TOPUP_MAX_RETRIES = 2


def archive_topup_argv(job, python, topup_path):
    """Argv for the archive top-up child. Dry-run unless the schedule
    entry explicitly sets dry_run to false."""
    argv = [python, str(topup_path)]
    if isinstance(job, dict) and job.get('dry_run') is False:
        argv.append('--live')
    return argv


def archive_topup_stub_result():
    """Result recorded when live/archive_topup.py is not on this
    branch yet (WP-B not merged): an explicit dry-run stub, no fetch,
    no writes, never reported as a real fill."""
    report = {'status': 'dry_run_stub', 'dry_run': True, 'live': False,
              'written': 0,
              'note': 'archive_topup.py lands with WP-B '
                      '(feat/archive-fill-w51); stub writes nothing'}
    return {'exit_code': 0, 'report_status': 'dry_run_stub',
            'report': report, 'stdout_tail': json.dumps(report)}


# Weekend adaptive catch-up (2 Jan 2027): on a non-trading day the
# adaptive_eod dispatch must not ask the runner for "today" (no
# session, no paper_eod row, regime/picks never publish). It runs
# the runner's own --catch-up over the last few completed sessions
# instead, in order, so each day's regime row and top picks publish
# for that day. Bounded to the last 4 sessions; already-marked
# SIMULATED days are skipped by the runner.
ADAPTIVE_CATCHUP_SESSIONS = 4


def adaptive_eod_argv(python, runner_path, today, config):
    """Argv for the adaptive_eod child.

    Trading day: single-session eod for today (unchanged).
    Non-trading day: eod --catch-up --from <first of the last
    ADAPTIVE_CATCHUP_SESSIONS completed sessions> --session <last
    completed session>. Calendar from config.json only
    (render_full_schedule.is_trading_day_config), bounded walk."""
    import render_full_schedule as rfs
    if rfs.is_trading_day_config(today, config or {}):
        return [python, str(runner_path), 'eod',
                '--session', today.isoformat()]
    sessions = []
    day = today - timedelta(days=1)
    for _ in range(31):
        if len(sessions) >= ADAPTIVE_CATCHUP_SESSIONS:
            break
        if rfs.is_trading_day_config(day, config or {}):
            sessions.append(day)
        day -= timedelta(days=1)
    if not sessions:
        # No completed session in the calendar window: fail closed
        # to the old single-session shape; the runner reports it.
        return [python, str(runner_path), 'eod',
                '--session', today.isoformat()]
    return [python, str(runner_path), 'eod', '--catch-up',
            '--from', sessions[-1].isoformat(),
            '--session', sessions[0].isoformat()]


def archive_retry_allowed(job, attempts_done):
    """At most max_retries retries after the first attempt (schedule
    max_retries, default 2): attempts_done is how many attempts have
    already run today."""
    try:
        max_retries = int((job or {}).get(
            'max_retries', ARCHIVE_TOPUP_MAX_RETRIES))
    except (TypeError, ValueError):
        max_retries = ARCHIVE_TOPUP_MAX_RETRIES
    max_retries = max(0, min(max_retries, ARCHIVE_TOPUP_MAX_RETRIES))
    return int(attempts_done or 0) <= max_retries


def run_signal_digest_job(store, namespace, session_day, owner_id,
                          send=False, sender=None, now=None):
    """Run the 09:15 morning picks digest as a recorded job.

    Dry-run by default: the message is built from the FINAL picks
    and recorded in the job result, nothing is sent. A real send
    needs send=True passed explicitly (the schedule never does);
    `sender` is injected in tests. The supervisor's engine child
    runs the same code via `engine.py signal-digest`."""
    import signal_digest

    def runner(job):
        out = signal_digest.run_digest_job(
            store.execute, namespace, now=now, send=send,
            sender=sender)
        return {'exit_code': 0, **out}

    return run_job(store, namespace, 'signal_digest', session_day,
                   owner_id, runner)


def run_evening_digest_job(store, namespace, session_day, owner_id,
                           send=False, sender=None, now=None):
    """Run the 18:15 evening action-sheet digest as a recorded job
    (W53 JM-1 evening_action_digest).

    Dry-run by default, exactly like the morning digest: a real
    send needs send=True here, or SIGNAL_DIGEST_SEND=1 on the
    engine-child path (`engine.py evening-digest`, which is how
    the schedule runs it). `sender` is injected in tests."""
    import signal_digest

    def runner(job):
        out = signal_digest.run_evening_digest_job(
            store.execute, namespace, now=now, send=send,
            sender=sender)
        return {'exit_code': 0, **out}

    return run_job(store, namespace, 'evening_action_digest',
                   session_day, owner_id, runner)


# N6 realmoney evening report (2 Jan 2027): read-only JSON report
# after the existing evening jobs (scheduled 19:15 IST, after
# adaptive_eod 17:45 and db_sync 19:00). Its own 5-minute timeout;
# a failure is a normal job failure only and never affects the
# paper engine or other jobs.
REALMONEY_JOB = 'realmoney_report'
REALMONEY_TIMEOUT_S = 300


def realmoney_argv(python, repo_root, today):
    """Argv for the realmoney_report child: the realmoney package
    CLI at the repo root, read-only against the live DB."""
    from pathlib import Path as _Path
    script = _Path(repo_root) / 'realmoney' / 'evening_report.py'
    return [python, str(script), '--date', today.isoformat()]


def run_realmoney_job_isolated(runner):
    """Failure isolation: any exception becomes a normal failed-job
    result dict instead of propagating into the scheduler."""
    try:
        return runner(REALMONEY_JOB)
    except Exception as ex:  # noqa: BLE001 - isolation is the point
        return {'exit_code': 1,
                'report_error': 'realmoney_report_failed:%s'
                                % type(ex).__name__}
