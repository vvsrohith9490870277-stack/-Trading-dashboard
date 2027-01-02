"""Adaptive sidecar orchestrator. Phases: preflight | eod | backfill | status.

- preflight (pre-open, light): kill switch, frozen Track A files (worktree AND installed runtime) vs freeze_lock.json,
  forbidden-import scan, harness hash, Turso read-only reachability. No heavy work, no writes outside the sidecar.
- eod (post-close, heavy): wait for Track A paper_eod(<day>) with ledger_reconciled (deadline from adaptive_policy),
  refresh the local market snapshot (read-only Turso), take protected-namespace row counts, run adaptive_daily.py in a
  scrubbed env with a memory cap, re-count, and fail loudly if any protected count changed. Then, only when the daily
  step actually simulated, run candidate_shadow.py (101-109 main child, 201-208 pack child) with the Turso mirror, so the daily
  shadow check can read the results.
- backfill (P1, minimal UDiFF era): guarded NSE Bhavcopy fetch into the LOCAL archive; refuses before the 11 Nov EOD.
"""
import argparse, fcntl, gc, json, os, re, resource, subprocess, sys, time
from contextlib import contextmanager
from datetime import datetime, date, time as dt_time
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(LIB)); sys.path.insert(0, str(HERE))
import adaptive_guard as ag      # noqa: E402
import adaptive_engine as ae     # noqa: E402
import adaptive_policy as apol   # noqa: E402
import adaptive_paths as apath   # noqa: E402
import adaptive_observation as aobs  # noqa: E402 — SESSION_DONE_CAUSE (R7)
from ro_client import TursoRO    # noqa: E402

IST = ZoneInfo('Asia/Kolkata')
CFG = json.loads((HERE / 'adaptive_live_config.json').read_text())
AP = apol.POLICY
TRACK_A = apath.track_a_root(CFG)
PY = sys.executable
STATE = HERE.parent / 'state'


def report_dir():
    """Report directory: ADAPTIVE_REPORT_DIR env override, else /workspace/reports/adaptive."""
    return apath.report_dir()


@contextmanager
def _timed(timings, key):
    """Monotonic-clock phase timing (Task 8): accumulates non-negative seconds
    into timings[key]; never touches any other logic."""
    t0 = time.monotonic()
    try:
        yield
    finally:
        timings[key] = timings.get(key, 0.0) + max(0.0, time.monotonic() - t0)


def get_track_a_namespace():
    """Lazily read the Track A namespace; raises track_a_root_not_found only when actually needed."""
    return apath.track_a_namespace(TRACK_A, CFG)


def _has_namespace_column(sql):
    """True only when the CREATE TABLE body defines a column named
    exactly `namespace` (a substring test also matched namespace_x
    and then the count query failed on a missing column)."""
    body = re.search(r'\((.*)\)\s*(?:WITHOUT\s+ROWID|STRICT)?\s*;?\s*$',
                     sql or '', re.IGNORECASE | re.DOTALL)
    if not body:
        return False
    depth, parts, cur = 0, [], ''
    for ch in body.group(1):
        if ch == '(':
            depth += 1
        elif ch == ')':
            depth -= 1
        if ch == ',' and depth == 0:
            parts.append(cur); cur = ''
        else:
            cur += ch
    parts.append(cur)
    for part in parts:
        token = part.strip().split(None, 1)[0].strip('"`[]') if part.strip() else ''
        if token.lower() == 'namespace':
            return True
    return False


# B27 read burn: append-only audit/history/log tables are excluded
# from protected_counts. Counting protected rows in them scans every
# protected row (paper_events ~340K, paper_quote_audit ~255K,
# paper_qualifier_states ~150K, plus decisions/prefilter/runs) on
# each of the two calls per adaptive EOD -- over 1.6M rows/day for a
# guard whose purpose is detecting the adaptive step writing the
# protected BOOK. A namespace bug in the adaptive daily step lands
# in the mutable book/state tables (signals, positions, fills,
# watermarks, meta, pnl/eod, top picks, pause state, ...), which are
# all still counted. Any namespace table not listed here -- including
# a future table nobody has classified yet -- is counted
# (fail-closed), so a new table joins the guard until it is
# explicitly classified append-only.
# B27 rework: the money-ledger tables (paper_closed_trades,
# paper_fill_costs, paper_cash_credits, paper_equity_closes,
# paper_dp_debits) are NOT excluded -- a stray adaptive write there
# moves real paper money and the guard must trip. Counting them is
# cheap: every one's PRIMARY KEY starts with namespace, so
# COUNT(*) WHERE namespace IN (...) GROUP BY namespace is a PK-prefix
# seek over fill-scale rows, not a table scan (pinned by EQP test).
APPEND_ONLY_TABLES = frozenset({
    'paper_runs', 'paper_quote_audit', 'paper_data_audit',
    'paper_scan_batches', 'paper_qualifier_states',
    'paper_prefilter_states', 'paper_entry_gate_proofs',
    'paper_entry_input_proofs', 'paper_history_gap_checks',
    'paper_events', 'paper_decisions', 'paper_sector_cap_skips',
    'daily_prefilter_universe', 'support_findings',
    'adaptive_daily_returns', 'adaptive_gate_evaluations',
    'adaptive_calibration_runs', 'adaptive_decision_logs',
    'paper_outages', 'paper_manual_trigger_audit',
    'paper_upper_circuit_blocks', 'paper_entry_cohorts',
    'paper_shadow_costs', 'paper_pause_overrides',
    'paper_state_scales', 'paper_manual_reviews',
    'paper_job_runs', 'render_job_runs',
})


