"""Top-pick ranking (feature): pure ranking maths, no I/O, no network.

Each of the 7 paper strategies gets ONE top pick per bar date, chosen
from that bar date's new BUY signals only, plus two backups. Paper
trading is unchanged: ranking only reads indicator values and never
changes an entry condition, a signal or a fill.

Score (0-100, relative to that strategy's candidates that bar date):
``0.5 * pct(strength) + 0.3 * pct(relative63) + 0.2 * pct(volume)``
where pct is the percentile rank 0-100 among the strategy's candidates
that day, ties getting the average rank. Weights come from
``top_pick_policy.json`` and are frozen for the trial.

Strength measures (higher = stronger; ATR = Wilder ATR(14) over
high/low/close unless stated):
  S1 Donchian  (close - prior 20-day high) / ATR14
  S2 Supertrend (close - prior bar's final_upper) / atr10
  S3 RSI Pullback  40 - rsi14
  S4 Dual MA  (ema20 - ema50) / ATR14
  S5 Bollinger  (bb_lower - close) / std20
  S6 MACD  histogram / ATR14
  S7 52W Momentum  -distance_below_high_pct

The S2 measure deliberately uses the prior bar's final_upper, not
(close - supertrend) / ATR: that one is almost constant (about 3.0)
and would rank noise.

Look-ahead rule: every input is computed from data up to and
including the bar date. ``compute_inputs`` slices the frame to rows
with trade_date <= bar_date, so bars appended after the bar date
cannot change any input or score.

The ADV filter mirrors the fill step's laggedAdv rule in db.mjs
(median traded value over the lookback, skipping the special
sessions), with two documented approximations: it is computed from
the in-memory frame (close x volume) instead of the stored turnover
column, and it uses the last sessions up to and including the bar
date, while laggedAdv is lagged by one session (trade_date < day).
"""
import json
import logging
import math
import os
import statistics
from pathlib import Path

import numpy as np
import pandas as pd

import capital as cap

LOG = logging.getLogger(__name__)

POLICY_FILENAME = 'top_pick_policy.json'
RANKING_VERSION = 'top_pick_v1'
ENV_LIMIT = 'TOP_PICK_REAL_MONEY_LIMIT_INR'

MEASURE_NAMES = {
    1: 'donchian_breakout_atr',
    2: 'supertrend_gap_atr10',
    3: 'rsi_headroom',
    4: 'ema_spread_atr',
    5: 'bollinger_reversion_std',
    6: 'macd_histogram_atr',
    7: 'high_proximity',
}

DEFAULT_WEIGHTS = {'strength': 50, 'relative63': 30, 'volume': 20}

# The picks table, identical to the CREATE TABLE in schema.sql (which
# engine.init applies). Kept here so ensure() can create it on a DB
# whose deploy never ran engine.init — the Render supervisor never
# runs init. Mirrors sector_cap.ensure.
SCHEMA = """CREATE TABLE IF NOT EXISTS paper_top_picks(namespace TEXT NOT NULL,bar_date TEXT NOT NULL,strategy INTEGER NOT NULL,rank INTEGER NOT NULL,state TEXT NOT NULL CHECK(state IN('PROVISIONAL','FINAL')),label TEXT NOT NULL CHECK(label IN('TOP_PICK','BACKUP','NO_SIGNAL')),symbol TEXT,signal_id TEXT,score REAL,unopposed INTEGER NOT NULL DEFAULT 0,components_json TEXT NOT NULL,candidates_n INTEGER NOT NULL,signals_n INTEGER NOT NULL,missing_n INTEGER NOT NULL DEFAULT 0,excluded_json TEXT NOT NULL DEFAULT '[]',ref_close REAL,shares_at_limit INTEGER,not_affordable INTEGER,limit_inr_used REAL,ranking_version TEXT NOT NULL,created_at TEXT NOT NULL,finalized_at TEXT,PRIMARY KEY(namespace,bar_date,strategy,rank))"""
INDEX_SQL = """CREATE INDEX IF NOT EXISTS paper_top_picks_ns_bar_idx ON paper_top_picks(namespace,bar_date)"""


