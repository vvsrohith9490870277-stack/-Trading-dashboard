"""Supervisor + web server for Render (Task 6, brief render-deploy-01).

One process: a thread serves GET /health from an in-memory snapshot, a
lease-renewal thread holds the runner lease, and the main loop manages the
engine worker subprocess and the IST schedule. SIGTERM stops the worker,
releases the lease and exits 0 within 25 s.

Test hooks: --check-namespace-only validates the resolved namespace and
exits 0 (ok) or 3 (refused) without starting anything; PAPER_FAKE_WORKER=1
runs a sleeping fake worker instead of the engine (with PAPER_TEST_DATABASE
for a local SQLite store).
"""
import argparse
import json
import os
import signal
import subprocess
import sys
import threading
import time
from datetime import date, datetime, time as dt_time, timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from zoneinfo import ZoneInfo

import read_budget as rb
import read_budget_indexes as rbi
import render_health as rh
import render_jobs as rj
import render_lease as rl
import render_schedule as rsch
import render_state as rs
import render_trial as rt
import render_fyers_auth as rfa
import render_full_schedule as rfs
import render_keepalive as rk
import manual_trigger as mt
import test_alert as ta
import job_telemetry as jt
import runtime_mode as rm
import support_monitor as sm
import support_agent_render as sar

IST = ZoneInfo('Asia/Kolkata')
WORKER_BACKOFF_SECONDS = (5, 10, 20, 40, 60)
# A worker that runs healthily this long resets its crash backoff.
WORKER_BACKOFF_RESET_SECONDS = 600
# The engine worker exits with this code when it stopped for auth
# (paused_auth); any other exit is a plain crash. Must match
# engine.WORKER_PAUSED_AUTH_EXIT_CODE.
WORKER_PAUSED_AUTH_EXIT_CODE = 2
# After this many consecutive paused_auth exits inside this window,
# the supervisor stops restarting the worker (auth loop stop).
WORKER_AUTH_LOOP_MAX_EXITS = 5
WORKER_AUTH_LOOP_WINDOW_SECONDS = 1800
# Fyers tokens expire at 06:30 IST daily: a stored token counts as a
# new valid token only when issued at or after the most recent 06:30.
WORKER_AUTH_LOOP_TOKEN_DAY_HOUR = 6
WORKER_AUTH_LOOP_TOKEN_DAY_MINUTE = 30
WORKER_STOP_TIMEOUT_SECONDS = 20
# Main-loop tick (read-usage guard): the supervisor re-checks the worker
# and refreshes the /health store fields at most once per tick. Was 5 s.
SUPERVISOR_TICK_SECONDS = 60
# Crash-loop cap (1 Jan 2027): more than this many worker exits inside
# 10 minutes means the worker is crash-looping; the restart wait then
# grows exponentially (120, 240, 300 s cap) instead of the normal
# 5..60 s ladder, and /health reasons.worker says worker_crash_loop.
WORKER_CRASH_LOOP_RESTARTS_10M = 5
WORKER_CRASH_LOOP_BACKOFF_SECONDS = (120, 240, 300)
# Boot migrate retry while the store refuses writes (degraded boot).
MIGRATE_RETRY_SECONDS = 300

_WRITE_BLOCK_MARKERS = ('blocked', 'writes are forbidden', 'quota',
                        'rows written limit')


def store_write_blocked(ex):
    """True when a store error says the database refuses writes (Turso
    monthly write quota: 'Operation was blocked: SQL write operations
    are forbidden (writes are blocked, ...)' / helper code BLOCKED)."""
    text = ' '.join([type(ex).__name__, str(ex),
                     str(getattr(ex, 'detail', '') or '')]).lower()
    return any(m in text for m in _WRITE_BLOCK_MARKERS)

# Default scan-retry Fyers reserve (I23 on Render), used only when
# config market_data.scan_retry_reserve_requests is missing: 856 =
# (EOD 0 + sync_history 713) x 1.2, rounded up. Measured 2026-11-27
# from the code: one Render scan uses 0 Fyers calls (engine.py scan
# reads stored bars only), one EOD uses 0 (the official close is an
# NSE bhavcopy download, not a Fyers call), one sync_history uses up
# to 713 (692 universe symbols + 1 benchmark + 20 history-repair
# budget). The reserve keeps EOD and sync_history runnable; the scan
# retry itself costs no Fyers calls, so the reserve is a policy
# guard for the evening jobs, not a cap the scan could breach.
SCAN_RETRY_RESERVE_REQUESTS_DEFAULT = 856


def repo_config_namespace():
    """The namespace from config.json (next to engine.py; never edited)."""
    cfg_path = Path(__file__).resolve().parent / 'config.json'
    return json.loads(cfg_path.read_text())['namespace']


def repo_config():
    """The whole config.json (read-only; the file is never edited)."""
    cfg_path = Path(__file__).resolve().parent / 'config.json'
    return json.loads(cfg_path.read_text())


def session_window(cfg, day):
    """Session window for `day` from config.json alone.

    Mirrors engine.session without importing the engine (so /health
    stays fast): None when the calendar does not verify the day,
    () when the market is closed, else (open, close) times.
    """
    key = day.isoformat()
    if not (cfg.get('calendar_valid_from', '')
            <= key <= cfg.get('calendar_valid_through', '')):
        return None
    if key in (cfg.get('special_sessions') or {}):
        return tuple(dt_time.fromisoformat(t)
                     for t in cfg['special_sessions'][key])
    if day.weekday() >= 5 or key in (cfg.get('holidays') or []):
        return ()
    return tuple(dt_time.fromisoformat(t)
                 for t in cfg['regular_session'])


def check_namespace():
    """Resolve the namespace for this process. Returns (ok, namespace).

    ok is False when the namespace is refused (exit 3); the refusal is
    printed, never the config value that was refused.
    """
    try:
        ns = rm.resolve_namespace({'namespace': repo_config_namespace()})
    except Exception as ex:
        print('namespace refused: %s' % type(ex).__name__, flush=True)
        return False, None
    # Full-schedule startup guard (brief 23 Nov 2026): paper_v1 is the
    # archived namespace and must never be written to. resolve() already
    # refuses it in both modes; this is defense in depth so no future
    # resolver path can start the supervisor under it.
    if ns == 'paper_v1':
        print('namespace refused: paper_v1', flush=True)
        return False, None
    return True, ns


def _latest_run(store, namespace, kind):
    """The latest paper_runs row for `kind` in this namespace
    ({status, details} or None).

    The engine writes it (engine.sync_history, db.run) even when its
    stdout report is too long for the 2000-char tail the supervisor
    keeps, so a truncated tail must not hide a 0/N sync. Best-effort:
    a missing table, a missing row or an unreadable store is None,
    never a made-up row. The caller fails closed to 'partial' then."""
    if store is None or not namespace:
        return None
    try:
        rows = store.execute(
            "SELECT status, details_json FROM paper_runs"
            " WHERE namespace=? AND kind=?"
            " ORDER BY id DESC LIMIT 1",
            (namespace, kind))
    except Exception:
        return None
    if not rows:
        return None
    details = {}
    try:
        details = json.loads(rows[0].get('details_json') or '{}')
    except Exception:
        details = {}
    return {'status': rows[0].get('status'), 'details': details}


def _latest_sync_history_run(store, namespace):
    return _latest_run(store, namespace, 'sync-history')


# WP-3/JM-2: jobs whose 'partial' report must never be recorded done,
# mapped to the paper_runs kind the engine writes for them.
PARTIAL_REPORT_KINDS = {'sync_history': 'sync-history', 'scan': 'scan',
                        'scan_finalise': 'scan-finalise'}
# Bounded morning retries: at most 3 scan attempts (08:45 + ~09:00 +
# ~09:15 at 15-min spacing) plus one 09:10 finalise, each repair sync
# capped at 40 history requests (engine sync_budget).
SCAN_PARTIAL_MAX_ATTEMPTS = 3
# WP-3: window in which scan_finalise outranks a scan catch-up retry.
# The finalise time itself comes from top_pick_policy.json
# (final_stamp_time_ist) and the schedule; this is only the
# supervisor's preference window, not the D5 late cutoff.
SCAN_FINALISE_WINDOW = (dt_time(9, 10), dt_time(9, 40))


def job_rss_cap_mb():
    """Per-job RSS cap in MB (env RENDER_JOB_RSS_CAP_MB, default 350)."""
    try:
        return max(1, int(os.environ.get('RENDER_JOB_RSS_CAP_MB', '350')))
    except ValueError:
        return 350


# A failed scheduled child's stderr tail is the diagnosis (traceback,
# missing module, budget latch); the supervisor used to keep it only
# in memory, so Render logs showed child_exit_1 with no cause. Emit
# it to stdout, sanitized and capped. Cap is env-tunable within hard
# bounds; the streaming drain already keeps only the last 2000 chars.
CHILD_STDERR_TAIL_CHARS_DEFAULT = 1200
CHILD_STDERR_TAIL_CHARS_MAX = 2000
import re as _re
_CHILD_SECRET_PATTERNS = (
    # URLs with credentials: scheme://user:pass@host -> scheme://[redacted]@host
    (_re.compile(r'([a-zA-Z][a-zA-Z0-9+.-]*://)[^\s/\'"<>@]+:[^\s/\'"<>@]+@'),
     r'\1[redacted]@'),
    # libsql/turso URLs whole (host + optional auth in one string).
    (_re.compile(r'(?:libsql|turso)://[^\s\'"<>]+'), '[redacted-db-url]'),
    # Authorization / Bearer values.
    (_re.compile(r'(?i)(authorization\s*[:=]\s*(?:bearer\s+)?)\S+'),
     r'\1[redacted]'),
    (_re.compile(r'(?i)\bbearer\s+[A-Za-z0-9._\-~+/=]+'), 'Bearer [redacted]'),
    # key=value / key: value / "key": "value" credentials.
    (_re.compile(r'(?i)((?:access[_-]?token|auth[_-]?token|authtoken|'
                 r'token|api[_-]?key|apikey|secret|password|passwd|pwd|'
                 r'pin|totp|auth)["\']?\s*[:=]\s*["\']?)'
                 r'[^\s\'"&,;\]}]+'),
     r'\1[redacted]'),
    # JWTs.
    (_re.compile(r'eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+'),
     '[redacted-jwt]'),
)


def child_stderr_tail_cap(env=None):
    env = os.environ if env is None else env
    try:
        cap = int(env.get('RENDER_CHILD_STDERR_TAIL_CHARS',
                          CHILD_STDERR_TAIL_CHARS_DEFAULT))
    except (TypeError, ValueError):
        return CHILD_STDERR_TAIL_CHARS_DEFAULT
    return max(1, min(cap, CHILD_STDERR_TAIL_CHARS_MAX))


def sanitize_child_stderr(text, cap=None, env=None):
    """Redact credential-shaped values, then keep the last `cap`
    chars (the end of a traceback is the diagnosis). Redaction runs
    on the full tail first so truncation can never leave half a
    secret readable. Also scrubs exact secret env values."""
    out = str(text or '')
    for pattern, replacement in _CHILD_SECRET_PATTERNS:
        out = pattern.sub(replacement, out)
    env = os.environ if env is None else env
    for key, value in env.items():
        if (value and len(str(value)) >= 8 and _re.search(
                r'(?i)token|secret|password|passwd|api[_-]?key|auth|pin|totp',
                str(key)) and str(value) in out):
            out = out.replace(str(value), '[redacted]')
    if cap is None:
        cap = child_stderr_tail_cap(env)
    cap = max(1, min(int(cap), CHILD_STDERR_TAIL_CHARS_MAX))
    return out[-cap:] if len(out) > cap else out