def protected_counts(ro):
    """Protected-namespace row counts (WP-52.4 read waste, B27
    mutable-only): ONE GROUP BY per counted namespace table,
    restricted to the protected namespaces -- no whole-table totals,
    no counts for tables without a namespace column, and no counts
    for the append-only audit/history tables in APPEND_ONLY_TABLES
    (counting them scans 100K+ protected rows per call). Every
    protected namespace is present for every counted table (0 when it
    has no rows), so the guard still trips when a protected row
    appears from zero in a mutable book/state table.
    Statements: 1 discovery + 1 per counted namespace table."""
    tables = ro.query("SELECT name, sql FROM sqlite_master WHERE type='table' AND name NOT LIKE 'sqlite_%' ORDER BY name")
    protected = list(CFG['protected_namespaces'])
    namespace_tables = [t['name'] for t in tables
                        if _has_namespace_column(t['sql'])
                        and t['name'] not in APPEND_ONLY_TABLES]
    counts = {f'{name}|{ns}': 0
              for name in namespace_tables for ns in protected}
    if not namespace_tables or not protected:
        return counts
    placeholders = ','.join('?' * len(protected))
    qs = [(f'SELECT namespace, COUNT(*) AS n FROM "{name}" '
           f'WHERE namespace IN ({placeholders}) GROUP BY namespace',
           tuple(protected)) for name in namespace_tables]
    for name, rows in zip(namespace_tables, ro.many(qs)):
        for row in rows:
            if row['namespace'] in protected:
                counts[f"{name}|{row['namespace']}"] = row['n']
    return counts


def protected_changed(before, after):
    """Guard comparison, unchanged semantics: any protected count
    that moved (keys are table|namespace; whole-table totals are no
    longer counted, so nothing is filtered out here)."""
    return {k: (before[k], after.get(k)) for k in before
            if before[k] != after.get(k)}



# Hard isolation (P5): never run eod/backfill in 09:00-15:35 IST; sidecar lockfile; niceness in child.
MARKET_QUIET_START = dt_time(9, 0)
MARKET_QUIET_END = dt_time(15, 35)
LOCK_PATH = STATE / 'adaptive.lock'


def in_market_quiet_window(now=None):
    """True during 09:00 inclusive .. 15:35 exclusive IST (covers the cash session plus a pre-open margin)."""
    t = (now or datetime.now(IST)).astimezone(IST).time()
    return MARKET_QUIET_START <= t < MARKET_QUIET_END


def assert_not_market_hours(phase, now=None):
    if in_market_quiet_window(now):
        raise RuntimeError(f'adaptive_{phase}_refused_in_market_hours_0900_1535_IST')


