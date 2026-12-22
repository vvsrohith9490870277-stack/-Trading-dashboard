"""Adaptive (Track B / Track C) daily post-EOD step. Runs in a scrubbed environment (no credentials, TZ=Asia/Kolkata)
and touches ONLY local SQLite files: reads state/market.sqlite + state/track_a_eod-<day>.json, writes state/adaptive.sqlite
(namespace from adaptive_live_config.json) and /workspace/reports/adaptive/<day>/. Paper-only; no broker, no Turso.

Usage: adaptive_daily.py --session YYYY-MM-DD --eod-json PATH [--report-dir DIR]
"""
import argparse, hashlib, json, os, sqlite3, sys, time
from collections import Counter
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(LIB)); sys.path.insert(0, str(HERE))
import adaptive_paths as apath          # noqa: E402
import pandas as pd                    # noqa: E402
import adaptive_engine as ae           # noqa: E402
import adaptive_sim_trades as ast      # noqa: E402
import adaptive_guard as ag            # noqa: E402
import market_frame as mf              # noqa: E402 -- chunked bars loader (no read_sql fetchall arenas)
import adaptive_logging as alog        # noqa: E402
import adaptive_observation as aobs    # noqa: E402
import adaptive_policy as apol         # noqa: E402
import pit_archive as pit              # noqa: E402
import prefilter as pf                 # noqa: E402
import circuit_bands as cb             # noqa: E402
import parity_record as pr             # noqa: E402
import no_session_record as nsr        # noqa: E402 — R9 404 record (R10)

IST = ZoneInfo('Asia/Kolkata')
CFG = json.loads((HERE / 'adaptive_live_config.json').read_text())
AP = apol.POLICY
NS = CFG['namespace']
ENGINE_CFG = apol.read_json('config.json')
EXCLUDED = set(ENGINE_CFG.get('indicator_excluded_sessions') or {})


class LocalDB:
    def __init__(self, path):
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.c = sqlite3.connect(path); self.c.row_factory = sqlite3.Row
    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)
    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


def open_adaptive_db():
    if NS in CFG['protected_namespaces'] or not NS:
        raise RuntimeError('adaptive_namespace_must_not_be_track_a')
    # ADAPTIVE_LIVE_DB lets the offline smoke test point at a throwaway copy; production uses the config path.
    db = LocalDB(__import__('os').environ.get('ADAPTIVE_LIVE_DB') or str(HERE.parent / CFG['adaptive_db']))
    for sql in (LIB / 'schema.sql').read_text().split(';'):
        s = sql.strip()
        # Only the adaptive / PIT-archive tables; never create Track A (paper_*), support,
        # manual journal or W54 backtest summary tables here (those live in DB2).
        if s.upper().startswith('CREATE') and 'paper_' not in s and 'support_' not in s \
                and 'manual_trade_journal' not in s and 'backtest_' not in s \
                and 'signal_backtest' not in s:
            db.batch([(s.replace('CREATE TABLE ', 'CREATE TABLE IF NOT EXISTS ', 1) if 'IF NOT EXISTS' not in s else s, ())])
    pit.init(db); alog.init(db); aobs.init(db); cb.init(db)
    db.batch([('CREATE TABLE IF NOT EXISTS adaptive_live_track_a_equity(namespace TEXT NOT NULL,trade_date TEXT NOT NULL,strategy INTEGER NOT NULL,'
               'equity_paise INTEGER NOT NULL,cash_paise INTEGER NOT NULL,market_value_paise INTEGER NOT NULL,open_positions INTEGER NOT NULL,'
               'basis TEXT NOT NULL,source_hash TEXT NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,trade_date,strategy))', ())])
    ast.ensure_table(db)
    return db


def candidate_params(strategy):
    """Track B candidates (pending review D6): baseline with ONE parameter moved +/- one plateau step, deterministic order."""
    s = int(strategy)
    base = ae.BASELINE_PARAMS[s]
    steps = AP['plateau_step_sizes'][str(s)]
    out = []
    for k in base:
        for sign in (+1, -1):
            v = base[k] + sign * steps[k]
            if isinstance(base[k], int):
                v = int(v)
            else:
                v = round(float(v), 10)
            try:
                p = ae.validate_parameter_only_mutation(s, {k: v})
            except ValueError:
                continue
            if p != base and p not in out:
                out.append(p)
            if len(out) >= AP['max_track_b_challengers']:
                return out
    return out