def emit_child_failure_stderr(job_name, result, env=None):
    """Print one JSON line with the sanitized stderr tail when a
    scheduled child exited non-zero. Success (exit 0), a missing
    result, or an empty tail prints nothing and returns None, so the
    success path stays byte-identical. Returns the emitted dict."""
    if not isinstance(result, dict):
        return None
    exit_code = result.get('exit_code')
    if not isinstance(exit_code, int) or isinstance(exit_code, bool) \
            or exit_code == 0:
        return None
    tail = sanitize_child_stderr(result.get('stderr_tail'), env=env)
    if not tail.strip():
        return None
    payload = {'event': 'scheduled_child_failed', 'job': job_name,
               'exit_code': exit_code, 'stderr_tail': tail}
    print(json.dumps(payload), flush=True)
    return payload


def run_job_streaming(cmd, env, timeout=1800, rss_cap_mb=None):
    """Run a job child streaming stdout/stderr (render-deploy-03 Task 1).

    The child's output is read as it arrives in fixed 64 KiB chunks
    (never readline: a single very long line must not be buffered) and
    only the last 2000 characters of each stream are kept, so a chatty
    job cannot grow the supervisor's memory — the base version used
    capture_output=True and buffered the whole output. Returns
    {'exit_code', 'stdout_tail', 'stderr_tail'}. Raises
    subprocess.TimeoutExpired on timeout, like subprocess.run.

    Memory guard (Task 2): the child's whole process tree is watched
    every 0.5 s; over RENDER_JOB_RSS_CAP_MB (default 350) the process
    group is killed and the result carries killed_reason 'memory_cap'
    plus the cap in force, so the job is recorded failed/memory_cap.
    The watcher also records 'peak_rss_mb' (Task 3): the largest
    sampled tree RSS. It is a sampled lower bound, not a continuous
    measurement — a job that allocates and exits between two polls is
    never observed using that memory.
    """
    import threading
    if rss_cap_mb is None:
        rss_cap_mb = job_rss_cap_mb()
    tails = {'out': '', 'err': ''}
    killed = {'reason': None}
    peak = {'mb': 0}
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE,
                            stderr=subprocess.PIPE, text=True, env=env,
                            start_new_session=True)

    def _drain(stream, key):
        try:
            while True:
                chunk = stream.read(65536)
                if not chunk:
                    break
                tails[key] = (tails[key] + chunk)[-2000:]
        except Exception:
            pass
        finally:
            try:
                stream.close()
            except Exception:
                pass

    def _watch():
        while proc.poll() is None:
            try:
                rss = rh.tree_rss_mb(proc.pid)
                if rss > peak['mb']:
                    peak['mb'] = rss
                if rss > rss_cap_mb:
                    try:
                        os.killpg(os.getpgid(proc.pid), signal.SIGKILL)
                    except Exception:
                        break
                    killed['reason'] = 'memory_cap'
                    break
            except Exception:
                pass
            time.sleep(0.5)

    threads = [threading.Thread(target=_drain, args=(proc.stdout, 'out'),
                                daemon=True),
               threading.Thread(target=_drain, args=(proc.stderr, 'err'),
                                daemon=True),
               threading.Thread(target=_watch, daemon=True)]
    for th in threads:
        th.start()
    try:
        rc = proc.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        proc.kill()
        try:
            proc.wait(timeout=10)
        except Exception:
            pass
        raise subprocess.TimeoutExpired(cmd, timeout)
    for th in threads:
        th.join(timeout=10)
    out = {'exit_code': rc, 'stdout_tail': tails['out'],
           'stderr_tail': tails['err'], 'peak_rss_mb': peak['mb']}
    if killed['reason']:
        out['killed_reason'] = killed['reason']
        out['rss_cap_mb'] = rss_cap_mb
    return out



def _record_job_telemetry(store, namespace, job, day, result):
    """Persist N2 telemetry (peak_rss_mb + child rows_read) on the
    render_job_runs row, best-effort: any telemetry error is
    swallowed so it can never fail or mask the job itself.
    rows_read comes from the child's stderr telemetry line first;
    a real 0 there is preserved (is None check, never falsy or),
    stdout is only the fallback when stderr carries none."""
    try:
        if not isinstance(result, dict):
            return
        rows_read = jt.extract_child_rows_read(
            result.get('stderr_tail'))
        if rows_read is None:
            rows_read = jt.extract_child_rows_read(
                result.get('stdout_tail'))
        peak = result.get('peak_rss_mb')
        if isinstance(peak, bool) or not isinstance(peak, (int, float)):
            peak = None
        else:
            peak = round(float(peak), 1)
        jt.record_job_telemetry(
            store, namespace, job, day,
            peak_rss_mb=peak, rows_read=rows_read)
    except Exception:
        pass

class Worker:
    """The engine worker subprocess, with crash backoff and a memory guard."""

    def __init__(self, cmd, env, restarts=0, restart_times=None,
                 backoff_idx=0, auth_exit_times=None):
        self.cmd = cmd
        self.env = env
        self.proc = None
        self.restarts = restarts
        self.restart_times = list(restart_times or [])
        self.backoff_idx = backoff_idx
        # Timestamps (time.time()) of paused_auth exits, carried
        # across Worker recreations like restart_times; pruned to the
        # auth loop window when read.
        self.auth_exit_times = list(auth_exit_times or [])
        self.next_start = 0.0
        self.started_at = 0.0
        self.last_exit_code = None
        self.state = 'stopped'

    def start(self):
        self.proc = subprocess.Popen(
            self.cmd, env=self.env)  # inherit stdout/stderr: Render captures them
        self.state = 'running'
        self.next_start = 0.0
        self.started_at = time.time()

    def stop(self, timeout=WORKER_STOP_TIMEOUT_SECONDS):
        if self.proc is None:
            self.state = 'stopped'
            return
        p, self.proc = self.proc, None
        if p.poll() is None:
            p.send_signal(signal.SIGTERM)
            try:
                p.wait(timeout=timeout)
            except subprocess.TimeoutExpired:
                p.kill()
                p.wait()
        self.state = 'stopped'

    def poll(self):
        """Update state from the child. Returns 'running', 'stopped' or
        'crashed' (exited; backoff applies before the next start)."""
        if self.proc is None:
            return self.state
        rc = self.proc.poll()
        if rc is None:
            # Healthy run: after 10 minutes up, the crash backoff
            # resets, so a later crash waits 5 s again.
            if self.backoff_idx and self.started_at and (
                    time.time() - self.started_at
                    >= WORKER_BACKOFF_RESET_SECONDS):
                self.backoff_idx = 0
            return 'running'
        self.proc = None
        self.restarts += 1
        self.restart_times.append(time.time())
        self.last_exit_code = rc
        if rc == WORKER_PAUSED_AUTH_EXIT_CODE:
            now = time.time()
            self.auth_exit_times = [
                t for t in self.auth_exit_times
                if now - t <= WORKER_AUTH_LOOP_WINDOW_SECONDS]
            self.auth_exit_times.append(now)
        backoff = WORKER_BACKOFF_SECONDS[
            min(self.backoff_idx, len(WORKER_BACKOFF_SECONDS) - 1)]
        self.backoff_idx += 1
        recent = [t for t in self.restart_times
                  if time.time() - t <= 600]
        if len(recent) > WORKER_CRASH_LOOP_RESTARTS_10M:
            # Crash-loop cap: exponential, longer than the normal ladder.
            step = len(recent) - WORKER_CRASH_LOOP_RESTARTS_10M - 1
            backoff = max(backoff, WORKER_CRASH_LOOP_BACKOFF_SECONDS[
                min(step, len(WORKER_CRASH_LOOP_BACKOFF_SECONDS) - 1)])
        self.next_start = time.time() + backoff
        self.state = 'crashed'
        return 'crashed'

    def rss_mb(self):
        if self.proc is None:
            return 0
        try:
            with open('/proc/%d/status' % self.proc.pid) as f:
                for line in f:
                    if line.startswith('VmRSS:'):
                        return int(line.split()[1]) // 1024
        except Exception:
            return 0
        return 0

    def describe(self):
        now = time.time()
        self.restart_times = [t for t in self.restart_times
                              if now - t <= 600]
        return {'state': self.poll(),
                'pid': self.proc.pid if self.proc is not None else None,
                'rss_mb': self.rss_mb(), 'restarts': self.restarts,
                'restarts_10m': len(self.restart_times),
                # Needs a store read (paper_monitor_health); left null
                # per brief 02 section 6 — see render_health.py.
                'last_heartbeat_age_s': None}