def ensure(db):
    """Create the picks table (and its index) once per database (per
    process). Memoised on the db object: the table is database-wide,
    not per-namespace. Mirrors sector_cap.ensure."""
    if getattr(db, '_top_picks_table_ensured', False):
        return
    db.batch([(SCHEMA, ()), (INDEX_SQL, ())])
    try:
        db._top_picks_table_ensured = True
    except Exception:
        pass


def _is_finite_number(v):
    try:
        return math.isfinite(float(v))
    except (TypeError, ValueError):
        return False


def _as_float(v):
    if not _is_finite_number(v):
        return None
    return float(v)


def load_policy(path=None):
    """Read and validate top_pick_policy.json.

    The real-money limit may be overridden by the environment variable
    TOP_PICK_REAL_MONEY_LIMIT_INR (positive number only; an invalid
    value is ignored with a warning, never a crash).
    """
    p = Path(path) if path is not None else (
        Path(__file__).resolve().parent / POLICY_FILENAME)
    data = json.loads(p.read_text())
    if not isinstance(data, dict):
        raise ValueError('top pick policy is not an object')
    weights = data.get('weights')
    if not isinstance(weights, dict):
        raise ValueError('top pick policy weights missing')
    for key in ('strength', 'relative63', 'volume'):
        w = weights.get(key)
        if not _is_finite_number(w) or float(w) < 0:
            raise ValueError('top pick policy weight invalid: ' + key)
    if abs(sum(float(weights[k]) for k in
               ('strength', 'relative63', 'volume')) - 100.0) > 1e-9:
        raise ValueError('top pick policy weights must sum to 100')
    limit = _as_float(data.get('real_money_limit_inr'))
    if limit is None or limit <= 0:
        raise ValueError('top pick policy real_money_limit_inr invalid')
    data['real_money_limit_inr'] = limit
    kept = data.get('candidates_kept')
    if not isinstance(kept, int) or isinstance(kept, bool) or kept < 1:
        raise ValueError('top pick policy candidates_kept invalid')
    stamp = str(data.get('final_stamp_time_ist') or '')
    try:
        hh, mm = stamp.split(':')
        if not (0 <= int(hh) < 24 and 0 <= int(mm) < 60 and len(hh) == 2
                and len(mm) == 2):
            raise ValueError
    except (ValueError, AttributeError):
        raise ValueError('top pick policy final_stamp_time_ist invalid')
    override = os.environ.get(ENV_LIMIT)
    if override is not None:
        value = _as_float(override)
        if value is not None and value > 0:
            data['real_money_limit_inr'] = value
        else:
            LOG.warning('TOP_PICK_REAL_MONEY_LIMIT_INR invalid; using file value')
    return data


def atr_wilder(high, low, close, period=14):
    """ATR with Wilder smoothing.

    Same recursion as adaptive_candidates._atr_wilder: the seed is the
    mean of TR[1:period+1], thereafter ATR[i] = ((period-1)*ATR[i-1]
    + TR[i]) / period. The first `period` entries are NaN.
    """
    h, l, c = (np.asarray(high, dtype=float), np.asarray(low, dtype=float),
               np.asarray(close, dtype=float))
    n = len(c)
    prev_c = np.r_[np.nan, c[:-1]]
    tr = np.maximum(h - l, np.maximum(np.abs(h - prev_c), np.abs(l - prev_c)))
    if n > 0:
        tr[0] = h[0] - l[0]
    atr = np.full(n, np.nan)
    if n > period:
        atr[period] = tr[1:period + 1].mean()
        for i in range(period + 1, n):
            atr[i] = ((period - 1) * atr[i - 1] + tr[i]) / period
    return pd.Series(atr, index=close.index)


def _atr14(frame):
    try:
        value = atr_wilder(frame['high'], frame['low'], frame['close'],
                           period=14).iloc[-1]
    except (KeyError, IndexError, TypeError, ValueError):
        return None
    return _as_float(value)


def _cell(frame, column):
    try:
        return _as_float(frame[column].iloc[-1])
    except (KeyError, IndexError, TypeError, ValueError):
        return None