def acquire_run_lock():
    LOCK_PATH.parent.mkdir(parents=True, exist_ok=True)
    fd = os.open(LOCK_PATH, os.O_CREAT | os.O_RDWR, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError as e:
        os.close(fd)
        raise RuntimeError('adaptive_sidecar_already_running') from e
    os.write(fd, f'{os.getpid()} {datetime.now(IST).isoformat()}\n'.encode())
    return fd


def apply_ionice_idle():
    """Best-effort IOPRIO_CLASS_IDLE for the current process (Linux)."""
    try:
        import ctypes
        libc = ctypes.CDLL('libc.so.6', use_errno=True)
        SYS_ioprio_set, IOPRIO_WHO_PROCESS, IOPRIO_CLASS_IDLE = 251, 1, 3
        libc.syscall(SYS_ioprio_set, IOPRIO_WHO_PROCESS, 0, IOPRIO_CLASS_IDLE << 13)
    except Exception:
        pass


def build_parser():
    """Argument parser used by the 16:50 / 18:05 / 18:30 routines. Exposed for tests."""
    ap = argparse.ArgumentParser()
    ap.add_argument('phase', choices=['preflight', 'eod', 'backfill', 'status'])
    ap.add_argument('--session', default=None)
    ap.add_argument('--no-wait', action='store_true')
    ap.add_argument('--catch-up', action='store_true', help='eod: process every missed session in order')
    ap.add_argument('--force', action='store_true', help='eod --catch-up: re-run already-marked days')
    ap.add_argument('--from', dest='frm', default=None)
    ap.add_argument('--to', default=None)
    ap.add_argument('--retry-missing', action='store_true',
                    help='backfill: re-attempt only dates without a valid local file or archive rows')
    return ap


def preflight():
    out = {'phase': 'preflight', 'at_ist': datetime.now(IST).isoformat()}
    out['kill_switch'] = ag.kill_switch_engaged()
    # Fail with a clear error (not a bare FileNotFoundError) when the Track A root is absent.
    track_a_ns = get_track_a_namespace()
    ag.assert_frozen_files()                                            # worktree copy
    ag.assert_frozen_files(lock_path=LIB / 'freeze_lock.json', root=TRACK_A)  # installed Track A (read-only)
    out['frozen_files'] = 'match (worktree and installed runtime)'
    v = ag.forbidden_import_violations()
    out['forbidden_import_violations'] = v['violations']
    out['modules_scanned'] = len(v['modules_scanned'])
    out['harness_hash'] = ae.compute_harness_hash()
    ro = TursoRO()
    r = ro.many([("SELECT MAX(trade_date) AS d FROM daily_ohlcv", ()), ("SELECT MAX(day) AS d FROM paper_eod WHERE namespace=?", (track_a_ns,))])
    out['turso_read_only'] = {'latest_daily_bar': r[0][0]['d'], 'latest_track_a_eod': r[1][0]['d']}
    out['ok'] = (not out['kill_switch']) and not out['forbidden_import_violations']
    return out


def wait_for_eod(ro, day, no_wait):
    deadline = datetime.combine(date.fromisoformat(day), datetime.strptime(AP['eod_marker_deadline_ist'], '%H:%M').time(), IST)
    ns = get_track_a_namespace()
    while True:
        rows = ro.query('SELECT report_json FROM paper_eod WHERE namespace=? AND day=?', (ns, day))
        if rows:
            rep = json.loads(rows[0]['report_json'])
            if rep.get('ledger_reconciled'):
                return rep
        if no_wait or datetime.now(IST) >= deadline:
            return None
        time.sleep(CFG['eod_wait_poll_seconds'])


def shadow_child_env():
    """Child env for candidate_shadow.py: the scrubbed env (no credential-like
    keys) plus the PAPER_ENV_FILE path, so node db.mjs reads the same .env
    file the Track A engine already uses. Only a file PATH crosses the
    boundary — no credential value does."""
    env = ag.scrubbed_env(pythonpath_prepend=[str(LIB)])
    if 'PAPER_ENV_FILE' in os.environ:
        env['PAPER_ENV_FILE'] = os.environ['PAPER_ENV_FILE']
    return env


def shadow_step(day, daily_report=None):
    """Run the main shadow evaluation (101-109) for one session day
    and mirror the results to Turso. A1-A8 (201-208) run in the pack
    child (pack_step) so no strategy is evaluated twice.

    Runs only when the daily step actually simulated (simulation_status ==
    'SIMULATED'): on a BLOCKED day the market snapshot is stale, so the
    shadow sim would be stale too. The shadow step runs candidate_shadow.py
    as a subprocess with the same memory cap / niceness as the daily child,
    reading the refreshed state/market.sqlite and writing the sidecar plus
    the Turso mirror (--turso). A shadow failure flips the eod status
    to FAILED (WP-A): a failed shadow step is a failed job, not ok
    (see eod_run_status). A SKIPPED shadow does not.
    """
    daily_report = daily_report or {}
    if daily_report.get('simulation_status') != 'SIMULATED':
        return {'status': 'SKIPPED',
                'reason': 'daily_not_simulated',
                'simulation_status': daily_report.get('simulation_status')}
    def limits():
        mb = int(AP['runner_memory_max_mb']) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mb, mb)); os.nice(10); apply_ionice_idle()
    p = subprocess.run([PY, str(HERE / 'candidate_shadow.py'),
                        '--db', str(HERE.parent / CFG['adaptive_db']),
                        '--session', day,
                        '--market-sqlite', str(STATE / 'market.sqlite'),
                        '--strategies',
                        ','.join(str(i) for i in range(101, 110)),
                        '--turso'],
                       env=shadow_child_env(), capture_output=True, text=True, preexec_fn=limits)
    if p.returncode:
        return {'status': 'FAILED', 'exit_code': p.returncode,
                'stderr_tail': p.stderr.strip().splitlines()[-5:]}
    try:
        summary = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'status': 'FAILED', 'exit_code': p.returncode, 'reason': 'shadow_stdout_not_json'}
    return {'status': 'OK',
            'turso_mirrored': bool(summary.get('turso_mirrored')),
            'strategies': {str(k): v.get('status') for k, v in (summary.get('results') or {}).items()}}


# Contract C1 (Junior Muse WP-52.6a): live/regime_daily.py CLI
#   python live/regime_daily.py --market-sqlite <path> --date YYYY-MM-DD
# prints one JSON line {status, trade_date, regime_raw, regime,
# inputs, policy_version}. Until that module merges, the hook reports
# pending and the job runs exactly as before.
REGIME_DAILY_PATH = HERE / 'regime_daily.py'


def regime_step(day, publisher_fn=None):
    """Evening regime hook (WP-52.4): run regime_daily.py right after
    the market snapshot refresh. Fail-soft and reported -- a missing
    module, a non-zero exit, a timeout or non-JSON stdout is recorded
    in the report and NEVER fails the adaptive_eod job."""
    if not Path(REGIME_DAILY_PATH).exists():
        return {'regime': 'pending WP-52.6a'}
    def limits():
        mb = int(AP['runner_memory_max_mb']) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mb, mb)); os.nice(10); apply_ionice_idle()
    env = ag.scrubbed_env(pythonpath_prepend=[str(LIB), str(HERE)])
    try:
        p = subprocess.run([PY, str(REGIME_DAILY_PATH),
                            '--market-sqlite', str(STATE / 'market.sqlite'),
                            '--date', day],
                           env=env, capture_output=True, text=True,
                           preexec_fn=limits, timeout=600)
    except Exception as e:  # noqa: BLE001 - fail-soft by contract
        return {'status': 'failed', 'error_code': type(e).__name__}
    if p.returncode:
        return {'status': 'failed', 'exit_code': p.returncode,
                'stderr_tail': p.stderr.strip().splitlines()[-5:]}
    try:
        summary = json.loads(p.stdout.strip().splitlines()[-1])
    except (ValueError, IndexError):
        return {'status': 'failed', 'exit_code': p.returncode,
                'reason': 'regime_stdout_not_json'}
    if not isinstance(summary, dict):
        return {'status': 'failed', 'exit_code': p.returncode,
                'reason': 'regime_stdout_not_json'}
    # SM-2: Gate-G1 Turso publish of the just-computed row, from the
    # runner process (the CLI child runs scrubbed: no gate flag, no
    # credentials). Fail-soft like the rest of this hook -- a store
    # error is recorded under summary['turso'] and never fails
    # adaptive_eod or Track A. The local SQLite write already landed.
    summary['turso'] = regime_turso_step(summary,
                                         publisher_fn=publisher_fn)
    return summary