def market_metadata(as_of, db_path=None):
    """Cheap session/latest-bar metadata for the freshness gate.

    The gate decision needs only dates, never prices: index sessions,
    the latest stock bar and which excluded sessions are present.
    Reading these with bounded SQL (distinct index dates + MAX) lets a
    BLOCKED day finish without loading the ~400k-row stock frame at
    all -- loading it first (plus an unused SELECT * over
    paper_price_bands) is what pushed the 2026-12-22 adaptive_eod
    tree to 634 MB against its 407 MB cap before the gate could even
    record BLOCKED_PIT_SERIES_ARCHIVE_P1.
    """
    c = sqlite3.connect(db_path or (HERE.parent / 'state' / 'market.sqlite'))
    try:
        sessions = [str(r[0])[:10] for r in c.execute(
            'SELECT DISTINCT trade_date FROM index_ohlcv'
            ' WHERE symbol=? AND trade_date<=? ORDER BY trade_date',
            (pf.POLICY['benchmark_db_symbol'], as_of))]
        row = c.execute(
            'SELECT MAX(trade_date) FROM daily_ohlcv WHERE trade_date<=?',
            (as_of,)).fetchone()
        latest_stock_bar = str(row[0])[:10] if row and row[0] else None
        excluded_present = []
        if EXCLUDED:
            marks = ','.join('?' for _ in EXCLUDED)
            excluded_present = sorted(str(r[0])[:10] for r in c.execute(
                'SELECT DISTINCT trade_date FROM daily_ohlcv'
                ' WHERE trade_date IN (%s) AND trade_date<=?' % marks,
                (*sorted(EXCLUDED), as_of)))
    finally:
        c.close()
    sessions = [d for d in sessions if d not in EXCLUDED]
    return {'sessions': sessions,
            'latest_stock_bar': latest_stock_bar,
            'latest_index_bar': sessions[-1] if sessions else None,
            'excluded_sessions_skipped': excluded_present}


def warm_start_windows(db, sessions):
    """{strategy: (warm_start_days, ws_dates)} or {'error': ...}.

    Same window maths the spawn block always used (recorded
    warm_start_end wins, else the latest session), split out so the
    coverage gate's need_from is known before any frame is loaded.
    """
    out = {}
    for s in sorted(ae.BASELINE_PARAMS):
        ws = ae.default_warm_start_days(s)
        if len(sessions) < ws:
            out[s] = {'error': 'not_enough_sessions_for_warm_start'}
            continue
        rec_end = [json.loads(r['decision_inputs_json']).get('warm_start_end')
                   for r in db.query(
                       "SELECT decision_inputs_json FROM adaptive_spawns"
                       " WHERE namespace=? AND strategy=? AND track='A'"
                       " AND candidate_kind='BASELINE'"
                       " ORDER BY spawned_at LIMIT 1", (NS, s))]
        ws_end = rec_end[0] if rec_end and rec_end[0] else sessions[-1]
        out[s] = (ws, [d for d in sessions if d <= ws_end][-ws:])
    return out


def market_frames(as_of, db_path=None):
    c = sqlite3.connect(db_path or (HERE.parent / 'state' / 'market.sqlite'))
    # Chunked loader, not pd.read_sql: read_sql's fetchall transient
    # retains ~140 MB of allocator arenas on a 403k-row snapshot.
    stock = mf.load_stock_frame(c, as_of)
    idx = pd.read_sql('SELECT symbol,trade_date,open,high,low,close,volume FROM index_ohlcv WHERE symbol=? AND trade_date<=? ORDER BY trade_date',
                      c, params=(pf.POLICY['benchmark_db_symbol'], as_of))
    cas = pd.read_sql('SELECT symbol,ex_date,kind,ratio_num,ratio_den,cash_paise,source,recorded_at FROM paper_corporate_actions WHERE ex_date<=?', c, params=(as_of,))
    # NOTE: paper_price_bands is deliberately NOT loaded here. The old
    # SELECT * over every band row up to as_of was unpacked as
    # bands_df and never used (the simulator's bands come from
    # circuit_bands.build_bands_by_date_symbol); it grew daily and
    # was pure peak-RSS waste.
    c.close()
    return stock, idx, cas.to_dict('records')


def snapshot_hash(stock, start):
    h = hashlib.sha256()
    part = stock[stock['trade_date'] >= start]
    h.update(pd.util.hash_pandas_object(part, index=False).values.tobytes())
    return h.hexdigest()