def strength_measure(strategy, frame):
    """(measure_name, value) for one strategy on a frame already sliced
    to rows up to and including the bar date. None when the value
    cannot be computed (missing column, too little history, zero
    divisor, non-finite input)."""
    strategy = int(strategy)
    name = MEASURE_NAMES.get(strategy, 'unknown')
    try:
        close = _cell(frame, 'close')
        if strategy == 1:
            prior_high = _as_float(
                frame['high'].shift().rolling(20).max().iloc[-1])
            atr = _atr14(frame)
            if close is None or prior_high is None or atr is None or atr == 0:
                return name, None
            return name, (close - prior_high) / atr
        if strategy == 2:
            if len(frame) < 2:
                return name, None
            upper = _as_float(frame['final_upper'].iloc[-2])
            atr10 = _cell(frame, 'atr10')
            if close is None or upper is None or atr10 is None or atr10 == 0:
                return name, None
            return name, (close - upper) / atr10
        if strategy == 3:
            rsi = _cell(frame, 'rsi14')
            return name, None if rsi is None else 40.0 - rsi
        if strategy == 4:
            ema20 = _cell(frame, 'ema20')
            ema50 = _cell(frame, 'ema50')
            atr = _atr14(frame)
            if ema20 is None or ema50 is None or atr is None or atr == 0:
                return name, None
            return name, (ema20 - ema50) / atr
        if strategy == 5:
            lower = _cell(frame, 'bb_lower')
            std = _cell(frame, 'std20')
            if close is None or lower is None or std is None or std == 0:
                return name, None
            return name, (lower - close) / std
        if strategy == 6:
            hist = _cell(frame, 'histogram')
            atr = _atr14(frame)
            if hist is None or atr is None or atr == 0:
                return name, None
            return name, hist / atr
        if strategy == 7:
            dist = _cell(frame, 'distance_below_high_pct')
            return name, None if dist is None else -dist
    except (KeyError, IndexError, TypeError, ValueError):
        return name, None
    return name, None


def signal_day_volume_ratio(frame):
    """Volume at the bar date divided by the mean volume of the 20
    sessions before it. None when the history is too short or the
    mean is not positive. (Not the prefilter's volume_ratio, which is
    a 20-day-vs-previous-20-day trend.)"""
    try:
        vol = frame['volume'].to_numpy(float)
    except (KeyError, TypeError, ValueError):
        return None
    if len(vol) < 21:
        return None
    today = vol[-1]
    mean = float(np.mean(vol[-21:-1]))
    if not _is_finite_number(today) or not _is_finite_number(mean) or mean <= 0:
        return None
    return float(today / mean)


def adv_check(frame, floor_inr, lookback=20, excluded_sessions=frozenset()):
    """Median traded value (close x volume) of the last `lookback`
    sessions up to and including the bar date, skipping the excluded
    sessions. Returns {'ok', 'reason', 'median_inr', 'sessions'}.
    Mirrors the fill step's laggedAdv median rule (see the module
    docstring for the two documented approximations)."""
    try:
        dates = frame['trade_date'].astype(str)
        usable = frame[~dates.isin(set(excluded_sessions or ()))]
    except (KeyError, TypeError, ValueError):
        usable = frame
    window = usable.tail(lookback)
    values = []
    try:
        closes = window['close'].to_numpy(float)
        volumes = window['volume'].to_numpy(float)
    except (KeyError, TypeError, ValueError):
        return {'ok': False, 'reason': 'adv_history_short',
                'median_inr': None, 'sessions': 0}
    for c, v in zip(closes, volumes):
        if _is_finite_number(c) and _is_finite_number(v) and c > 0 and v > 0:
            values.append(float(c) * float(v))
    sessions = len(values)
    if sessions < lookback:
        return {'ok': False, 'reason': 'adv_history_short',
                'median_inr': None, 'sessions': sessions}
    median = float(statistics.median(values))
    if median < float(floor_inr):
        return {'ok': False, 'reason': 'adv_below_floor',
                'median_inr': median, 'sessions': sessions}
    return {'ok': True, 'reason': None, 'median_inr': median,
            'sessions': sessions}