# WP-52.9a evening steps (contracts C5/C6): after the C101-C109 shadow
# child, the A-pack child (201-208 live_shadow from Mon 2027-01-04,
# VVS 2027-01-01), then the Adaptive Top Picks publisher and the
# dashboard_daily_summary writer. Each step is fail-soft and reported
# in the flat final JSON; none can fail adaptive_eod, and
# simulation_status stays the last key (JM-8). Publisher/summary
# writes are Gate G1: env ADAPTIVE_GATE_G1_LIVE must be exactly "1"
# (VVS opens the gate) or the step is SKIPPED and writes nothing.
def fail_soft_step(name, fn, day):
    """Run one evening step; failure is reported, never raised."""
    try:
        out = fn(day)
        return out if isinstance(out, dict) else {'status': 'ok'}
    except Exception as e:  # noqa: BLE001 - fail-soft by contract
        return {'status': 'failed', 'step': name,
                'error_code': type(e).__name__}


def pack_step(day, registry=None, runner_fn=None, daily_report=None):
    """A-pack child (C5): 201-208 live_shadow entries, started only
    when the daily step actually simulated -- on a BLOCKED_STALE_INPUT
    day the snapshot is stale, so no A-pack shadow rows are written
    from it (same rule as shadow_step)."""
    import adaptive_top_picks as atp
    ids = atp.live_shadow_pack_ids(registry)
    if not ids:
        return {'status': 'SKIPPED', 'reason': 'a_pack_none_live_shadow',
                'started': []}
    if daily_report is not None and \
            daily_report.get('simulation_status') != 'SIMULATED':
        return {'status': 'SKIPPED', 'reason': 'daily_not_simulated',
                'simulation_status': daily_report.get(
                    'simulation_status'),
                'started': []}
    if runner_fn is not None:
        runner_fn(ids)
        return {'status': 'OK', 'started': ids}
    def limits():
        mb = int(AP['runner_memory_max_mb']) * 1024 * 1024
        resource.setrlimit(resource.RLIMIT_AS, (mb, mb)); os.nice(10)
        apply_ionice_idle()
    p = subprocess.run(
        [PY, str(HERE / 'candidate_shadow.py'),
         '--db', str(HERE.parent / CFG['adaptive_db']),
         '--session', day,
         '--market-sqlite', str(STATE / 'market.sqlite'),
         '--strategies', ','.join(str(i) for i in ids), '--turso'],
        env=shadow_child_env(), capture_output=True, text=True,
        preexec_fn=limits)
    if p.returncode:
        return {'status': 'FAILED', 'exit_code': p.returncode,
                'started': ids,
                'stderr_tail': p.stderr.strip().splitlines()[-5:]}
    return {'status': 'OK', 'started': ids}


def _gate_g1_open():
    return os.environ.get('ADAPTIVE_GATE_G1_LIVE') == '1'


def regime_turso_step(summary, publisher_fn=None):
    """SM-2 market_regime_daily Turso publish, fail-soft, Gate G1.

    Writes ONLY when the regime CLI computed ok AND
    ADAPTIVE_GATE_G1_LIVE is exactly "1"; unset/"0"/anything else is
    SKIPPED with zero store writes (the gate is checked even when a
    publisher_fn is injected, unlike the older steps, so tests prove
    the closed gate). A store error returns failed, never raises."""
    if not isinstance(summary, dict) or summary.get('status') != 'ok':
        return {'status': 'SKIPPED', 'reason': 'regime_not_ok'}
    if not _gate_g1_open():
        return {'status': 'SKIPPED', 'reason': 'gate_g1_closed'}
    return fail_soft_step(
        'regime_turso',
        lambda _day: (publisher_fn or _publish_regime_live)(summary),
        summary.get('trade_date'))


def _publish_regime_live(summary):
    """Gate-G1 live publisher: upsert the computed regime row into
    market_regime_daily via the Turso write client (db.mjs reads its
    credentials itself; this module never sees a token)."""
    import regime_daily as rd
    from turso_write import TursoWrite
    return rd.publish_regime(TursoWrite(), summary)


def top_picks_step(day, publisher_fn=None):
    """Adaptive Top Picks publisher (C6), fail-soft, Gate G1."""
    if publisher_fn is None and not _gate_g1_open():
        return {'status': 'SKIPPED', 'reason': 'gate_g1_closed'}
    return fail_soft_step(
        'adaptive_top_picks',
        publisher_fn or _publish_top_picks_live, day)


def _publish_top_picks_live(day):
    """Gate-G1 live publisher: rank from the refreshed market snapshot
    and write adaptive_top_picks via the Turso write client."""
    import adaptive_top_picks as atp
    from turso_write import TursoWrite
    signals, frames = _top_pick_inputs(day)
    built = atp.build_picks(signals, frames, day,
                            adv_floor_inr=_adv_floor())
    return atp.publish_picks(TursoWrite(), built['rows'], day)


def _adv_floor():
    try:
        import capital as cap
        return cap.POLICY['adv_floor_inr']
    except Exception:  # noqa: BLE001
        return 0


# Sessions of history _top_pick_inputs loads (Task 2A). Derivation:
# the longest finite lookback in ac.candidate_signals is 253 bars
# (close.shift(252) for C101 RS rank and C105/C106 12-1 rank; 252-bar
# rolling high/low, SMA200 shifted 20). State walks converge inside
# the window: C105 holds at most 63 sessions, and C105/C106 monthly
# rebalances re-sync holding state at the first valid-rank rebalance,
# so 253 + 63 + one month (~23) covers every state decision. The
# remainder is warmup for the recursive indicators (EMA50 residual
# (49/51)**504 < 2e-9 relative; Wilder RSI/ADX/ATR (13/14)**504 is
# below float noise), so entry signals match the unbounded history.
_TOP_PICK_LOOKBACK_SESSIONS = 504