class Supervisor:
    def __init__(self, store, namespace, mode, owner_id):
        self.store = store
        self.namespace = namespace
        self.mode = mode
        self.owner_id = owner_id
        self.config = repo_config()
        # Startup check (I23 rework, Grok review): the scan-retry
        # deadline must be before the completed-bar cutoff, or the
        # supervisor refuses to start rather than ever offering a
        # scan that targets a bar that cannot be loaded yet.
        rfs.validate_scan_retry_config(self.config)
        self.lease = rl.Lease(store, namespace, owner_id)
        self.lease_held = False
        self.worker = None
        # Auth loop stop (Task F-03): set to {'since', 'count',
        # 'restarts', 'token_issued_at'} when the worker is stopped
        # after repeated paused_auth exits; cleared on resume.
        self._auth_loop_stopped = None
        self.started_at = time.time()
        self.stopping = False
        self.store_error = None
        # Set when boot migrate failed because the store refuses writes;
        # cleared when a later migrate retry succeeds.
        self.store_write_blocked = None
        self._migrate_retry_at = 0.0
        self._job_thread = None
        # One-shot boot actions (Tasks 1-2) run once per supervisor
        # boot, on the first tick where the lease is held.
        self._boot_actions_done = False
        self._lock = threading.Lock()
        self.last_flag = None
        self.last_snapshot = None
        self.last_tick_at = None
        self.last_lease_renew_at = None
        # Open crash-loop breakers {job: info}, refreshed from
        # paper_job_runs (authoritative; survives a restart).
        self.breakers = {}
        # /health store-read fields (Task 3): cached by the background
        # refresher (see _refresh_health_store); snapshot() never reads
        # the store. Replaced wholesale on each refresh (never
        # mutated), so the HTTP thread can read it without a lock.
        self._health_cache = rh.new_health_cache()
        # Read-only support monitor (brief 23 Nov 2026): the monitor
        # runner replaces this dict wholesale after each cycle (see
        # _monitor_state below); snapshot() serves it from memory.
        # getattr fallbacks in snapshot() keep Supervisors constructed
        # without __init__ (tests) working.
        self.support_monitor_state = sm.default_state(
            enabled=sm.monitor_enabled())
        # Full Support Agent (brief Nov 2026): the agent runner
        # replaces this dict wholesale after each cycle (see
        # _agent_state below); snapshot() serves it from memory.
        self.support_agent_state = sar.default_state(
            enabled=sar.agent_enabled())
        self.self_keepalive_state = rk.default_status()
        self.surveillance_test_state = None
        if os.environ.get('RENDER') == 'true' and mode == 'live':
            threading.Thread(target=self._surveillance_shadow_test, daemon=True).start()
        # Fyers token auto-refresh: one manager per supervisor
        # process. Successful logins are persisted to the encrypted
        # token store so a later process can reuse a same-day token;
        # see render_fyers_auth.
        self._fyers_auth = rfa.FyersTokenManager(
            env=dict(os.environ), mode=self.mode,
            stored_refresh_token=self._stored_refresh_token,
            token_store=self._open_token_store())

    def _surveillance_shadow_test(self):
        try:
            import reference_feeds as rf
            self.surveillance_test_state = rf.shadow_test()
        except Exception as ex:
            self.surveillance_test_state = {'error': type(ex).__name__}

    # -- worker ---------------------------------------------------------
    def _worker_cmd(self):
        if os.environ.get('PAPER_FAKE_WORKER') == '1':
            return [sys.executable, '-c', 'import time; time.sleep(3600)']
        return [sys.executable, 'engine.py', 'worker']

    def _open_token_store(self):
        """Encrypted TokenStore over this supervisor's store, or None."""
        try:
            import token_store as ts
            return ts.TokenStore(self.store)
        except Exception:
            return None

    def _stored_refresh_token(self):
        """Refresh token from the encrypted token store, or None.

        Fails closed: any store problem returns None, and the manager
        then falls back to the full TOTP login."""
        try:
            import token_store as ts
            tok = ts.TokenStore(self.store).get_token()
            return (tok or {}).get('refresh_token')
        except Exception:
            return None

    def _child_env(self):
        env = dict(os.environ)
        env['PAPER_RUNTIME'] = 'render'
        env['RENDER_MODE'] = self.mode
        env['RENDER_OWNER_ID'] = self.owner_id
        # Every child (worker, job, probe) gets the token through the
        # manager: the cached token, the env token, or a fresh one
        # from the refresh-token / TOTP login. When the manager has
        # no token, the env is left as-is and the child falls back to
        # the token store, exactly as today.
        mgr = getattr(self, '_fyers_auth', None)
        if mgr is not None:
            try:
                token = mgr.get_access_token()
            except Exception:
                token = None
            if token:
                env['FYERS_ACCESS_TOKEN'] = token
        return env

    def _worker_window_open(self, now=None):
        """True from 2 minutes before the session open to the close.
        Outside it the worker is not started (and is stopped if running);
        engine.worker exits outside the session, so starting it there only
        burns the crash-restart budget."""
        if os.environ.get('PAPER_FAKE_WORKER') == '1':
            return True
        now = now or datetime.now(IST)
        window = session_window(self.config, now.date())
        if not window:
            return False
        moment = now.time()
        start = (datetime.combine(now.date(), window[0])
                 - timedelta(minutes=2)).time()
        return start <= moment < window[1]

    def _stored_token_issued_at(self):
        """Issued_at of the token in the encrypted store, or None.

        Fails closed: any store problem returns None, so the auth
        loop never resumes on a token it cannot read. The value is a
        timestamp, never a secret."""
        try:
            import token_store as ts
            tok = ts.TokenStore(self.store).get_token()
            return (tok or {}).get('issued_at')
        except Exception:
            return None

    def _auth_loop_new_token_issued_at(self, now):
        """Issued_at of a new valid token since the loop stopped, or
        None. A token counts as new and valid when its issued_at
        differs from the one recorded at the stop, and it was issued
        at or after the most recent 06:30 IST (a token issued before
        06:30 today is already dead)."""
        stopped = getattr(self, '_auth_loop_stopped', None)
        if not stopped:
            return None
        issued = self._stored_token_issued_at()
        if not issued or issued == stopped.get('token_issued_at'):
            return None
        try:
            issued_dt = datetime.fromisoformat(issued)
        except Exception:
            return None
        if issued_dt.tzinfo is None:
            issued_dt = issued_dt.replace(tzinfo=IST)
        day_start = now.replace(
            hour=WORKER_AUTH_LOOP_TOKEN_DAY_HOUR,
            minute=WORKER_AUTH_LOOP_TOKEN_DAY_MINUTE,
            second=0, microsecond=0)
        if now < day_start:
            day_start -= timedelta(days=1)
        return issued if issued_dt >= day_start else None

    def _manage_worker(self, now=None):
        now = now or datetime.now(IST)
        if not self._worker_window_open(now):
            if self.worker is not None:
                self.worker.stop()
                self.worker = None
            return
        if getattr(self, '_auth_loop_stopped', None) is not None:
            issued = self._auth_loop_new_token_issued_at(now)
            if issued is None:
                return
            print('worker resuming: new token stored at %s'
                  % issued, flush=True)
            self._auth_loop_stopped = None
        if self.worker is None:
            self.worker = Worker(self._worker_cmd(), self._child_env())
            self.worker.start()
            return
        state = self.worker.poll()
        if state == 'running':
            if rh.memory_over_limit(self.worker.rss_mb()):
                # memory guard: restart a worker over 450 MB
                restarts = self.worker.restarts
                times = self.worker.restart_times
                backoff_idx = self.worker.backoff_idx
                auth_times = self.worker.auth_exit_times
                self.worker.stop()
                self.worker = Worker(self._worker_cmd(), self._child_env(),
                                     restarts=restarts, restart_times=times,
                                     backoff_idx=backoff_idx,
                                     auth_exit_times=auth_times)
                self.worker.start()
            return
        if state == 'crashed':
            # Auth loop stop: 5 paused_auth exits within 30 minutes.
            # A dead token must not spin the worker forever.
            recent = [t for t in self.worker.auth_exit_times
                      if time.time() - t <= WORKER_AUTH_LOOP_WINDOW_SECONDS]
            if len(recent) >= WORKER_AUTH_LOOP_MAX_EXITS:
                self._auth_loop_stopped = {
                    'since': datetime.fromtimestamp(
                        recent[0], IST).isoformat(),
                    'count': len(recent),
                    'restarts': self.worker.restarts,
                    'token_issued_at': self._stored_token_issued_at()}
                print('worker stopped: %d paused_auth exits in 30 min; '
                      'not restarting until a new token arrives'
                      % len(recent), flush=True)
                self.worker = None
                return
            if time.time() >= self.worker.next_start:
                restarts = self.worker.restarts
                times = self.worker.restart_times
                backoff_idx = self.worker.backoff_idx
                auth_times = self.worker.auth_exit_times
                self.worker = Worker(self._worker_cmd(), self._child_env(),
                                     restarts=restarts, restart_times=times,
                                     backoff_idx=backoff_idx,
                                     auth_exit_times=auth_times)
                self.worker.start()

    # -- jobs -----------------------------------------------------------
    def _job_runner(self, job):
        """The runner run_job uses for a job: engine.py <command> as a
        child with the memory guard (run_job_streaming). Shared by the
        scheduler and the one-shot run (Task 2). A job may carry its own
        per-job limits in the schedule (timeout_s / rss_cap_mb); they
        apply to that job only -- jobs without them keep the defaults
        (timeout 1800 s, cap from RENDER_JOB_RSS_CAP_MB, default 350 MB).
        The adaptive_eod job sets both (measured 244 s, daily tree peak
        ~401 MB; cap 407 MB = 512 MB container less the ~105 MB
        supervisor, so the container cannot OOM from this job)."""
        def runner(name):
            if job['name'] == rj.ARCHIVE_TOPUP_JOB:
                # WP-A archive top-up dispatch only (JM-8 parser below
                # is untouched): live/archive_topup.py lands with WP-B;
                # until then record an explicit dry-run stub.
                from pathlib import Path as _Path
                topup = (_Path(__file__).resolve().parents[2]
                         / 'live' / 'archive_topup.py')
                if not topup.exists():
                    return rj.archive_topup_stub_result()
                cmd = rj.archive_topup_argv(job, sys.executable, topup)
            elif job['name'] == rj.REALMONEY_JOB:
                # N6: read-only evening report child (realmoney/
                # evening_report.py); isolated, 5-minute timeout
                # from the schedule entry, writes only the local
                # state JSON served by GET /realmoney/latest.
                from pathlib import Path as _Path
                repo_root = _Path(__file__).resolve().parents[2]
                cmd = rj.realmoney_argv(
                    sys.executable, repo_root,
                    datetime.now(IST).date())
            elif job['name'] == 'adaptive_eod':
                # Dispatch adaptive_runner.py directly (same pattern as
                # adaptive_archive above) so an idle engine.py parent
                # (~50 MB RSS) does not sit inside tree_rss_mb while
                # adaptive_daily.py / candidate_shadow.py run.
                from pathlib import Path as _Path
                runner_py = (_Path(__file__).resolve().parents[2]
                             / 'live' / 'adaptive_runner.py')
                if runner_py.is_file():
                    # Weekend catch-up: on a non-trading day this
                    # becomes eod --catch-up through the last
                    # completed session (render_jobs.adaptive_eod_argv);
                    # a trading day keeps the single-session shape.
                    cmd = rj.adaptive_eod_argv(
                        sys.executable, runner_py,
                        datetime.now(IST).date(),
                        getattr(self, 'config', None) or {})
                else:
                    cmd = [sys.executable, 'engine.py', job['command']]
            else:
                cmd = [sys.executable, 'engine.py', job['command']]
                args = job.get('args') or []
                if isinstance(args, list) and all(
                        isinstance(a, str) for a in args):
                    cmd = cmd + args
            timeout = job.get('timeout_s') or 1800
            rss_cap = job.get('rss_cap_mb')
            res = run_job_streaming(cmd, self._child_env(),
                                    timeout=timeout, rss_cap_mb=rss_cap)
            # A BLOCKED adaptive simulation rides in the child's JSON
            # report. The adaptive runner pretty-prints it
            # (json.dumps(out, indent=1)), so parse the whole tail
            # as one JSON document first; other jobs print one JSON
            # line, so fall back to the last non-empty line. Surface
            # its status so run_job records 'blocked' instead of 'ok'
            # (Grok review of PR #25). Any other job's output, and any
            # unparseable tail, is untouched.
            tail_text = str(res.get('stdout_tail') or '')
            parsed = None
            for candidate in (tail_text.strip(),
                              tail_text.strip().splitlines()[-1]
                              if tail_text.strip() else ''):
                try:
                    value = json.loads(candidate)
                except Exception:
                    continue
                if isinstance(value, dict):
                    parsed = value
                    break
            if not isinstance(parsed, dict) and \
                    job['name'] == 'adaptive_eod' and \
                    res.get('exit_code') == 0:
                # JM-8: the report is longer than the 2000-char
                # tail, so the tail starts mid-document and cannot
                # parse. Scan it for simulation_status text (the
                # hoisted status is last in the report, so it
                # survives the tail): any BLOCKED is blocked, a
                # readable non-BLOCKED status (SIMULATED) stays
                # ok, and no readable status at all fails closed
                # as blocked instead of recording 'ok' for a day
                # that may not have simulated.
                import re as _re
                found = _re.findall(
                    r'"simulation_status"\s*:\s*"([^"]+)"',
                    tail_text)
                blocked = [x for x in found
                           if x.startswith('BLOCKED')]
                if blocked:
                    res = dict(res)
                    res['simulation_status'] = blocked[-1]
                elif not found:
                    res = dict(res)
                    res['simulation_status'] = \
                        'BLOCKED_REPORT_UNREADABLE'
            if isinstance(parsed, dict):
                # JM-8: the status may be top-level (hoisted by the
                # runner), nested under daily{} (older runner), or
                # per-day in a catch-up report. Any BLOCKED wins.
                sims = [parsed.get('simulation_status')]
                daily = parsed.get('daily')
                if isinstance(daily, dict):
                    sims.append(daily.get('simulation_status'))
                for entry in parsed.get('days') or []:
                    if isinstance(entry, dict):
                        sims.append(entry.get('simulation_status'))
                sim = next((x for x in sims if isinstance(x, str)
                            and x.startswith('BLOCKED')), None)
                if sim:
                    res = dict(res)
                    res['simulation_status'] = sim
                elif job['name'] == 'adaptive_eod' and \
                        res.get('exit_code') == 0 and \
                        parsed.get('status') == 'OK' and \
                        not any(isinstance(x, str) and x
                                for x in sims):
                    # An OK adaptive report with no simulation
                    # status anywhere says nothing about whether
                    # the day simulated: fail closed as blocked.
                    res = dict(res)
                    res['simulation_status'] = \
                        'BLOCKED_REPORT_UNREADABLE'
                # P5-01 (sync-partial brief Task 2): a 'partial'
                # report rides the same way, so run_job records
                # 'partial' for sync_history instead of 'ok'.
                if parsed.get('status') == 'partial':
                    res = dict(res)
                    res['report_status'] = 'partial'
                    res['report'] = parsed
            if job['name'] in PARTIAL_REPORT_KINDS and \
                    res.get('report_status') != 'partial' and \
                    not (isinstance(parsed, dict)
                         and parsed.get('status') == 'ok'):
                # Stdout is truncated (the 692-symbol report is
                # longer than the 2000-char tail) or unparseable:
                # read the paper_runs row the engine already wrote
                # instead of trusting exit 0 alone.
                row = _latest_run(
                    getattr(self, 'store', None),
                    getattr(self, 'namespace', None),
                    PARTIAL_REPORT_KINDS[job['name']])
                res = dict(res)
                if row is not None and row.get('status') == 'partial':
                    res['report_status'] = 'partial'
                    res['report'] = row.get('details') or {}
                elif row is not None and row.get('status') == 'ok':
                    pass
                else:
                    # Neither stdout nor paper_runs says what the
                    # sync did: fail closed to 'partial' (a hidden
                    # 0/N is worse than one extra retry, and Task 3
                    # caps attempts at two).
                    res['report_status'] = 'partial'
                    res['report_error'] = 'report_unreadable'
            if job['name'] == 'surveillance_snapshot' and \
                    res.get('exit_code') == 0:
                snap = parsed.get('evening_snapshot') if isinstance(parsed, dict) else None
                written = isinstance(snap, dict) and snap.get('written') is True
                reason = snap.get('reason') if isinstance(snap, dict) else None
                if not written and not isinstance(parsed, dict):
                    import re as _re
                    m_wr = _re.search(r'"evening_snapshot"\s*:\s*\{[^}]*"written"\s*:\s*(true|false)', tail_text)
                    if m_wr and m_wr.group(1) == 'true':
                        written = True
                    elif reason is None:
                        # B08: the full report exceeds the stdout
                        # tail, so the parsed dict is gone; keep the
                        # snapshot refusal reason (e.g.
                        # source_not_live_ok_asm) instead of recording
                        # only the generic not-written error.
                        m_reason = _re.search(
                            r'"evening_snapshot"\s*:\s*\{[^}]*'
                            r'"reason"\s*:\s*"([A-Za-z0-9_]+)"',
                            tail_text)
                        if m_reason:
                            reason = m_reason.group(1)
                if not written:
                    res = dict(res)
                    res['exit_code'] = 1
                    res['report_error'] = str(reason or 'evening_snapshot_not_written')
            return res
        if job['name'] == rj.REALMONEY_JOB:
            # N6-5: failure isolation in the real supervisor path:
            # a child exception becomes a failed-job result, never
            # propagates into the scheduler / next job.
            def isolated(name, _runner=runner):
                return rj.run_realmoney_job_isolated(_runner)
            return isolated
        return runner

    def _run_job_sync(self, job, now=None, record_day=None):
        now = now or datetime.now(IST)
        # record_day: the trade_date the run is recorded under. Only
        # the manual morning recovery sync passes it (the previous
        # trading day whose bar it loads); the child process itself
        # always uses the wall clock, so the target bar is unchanged.
        day = record_day or now.date().isoformat()
        # Record the run in render_job_runs (the scheduler's record);
        # a job that already completed today is never started (the
        # guard lives in record_job_start as well as in the due
        # check). The record is best-effort: run_job's paper_job_runs
        # row stays authoritative, so a record failure never blocks
        # the job itself.
        try:
            started = rfs.record_job_start(
                self.store, self.namespace, job['name'], day)
        except Exception:
            started = True
        if not started:
            self._job_state_cache = None
            return
        result = None
        try:
            result = rj.run_job(self.store, self.namespace, job['name'],
                                day, self.owner_id, self._job_runner(job))
            # Non-zero child: its sanitized/truncated stderr tail goes
            # to supervisor stdout (Render logs); success stays silent.
            emit_child_failure_stderr(job['name'], result)
            status, error = 'ok', None
            if isinstance(result, dict):
                # A child that exited nonzero failed: record 'error'
                # in render_job_runs too, matching the paper_job_runs
                # row run_job just wrote, so /health.schedule shows
                # it and the day is not counted as done. (Before
                # this, a failed adaptive_eod child was recorded
                # 'ok' here as well as in paper_job_runs.)
                exit_code = result.get('exit_code')
                if isinstance(exit_code, int) and exit_code == 75:
                    # EX_TEMPFAIL: the engine lock was held, so the
                    # child did not run. A transient "retry later":
                    # record 'retry' in render_job_runs too,
                    # matching the paper_job_runs row run_job just
                    # wrote, so /health.schedule shows it.
                    status, error = 'retry', 'child_exit_75'
                elif isinstance(exit_code, int) and exit_code != 0:
                    status, error = 'error', (
                        str(result.get('report_error'))
                        if result.get('report_error')
                        else 'child_exit_%s' % exit_code)
                else:
                    # A BLOCKED adaptive simulation is not a success:
                    # the day was not simulated, so record 'blocked'
                    # (with the reason) in render_job_runs too,
                    # matching the paper_job_runs row run_job just
                    # wrote.
                    sim = result.get('simulation_status')
                    if isinstance(sim, str) and sim.startswith('BLOCKED'):
                        status, error = 'blocked', sim
                    elif job['name'] in PARTIAL_REPORT_KINDS and \
                            result.get('report_status') == 'partial':
                        # P5-01 + WP-3/JM-2: the child's report said
                        # 'partial' on exit 0 — record 'partial' in
                        # render_job_runs too, with the reason as the
                        # error code, so /health.schedule shows it and
                        # the day is not counted done. For scan /
                        # scan_finalise the error names the missing
                        # symbols (first 10) and their count.
                        rep = result.get('report') or {}
                        if job['name'] == 'sync_history':
                            sync = rep.get('sync') or {}
                            error = (sync.get('stopped')
                                     or rep.get('benchmark_sync_error')
                                     or result.get('report_error')
                                     or 'partial_sync')
                        else:
                            missing = sorted(set(
                                rep.get('unavailable_current_symbols')
                                or rep.get('missing_symbols') or []))
                            error = ('missing_symbols:%d:%s' % (
                                len(missing), ','.join(missing[:10]))
                                if missing else
                                result.get('report_error')
                                or 'partial_scan')
                        status = 'partial'
        except Exception as ex:
            # Recorded in paper_job_runs; the next tick retries
            # in-window. A job exception never kills the scheduler
            # or the worker.
            status, error = 'error', type(ex).__name__
        try:
            rfs.record_job_finish(
                self.store, self.namespace, job['name'], day,
                status, error)
        except Exception:
            pass
        _record_job_telemetry(self.store, self.namespace,
                              job['name'], day, result)
        # Turso read budget: the job tables just changed; the next
        # tick re-reads them instead of using the cached job state.
        self._job_state_cache = None
        # SM-16: /health job state must match render_job_runs within
        # 60 s; force the store refresh on the next tick (<=60 s)
        # instead of waiting out the 300 s health interval.
        self._health_force_refresh = True

    def _refresh_health_store(self, force=False):
        """Refresh the cached /health store fields (Task 3), at most
        once per rh.health_refresh_seconds() (300 s in NSE market hours,
        1800 s otherwise; Turso read budget) unless forced.
        One refresh is a handful of SELECTs; /health itself never
        touches the store. A failed refresh keeps the last good values
        (stale, with store_age_s growing) and marks store_ok false;
        it never raises into the tick or /health. Also updates
        self.breakers from the same job rows."""
        cache = getattr(self, '_health_cache', None)
        if cache is None:
            cache = rh.new_health_cache()
            self._health_cache = cache
        if not force and cache.get('refreshed_at') is not None and \
                time.time() - cache['refreshed_at'] < \
                rh.health_refresh_seconds(datetime.now(IST)):
            return cache
        err = None
        result = None
        try:
            # The loaded schedule and config feed /health.schedule
            # (full daily schedule, brief 23 Nov 2026). A schedule
            # load failure leaves that field unknown, never the whole
            # refresh failed.
            try:
                sched = rsch.load_schedule(mode=self.mode)
            except Exception:
                sched = None
            result = rh.refresh_store_fields(
                self.store, self.namespace, self.mode,
                schedule=sched, config=self.config)
            # Turso read budget: fold the store's rows-read counter into
            # the IST-day total (persisted; one WARN event per day over
            # RENDER_TURSO_ROWS_READ_WARN). Never fails the refresh.
            try:
                meter = getattr(self, '_read_meter', None)
                if meter is None:
                    meter = rb.ReadMeter(self.store, self.namespace)
                    self._read_meter = meter
                result['fields']['store_rows_read'] = meter.sample(
                    datetime.now(IST),
                    persist=bool(getattr(self, 'lease_held', False)))
                result.get('reasons', {}).pop('store_rows_read', None)
            except Exception as ex:
                result.setdefault('reasons', {})['store_rows_read'] = \
                    type(ex).__name__
            if not result.get('ok'):
                # The store answered nothing: every read group failed.
                err = 'store_unreachable'
        except Exception as ex:
            err = type(ex).__name__
        if err is not None:
            reasons = dict(cache.get('reasons') or {})
            reasons['store_refresh'] = err
            if cache.get('refreshed_at') is None:
                # No good data yet: every field is unknown because the
                # store could not be read, not because it is empty.
                reasons = {k: 'store_unreachable'
                           for k in (cache.get('fields') or {})}
                reasons['store_refresh'] = err
            self._health_cache = {
                'ok': False, 'refreshed_at': cache.get('refreshed_at'),
                'error': err, 'fields': cache.get('fields') or {},
                'reasons': reasons}
            return self._health_cache
        self._health_cache = {
            'ok': True, 'refreshed_at': time.time(),
            'error': None, 'fields': result['fields'],
            'reasons': result['reasons']}
        self.breakers = result['fields'].get('breakers') or {}
        return self._health_cache

    def _refresh_breakers(self):
        """Re-read the open crash-loop breakers from the store into
        self.breakers. The store is authoritative; on a read failure
        the last known breakers stand (a breaker is never silently
        cleared by a transient store error)."""
        try:
            day = datetime.now(IST).date().isoformat()
            self.breakers = rj.open_breakers(self.store, self.namespace,
                                             day)
        except Exception:
            pass
        return self.breakers

    # Turso read budget: the job tables are read into an in-memory
    # job state at most every JOB_STATE_TTL_S (by the tick's clock),
    # after every job this supervisor finishes, and fresh again right
    # before a job is started, so the 60 s tick no longer reads them
    # on every idle tick. A job started by another process shows up
    # within the TTL; it is never re-run because the start decision
    # always uses a fresh read (and record_job_start guards it too).
    JOB_STATE_TTL_S = 600

    def _job_state(self, now, force=False):
        """{'day', 'loaded_at', 'last', 'completed'} for `now`'s IST
        day, cached; None when last_run_times cannot be read (the
        tick then starts nothing, as before). `completed` is None when
        its read failed (catch-up skipped, adaptive_eod held back, as
        before). Breakers are refreshed into self.breakers on every
        reload (a read failure keeps the last known breakers)."""
        day = now.date().isoformat()
        cache = getattr(self, '_job_state_cache', None)
        if (not force and cache is not None and cache['day'] == day
                and 0 <= (now - cache['loaded_at']).total_seconds()
                < self.JOB_STATE_TTL_S):
            return cache
        try:
            last = rj.last_run_times(self.store, self.namespace, now=now)
        except Exception:
            self._job_state_cache = None
            return None
        try:
            completed = rfs.completed_jobs_today(
                self.store, self.namespace, day)
        except Exception:
            completed = None
        self._refresh_breakers()
        cache = {'day': day, 'loaded_at': now, 'last': last,
                 'completed': completed}
        self._job_state_cache = cache
        return cache

    def _scan_retry_budget(self):
        """(remaining, reserve) for the scan-retry Fyers guard
        (I23 on Render).

        remaining is the Fyers day budget left (the per-day limit
        less the used count from the health cache), or None when the
        usage is unknown. reserve is the config reserve kept for EOD
        and sync_history. Live mode uses the shared day budget;
        trial mode uses the trial day cap and the trial counter.
        Unknown usage fails open: the scan itself makes no Fyers
        calls, so it cannot breach the budget — the reserve is a
        policy guard for the evening jobs, not a cap the scan needs.
        Since the I23 rework it is alert-only: a low budget writes
        one ERROR scan_retry_budget_warning event and the retry
        still runs. (M2: the warning has its own event type so it
        cannot suppress a later scan_abandoned deadline event.)
        """
        md = self.config.get('market_data') or {}
        reserve = md.get('scan_retry_reserve_requests',
                         SCAN_RETRY_RESERVE_REQUESTS_DEFAULT)
        try:
            reserve = int(reserve)
        except (TypeError, ValueError):
            reserve = SCAN_RETRY_RESERVE_REQUESTS_DEFAULT
        cache = getattr(self, '_health_cache', None) or {}
        fields = cache.get('fields') or {}
        if self.mode == 'trial':
            used = fields.get('trial_budget_day_used')
            limit = rt.trial_caps()['day']
        else:
            used = fields.get('fyers_budget_day_used')
            limit = md.get('budget_requests_per_day', 4000)
        if used is None:
            return None, reserve
        try:
            return max(0, int(limit) - int(used)), reserve
        except (TypeError, ValueError):
            return None, reserve

    def _maybe_emit_scan_deadline_abandoned(self, now, completed=None):
        """Write one ERROR scan_abandoned event (reason
        scan_deadline_reached) when the scan-retry deadline has
        passed with no ok scan today (I23 rework, Grok review).

        Never writes on a non-trading day, when an ok scan already
        ran, or when this supervisor does not hold the lease (a
        standby supervisor never writes for the day). The emit
        itself is once-per-day: a second tick finds the event
        already recorded. Never raises into the tick.

        `completed` is the cached completed-jobs set for today
        when the caller already holds it (from _job_state); when
        None it is read here. Passing the cached set keeps idle
        ticks from re-reading the job tables (read budget)."""
        if not getattr(self, 'lease_held', False):
            return
        day = now.date()
        try:
            if not rfs.is_trading_day_config(day, self.config):
                return
            if now.time() < rfs.scan_retry_deadline(self.config):
                return
        except Exception:
            return
        if completed is None:
            try:
                completed = rfs.completed_jobs_today(
                    self.store, self.namespace, day.isoformat())
            except Exception:
                return
        if completed is None or 'scan' in completed:
            return
        import render_boot as rb
        try:
            rb.emit_scan_abandoned_audit(
                self.store, self.namespace,
                reason='scan_deadline_reached', day=day)
        except Exception:
            pass

    def _pick_due_jobs(self, sched, now, state):
        """The due jobs for `now` from a job state (the pre-cache
        _manage_jobs selection, unchanged)."""
        last = state['last']
        completed = state['completed']
        # Last scan attempt (I23 on Render): retries are spaced at
        # least 15 minutes apart. Best-effort: an unreadable store
        # leaves the last attempt unknown, and the scan runs (it makes
        # no Fyers calls itself, so it cannot breach the budget). The
        # value comes from paper_job_runs, so spacing survives a
        # supervisor restart (S2). Read it only when a scan could
        # actually be offered (scan not completed ok today) — when
        # the scan already ran ok, neither catch-up nor the normal
        # due window can offer it again, so reading on every idle
        # tick would re-read the job tables and defeat the 10-minute
        # job-state cache (read budget).
        last_scan_start = None
        if 'scan' not in (completed or set()):
            try:
                last_scan_start = rj.last_job_start(
                    self.store, self.namespace, 'scan',
                    now.date().isoformat())
            except Exception:
                last_scan_start = None
        # Last sync_history attempt (sync-partial brief Task 3): the
        # same spacing/attempt rules must apply on both the catch-up
        # path and the normal due window, or a 'partial' sync would
        # be re-offered on every tick until 18:00 and trip the
        # breaker. Best-effort like the scan read above. Read it only
        # when a sync could actually be offered — its slot has passed
        # and the evening catch-up window (until 19:00) is still
        # open. Reading it on every idle tick outside the window
        # would defeat the 10-minute job-state cache (read budget).
        last_sync_start = None
        last_sync_outcome = None
        sync_slot = None
        sync_job = next((j for j in (sched or {}).get('jobs', [])
                         if j.get('name') == 'sync_history'), None)
        if sync_job is not None:
            try:
                sync_slot = rfs._slot_today(sync_job, now.date())
            except Exception:
                sync_slot = None
        if ('sync_history' not in (completed or set())
                and sync_slot is not None and sync_slot <= now
                and now.time() < rfs.CATCH_UP_SYNC_HISTORY_UNTIL):
            try:
                last_sync_outcome = rj.last_job_outcome(
                    self.store, self.namespace, 'sync_history',
                    now.date().isoformat())
                if last_sync_outcome is not None:
                    last_sync_start = last_sync_outcome.get('last_start')
            except Exception:
                last_sync_start = None
                last_sync_outcome = None
        # Startup catch-up first (full schedule, brief 23 Nov 2026):
        # a missed scan (before 15:00) or a missed EOD (after 16:10)
        # after a restart is a trading job and outranks housekeeping.
        # The normal 30-minute window is too short for a restart
        # mid-morning, so catch-up covers it, each exactly once per
        # trade_date. Completed jobs come from both job tables, so a
        # job that finished through the older path is not re-run
        # after a restart. On a normal tick the catch-up is empty
        # (the slot has not passed yet, or the job already ran).
        due = []
        if completed is not None:
            try:
                last_attempt = {}
                if last_scan_start is not None:
                    last_attempt['scan'] = last_scan_start
                if last_sync_start is not None:
                    last_attempt['sync_history'] = last_sync_start
                last_outcome = {}
                if last_sync_outcome is not None:
                    last_outcome['sync_history'] = {
                        'status': last_sync_outcome.get('status'),
                        'attempt': last_sync_outcome.get('attempt')}
                due = rfs.catch_up_due_jobs(
                    sched, now, completed, self.config,
                    last_attempt=last_attempt or None,
                    last_outcome=last_outcome or None)
            except Exception:
                due = []
        # A job whose breaker is open is not started again today.
        # Apply the filter to the catch-up list BEFORE deciding to
        # fall back to the normal schedule: if every catch-up job
        # is breaker-blocked (e.g. eod failed 3 times), the tick
        # must still consider the normal due jobs (e.g.
        # sync_history at 17:30) instead of running nothing for
        # the rest of the evening.
        due = [j for j in due if j['name'] not in self.breakers]
        if not due:
            try:
                due = rsch.due_jobs(sched, now=now, last_run=last)
            except Exception:
                return []
            due = [j for j in due if j['name'] not in self.breakers]
            if not due:
                return []
        # WP-3/JM-2 bounded morning retries: a partial scan is
        # retried at most SCAN_PARTIAL_MAX_ATTEMPTS times in total
        # (15-min spacing below), and scan_finalise runs once a day.
        # Without the caps a permanently missing symbol would keep
        # both due all morning. Failed/error scans keep the existing
        # catch-up behaviour; only 'partial' is capped here.
        def _outcome(job_name):
            try:
                return rj.last_job_outcome(
                    self.store, self.namespace, job_name,
                    now.date().isoformat())
            except Exception:
                return None
        if any(j['name'] == 'scan' for j in due):
            outcome = _outcome('scan')
            if outcome is not None and \
                    outcome.get('status') == 'partial' and \
                    (outcome.get('attempt') or 0) >= \
                    SCAN_PARTIAL_MAX_ATTEMPTS:
                due = [j for j in due if j['name'] != 'scan']
        if any(j['name'] == 'scan_finalise' for j in due):
            outcome = _outcome('scan_finalise')
            if outcome is not None and \
                    (outcome.get('attempt') or 0) >= 1:
                due = [j for j in due
                       if j['name'] != 'scan_finalise']
        # WP-3/JM-2: at/after 09:10 the finalise job outranks a scan
        # catch-up retry, so picks are stamped FINAL on time even
        # when a retry was also due this tick. The finalise scan
        # itself repairs missing bars (bounded sync), so no signal
        # is lost by preferring it.
        if SCAN_FINALISE_WINDOW[0] <= now.time() \
                < SCAN_FINALISE_WINDOW[1] and \
                'scan_finalise' not in (completed or set()) and \
                'scan_finalise' not in self.breakers:
            finalise = next(
                (j for j in (sched or {}).get('jobs', [])
                 if j.get('name') == 'scan_finalise'
                 and j.get('enabled', True)), None)
            if finalise is not None:
                outcome = _outcome('scan_finalise')
                if outcome is None or \
                        (outcome.get('attempt') or 0) < 1:
                    return [finalise]
        # Adaptive EOD depends on today's history sync (Grok review of
        # PR #25): the adaptive job needs sync_history's data, so it
        # must not run before sync_history has finished ok today. The
        # sync is listed before adaptive in render_schedule.json, so
        # when both are due the sync runs first; this filter covers the
        # case where the sync's window has passed without an ok run
        # (then adaptive waits for tomorrow instead of running on
        # stale data). A store read failure leaves the dependency
        # unsatisfied: the job is skipped this tick, never run blind.
        if any(j['name'] == 'adaptive_eod' for j in due):
            if 'sync_history' not in (completed or set()):
                due = [j for j in due if j['name'] != 'adaptive_eod']
        # Scan spacing (I23 on Render): a scan retry never starts
        # within 15 minutes of the previous scan attempt, whichever
        # path offered it — so a crash loop can never burst, even
        # when the breaker reopens.
        if any(j['name'] == 'scan' for j in due):
            if last_scan_start is not None and \
                    now - last_scan_start < timedelta(minutes=15):
                due = [j for j in due if j['name'] != 'scan']
        # Sync spacing (sync-partial brief Task 3): the same rule
        # for a 'partial'/'retry' sync, on whichever path offered
        # it — at most one retry, at least 15 minutes after the
        # last attempt. Other outcomes (ok, failed, error) keep
        # today's behaviour.
        if any(j['name'] == 'sync_history' for j in due):
            if last_sync_outcome is not None and \
                    last_sync_outcome.get('status') in ('partial',
                                                        'retry'):
                if (last_sync_outcome.get('attempt') or 0) >= 2 or (
                        last_sync_start is not None and
                        now - last_sync_start < timedelta(minutes=15)):
                    due = [j for j in due
                           if j['name'] != 'sync_history']
        # WP-A archive top-up: at most max_retries (2) retries after
        # the first attempt today, whichever path offered it.
        if any(j['name'] == rj.ARCHIVE_TOPUP_JOB for j in due):
            try:
                outcome = rj.last_job_outcome(
                    self.store, self.namespace, rj.ARCHIVE_TOPUP_JOB,
                    now.date().isoformat())
                attempts = (outcome or {}).get('attempt') or 0
            except Exception:
                attempts = 0
            archive_job = next(
                j for j in due if j['name'] == rj.ARCHIVE_TOPUP_JOB)
            if not rj.archive_retry_allowed(archive_job, attempts):
                due = [j for j in due
                       if j['name'] != rj.ARCHIVE_TOPUP_JOB]
        return due

    def _manage_jobs(self, now=None):
        if self._job_thread is not None and self._job_thread.is_alive():
            return
        now = now or datetime.now(IST)
        try:
            sched = rsch.load_schedule(mode=self.mode)
        except Exception:
            return
        state = self._job_state(now)
        if state is None:
            # Job state unreadable: fall back to a direct read for
            # the deadline check (as before), then return.
            self._maybe_emit_scan_deadline_abandoned(now)
            return
        # Scan-retry deadline (I23 rework, Grok review): once the
        # retry deadline has passed with no ok scan today, write one
        # ERROR scan_abandoned event for the day (ready for I22).
        # Runs on every tick where no job is running — even when
        # nothing is due — and only while this supervisor holds the
        # lease. Uses the cached completed set so idle ticks do not
        # re-read the job tables (read budget).
        self._maybe_emit_scan_deadline_abandoned(
            now, completed=state.get('completed'))
        due = self._pick_due_jobs(sched, now, state)
        if not due:
            return
        # Something looks due on the cached state: decide on a fresh
        # read of the job tables before starting it.
        state = self._job_state(now, force=True)
        if state is None:
            return
        due = self._pick_due_jobs(sched, now, state)
        if not due:
            return
        job = due[0]
        # Single writer (full schedule): a write job only runs when
        # this supervisor holds the lease. The tick gates on it, so
        # this is defense in depth for a lease lost mid-tick; the
        # skip is recorded so /health.schedule shows it.
        if not self.lease_held:
            try:
                rfs.record_job_skipped(
                    self.store, self.namespace, job['name'],
                    now.date().isoformat(), 'lease_held_by_other')
            except Exception:
                pass
            return
        # Scan-retry Fyers reserve (I23 rework, Grok review):
        # alert-only, after the lease check. A scan retry costs no
        # Fyers calls, so a low remaining day budget never blocks
        # it — the supervisor writes one ERROR
        # scan_retry_budget_warning event for the day (ready for I22)
        # and still runs the scan. The write is after the lease
        # check: a standby supervisor never writes it. The first
        # scan of the day is never gated either. (M2: the warning
        # uses its own event type so it cannot suppress a later
        # scan_abandoned / scan_deadline_reached event for the day.)
        if job['name'] == 'scan':
            last_scan_start = None
            try:
                last_scan_start = rj.last_job_start(
                    self.store, self.namespace, 'scan',
                    now.date().isoformat())
            except Exception:
                last_scan_start = None
            if last_scan_start is not None:
                remaining, reserve = self._scan_retry_budget()
                if remaining is not None and remaining < reserve:
                    import render_boot as rb
                    try:
                        rb.emit_scan_abandoned_audit(
                            self.store, self.namespace, remaining, reserve,
                            reason='fyers_budget_below_scan_retry_reserve',
                            day=now.date(),
                            event_type='scan_retry_budget_warning')
                    except Exception:
                        pass
        # Manual-trigger lock (manual_trigger.JOB_LOCK): one job at a
        # time across the service. A manual run holds it; the
        # scheduler defers to the next tick instead of starting a
        # second job. Non-blocking, so the tick never waits. The
        # spawned wrapper releases it when the job settles.
        if not mt.JOB_LOCK.acquire(blocking=False):
            return
        try:
            self._job_thread = threading.Thread(
                target=self._run_job_sync_locked, args=(job, now),
                daemon=True)
            self._job_thread.start()
        except Exception:
            try:
                mt.JOB_LOCK.release()
            except Exception:
                pass
            raise

    def _run_job_sync_locked(self, job, now=None):
        """_run_job_sync holding the manual-trigger job lock.

        _manage_jobs takes mt.JOB_LOCK before spawning (non-blocking;
        a held lock defers the job to the next tick), and this
        wrapper releases it when the job settles — so a scheduled run
        and a manual trigger can never run at the same time."""
        try:
            self._run_job_sync(job, now)
        finally:
            try:
                mt.JOB_LOCK.release()
            except Exception:
                pass
    # -- boot-time one-shot actions (Tasks 1-2) ----------------------
    def _run_probe_child(self):
        """Spawn the quote-probe child and return its run_job_streaming
        result (or raise subprocess.TimeoutExpired). Tests replace this
        with a canned result; the default runs the real child, which
        imports the engine in its own process and exits with it, so
        the supervisor never pays the numpy/pandas import."""
        cmd = [sys.executable, 'render_quote_probe.py']
        return run_job_streaming(cmd, self._child_env(), timeout=120)

    def _maybe_run_quote_probe(self):
        """Run the one-shot quote probe (Task 1) when enabled.

        Returns the recorded result, a refusal record, or None when
        the env is unset. The result is written to paper_runtime_kv
        (key 'quote_probe') and to the audit event
        'render_quote_probe'; /health serves it from the refresher's
        cache. A refusal never writes to the store. Never raises into
        the tick."""
        import render_boot as rb
        if not rb.probe_enabled():
            return None
        ok, reason = rb.guard_ok(self.mode, self.namespace)
        if not ok:
            print('quote probe refused: %s' % reason, flush=True)
            return {'status': 'refused', 'reason': reason,
                    'symbols': list(rb.PROBE_SYMBOLS),
                    'at': datetime.now(IST).isoformat()}
        try:
            res = self._run_probe_child()
        except subprocess.TimeoutExpired:
            result = rb.probe_failed_result(
                'probe_timeout', 'quote probe child timed out')
        except Exception as ex:
            result = rb.probe_failed_result(
                'probe_child_failed', type(ex).__name__)
        else:
            result = rb.probe_result_from_child(res)
        try:
            result['audit_ok'] = rb.emit_probe_audit(
                self.store, self.namespace, result)
        except Exception:
            result['audit_ok'] = False
        try:
            rb.kv_put(self.store, self.namespace, rb.QUOTE_PROBE_KEY,
                      result)
        except Exception as ex:
            print('quote probe kv write failed: %s' % type(ex).__name__,
                  flush=True)
        return result

    def _maybe_run_once_job(self):
        """Run the one-shot trial job (Task 2) when requested.

        Returns a status record, or None when RENDER_RUN_ONCE is
        unset. The job goes through the normal job runner (paper_job_
        runs, RSS cap, crash-loop breaker) even though it is in
        RENDER_DISABLED_JOBS, and a done-marker keyed by date+job is
        written after the run settles, so a restart never repeats it.
        A refusal or an open breaker writes no marker and starts
        nothing. Never raises into the tick."""
        import render_boot as rb
        job_name = rb.run_once_requested()
        if job_name is None:
            return None
        ok, reason = rb.guard_ok(self.mode, self.namespace)
        if not ok:
            print('run-once refused: %s' % reason, flush=True)
            return {'status': 'refused', 'reason': reason, 'job': job_name}
        day = datetime.now(IST).date().isoformat()
        if rb.run_once_done(self.store, self.namespace, job_name, day) \
                is not None:
            return {'status': 'already_done', 'job': job_name, 'day': day}
        job = rb.find_run_once_job(job_name)
        if job is None:
            print('run-once refused: no enabled trial job %r' % job_name,
                  flush=True)
            return {'status': 'refused', 'reason': 'job_not_found',
                    'job': job_name}
        if rj.breaker_open(self.store, self.namespace, job_name, day):
            print('run-once skipped: breaker open for %s' % job_name,
                  flush=True)
            return {'status': 'skipped', 'reason': 'breaker_open',
                    'job': job_name, 'day': day}
        if self._job_thread is not None and self._job_thread.is_alive():
            return {'status': 'skipped', 'reason': 'job_already_running',
                    'job': job_name, 'day': day}
        # Manual-trigger lock: one job at a time across the service.
        # A manual run holds it; the run-once defers (no marker is
        # written, so a later tick can still run it).
        if not mt.JOB_LOCK.acquire(blocking=False):
            return {'status': 'skipped', 'reason': 'job_already_running',
                    'job': job_name, 'day': day}

        def _run():
            try:
                try:
                    rj.run_job(self.store, self.namespace, job['name'],
                               day, self.owner_id, self._job_runner(job))
                    outcome = {'status': 'ok'}
                except Exception as ex:
                    outcome = {'status': 'error',
                               'error': type(ex).__name__}
                try:
                    rb.mark_run_once(self.store, self.namespace, job_name,
                                     day, outcome)
                except Exception:
                    pass
            finally:
                try:
                    mt.JOB_LOCK.release()
                except Exception:
                    pass

        try:
            self._job_thread = threading.Thread(target=_run, daemon=True)
            self._job_thread.start()
        except Exception:
            try:
                mt.JOB_LOCK.release()
            except Exception:
                pass
            raise
        return {'status': 'started', 'job': job_name, 'day': day}

    def _run_boot_actions(self):
        """One-shot boot actions (Tasks 1-2), once per supervisor boot.

        Runs on the first tick where the lease is held (so this
        supervisor is the active runner), before the worker starts.
        Each action never raises into the tick; a failure is printed
        (type only, never a secret) and the other action still runs.
        """
        if getattr(self, '_boot_actions_done', False):
            return
        self._boot_actions_done = True
        # Fyers token first, so the probe child (spawned below) gets
        # the fresh token through _child_env. Never raises into the
        # tick; a failure leaves the legacy token path untouched.
        try:
            mgr = getattr(self, '_fyers_auth', None)
            if mgr is not None:
                mgr.refresh(kind='scheduled')
        except Exception as ex:
            print('fyers token refresh error: %s' % type(ex).__name__,
                  flush=True)
        try:
            self._maybe_run_quote_probe()
        except Exception as ex:
            print('quote probe error: %s' % type(ex).__name__, flush=True)
        try:
            self._maybe_run_once_job()
        except Exception as ex:
            print('run-once error: %s' % type(ex).__name__, flush=True)

    def _maybe_refresh_token(self, now=None):
        """Daily 08:30 IST token refresh (retry window until 09:05).

        Only the active runner (lease held) refreshes, only on
        trading days, only inside 08:30-09:05 IST, and only when no
        token was obtained today yet. The supervisor tick runs every
        60 s, so a failed attempt is retried on the next tick until
        09:05, bounded by the manager (3 attempts per hour, 30-minute
        circuit). `now` is injectable for tests. Never raises into
        the tick."""
        mgr = getattr(self, '_fyers_auth', None)
        if mgr is None or not self.lease_held:
            return
        try:
            now = now or datetime.now(IST)
            # Cheap time check first: is_trading_day imports the
            # engine (slow), so it must only run inside the window,
            # never on every tick before the worker starts.
            if not (dt_time(8, 30) <= now.time() < dt_time(9, 5)):
                return
            if not rsch.is_trading_day(now.date()):
                return
            # last_success_date() is the token day (06:30-to-06:30
            # IST) of the last success: skip only when this token
            # day already has a token, never on calendar date alone
            # (a 02:49 token is dead from 06:30 the same date).
            if mgr.last_success_date() == rfa.fyers_token_day(now):
                return
            mgr.refresh(kind='scheduled')
        except Exception:
            pass

    # -- main tick ------------------------------------------------------
    def tick(self, now=None):
        now = now or datetime.now(IST)
        self.last_tick_at = time.time()
        self._retry_migrate()
        # Independent of the renewal thread: once the last confirmed
        # lease is older than LEASE_LOST_SECONDS, stop the worker and
        # do not run jobs unless the lease is acquired again below.
        last_confirm = getattr(self, 'last_lease_renew_at', None)
        if getattr(self, 'lease_held', False) and last_confirm is not None                 and time.time() - last_confirm >= rl.LEASE_LOST_SECONDS:
            self.lease_held = False
            self.lease.held = False
            if self.worker is not None:
                self.worker.stop()
                self.worker = None
            print('lease lost: no confirmed renewal for >= %d s; worker stopped'
                  % rl.LEASE_LOST_SECONDS, flush=True)
        # The background refresher (due-checked, at most once per
        # RENDER_HEALTH_REFRESH_S): /health serves its cache. A job
        # finish forces one refresh (SM-16, <=60 s to /health).
        self._refresh_health_store(
            force=bool(getattr(self, '_health_force_refresh', False)))
        self._health_force_refresh = False
        try:
            flag = rl.get_active_runner(self.store, self.namespace)
            self.store_error = None
        except Exception as ex:
            self.store_error = type(ex).__name__
            self.last_snapshot = self.snapshot(None)
            return self.last_snapshot
        self.last_flag = flag
        lease_was_held = self.lease_held
        if flag != 'render':
            if self.worker is not None:
                self.worker.stop()
                self.worker = None
            if self.lease_held:
                self.lease.release()
                self.lease_held = False
            if self.lease_held != lease_was_held:
                # The lease just changed hands: refresh so /health
                # shows the new lease state, not the pre-change cache.
                self._refresh_health_store(force=True)
            self.last_snapshot = self.snapshot(flag)
            return self.last_snapshot
        if not self.lease_held:
            try:
                self.lease_held = self.lease.acquire()
            except Exception as ex:
                # Lease acquire is a write. When the store refuses it
                # (quota) this used to raise out of tick; stay up, hold
                # no lease, run no worker (no fills without a lease).
                self.lease_held = False
                self._note_store_error(ex)
            if self.lease_held:
                self.last_lease_renew_at = time.time()
                # Writes work again (lease acquire is a write). A boot
                # migrate that was refused is retried by _retry_migrate,
                # which clears the flag itself.
                if self.store_write_blocked and not getattr(
                        self, '_migrate_retry_needed', False):
                    self.store_write_blocked = None
            if self.lease_held != lease_was_held:
                # The lease was just acquired in this tick, after the
                # start-of-tick refresh read no lease row: refresh
                # again so the snapshot shows the held lease.
                self._refresh_health_store(force=True)
            if not self.lease_held:
                # No lease: never keep a worker running (it could fill
                # while another runner owns the lease).
                if self.worker is not None:
                    self.worker.stop()
                    self.worker = None
                self.last_snapshot = self.snapshot(flag)
                return self.last_snapshot
        # One-shot boot actions (probe + run-once) on the first tick
        # where this supervisor holds the lease.
        self._run_boot_actions()
        # worker first (the primary process), then due jobs
        self._manage_worker()
        self._manage_jobs(now)
        # Daily 08:30 token refresh (retry window until 09:05). Runs
        # after the worker starts, so a slow calendar read here can
        # never delay the worker or serve a healthy snapshot with
        # the worker still stopped.
        self._maybe_refresh_token(now)
        self.last_snapshot = self.snapshot(flag)
        return self.last_snapshot

    def renew_lease(self):
        """Called by the renewal thread every 20 s while the lease is held."""
        if self.lease_held:
            try:
                renewed = self.lease.renew()
            except Exception as ex:
                # Renewal write failed (e.g. writes blocked). Keep the
                # lease only while the last successful renew/acquire is
                # younger than LEASE_LOST_SECONDS (< TTL 150 s); after
                # that the lease may have expired and been taken over,
                # so drop it and stop the worker: no fills without a
                # confirmed lease.
                self._note_store_error(ex)
                last = self.last_lease_renew_at
                # Renewals are 45 s apart. Do not wait for the next
                # attempt if that attempt would leave too little time
                # to stop the worker before the 150 s lease expires.
                if last is None or time.time() - last >= rl.LEASE_LOST_SECONDS or                         time.time() - last + rl.LEASE_RENEW_SECONDS >=                         rl.LEASE_TTL_SECONDS - WORKER_STOP_TIMEOUT_SECONDS:
                    self.lease_held = False
                    self.lease.held = False
                    if self.worker is not None:
                        try:
                            self.worker.stop()
                        except Exception:
                            pass
                        self.worker = None
                    print('lease lost: renewal failing for >= %d s; worker '
                          'stopped until the lease is re-acquired'
                          % rl.LEASE_LOST_SECONDS, flush=True)
                return
            self.lease_held = renewed
            if self.lease_held:
                self.last_lease_renew_at = time.time()
            elif self.worker is not None:
                # Another owner took the lease over.
                try:
                    self.worker.stop()
                except Exception:
                    pass
                self.worker = None

    def _note_store_error(self, ex):
        if store_write_blocked(ex):
            if not self.store_write_blocked:
                print('store_write_blocked: %s' % type(ex).__name__,
                      flush=True)
            self.store_write_blocked = 'store_write_blocked'

    def _retry_migrate(self):
        """Degraded boot: retry the schema migrate every
        MIGRATE_RETRY_SECONDS until writes are accepted again."""
        if not getattr(self, 'store_write_blocked', None):
            return
        if time.time() < self._migrate_retry_at:
            return
        self._migrate_retry_at = time.time() + MIGRATE_RETRY_SECONDS
        try:
            rs.migrate(self.store)
        except Exception as ex:
            if not store_write_blocked(ex):
                print('migrate retry failed: %s' % type(ex).__name__,
                      flush=True)
            return
        self.store_write_blocked = None
        self._migrate_retry_needed = False
        print('store writes restored: migrate ok', flush=True)

    def snapshot(self, flag):
        """Build the /health payload from memory only (Task 3).

        Never touches the store: the lease, jobs and all store-read
        fields come from the background refresher's cache
        (_refresh_health_store, driven by tick). Before the first
        refresh the fields are null with 'not_refreshed_yet' reasons.
        `getattr` fallbacks keep Supervisors constructed without
        __init__ (tests) working.
        """
        if flag is None:
            flag = self.last_flag
        cache = getattr(self, '_health_cache', None)
        if cache is None:
            cache = rh.EMPTY_HEALTH_CACHE
        fields = cache.get('fields') or {}
        reasons = dict(cache.get('reasons') or {})
        if getattr(self, 'store_write_blocked', None):
            reasons['store'] = 'store_write_blocked'
        worker = (self.worker.describe() if self.worker is not None
                  else {'state': 'stopped', 'pid': None, 'rss_mb': 0,
                        'restarts': 0, 'restarts_10m': 0,
                        'last_heartbeat_age_s': None})
        if self.store_error is not None:
            worker = dict(worker, state='crashed')
        # The heartbeat age comes from the store refresher (the worker
        # process itself does not report it); the rest is in-memory.
        # Fix 2: the worker's own status, consecutive failures and
        # last successful quote also come from the refresher (they are
        # read from the heartbeat row / the audit events, not from the
        # process), so /health shows a backoff instead of hiding it.
        worker = dict(worker, last_heartbeat_age_s=fields.get(
            'worker_last_heartbeat_age_s'),
            status=fields.get('worker_status'),
            consecutive_failures=fields.get(
                'worker_consecutive_failures'),
            last_quote_ok_at=fields.get('worker_last_quote_ok_at'))
        if worker.get('restarts_10m', 0) > WORKER_CRASH_LOOP_RESTARTS_10M:
            reasons['worker'] = 'worker_crash_loop'
        stopped = getattr(self, '_auth_loop_stopped', None)
        if stopped is not None:
            # The worker was deliberately stopped after repeated
            # paused_auth exits; /health shows it instead of
            # 'stopped' so an operator can tell it from a worker
            # that never started. Since/count ride on the log line
            # (build_snapshot keeps a fixed worker key set).
            worker = dict(worker, state='stopped_auth_loop',
                          restarts=stopped.get('restarts', 0))
        breakers = getattr(self, 'breakers', None) or {}
        if self.stopping:
            state = 'stopping'
        elif self.store_error is not None or worker['state'] in (
                'crashed', 'stopped_auth_loop'):
            state = 'degraded'
        elif getattr(self, 'store_write_blocked', None):
            state = 'degraded'
        elif breakers:
            # A breaker is protective, not a failure: the supervisor is
            # up and the worker runs, it just will not start that job
            # again today. State degraded, /health stays 200 (see
            # build_snapshot's ok rule).
            state = 'degraded'
        elif flag != 'render':
            state = 'idle_not_active_runner'
        elif not self.lease_held:
            state = 'standby'
        elif worker['state'] == 'running':
            state = 'active'
        else:
            state = 'starting'
        if self.lease_held and flag == 'render':
            role = 'active'
        elif flag == 'render':
            role = 'standby'
        else:
            role = 'idle'
        now = datetime.now(IST)
        today = now.date()
        session_open = False
        window = session_window(self.config, today)
        if window:
            moment = now.timetz().replace(tzinfo=None)
            session_open = window[0] <= moment < window[1]
        valid_through = self.config.get('calendar_valid_through')
        try:
            days_left = (date.fromisoformat(valid_through) - today).days \
                if valid_through else None
        except Exception:
            days_left = None
        caps = rt.trial_caps()
        refreshed_at = cache.get('refreshed_at')
        # SM-16: stamp the schedule payload with when it was read and
        # its age, so a stale /health is visible as stale.
        schedule = fields.get('schedule')
        if isinstance(schedule, dict):
            schedule = dict(schedule)
            schedule['updated_at'] = (
                datetime.fromtimestamp(refreshed_at, IST).isoformat()
                if refreshed_at is not None else None)
            schedule['age_s'] = (
                int(time.time() - refreshed_at)
                if refreshed_at is not None else None)
        mgr = getattr(self, '_fyers_auth', None)
        return rh.build_snapshot(
            mode=self.mode, namespace=self.namespace, active_runner=flag,
            lease_held=self.lease_held, lease=fields.get('lease'),
            worker=worker, jobs=fields.get('jobs') or {},
            uptime_seconds=time.time() - self.started_at,
            memory_mb=rh.memory_rss_mb(),
            state=state, role=role, runner_id=self.owner_id,
            session_open=session_open,
            calendar_valid_through=valid_through,
            calendar_days_left=days_left,
            last_tick_ist=(datetime.fromtimestamp(
                self.last_tick_at, IST).isoformat()
                if self.last_tick_at is not None else None),
            last_lease_renew_age_s=(
                round(time.time() - self.last_lease_renew_at, 1)
                if self.last_lease_renew_at is not None else None),
            jobs_today=fields.get('jobs_today') or {},
            last_job=fields.get('last_job'),
            children_rss_mb=rh.children_rss_mb(),
            breakers=breakers,
            store_ok=cache.get('ok', False),
            store_age_s=(int(time.time() - refreshed_at)
                         if refreshed_at is not None else None),
            reasons=reasons,
            peak_job_rss_mb=fields.get('peak_job_rss_mb'),
            last_job_peak_rss_mb=fields.get('last_job_peak_rss_mb'),
            job_rss_cap_mb=job_rss_cap_mb(),
            quote_probe=fields.get('quote_probe'),
            store_reads_total=fields.get('store_reads_total'),
            store_rows_read=fields.get('store_rows_read'),
            support_monitor=getattr(
                self, 'support_monitor_state', None),
            support_agent=getattr(
                self, 'support_agent_state', None),
            fyers_auth=(mgr.status() if mgr is not None else None),
            schedule=schedule,
            fyers_budget={
                'day_used': fields.get('fyers_budget_day_used'),
                'per_day_limit': int(
                    (self.config.get('market_data') or {}).get(
                        'budget_requests_per_day', 4000))},
            auth={'circuit_open': None},
            trial_budget=({'day_used': fields.get(
                               'trial_budget_day_used'),
                           'day_cap': caps['day'],
                           'minute_cap': caps['minute']}
                          if self.mode == 'trial' else None),
            box_conflict_check=(
                fields.get('box_conflict_check')
                if self.mode == 'trial' else None),
            self_keepalive=getattr(self, 'self_keepalive_state', None),
            surveillance_test=getattr(self, 'surveillance_test_state', None),
            indexes=rbi.last_ensure_result())

    def shutdown(self):
        self.stopping = True
        if self.worker is not None:
            self.worker.stop()
            self.worker = None
        if self.lease_held:
            try:
                self.lease.release()
            except Exception:
                pass
            self.lease_held = False