def compute_inputs(strategy, frame, gate, bar_date):
    """Candidate inputs for one (strategy, symbol) at one bar date.

    The frame is sliced to rows with trade_date <= bar_date, so later
    bars cannot change the result. Returns a dict with strength,
    relative63, signal-day volume_ratio, the prefilter volume_ratio
    (display only), ref_close, missing_inputs and excluded_reason
    ('strength_unavailable' when the strength cannot be computed).
    """
    bar_date = str(bar_date)
    out = {'strategy': int(strategy), 'bar_date': bar_date, 'strength': None,
           'strength_name': MEASURE_NAMES.get(int(strategy), 'unknown'),
           'relative63': None, 'volume_ratio': None,
           'prefilter_volume_ratio': None, 'ref_close': None,
           'sma50': None, 'prior10_low': None,
           'missing_inputs': [], 'excluded_reason': None}
    try:
        if 'trade_date' in frame.columns:
            f = frame[frame['trade_date'].astype(str) <= bar_date]
        else:
            f = frame
    except (KeyError, TypeError, ValueError):
        f = frame
    if len(f) == 0:
        out['missing_inputs'] = ['bar_date']
        out['excluded_reason'] = 'strength_unavailable'
        return out
    if 'trade_date' in f.columns and str(f['trade_date'].iloc[-1]) != bar_date:
        out['missing_inputs'] = ['bar_date']
        out['excluded_reason'] = 'strength_unavailable'
        return out
    name, value = strength_measure(int(strategy), f)
    out['strength_name'] = name
    if value is None:
        out['missing_inputs'].append('strength')
        out['excluded_reason'] = 'strength_unavailable'
    else:
        out['strength'] = float(value)
    gate = gate or {}
    rel = _as_float(gate.get('relative63'))
    if rel is None:
        out['missing_inputs'].append('relative63')
    else:
        out['relative63'] = rel
    vol = signal_day_volume_ratio(f)
    if vol is None:
        out['missing_inputs'].append('volume_ratio')
    else:
        out['volume_ratio'] = vol
    out['prefilter_volume_ratio'] = _as_float(gate.get('volume_ratio'))
    out['sma50'] = _cell(f, 'sma50')
    try:
        out['prior10_low'] = _as_float(
            f['low'].shift().rolling(10).min().iloc[-1])
    except (KeyError, IndexError, TypeError, ValueError):
        out['prior10_low'] = None
    close = _cell(f, 'close')
    if close is None:
        out['missing_inputs'].append('close')
        if out['excluded_reason'] is None:
            out['excluded_reason'] = 'strength_unavailable'
    else:
        out['ref_close'] = close
    return out


def apply_filters(inputs, frame, adv_floor_inr, target_notional_inr,
                  lookback=20, excluded_sessions=frozenset()):
    """Exclusion reasons for a candidate, in order: an already-set
    excluded_reason, the ADV floor, then zero paper shares. None means
    the candidate stays in the ranking population."""
    if inputs.get('excluded_reason'):
        return inputs['excluded_reason']
    bar_date = str(inputs.get('bar_date'))
    try:
        if 'trade_date' in frame.columns:
            f = frame[frame['trade_date'].astype(str) <= bar_date]
        else:
            f = frame
    except (KeyError, TypeError, ValueError):
        f = frame
    adv = adv_check(f, adv_floor_inr, lookback=lookback,
                    excluded_sessions=excluded_sessions)
    if not adv['ok']:
        return adv['reason']
    try:
        shares = cap.integer_shares(inputs.get('ref_close'),
                                    target_notional_inr)
    except (ValueError, TypeError):
        return 'zero_paper_shares'
    if shares < 1:
        return 'zero_paper_shares'
    return None


def percentile_ranks(values):
    """Percentile rank 0-100 for each value, ties getting the average
    rank. A single present value gives 100. Missing (None/NaN) values
    get 0 and do not join the ranking population."""
    clean = [float(v) for v in values if _is_finite_number(v)]
    n = len(clean)
    out = []
    for v in values:
        if not _is_finite_number(v):
            out.append(0.0)
            continue
        if n <= 1:
            out.append(100.0)
            continue
        fv = float(v)
        less = sum(1 for x in clean if x < fv)
        equal = sum(1 for x in clean if x == fv)
        avg_rank = less + (equal + 1) / 2.0
        out.append((avg_rank - 1.0) / (n - 1.0) * 100.0)
    return out