def _top_pick_inputs(day):
    """New entry signals per live-shadow strategy from market.sqlite.

    Bounded: only the last _TOP_PICK_LOOKBACK_SESSIONS sessions up to
    `day` are loaded (never the whole archive into one frame), and
    frames keep only symbols with a bar on `day`. Candidate entry
    conditions come from adaptive_candidates (the same evaluator the
    shadow child uses); strength is left to the signal dict when the
    evaluator provides none."""
    import sqlite3
    import pandas as pd
    import adaptive_candidates as ac
    import adaptive_top_picks as atp
    path = STATE / 'market.sqlite'
    conn = sqlite3.connect(str(path))
    try:
        row = conn.execute(
            'SELECT MIN(trade_date) FROM (SELECT DISTINCT trade_date '
            'FROM daily_ohlcv WHERE trade_date<=? '
            'ORDER BY trade_date DESC LIMIT ?)',
            (day, _TOP_PICK_LOOKBACK_SESSIONS)).fetchone()
        cutoff = row[0] if row else None
        if cutoff is None:
            return {}, {}
        # Chunked loader, not pd.read_sql: same fetchall-arena
        # transient the daily step avoids (market_frame docstring);
        # this runs in the resident runner, so its peak stacks on
        # the engine+supervisor tree RSS.
        import market_frame as mf
        bars = mf.load_bars_frame(
            conn,
            'SELECT symbol,trade_date,open,high,low,close,volume '
            'FROM daily_ohlcv WHERE trade_date>=? AND trade_date<=? '
            'ORDER BY symbol,trade_date', (cutoff, day))
    finally:
        conn.close()
    frames, signals = {}, {}
    universe = bars
    # C106 sector-adjusted rank needs the symbol->sector map; without
    # it candidate_signals(106) can never enter. Fail-soft: no map
    # means 106 simply produces no pick that evening.
    try:
        import candidate_shadow as _cs
        sector_map = _cs.load_universe_sector_map()
    except Exception:  # noqa: BLE001
        sector_map = None
    for symbol, frame in bars.groupby('symbol'):
        frame = frame.reset_index(drop=True)
        if str(frame['trade_date'].iloc[-1]) != str(day):
            continue
        frames[symbol] = frame
    for sid in sorted(atp.REGISTRY):
        if atp.REGISTRY[sid]['status'] != 'live_shadow':
            continue
        picked = []
        for symbol, frame in frames.items():
            try:
                out = ac.candidate_signals(sid, frame, universe=universe,
                                           sector_map=sector_map)
            except Exception:  # noqa: BLE001 - one symbol never sinks it
                continue
            entry = out.get('entry_condition') if isinstance(out, dict) \
                else getattr(out, 'entry_condition', None)
            try:
                fired = bool(entry.iloc[-1]) if entry is not None else False
            except Exception:  # noqa: BLE001
                fired = False
            if fired:
                picked.append({'symbol': symbol, 'strength': 0.0,
                               'gate': {}})
        if picked:
            signals[sid] = picked
    return signals, frames


def summary_step(day, writer_fn=None):
    """dashboard_daily_summary writer (S5 module), fail-soft, G1."""
    if writer_fn is None and not _gate_g1_open():
        return {'status': 'SKIPPED', 'reason': 'gate_g1_closed'}
    def run(d):
        if writer_fn is not None:
            return writer_fn(d)
        import adaptive_summary
        from turso_write import TursoWrite
        return adaptive_summary.write_summary(TursoWrite(), d)
    return fail_soft_step('adaptive_summary', run, day)


def eod_run_status(returncode, protected_changed=None, shadow=None):
    """Sidecar eod status: adaptive_daily exit code AND shadow step.

    WP-A: a shadow failure (status FAILED) fails the job even when
    the daily step exited 0, so adaptive_eod is never recorded ok
    for a day whose shadow evaluation failed. A SKIPPED shadow
    (daily not simulated / BLOCKED) keeps the previous behaviour.
    Live Track A paper_v1 event counts can grow during a long
    shadow run; that is not a sidecar failure. protected_changed
    is still recorded on the report for audit.
    """
    if int(returncode or 0) != 0:
        return 'FAILED'
    if isinstance(shadow, dict) and shadow.get('status') == 'FAILED':
        return 'FAILED'
    return 'OK'