def realmoney_latest_payload():
    """(code, payload) for GET /realmoney/latest: the latest
    evening report JSON file plus generated_at (IST). File-backed
    (state/realmoney_latest.json, REALMONEY_REPORT_PATH override);
    no DB read or write. 404 until the first report exists."""
    from pathlib import Path as _Path
    path = _Path(os.environ.get('REALMONEY_REPORT_PATH') or
                 _Path(__file__).resolve().parents[2] / 'state' /
                 'realmoney_latest.json')
    try:
        report = json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return 404, {'status': 'not_available',
                     'reason': 'realmoney_report_not_generated_yet',
                     'generated_at': None, 'report': None}
    return 200, {'status': 'ok',
                 'generated_at': report.get('generated_at'),
                 'generated_at_ist': report.get('generated_at_ist'),
                 'report': report}


class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):
        if self.path == '/realmoney/latest':
            # N6-5: report can contain real fills; require the
            # admin trigger secret (constant-time, fail closed:
            # 404 when unconfigured, 403 on wrong secret).
            if not mt.secret_configured():
                code, payload = 404, {'status': 'not_available'}
            elif not mt.check_secret(
                    self.headers.get(mt.SECRET_HEADER)):
                code, payload = 403, {'status': 'forbidden'}
            else:
                code, payload = realmoney_latest_payload()
            body = json.dumps(payload).encode()
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.send_header('Content-Length', str(len(body)))
            self.end_headers()
            self.wfile.write(body)
            return
        if self.path != '/health':
            self.send_response(404)
            self.end_headers()
            return
        code, payload = rh.health_response(
            self.server.supervisor.last_snapshot
            or self.server.supervisor.snapshot(None))
        # Render restarts an instance after 60 s of failed health
        # checks. Restarting cannot lift a database write block, so
        # keep this degraded process alive (HTTP 200) while the body
        # still reports ok=false, state=degraded and store_write_blocked.
        if code != 200 and payload.get('state') != 'stopping' and                 (payload.get('reasons') or {}).get('store') == 'store_write_blocked':
            code = 200
        body = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):
        pass

    def do_POST(self):
        if self.path == '/admin/run-job':
            self._handle_admin_post(mt.handle_run_job)
            return
        if self.path == '/admin/test-alert':
            self._handle_admin_post(ta.handle_test_alert)
            return
        # The health endpoint is GET-only; anything else is not a route.
        self.send_response(405)
        self.send_header('Content-Length', '0')
        self.end_headers()

    def _handle_admin_post(self, handler):
        """POST /admin/run-job and /admin/test-alert (shared shell).

        The secret comes from the ADMIN_TRIGGER_SECRET env var (see
        manual_trigger.handle_run_job / test_alert.handle_test_alert);
        both endpoints fail closed with 404 when it is not set. The
        body is JSON. Never logs the secret. Never raises into the
        server: any failure is a JSON error."""
        try:
            length = int(self.headers.get('Content-Length') or 0)
        except (TypeError, ValueError):
            length = 0
        body = None
        if 0 < length <= 65536:
            try:
                raw = self.rfile.read(length)
                body = json.loads(raw.decode('utf-8'))
            except Exception:
                body = None
        elif length > 65536:
            self.send_response(413)
            self.send_header('Content-Length', '0')
            self.end_headers()
            return
        secret = self.headers.get(mt.SECRET_HEADER)
        try:
            code, payload = handler(
                self.server.supervisor, body, secret)
        except Exception:
            code, payload = 500, {'status': 'error',
                                  'reason': 'internal'}
        data = json.dumps(payload).encode()
        self.send_response(code)
        self.send_header('Content-Type', 'application/json')
        self.send_header('Content-Length', str(len(data)))
        self.end_headers()
        self.wfile.write(data)