class PhaseTimer:
    """Monotonic-clock phase timings (Task 8). Accumulates seconds per key;
    never touches simulation inputs or outputs."""

    def __init__(self):
        self.timings = {}
        self._started = {}

    def start(self, key):
        self._started[key] = time.monotonic()

    def stop(self, key):
        t0 = self._started.pop(key, None)
        if t0 is None:
            return
        self.timings[key] = self.timings.get(key, 0.0) + max(0.0, time.monotonic() - t0)


def report_dir_default():
    """Report directory: ADAPTIVE_REPORT_DIR env override, else /workspace/reports/adaptive."""
    return str(apath.report_dir())


HOLIDAYS = set(ENGINE_CFG.get('holidays') or [])


def expected_session_days(frm, to):
    """Expected trading sessions, inclusive: weekdays minus config holidays
    minus indicator-excluded sessions (same calendar as bhavcopy_backfill.session_days)."""
    from datetime import date as _date, timedelta as _td
    d0, d1 = _date.fromisoformat(str(frm)[:10]), _date.fromisoformat(str(to)[:10])
    out, d = [], d0
    while d <= d1:
        iso = d.isoformat()
        if d.weekday() < 5 and iso not in HOLIDAYS and iso not in EXCLUDED:
            out.append(iso)
        d += _td(days=1)
    return out


def covered_archive_dates(db, need_from):
    """Set of trade_dates >= need_from with official Bhavcopy archive rows.

    Skip-scan over the (trade_date, symbol) primary key: one index seek
    per distinct date (~630 rows read once the archive is full) instead
    of SELECT DISTINCT, which scans every archive row in range
    (~1.9M rows read per adaptive run once filled — the read-burn
    shape). The source filter rides each seek: MIN(trade_date) with
    trade_date > last AND source LIKE 'NSE_BHAVCOPY%' stops at the
    first matching row of the next covered date.
    """
    sql = (
        'WITH RECURSIVE d(t) AS ('
        'SELECT MIN(trade_date) FROM bhavcopy_series_archive'
        ' WHERE trade_date>=? AND source LIKE ?'
        ' UNION ALL '
        'SELECT (SELECT MIN(trade_date) FROM bhavcopy_series_archive'
        ' WHERE trade_date>d.t AND source LIKE ?)'
        ' FROM d WHERE d.t IS NOT NULL'
        ') SELECT t AS trade_date FROM d WHERE t IS NOT NULL'
    )
    pat = aobs.OFFICIAL_BHAVCOPY_PREFIX + '%'
    return {str(r['trade_date']) for r in db.query(sql, (need_from, pat, pat))}