def eod(day, no_wait=False, ro=None):
    ag.assert_runnable(heavy=True)
    ro = ro or TursoRO()
    out = {'phase': 'eod', 'session_day': day, 'at_ist': datetime.now(IST).isoformat()}
    rep = wait_for_eod(ro, day, no_wait)
    if rep is None:
        out['status'] = 'SKIPPED_TRACK_A_EOD_NOT_RECONCILED_BY_DEADLINE'
        out['simulation_status'] = None  # JM-8: last key, always present
        return out
    eod_path = STATE / f'track_a_eod-{day}.json'
    STATE.mkdir(parents=True, exist_ok=True)
    eod_path.write_text(json.dumps(rep))
    # Task 4: live fills for the session, for the replica-parity comparison in
    # adaptive_daily.py. Best effort: if Turso cannot be read here, the daily
    # step reports parity as not_evaluable instead of failing the whole run.
    fills_path = STATE / f'track_a_live_fills-{day}.json'
    try:
        fills = ro.query('SELECT strategy, symbol, side, qty, price, filled_at FROM paper_fills '
                         'WHERE namespace=? AND substr(filled_at,1,10)=? ORDER BY filled_at',
                         (get_track_a_namespace(), day))
        fills_path.write_text(json.dumps(fills, default=str))
        out['live_fills_written'] = len(fills)
    except Exception as e:
        out['live_fills'] = {'status': 'unavailable', 'error_code': str(e).split(':')[0]}
    import market_snapshot
    timings = {}
    with _timed(timings, 'snapshot'):
        out['snapshot'] = market_snapshot.refresh(ro)
    gc.collect()
    # WP-52.4 regime hook: right after the snapshot refresh (fresh
    # market.sqlite), fail-soft and reported, never fails the job.
    with _timed(timings, 'regime'):
        out['regime'] = regime_step(day)
    with _timed(timings, 'protected_counts_before'):
        before = protected_counts(ro)
    def limits():
        mb = int(AP['runner_memory_max_mb']) * 1024 * 1024   # address-space cap from policy (C-06)
        resource.setrlimit(resource.RLIMIT_AS, (mb, mb)); os.nice(10); apply_ionice_idle()
    env = ag.scrubbed_env(pythonpath_prepend=[str(LIB)])
    with _timed(timings, 'daily'):
        # R6: pass --report-dir explicitly — the scrubbed child env drops
        # ADAPTIVE_REPORT_DIR, so without this the daily step would write to
        # /workspace/reports/adaptive while the runner writes to the override.
        p = subprocess.run([PY, str(HERE / 'adaptive_daily.py'), '--session', day, '--eod-json', str(eod_path),
                            '--report-dir', str(report_dir())],
                           env=env, capture_output=True, text=True, preexec_fn=limits)
    out['daily_exit_code'] = p.returncode
    if p.returncode:
        out['daily_stderr_tail'] = p.stderr.strip().splitlines()[-5:]
    else:
        out['daily'] = json.loads(p.stdout.strip().splitlines()[-1])
    with _timed(timings, 'shadow'):
        out['shadow'] = shadow_step(day, out.get('daily'))
    # WP-52.9a: A-pack (201-208), picks publisher, summary --
    # each fail-soft and reported flat; simulation_status stays last.
    with _timed(timings, 'a_pack'):
        out['a_pack'] = fail_soft_step(
            'a_pack',
            lambda d: pack_step(d, daily_report=out.get('daily')), day)
    with _timed(timings, 'adaptive_top_picks'):
        out['adaptive_top_picks'] = top_picks_step(day)
    with _timed(timings, 'adaptive_summary'):
        out['adaptive_summary'] = summary_step(day)
    with _timed(timings, 'protected_counts_after'):
        after = protected_counts(ro)
    out['timings_seconds'] = timings
    changed = protected_changed(before, after)
    out['protected_rows_changed'] = changed
    # Whole-table totals are no longer counted (WP-52.4); kept as an
    # empty dict so the report shape does not break existing readers.
    out['all_table_totals_changed'] = {}
    out['status'] = eod_run_status(p.returncode, changed, out.get('shadow'))
    # JM-8: hoist simulation_status to the top level, last in the
    # report. It used to live only nested under daily{}, and the
    # supervisor parses the last 2000 chars of stdout, so a BLOCKED
    # day was recorded 'ok' and the adaptive_blocked detector could
    # never fire. Last position keeps it inside that tail.
    daily = out.get('daily') if isinstance(out.get('daily'), dict) else {}
    out['simulation_status'] = daily.get('simulation_status')
    return out


def _read_marked_days():
    """Days whose simulation actually ran (simulation_status == 'SIMULATED').

    R7: a reconciled adaptive_eod_markers row alone is NOT "done" — the EOD
    marker is written before the freshness/PIT gate, so a day whose simulation
    was BLOCKED would otherwise never be caught up. A day counts as done only
    when the shadow runner also logged a SESSION_DONE_CAUSE decision-log row
    for it (written only on the SIMULATED path in adaptive_daily.py)."""
    p = HERE.parent / CFG['adaptive_db']
    if not p.exists():
        return set()
    import sqlite3
    try:
        c = sqlite3.connect(p)
        rows = c.execute('SELECT trade_date FROM adaptive_eod_markers WHERE namespace=? AND reconciled=1',
                         (CFG['namespace'],)).fetchall()
        done = c.execute("SELECT DISTINCT substr(source_at,1,10) FROM adaptive_decision_logs "
                         "WHERE namespace=? AND named_cause=?",
                         (CFG['namespace'], aobs.SESSION_DONE_CAUSE)).fetchall()
        c.close()
        return {r[0] for r in rows} & {r[0] for r in done}
    except Exception:
        return set()