def _normalised_weights(weights):
    total = sum(float(weights[k]) for k in
                ('strength', 'relative63', 'volume'))
    if abs(total - 100.0) > 1e-9:
        raise ValueError('top pick weights must sum to 100')
    return {k: float(weights[k]) / 100.0 for k in
            ('strength', 'relative63', 'volume')}


def rank_candidates(candidates, weights):
    """Rank one strategy's candidates for one bar date.

    Each candidate needs strength, relative63, volume_ratio (each may
    be None: that component gets percentile 0 and is recorded in
    missing_inputs). Returns the candidates sorted by the tie-break
    chain (score, strength percentile, raw signal-day volume ratio,
    symbol) with pct_strength, pct_relative63, pct_volume, score and
    the merged missing_inputs added."""
    w = _normalised_weights(weights)
    pcts = [percentile_ranks([c.get(k) for c in candidates])
            for k in ('strength', 'relative63', 'volume_ratio')]
    ranked = []
    for i, c in enumerate(candidates):
        missing = set(c.get('missing_inputs') or [])
        for key in ('strength', 'relative63', 'volume_ratio'):
            if not _is_finite_number(c.get(key)):
                missing.add(key)
        row = dict(c)
        row['pct_strength'] = pcts[0][i]
        row['pct_relative63'] = pcts[1][i]
        row['pct_volume'] = pcts[2][i]
        row['score'] = float(w['strength'] * pcts[0][i]
                             + w['relative63'] * pcts[1][i]
                             + w['volume'] * pcts[2][i])
        row['missing_inputs'] = sorted(missing)
        ranked.append(row)

    def sort_key(r):
        vol = r.get('volume_ratio')
        vol = float(vol) if _is_finite_number(vol) else float('-inf')
        return (-r['score'], -r['pct_strength'], -vol,
                str(r.get('symbol') or ''))

    ranked.sort(key=sort_key)
    return ranked


def merge_provisional(existing, new_candidates, weights):
    """Merge earlier PROVISIONAL candidates (parsed from stored
    components_json) with this run's new candidates, keyed by
    signal_id, and re-rank the merged set deterministically."""
    by_id = {}
    for row in existing or []:
        by_id[row.get('signal_id')] = row
    for row in new_candidates or []:
        by_id[row.get('signal_id')] = row
    return rank_candidates(list(by_id.values()), weights)


def _raw_candidate_inputs(r):
    """Raw ranking inputs of one ranked candidate, without the
    recomputed percentiles/score. Stored on the rank-1 row so a later
    provisional scan re-ranks the full group, not only the stored top
    3 rank rows (M1)."""
    return {'symbol': r.get('symbol'), 'signal_id': r.get('signal_id'),
            'strength': r.get('strength'),
            'relative63': r.get('relative63'),
            'volume_ratio': r.get('volume_ratio'),
            'prefilter_volume_ratio': r.get('prefilter_volume_ratio'),
            'ref_close': r.get('ref_close'),
            'sma50': r.get('sma50'), 'prior10_low': r.get('prior10_low'),
            'manual_buy_block': r.get('manual_buy_block'),
            'missing_inputs': list(r.get('missing_inputs') or []),
            'strength_name': r.get('strength_name')}


def stored_full_candidates(components):
    """Full candidate raw inputs stored on a rank-1 row (M1), or [].

    Validates shape defensively: entries without a usable
    signal_id/symbol are skipped; a missing or malformed list yields
    [], and the caller falls back to the stored rank rows. Percentiles
    are never stored; rank_candidates recomputes them."""
    raw = (components or {}).get('candidates') \
        if isinstance(components, dict) else None
    if not isinstance(raw, list):
        return []
    out = []
    for c in raw:
        if not isinstance(c, dict):
            continue
        sid = c.get('signal_id')
        sym = c.get('symbol')
        if not isinstance(sid, str) or not sid:
            continue
        if not isinstance(sym, str) or not sym:
            continue
        missing = c.get('missing_inputs')
        out.append({'symbol': sym, 'signal_id': sid,
                    'strength': _as_float(c.get('strength')),
                    'relative63': _as_float(c.get('relative63')),
                    'volume_ratio': _as_float(c.get('volume_ratio')),
                    'prefilter_volume_ratio':
                        _as_float(c.get('prefilter_volume_ratio')),
                    'ref_close': _as_float(c.get('ref_close')),
                    'sma50': _as_float(c.get('sma50')),
                    'prior10_low': _as_float(c.get('prior10_low')),
                    'manual_buy_block': c.get('manual_buy_block')
                    if isinstance(c.get('manual_buy_block'), str) else None,
                    'missing_inputs': list(missing)
                    if isinstance(missing, list) else [],
                    'strength_name': c.get('strength_name')})
    return out