def evaluate_freshness(session_day, latest_bar, covered_dates, index_sessions, need_from, no_session_dates=None, latest_index_bar=None):
    """Freshness + PIT coverage decision (Task 5), pure and offline-testable.

    latest_bar is the stock snapshot's latest completed bar (daily_ohlcv
    max trade_date); latest_index_bar is the index max (defaults to
    latest_bar when not supplied, preserving old single-value callers).
    R11: the input is stale if EITHER is earlier than session_day — a fresh
    index no longer masks stale stock bars.

    - Stale: the snapshot's latest completed bar is earlier than session_day,
      or session_day is not a regular trading session -> BLOCKED_STALE_INPUT.
    - Same-evening Bhavcopy for the session day missing -> BLOCKED_PIT_SERIES_ARCHIVE_P1
      (even if the percentage would still pass: a session must never be reported
      without its own official Bhavcopy).
    - Coverage is over the *expected calendar* (not the snapshot's own index),
      so a stale snapshot cannot lower the bar. R10: a calendar date with
      neither an archive row nor an index bar is a no_session day ONLY if it
      is in no_session_dates (the R9 record: NSE answered 404 for every
      archive form) — config holidays / excluded sessions never reach this
      function (expected_session_days removes them). Any other such date is
      a missed session: it stays in `needed`, counts in missing_dates, and
      can fail the gate. The 99% threshold is untouched and a missing series
      is never assumed to be EQ.
    """
    day = str(session_day)[:10]
    covered = {str(d)[:10] for d in (covered_dates or [])}
    index_set = {str(d)[:10] for d in (index_sessions or [])}
    latest = str(latest_bar)[:10] if latest_bar else None
    index_latest = str(latest_index_bar)[:10] if latest_index_bar else latest
    reasons = []
    regular = aobs.is_regular_session_date(day)
    bhav_for_day = day in covered
    latest_bhav = max(covered) if covered else None
    fresh = True
    if not regular:
        fresh = False
        reasons.append(f'session_day {day} is not a regular trading session')
    else:
        if latest is None or latest < day:
            fresh = False
            reasons.append(f'stock daily_ohlcv latest_completed_bar {latest} is earlier than session_day {day}')
        if index_latest is None or index_latest < day:
            fresh = False
            reasons.append(f'latest_index_bar {index_latest} is earlier than session_day {day}')
    if regular and not bhav_for_day:
        fresh = False
        reasons.append(f'no_official_bhavcopy_for_session_day {day}')
    calendar_dates = expected_session_days(need_from, day) if need_from else []
    known_no_session = {str(d)[:10] for d in (no_session_dates or [])}
    latest_any = max([x for x in (latest, index_latest) if x], default=None)
    no_session = [d for d in calendar_dates
                  if d not in covered and d not in index_set and (latest_any is None or d <= latest_any)
                  and d in known_no_session]
    needed = [d for d in calendar_dates if d not in no_session]
    missing = [d for d in needed if d not in covered]
    cov = (len(needed) - len(missing)) / len(needed) if needed else 0.0
    if not regular or latest is None or latest < day or index_latest is None or index_latest < day:
        status = 'BLOCKED_STALE_INPUT'
    elif not bhav_for_day:
        status = 'BLOCKED_PIT_SERIES_ARCHIVE_P1'
    elif cov < AP['archive_min_coverage']:
        status = 'BLOCKED_PIT_SERIES_ARCHIVE_P1'
    else:
        status = 'SIMULATED'
    return {
        'input_freshness': {'session_day': day, 'latest_completed_bar_in_snapshot': latest,
                            'latest_index_bar': index_latest, 'bhavcopy_for_session_day': bhav_for_day,
                            'latest_bhavcopy_date': latest_bhav, 'fresh': fresh, 'reasons': reasons},
        'pit_series_coverage': {'needed_sessions': len(needed),
                                'covered_sessions': len(needed) - len(missing), 'coverage': cov,
                                'required': AP['archive_min_coverage'], 'from': need_from, 'to': latest,
                                'missing_dates': missing[:50], 'missing_count': len(missing),
                                'no_session_dates': no_session},
        'simulation_status': status,
    }


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument('--session', required=True)
    ap.add_argument('--eod-json', required=True)
    ap.add_argument('--report-dir', default=None)
    a = ap.parse_args()
    day = str(a.session)[:10]
    ag.assert_runnable(heavy=True)
    leaked = ag.credential_like_keys(dict(__import__('os').environ))
    if leaked:
        raise RuntimeError('adaptive_env_not_scrubbed')
    db = open_adaptive_db()
    cb.init(db)
    stamp = datetime.now(IST).isoformat()
    eod = json.loads(Path(a.eod_json).read_text())
    report = {'session_day': day, 'namespace': NS, 'started_at_ist': stamp, 'observation_only': bool(ENGINE_CFG.get('adaptive_observation_only', True)),
              'harness_hash': ae.compute_harness_hash()}
    timer = PhaseTimer()

    # 1. Reconciled Track A EOD marker (session-truth rule input) and the forward Track A arm per strategy.
    rec = bool(eod.get('ledger_reconciled'))
    src_hash = alog.compute_hash(eod)
    report['eod_marker'] = aobs.record_eod_marker(db, NS, day, rec, f"turso:paper_eod/{eod.get('namespace')}/{day}", src_hash)
    sleeves = ((eod.get('capped_master_ledger') or {}).get('sleeves')) or {}
    db.batch([('INSERT OR REPLACE INTO adaptive_live_track_a_equity VALUES(?,?,?,?,?,?,?,?,?,?)',
               (NS, day, int(k), int(v['equity_paise']), int(v['cash_paise']), int(v['market_value_paise']), int(v['open_positions']),
                'track_a_ledger_marks_gross_not_liquidation_net', src_hash, stamp)) for k, v in sleeves.items()])
    report['track_a_forward_arm'] = {k: {'equity_paise': v['equity_paise'], 'open_positions': v['open_positions']} for k, v in sorted(sleeves.items())}

    # 2. Freshness + PIT coverage gate FIRST, from cheap metadata
    # only (2026-12-22 memory fix): a BLOCKED day must record its
    # verdict without loading the ~400k-row stock frame. Previously
    # the frame (plus an unused bands SELECT *) loaded before the
    # gate and the tree was memory-killed at 634 MB vs the 407 MB
    # cap, so even the blocked verdict was lost and the evening
    # queue behind it (revalue) expired. R11: stock max and index
    # max are separate -- a fresh index must not mask stale bars.
    meta = market_metadata(day)
    sessions = meta['sessions']
    latest_stock_bar = meta['latest_stock_bar']
    latest_bar = meta['latest_index_bar']
    report['latest_completed_bar_in_snapshot'] = latest_stock_bar
    report['latest_index_bar'] = latest_bar
    report['excluded_sessions_skipped'] = meta['excluded_sessions_skipped']
    # Official NSE sec_list already on disk (state/circuit_bands); never fetch Fyers; never invent bands.
    raw_cir = HERE.parent / (CFG.get('circuit_bands') or {}).get('raw_dir', 'state/circuit_bands')
    report['circuit_ingest'] = cb.ingest_raw_dir(db, raw_cir, as_of=day)

    windows = warm_start_windows(db, sessions)
    starts = [w[1][0] for w in windows.values()
              if isinstance(w, tuple) and w[1]]
    need_from = min(starts) if starts else (sessions[0] if sessions else day)
    timer.start('coverage_gate')
    covered = covered_archive_dates(db, need_from)
    gate = evaluate_freshness(day, latest_stock_bar, covered, sessions, need_from,
                              no_session_dates=nsr.load_no_session_dates(),
                              latest_index_bar=latest_bar)
    timer.stop('coverage_gate')
    report['input_freshness'] = gate['input_freshness']
    report['pit_series_coverage'] = gate['pit_series_coverage']

    # 3. Spawns + frames only when the gate passes. On a BLOCKED day
    # no track is spawned and no frame is loaded; spawning resumes
    # on the first SIMULATED day (warm_start_end then fixes at that
    # day's latest session, forward-only as designed). This is the
    # one behaviour change vs the old order, where spawns were
    # recorded even on blocked days -- flagged for Grok review.
    spawns = {}
    stock = idx = cas = None
    if gate['simulation_status'] == 'SIMULATED':
        stock, idx, cas = market_frames(day)
        timer.start('spawn')
        for s in sorted(ae.BASELINE_PARAMS):
            win = windows[s]
            if isinstance(win, dict):
                spawns[s] = win; continue
            ws, ws_dates = win
            live = db.query("SELECT track,slot_index,spawn_id,params_json,status FROM adaptive_tracks WHERE namespace=? AND strategy=? AND status IN ('active','challenger','champion','probation') ORDER BY track,slot_index", (NS, s))
            have_a = any(r['track'] == 'A' for r in live)
            have_b = [json.loads(r['params_json']) for r in live if r['track'] == 'B']
            d_hash = snapshot_hash(stock, ws_dates[0])
            common = dict(warm_start_days=ws, data_snapshot_hash=d_hash, rng_seeds=[AP['base_seed']], spawned_at=stamp)
            if not have_a:
                ae.spawn_candidate(db, NS, s, dict(ae.BASELINE_PARAMS[s]), track='A', candidate_kind='BASELINE',
                                   decision_inputs={'role': 'track_a_replica_for_parity', 'warm_start_end': ws_dates[-1]}, **common)
            for p_ in candidate_params(s):
                if p_ in have_b or len(have_b) >= AP['max_track_b_challengers']:
                    continue
                ae.spawn_candidate(db, NS, s, p_, track='B', candidate_kind='CANDIDATE',
                                   decision_inputs={'rule': CFG['track_b_candidates']['rule'], 'status': CFG['track_b_candidates']['status'], 'warm_start_end': ws_dates[-1]}, **common)
                have_b.append(p_)
            rows = db.query("SELECT track,slot_index,spawn_id,params_json,cash_paise,allocated_capital_paise,starting_equity_net_haircut_paise FROM adaptive_tracks WHERE namespace=? AND strategy=? AND status IN ('active','challenger','champion','probation') ORDER BY track,slot_index", (NS, s))
            spawns[s] = {'warm_start_days': ws, 'warm_start': [ws_dates[0], ws_dates[-1]],
                         'track_a_replica': [r['spawn_id'] for r in rows if r['track'] == 'A'],
                         'track_b_challengers': [{'spawn_id': r['spawn_id'], 'params_changed': {k: v for k, v in json.loads(r['params_json']).items() if ae.BASELINE_PARAMS[s][k] != v}} for r in rows if r['track'] == 'B'],
                         'track_c_champions': [r['spawn_id'] for r in rows if r['track'] == 'C'],
                         'ledger': [{'track': r['track'], 'slot': r['slot_index'], 'cash_paise': r['cash_paise'], 'allocated_paise': r['allocated_capital_paise'],
                                     'reconciled': int(r['cash_paise']) == int(r['allocated_capital_paise']) == int(r['starting_equity_net_haircut_paise'])} for r in rows]}
        timer.stop('spawn')
    else:
        for s in sorted(ae.BASELINE_PARAMS):
            win = windows[s]
            spawns[s] = win if isinstance(win, dict) else {
                'warm_start_days': win[0],
                'warm_start': [win[1][0], win[1][-1]],
                'status': 'deferred_until_simulated'}
    report['spawns'] = spawns
    report['track_c_note'] = 'No Track C champion can exist: promotion is locked (observation-only, calibration P7 and CI proof not done).'

    sims = {}
    report['parity'] = {}
    if gate['simulation_status'] != 'SIMULATED':
        report['simulation_status'] = gate['simulation_status']
    else:
        # 5. Forward-only evaluation: warm-start ends at the spawn's warm_start_end; eval = sessions after it, up to latest_bar.
        closes = idx.set_index(idx['trade_date'].astype(str))['close'].astype(float)
        r_idx = (closes / closes.shift(1) - 1.0).to_dict()   # benchmark daily return for Gate 4 / residualized d_t
        bands = cb.build_bands_by_date_symbol(db, stock, sessions, as_of=day)
        report['circuit_bands'] = cb.summarize_bands(bands)
        # One shared _SimContext for all 28 sims in this run: the frame
        # scans, lagged ADV, PIT lookups and indicator frames are computed
        # once instead of once per sim (identical results; see
        # test_sim_context). Without it each sim rescans the ~400k-row
        # frame per (symbol, day) and the daily run takes 100+ minutes.
        sim_ctx = ae._SimContext(stock, idx, cas)
        for s, info in spawns.items():
            if 'warm_start' not in info:
                continue
            ws_all = [d for d in sessions if d <= info['warm_start'][1]][-info['warm_start_days']:]
            ev = [d for d in sessions if d > info['warm_start'][1]]
            if not ev:
                sims[s] = {'status': 'WARM_START_ONLY_NO_FORWARD_SESSION_YET'}; continue
            timer.start(f'simulate_{s}')
            base = ae.simulate_track_window(db, NS, s, ae.BASELINE_PARAMS[s], stock, idx, ws_all, ev, corp_actions=cas, bands_by_date_symbol=bands, sim_context=sim_ctx)
            timer.stop(f'simulate_{s}')
            out = []
            tape = {}
            timer.start('persist')
            for sid in info.get('track_a_replica') or []:
                tape[sid] = ast.persist_sim_trades(db, NS, sid, s, day, base['closed_trades'], stamp, track='A')
            timer.stop('persist')
            for ch in info['track_b_challengers']:
                params = {**ae.BASELINE_PARAMS[s], **ch['params_changed']}
                timer.start(f'simulate_{s}')
                var = ae.simulate_track_window(db, NS, s, params, stock, idx, ws_all, ev, corp_actions=cas, bands_by_date_symbol=bands, sim_context=sim_ctx)
                timer.stop(f'simulate_{s}')
                rows = []
                for rv, rb in zip(var['daily_records'], base['daily_records']):
                    rows.append(('INSERT OR REPLACE INTO adaptive_daily_returns(namespace,spawn_id,strategy,trade_date,r_var,r_base,d_t,r_index,equity_var_paise,equity_base_paise,cash_var_paise,cash_base_paise,open_positions_var,open_positions_base,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                                 (NS, ch['spawn_id'], s, rv['trade_date'], rv['return'], rb['return'], rv['return'] - rb['return'], float(r_idx.get(rv['trade_date']) or 0.0), rv['equity_paise'], rb['equity_paise'], rv['cash_paise'], rb['cash_paise'], rv['open_positions'], rb['open_positions'], stamp)))
                timer.start('persist')
                db.batch(rows)
                tape[ch['spawn_id']] = ast.persist_sim_trades(db, NS, ch['spawn_id'], s, day, var['closed_trades'], stamp, track='B')
                timer.stop('persist')
                out.append({'spawn_id': ch['spawn_id'], 'eval_days': len(ev), 'closed_trades': len(var['closed_trades']), 'open_positions': len(var['open_positions']),
                            'skips': dict(Counter(x['cause'] for x in var['entry_skips']))})
            sims[s] = {'status': 'SIMULATED', 'baseline_replica_closed': len(base['closed_trades']), 'challengers': out, 'sim_tape': tape}
            aobs.log_shadow_session_completed(db, NS, s, day, {'eval_days': len(ev)})
            # Task 4: real replica parity, only for reconciled EOD + SIMULATED.
            # Live fills come from state/track_a_live_fills-<day>.json (written by
            # the runner from Turso, read-only); if that file is absent, record
            # nothing and report not_evaluable.
            fills_path = HERE.parent / 'state' / f'track_a_live_fills-{day}.json'
            live_fills = None
            if fills_path.exists():
                try:
                    live_fills = json.loads(fills_path.read_text())
                except Exception:
                    live_fills = None
            replica_day = [r for r in base['daily_records'] if r['trade_date'] == day]
            live_sleeve = sleeves.get(str(s)) or sleeves.get(s) or {}
            live_eq = live_sleeve.get('equity_paise')
            # B2 (P2+E1 condition 5): equity is change-based, so pass the
            # previous day's equities too. Replica prev comes from the
            # previous daily record; live prev from the sidecar's copied
            # Track A equity rows (latest trade_date before today). Either
            # may be None (first evaluated day) — then the equity part of
            # the parity row is not_evaluable, never a level comparison.
            recs = base['daily_records']
            today_i = next((i for i, r in enumerate(recs) if r['trade_date'] == day), None)
            replica_prev = recs[today_i - 1]['equity_paise'] if today_i else None
            live_prev = None
            try:
                prev_rows = db.query('SELECT equity_paise FROM adaptive_live_track_a_equity WHERE namespace=? AND strategy=? AND trade_date<? ORDER BY trade_date DESC LIMIT 1', (NS, s, day))
                live_prev = int(prev_rows[0]['equity_paise']) if prev_rows else None
            except Exception:
                live_prev = None
            report['parity'][s] = pr.record_for_session(
                db, NS, s, day, reconciled=rec, simulated=True, live_fills=live_fills,
                replica_closed_trades=base['closed_trades'], replica_open_positions=base['open_positions'],
                replica_entry_skips=base['entry_skips'], warm_start_end=info['warm_start'][1],
                replica_equity_paise=(replica_day[-1]['equity_paise'] if replica_day else None),
                live_equity_paise=(int(live_eq) if live_eq is not None else None),
                replica_equity_prev_paise=replica_prev, live_equity_prev_paise=live_prev)
        report['simulation_status'] = 'SIMULATED'
    for s in sorted(ae.BASELINE_PARAMS):
        if s not in report['parity']:
            report['parity'][s] = {'status': 'not_evaluable',
                                   'reason': 'simulation_not_simulated' if report.get('simulation_status') == 'SIMULATED' else str(report.get('simulation_status') or 'not_simulated')}
    report['simulations'] = sims
    timer.start('after')
    timer.start('hash_chain')
    report['hash_chain'] = alog.verify_hash_chain(db, NS)
    timer.stop('hash_chain')
    report['decision_log_rows'] = db.query('SELECT COUNT(*) n FROM adaptive_decision_logs WHERE namespace=?', (NS,))[0]['n']
    report['observation'] = {s: {k: v for k, v in aobs.observation_status(db, NS, s).items() if k in ('sessions', 'parity_streak', 'completed', 'min_sessions')} for s in sorted(ae.BASELINE_PARAMS)}
    report['finished_at_ist'] = datetime.now(IST).isoformat()
    timer.stop('after')
    # 'after' is finalisation time excluding the hash-chain check itself.
    timer.timings['after'] = max(0.0, timer.timings.get('after', 0.0) - timer.timings.get('hash_chain', 0.0))
    report['timings_seconds'] = timer.timings
    out_dir = Path(a.report_dir or report_dir_default()) / day; out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / 'adaptive-daily.json').write_text(json.dumps(report, indent=2, default=str))
    print(json.dumps(report, default=str))


if __name__ == '__main__':
    main()