def eod_catch_up(frm=None, to=None, force=False, ro=None, eod_fn=None, marked_days=None, namespace=None, now_fn=None):
    """Catch-up (Task 7): from the day after the earliest SIMULATED day
    (or --from) through --session/today, iterate calendar trading
    sessions in order. A day runs the normal eod flow only if Track A's
    paper_eod row exists and ledger_reconciled is true; otherwise it is
    recorded SKIPPED_NO_RECONCILED_TRACK_A_EOD and nothing is synthesised.
    Already-marked days are skipped unless --force. Stops on the first hard
    failure (the runner writes the FAILED report). Market-hours refusal, the
    lock and the memory cap are enforced by main()/eod() as for a single eod.

    R7: a day counts as done only when its simulation_status is 'SIMULATED'
    (a BLOCKED run never marks the day, so a later catch-up re-runs it).
    Every days[] entry carries simulation_status.
    R7b: start at min(marked)+1, not max(marked)+1 — a BLOCKED day older
    than the newest marked day (e.g. 11 blocked, 12 SIMULATED) must be
    re-run; days already marked are skipped anyway as SKIPPED_ALREADY_MARKED.
    """
    ns = namespace or get_track_a_namespace()
    marked = set(marked_days) if marked_days is not None else _read_marked_days()
    if frm:
        start = str(frm)[:10]
    elif marked:
        from datetime import timedelta
        start = (date.fromisoformat(min(marked)) + timedelta(days=1)).isoformat()
    else:
        raise RuntimeError('catch_up_needs_from_when_no_markers')
    end = str(to)[:10] if to else datetime.now(IST).date().isoformat()
    import adaptive_daily as ad
    days = ad.expected_session_days(start, end)
    ro = ro or TursoRO()
    fn = eod_fn or eod
    out = {'phase': 'eod', 'catch_up': True, 'from': start, 'to': end,
           'at_ist': datetime.now(IST).isoformat(), 'days': []}

    def _fail(day, exc):
        summary = ';'.join(f"{d['day']}:{d['status']}" for d in out['days'])
        raise RuntimeError(f'catch_up_failed_at:{day}:{summary}') from exc

    for day in days:
        # R8: the 09:00-15:35 refusal is checked before EVERY day, not only
        # at start — a multi-hour catch-up can run into market hours. On
        # refusal, stop at once: the runner writes the FAILED report (via
        # main()) whose detail lists the days already done.
        try:
            assert_not_market_hours('eod', now=now_fn() if now_fn else None)
        except RuntimeError as e:
            summary = ';'.join(f"{d['day']}:{d['status']}" for d in out['days'])
            raise RuntimeError(f'catch_up_stopped_in_market_hours:{day}:{e}:{summary}') from e
        if day in marked and not force:
            # Marked days are SIMULATED by construction (see _read_marked_days).
            out['days'].append({'day': day, 'status': 'SKIPPED_ALREADY_MARKED', 'simulation_status': 'SIMULATED'})
            continue
        try:
            rows = ro.query('SELECT report_json FROM paper_eod WHERE namespace=? AND day=?', (ns, day))
        except Exception as e:
            out['days'].append({'day': day, 'status': 'FAILED', 'error': str(e), 'simulation_status': None})
            _fail(day, e)
        reconciled = False
        if rows:
            try:
                reconciled = bool(json.loads(rows[0]['report_json']).get('ledger_reconciled'))
            except Exception:
                reconciled = False
        if not reconciled:
            out['days'].append({'day': day, 'status': 'SKIPPED_NO_RECONCILED_TRACK_A_EOD', 'simulation_status': None})
            continue
        try:
            res = fn(day, no_wait=True)
        except Exception as e:
            out['days'].append({'day': day, 'status': 'FAILED', 'error': str(e), 'simulation_status': None})
            _fail(day, e)
        status = res.get('status') if isinstance(res, dict) else 'OK'
        # The real eod() nests the daily report under res['daily']; fakes may
        # carry simulation_status at the top level.
        sim = None
        if isinstance(res, dict):
            sim = res.get('simulation_status')
            if sim is None and isinstance(res.get('daily'), dict):
                sim = res['daily'].get('simulation_status')
        out['days'].append({'day': day, 'status': status, 'simulation_status': sim})
        if status == 'OK' and sim == 'SIMULATED':
            marked.add(day)
        elif status == 'OK':
            # R7: the eod run "succeeded" but the simulation was blocked — the
            # day is NOT done and a later catch-up must re-run it.
            pass
        else:
            _fail(day, RuntimeError(f'eod_status:{status}'))
    out['status'] = 'OK'
    # JM-8: same hoist for catch-up — a BLOCKED day anywhere in the
    # run is the top-level status the supervisor records.
    sims = [d.get('simulation_status') for d in out['days']]
    blocked = [x for x in sims if isinstance(x, str)
               and x.startswith('BLOCKED')]
    out['simulation_status'] = blocked[0] if blocked else (
        'SIMULATED' if sims and all(x == 'SIMULATED' for x in sims)
        else None)
    return out


# bhavcopy_backfill exit codes: 0 complete, 2 incomplete (retry),
# 3 aborted on consecutive fetch failures (back off), 4 stopped by
# stop file (stop). For 2/3/4 the script still prints its JSON result,
# so keep it instead of dropping it as REFUSED_OR_FAILED (before, a
# partial run returned OK + result; dropping it hid the coverage and
# detail from the caller). Any other nonzero code is still
# REFUSED_OR_FAILED, and rc 0 keeps the strict parse as before.
_BACKFILL_RC_STATUS = {2: 'INCOMPLETE', 3: 'ABORTED', 4: 'STOPPED'}


def backfill(frm, to, retry_missing=False):
    """P1 minimal (UDiFF era). Guards live in bhavcopy_backfill.py; runs in a scrubbed env (no credentials needed)."""
    env = ag.scrubbed_env(pythonpath_prepend=[str(LIB)])
    args = [PY, str(HERE / 'bhavcopy_backfill.py'), '--from', frm, '--to', to]
    if retry_missing:
        args.append('--retry-missing')
    p = subprocess.run(args, env=env, capture_output=True, text=True)
    out = {'phase': 'backfill', 'from': frm, 'to': to, 'exit_code': p.returncode}
    if p.returncode == 0:
        out['status'] = 'OK'; out['result'] = json.loads(p.stdout)
    elif p.returncode in _BACKFILL_RC_STATUS:
        out['status'] = _BACKFILL_RC_STATUS[p.returncode]
        try:
            out['result'] = json.loads(p.stdout)
        except ValueError:
            out['stderr_tail'] = p.stderr.strip().splitlines()[-3:]
    else:
        out['status'] = 'REFUSED_OR_FAILED'; out['stderr_tail'] = p.stderr.strip().splitlines()[-3:]
    return out