def display_values(ref_close, limit_inr):
    """(shares_at_limit, not_affordable) for one stored row. Since
    D4 the limit also demotes a too-costly candidate from rank 1
    (see order_for_manual_buy); ranking scores are unchanged.
    (None, None) when the close is missing."""
    if not _is_finite_number(ref_close) or float(ref_close) <= 0:
        return (None, None)
    if not _is_finite_number(limit_inr) or float(limit_inr) <= 0:
        return (None, None)
    close = float(ref_close)
    limit = float(limit_inr)
    not_affordable = 1 if close > limit else 0
    return (int(math.floor(limit / close)), int(not_affordable))


# Manual-buy block reasons (D4, WP-4). The engine write path sets
# `manual_buy_block` on each candidate from the paper book, read-only
# (sleeve full, ISIN cap, sector blocked, paused); price above the
# real-money limit is derived here from ref_close. Rank 1 shown to
# VVS must be fillable:
# blocked candidates are demoted to backups, never deleted, and if
# none is fillable the strategy shows NO_SIGNAL with the reasons.
MANUAL_BUY_BLOCKS = {
    'sleeve_full': "paper book won't take this (sleeve full)",
    'isin_cap': 'ISIN cap reached',
    'sector_blocked': 'sector cap blocked',
    'paused': 'entries paused',
    'too_costly': "too costly, don't buy (one share above the limit)",
}


def manual_buy_block_reason(candidate, limit_inr):
    """Block reason key for the manual-buy pick, or None if fillable."""
    flag = (candidate or {}).get('manual_buy_block')
    if isinstance(flag, str) and flag in MANUAL_BUY_BLOCKS:
        return flag
    shares, not_aff = display_values((candidate or {}).get('ref_close'),
                                     limit_inr)
    if not_aff == 1 or shares == 0:
        return 'too_costly'
    return None


def order_for_manual_buy(ranked, limit_inr):
    """(ordered, skipped): fillable candidates first in ranked order,
    then blocked ones in ranked order. skipped = [{symbol, reason}]
    for every blocked candidate, in ranked order."""
    fillable, blocked, skipped = [], [], []
    for r in ranked or []:
        reason = manual_buy_block_reason(r, limit_inr)
        if reason is None:
            fillable.append(r)
        else:
            blocked.append(r)
            skipped.append({'symbol': r.get('symbol'), 'reason': reason,
                            'flag': MANUAL_BUY_BLOCKS[reason]})
    return fillable + blocked, skipped


def indicative_stop(strategy, ref_close, sma50=None, prior10_low=None):
    """Read-only indicative stop from the frozen exit rule. S7: 10%
    below the entry reference (high-water trail starts at entry), or
    a close below SMA50. S1: close below the prior 10-day low.
    Other strategies have indicator exits with no single price
    level: level None, basis names the exit. Never a strategy change."""
    strategy = int(strategy)
    close = _as_float(ref_close)
    if strategy == 7 and close is not None and close > 0:
        basis = '10% below entry reference'
        sma = _as_float(sma50)
        if sma is not None:
            basis += f', or close below 50-day average ({sma:.2f})'
        return {'level': round(0.9 * close, 2), 'basis': basis}
    if strategy == 1:
        low = _as_float(prior10_low)
        return {'level': low,
                'basis': 'close below prior 10-day low'}
    return {'level': None, 'basis': 'indicator exit, no fixed stop level'}