def main(argv=None):
    parser = argparse.ArgumentParser(description='Render supervisor + health')
    parser.add_argument('--check-namespace-only', action='store_true')
    parser.add_argument('--port', type=int,
                        default=int(os.environ.get('PORT', '10000')))
    args = parser.parse_args(argv)
    if args.check_namespace_only:
        ok, ns = check_namespace()
        if ok:
            print('namespace ok: %s' % ns, flush=True)
            return 0
        return 3
    store = rs.open_store_from_env()
    boot_write_blocked = None
    try:
        rs.migrate(store)
    except Exception as ex:
        # 30-31 Dec 2026: the write quota made migrate raise at boot,
        # the process exited 1 and Render restarted it (~110 crashes on
        # 31 Dec). Stay up degraded instead: /health keeps serving and
        # reports store_write_blocked; the lease (a write) cannot be
        # acquired, so no worker runs and no fill is placed. Any other
        # migrate error still fails the boot as before.
        if not store_write_blocked(ex):
            raise
        boot_write_blocked = 'store_write_blocked'
        print('store_write_blocked: boot migrate refused by the store; '
              'supervisor starting degraded', flush=True)
    ok, namespace = check_namespace()
    if not ok:
        print('namespace refused; supervisor not starting', flush=True)
        return 3
    mode = rm.render_mode()
    owner_id = rl.make_owner_id('render')
    sup = Supervisor(store, namespace, mode, owner_id)
    if boot_write_blocked:
        sup.store_write_blocked = boot_write_blocked
        sup._migrate_retry_needed = True
        sup._migrate_retry_at = time.time() + MIGRATE_RETRY_SECONDS
        sup.last_snapshot = sup.snapshot(None)

    httpd = ThreadingHTTPServer(('0.0.0.0', args.port), _Handler)
    httpd.supervisor = sup
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    print('render supervisor up: mode=%s namespace=%s port=%d' % (
        mode, namespace, args.port), flush=True)

    def _stop(signum, frame):
        sup.stopping = True

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    def _renew_loop():
        while not sup.stopping:
            time.sleep(rl.LEASE_RENEW_SECONDS)
            if not sup.stopping:
                try:
                    sup.renew_lease()
                except Exception:
                    pass

    threading.Thread(target=_renew_loop, daemon=True).start()

    # Read-only support monitor (brief 23 Nov 2026): its own daemon
    # thread next to the worker. It reads the paper book from Turso
    # (SELECT only) and the in-process /health snapshot, and records
    # findings in support_monitor_findings. A monitor crash never
    # stops the worker: each cycle is try/except and it backs off
    # after errors (see support_monitor.Monitor). Disabled entirely
    # when SUPPORT_MONITOR_ENABLED=0 (the /health field then reports
    # enabled false). The thread is not started when disabled.
    def _monitor_state(state):
        sup.support_monitor_state = state

    sm.start_monitor_thread(
        store, namespace, sup.config,
        lambda: sup.last_snapshot,
        _monitor_state, lambda: sup.stopping)

    # Full Support Agent (brief Nov 2026): its own daemon thread
    # next to the worker and the monitor. It runs the box Support
    # Agent's v3 detector suite on Turso (SELECT only) and records
    # hash-chained findings in support_findings. An agent crash never
    # stops the worker: each cycle is try/except and it backs off
    # after errors (see support_agent_render.Agent). Disabled
    # entirely when SUPPORT_AGENT_ENABLED=0 (the /health field then
    # reports enabled false). The thread is not started when disabled.
    def _agent_state(state):
        sup.support_agent_state = state

    sar.start_agent_thread(
        store, namespace, sup.config,
        _agent_state, lambda: sup.stopping,
        # Good Support Agent, Phase 1: the ops pass reads the
        # in-process /health snapshot (zero Turso reads), exactly
        # like the monitor above. It never HTTP-calls /health.
        health_snapshot_fn=lambda: sup.last_snapshot)

    # Self-keepalive: public HTTPS GET /health so the free-tier proxy
    # counts inbound traffic. No-op without RENDER_EXTERNAL_URL or
    # when RENDER_SELF_KEEPALIVE=0. Failures never stop the supervisor.
    def _keepalive_state(state):
        sup.self_keepalive_state = state

    rk.start_keepalive_thread(
        sup.config, lambda: sup.stopping,
        state_fn=_keepalive_state)

    while not sup.stopping:
        try:
            sup.tick()
        except Exception:
            pass
        # Sleep the 60 s tick in 1 s slices so SIGTERM (which sets
        # sup.stopping) is honoured within ~1 s, not up to 60 s:
        # time.sleep() retries after a signal handler (PEP 475), so a
        # single 60 s sleep would delay shutdown past the 25 s exit
        # guarantee the SIGTERM test pins.
        for _ in range(SUPERVISOR_TICK_SECONDS):
            if sup.stopping:
                break
            time.sleep(1)
    sup.shutdown()
    httpd.shutdown()
    print('render supervisor stopped', flush=True)
    return 0


if __name__ == '__main__':
    sys.exit(main())