def status():
    import sqlite3
    p = HERE.parent / CFG['adaptive_db']
    if not p.exists():
        return {'phase': 'status', 'adaptive_db': 'absent'}
    c = sqlite3.connect(p)
    q = lambda s, a=(): c.execute(s, a).fetchall()
    return {'phase': 'status', 'namespace': CFG['namespace'],
            'tracks': q('SELECT track,strategy,COUNT(*) FROM adaptive_tracks WHERE namespace=? GROUP BY track,strategy', (CFG['namespace'],)),
            'eod_markers': q('SELECT trade_date,reconciled FROM adaptive_eod_markers WHERE namespace=? ORDER BY trade_date', (CFG['namespace'],)),
            'daily_returns_rows': q('SELECT COUNT(*) FROM adaptive_daily_returns WHERE namespace=?', (CFG['namespace'],))[0][0],
            'log_rows': q('SELECT COUNT(*) FROM adaptive_decision_logs WHERE namespace=?', (CFG['namespace'],))[0][0]}


def _scrub_detail(detail):
    """Remove values of credential-like env vars from a report detail (never leak secrets)."""
    out = str(detail)
    for k in ag.credential_like_keys(dict(os.environ)):
        v = os.environ.get(k)
        if v and len(v) >= 4:
            out = out.replace(v, '[redacted]')
    return out


def _error_code(exc):
    msg = str(exc).strip()
    if msg:
        return msg.split(':')[0].strip() or type(exc).__name__
    return type(exc).__name__


def _error_detail(exc):
    mm = getattr(exc, 'frozen_mismatch', None)
    if mm:
        root = str(mm.get('root') or '')
        label = 'installed' if root == str(TRACK_A) else ('worktree' if root == str(LIB) else root)
        return _scrub_detail(
            f"root={label} ({root}) file={mm.get('name')} expected={mm.get('expected')} actual={mm.get('actual')}")
    return _scrub_detail(str(exc))


def failure_report(phase, session_day, exc):
    return {'phase': phase, 'session_day': session_day, 'at_ist': datetime.now(IST).isoformat(),
            'status': 'FAILED', 'error_code': _error_code(exc), 'detail': _error_detail(exc), 'ok': False}


def main(argv=None):
    t0 = time.monotonic()
    a = build_parser().parse_args(argv)
    lock_fd = None
    out, error = None, None
    try:
        # R5: the market-hours refusal and the lock acquisition run INSIDE the
        # structured-failure handling, so a refusal still writes a
        # runner-<phase>-FAILED.json report and exits 1 — and still runs no
        # heavy work (both checks happen before any phase dispatch).
        if a.phase in ('eod', 'backfill'):
            assert_not_market_hours(a.phase)
            lock_fd = acquire_run_lock()
        if a.phase == 'preflight':
            out = preflight()
        elif a.phase == 'eod':
            if a.catch_up:
                out = eod_catch_up(a.frm, a.session, a.force)
            else:
                out = eod(a.session or datetime.now(IST).date().isoformat(), a.no_wait)
        elif a.phase == 'backfill':
            if not a.frm or not a.to:
                out = {'phase': 'backfill', 'status': 'REFUSED_OR_FAILED', 'error': 'backfill_requires_from_and_to'}
            else:
                out = backfill(a.frm, a.to, a.retry_missing)
        else:
            out = status()
    except Exception as e:  # noqa: BLE001 — every phase failure becomes a structured FAILED report
        error = e
        import traceback
        traceback.print_exc()
    finally:
        if lock_fd is not None:
            try:
                fcntl.flock(lock_fd, fcntl.LOCK_UN)
                os.close(lock_fd)
            except Exception:
                pass
    day = a.session or datetime.now(IST).date().isoformat()
    rdir = report_dir() / day; rdir.mkdir(parents=True, exist_ok=True)
    total = max(0.0, time.monotonic() - t0)
    if error is not None:
        failed = failure_report(a.phase, day, error)
        failed['timings_seconds'] = {'total': total}
        (rdir / f'runner-{a.phase}-FAILED.json').write_text(json.dumps(failed, indent=2, default=str))
        try:
            print(json.dumps(failed, indent=1, default=str))
        except BrokenPipeError:
            try:
                sys.stdout.close()
            except Exception:
                pass
        sys.exit(1)
    (rdir / f'runner-{a.phase}-FAILED.json').unlink(missing_ok=True)
    out.setdefault('timings_seconds', {})['total'] = total
    # JM-8: simulation_status must be the LAST key of the final JSON
    # (the supervisor parses the stdout tail). Adding timings above
    # would otherwise push it out of last place on catch-up runs.
    if 'simulation_status' in out:
        out['simulation_status'] = out.pop('simulation_status')
    (rdir / f'runner-{a.phase}.json').write_text(json.dumps(out, indent=2, default=str))
    try:
        print(json.dumps(out, indent=1, default=str))
    except BrokenPipeError:
        # The report file above is the durable record; a closed stdout pipe
        # (seen 11 Nov) must not turn a successful run into a failure.
        try:
            sys.stdout.close()
        except Exception:
            pass
    sys.exit(0 if out.get('ok', out.get('status') in (None, 'OK')) else 1)


if __name__ == '__main__':
    main()