def rows_for_strategy(strategy, bar_date, ranked, *, signals_n, missing_n,
                      excluded, limit_inr, ranking_version, state,
                      created_at, finalized_at=None, candidates_kept=3):
    """DB row dicts for one strategy and bar date (namespace, created
    timestamps and the writer's columns are added by the caller).

    Empty ranking, or no candidate VVS can buy by hand (D4), -> one
    NO_SIGNAL row (rank 1, no symbol) with the skip reasons in
    components_json. Otherwise fillable candidates first: rank 1
    TOP_PICK is the next fillable candidate, blocked ones follow as
    BACKUP rows carrying their block flag. The excluded list rides
    on the rank-1 row only.
    """
    bar_date = str(bar_date)
    base = {'strategy': int(strategy), 'bar_date': bar_date,
            'signals_n': int(signals_n), 'missing_n': int(missing_n),
            'ranking_version': ranking_version, 'state': state,
            'created_at': created_at, 'finalized_at': finalized_at}
    ordered, skipped = order_for_manual_buy(ranked, limit_inr)
    if not ranked or len(skipped) == len(ranked):
        row = dict(base)
        reason = ('no_signal' if not ranked else
                  'no_fillable_candidate')
        row.update({'rank': 1, 'label': 'NO_SIGNAL', 'symbol': None,
                    'signal_id': None, 'score': None, 'unopposed': 0,
                    'components_json': json.dumps(
                        {'no_signal_reason': reason,
                         'skipped_manual_buy': skipped}),
                    'candidates_n': len(ranked or []),
                    'excluded_json': json.dumps(list(excluded or [])),
                    'ref_close': None, 'shares_at_limit': None,
                    'not_affordable': None,
                    'limit_inr_used': float(limit_inr)})
        return [row]
    rows = []
    kept = list(ordered)[:int(candidates_kept)]
    for i, r in enumerate(kept):
        rank = i + 1
        shares, not_aff = display_values(r.get('ref_close'), limit_inr)
        components = {'strength': r.get('strength'),
                      'relative63': r.get('relative63'),
                      'volume_ratio': r.get('volume_ratio'),
                      'prefilter_volume_ratio': r.get('prefilter_volume_ratio'),
                      'pct_strength': r.get('pct_strength'),
                      'pct_relative63': r.get('pct_relative63'),
                      'pct_volume': r.get('pct_volume'),
                      'measure_name': r.get('strength_name'),
                      'sma50': r.get('sma50'),
                      'prior10_low': r.get('prior10_low'),
                      'indicative_stop': indicative_stop(
                          strategy, r.get('ref_close'),
                          sma50=r.get('sma50'),
                          prior10_low=r.get('prior10_low')),
                      'manual_buy': {
                          'fillable': manual_buy_block_reason(
                              r, limit_inr) is None,
                          'block_reason': manual_buy_block_reason(
                              r, limit_inr),
                          'flag': MANUAL_BUY_BLOCKS.get(
                              manual_buy_block_reason(r, limit_inr))},
                      'missing_inputs': list(r.get('missing_inputs') or [])}
        if rank == 1:
            # M1: keep every candidate's raw inputs on the rank-1 row,
            # not only the top `candidates_kept` rank rows, so a later
            # provisional scan re-ranks the full group.
            components['candidates'] = [_raw_candidate_inputs(x)
                                        for x in ranked]
            components['skipped_manual_buy'] = skipped
        row = dict(base)
        row.update({'rank': rank,
                    'label': 'TOP_PICK' if rank == 1 else 'BACKUP',
                    'symbol': r.get('symbol'), 'signal_id': r.get('signal_id'),
                    'score': float(r['score']),
                    'unopposed': 1 if len(ranked) == 1 and rank == 1 else 0,
                    'components_json': json.dumps(components, default=str),
                    'candidates_n': len(ranked),
                    'excluded_json': (json.dumps(list(excluded or []))
                                     if rank == 1 else '[]'),
                    'ref_close': r.get('ref_close'),
                    'shares_at_limit': shares, 'not_affordable': not_aff,
                    'limit_inr_used': float(limit_inr)})
        rows.append(row)
    return rows
