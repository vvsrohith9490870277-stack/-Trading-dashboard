"""WP-52.6a evening regime CLI (contract C1/C2) + SM-2 Gate-G1 publish.

The CLI itself stays local-SQLite only: adaptive_runner runs it in a
scrubbed env (no gate flag, no credentials), then -- only when
ADAPTIVE_GATE_G1_LIVE is exactly "1" in the runner process -- publishes
the computed row to Turso via publish_regime() below, mirroring the
top-picks/summary Gate-G1 publishers.

  python live/regime_daily.py --market-sqlite <path> --date YYYY-MM-DD [--dry-run]

Prints exactly one JSON line:
  {"status": "ok"|"failed"|"skipped", "trade_date": ..., "regime_raw": ...,
   "regime": ..., "inputs": {...}, "policy_version": ...}

Reads index_ohlcv (NIFTY50-INDEX) and daily_ohlcv breadth from the local
market SQLite, using only bars on or before --date (no future bars).
Without --dry-run it writes one row to market_regime_daily in that same
local SQLite file (guarded CREATE TABLE IF NOT EXISTS, contract C2).
The CLI never touches Turso or any network. Thresholds are provisional
until VVS approves Gate G1 (relayed claim; code stays env-gated off by
default either way).
"""
import argparse
import json
import math
import os
import sqlite3
import statistics
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))

import market_regime as mr  # noqa: E402

POLICY_PATH = HERE.parent / 'automation' / 'paper-trading' / 'regime_policy.json'

MARKET_REGIME_DDL = (
    'CREATE TABLE IF NOT EXISTS market_regime_daily('
    'trade_date TEXT PRIMARY KEY, regime_raw TEXT, regime TEXT, '
    'inputs_json TEXT, policy_version TEXT, computed_at TEXT)')


# Column contract with server/regime-read.mjs REGIME_SQL (view=regime):
# exactly these columns, in this order, no namespace column.
REGIME_COLUMNS = ('trade_date', 'regime_raw', 'regime', 'inputs_json',
                  'policy_version', 'computed_at')
REGIME_UPSERT_SQL = (
    'INSERT INTO market_regime_daily'
    '(trade_date, regime_raw, regime, inputs_json, policy_version,'
    ' computed_at) VALUES(?,?,?,?,?,?)'
    ' ON CONFLICT(trade_date) DO UPDATE SET'
    ' regime_raw=excluded.regime_raw, regime=excluded.regime,'
    ' inputs_json=excluded.inputs_json,'
    ' policy_version=excluded.policy_version,'
    ' computed_at=excluded.computed_at')


def gate_g1_open(env=None):
    """Gate G1: open only when ADAPTIVE_GATE_G1_LIVE is exactly "1"
    (no trimming, no truthy aliases -- same check as adaptive_runner)."""
    src = os.environ if env is None else env
    return src.get('ADAPTIVE_GATE_G1_LIVE') == '1'


def _regime_values(row, computed_at=None):
    """Validated REGIME_COLUMNS tuple for one computed row dict.

    Accepts inputs as a dict (CLI summary) or a pre-encoded inputs_json
    string. Raises ValueError on anything the reader would have to
    guess at (bad date, unknown regime label, non-dict inputs)."""
    if not isinstance(row, dict):
        raise ValueError('regime_row_not_dict')
    trade_date = row.get('trade_date')
    datetime.strptime(str(trade_date), '%Y-%m-%d')  # raises if malformed
    for key in ('regime_raw', 'regime'):
        if row.get(key) not in mr.REGIMES:
            raise ValueError(f'bad_{key}:{row.get(key)!r}')
    if isinstance(row.get('inputs'), dict):
        inputs_json = json.dumps(row['inputs'], sort_keys=True)
    elif isinstance(row.get('inputs_json'), str):
        json.loads(row['inputs_json'])  # must be readable JSON
        inputs_json = row['inputs_json']
    else:
        raise ValueError('regime_inputs_missing')
    policy_version = row.get('policy_version')
    if policy_version is not None and not isinstance(policy_version, str):
        raise ValueError('bad_policy_version')
    stamp = computed_at or row.get('computed_at') or \
        datetime.now(timezone.utc).isoformat()
    return (str(trade_date), row['regime_raw'], row['regime'],
            inputs_json, policy_version, str(stamp))


def regime_statements(row, computed_at=None):
    """Guarded DDL + one idempotent upsert (one row per trade_date)."""
    return [(MARKET_REGIME_DDL, ()),
            (REGIME_UPSERT_SQL, _regime_values(row, computed_at))]


def publish_regime(db, row, computed_at=None):
    """SM-2 Gate-G1 Turso write: create market_regime_daily if absent
    and upsert the computed row, matching every column
    server/regime-read.mjs selects. db needs batch(statements) (the
    live/turso_write.py interface, or a local SQLite fake in tests).
    Callers own the gate check and fail-soft handling; this raises on
    a store error so the caller can record it. Never writes any
    other table."""
    db.batch(regime_statements(row, computed_at))
    return {'status': 'ok', 'table': 'market_regime_daily',
            'trade_date': str(row['trade_date']), 'written': 1}


def write_regime_row(conn, row, computed_at=None):
    """C2 write against an already-open local SQLite connection only.
    Returns the computed_at stamp used, so the Gate-G1 Turso row can
    carry the identical stamp."""
    values = _regime_values(row, computed_at)
    conn.execute(MARKET_REGIME_DDL)
    conn.execute(REGIME_UPSERT_SQL, values)
    conn.commit()
    return values[-1]


def _sma(values, n):
    return sum(values[-n:]) / n if len(values) >= n else None


def _vol_20(closes):
    """Annualised stdev of the last 20 daily log returns."""
    if len(closes) < 21:
        return None
    rets = [math.log(closes[i] / closes[i - 1])
            for i in range(len(closes) - 20, len(closes))]
    return statistics.pstdev(rets) * math.sqrt(252)


def _inputs_for(idx_closes, universe, day):
    """Inputs for one session, or None if history is insufficient.

    idx_closes: index closes up to and including `day` (oldest first).
    universe: {symbol: (dates, closes)} with bars up to `day`.
    Needs 220 index bars (SMA200 + 20-session slope) and a 1-year vol
    median (252 sessions of 20-session vol, so 272 index bars).
    """
    if len(idx_closes) < 272:
        return None
    sma50, sma200 = _sma(idx_closes, 50), _sma(idx_closes, 200)
    sma200_20ago = _sma(idx_closes[:-20], 200)
    vols = [v for v in (_vol_20(idx_closes[:i + 1])
                        for i in range(len(idx_closes) - 252,
                                       len(idx_closes))) if v is not None]
    if not vols or sma200_20ago in (None, 0):
        return None
    above50 = total50 = above200 = total200 = 0
    for dates, closes in universe.values():
        if not dates or dates[-1] != day:
            continue  # only symbols that actually traded on `day`
        if len(closes) >= 50:
            total50 += 1
            above50 += closes[-1] > _sma(closes, 50)
        if len(closes) >= 200:
            total200 += 1
            above200 += closes[-1] > _sma(closes, 200)
    if not total50 or not total200:
        return None
    return {
        'index_close': idx_closes[-1], 'sma50': sma50, 'sma200': sma200,
        'sma200_slope_20': sma200 / sma200_20ago - 1.0,
        'breadth_above_sma50': above50 / total50,
        'breadth_above_sma200': above200 / total200,
        'breadth_symbols_sma50': total50,
        'breadth_symbols_sma200': total200,
        'vol_20_ann': _vol_20(idx_closes),
        'vol_1y_median_ann': statistics.median(vols),
    }


def compute(conn, trade_date, policy):
    """(status, regime_raw, regime, inputs) from a local SQLite connection."""
    idx = conn.execute(
        'SELECT trade_date, close FROM index_ohlcv WHERE symbol=?'
        ' AND trade_date<=? AND close>0 ORDER BY trade_date',
        (policy.get('index_symbol', 'NIFTY50-INDEX'), trade_date)).fetchall()
    if not idx or idx[-1][0] != trade_date:
        return 'skipped', 'unclassified', 'unclassified', {
            'reason': 'no_index_bar_on_trade_date',
            'index_bars_available': len(idx)}
    rows = conn.execute(
        'SELECT symbol, trade_date, close FROM daily_ohlcv'
        ' WHERE trade_date<=? AND close>0 ORDER BY symbol, trade_date',
        (trade_date,)).fetchall()
    universe = {}
    for symbol, day, close in rows:
        dates, closes = universe.setdefault(symbol, ([], []))
        dates.append(day)
        closes.append(float(close))
    # Raw regime for each of the last hysteresis-window sessions, then
    # smooth; every session uses only bars up to that session.
    window = int(policy.get('hysteresis_window_sessions', 10))
    raw_states, last_inputs = [], None
    for end in range(max(0, len(idx) - window), len(idx)):
        day = idx[end][0]
        sub_universe = {}
        for symbol, (dates, closes) in universe.items():
            cut = 0
            for i, d in enumerate(dates):
                if d <= day:
                    cut = i + 1
                else:
                    break
            sub_universe[symbol] = (dates[:cut], closes[:cut])
        inputs = _inputs_for([float(c) for _, c in idx[:end + 1]],
                             sub_universe, day)
        if inputs is None:
            if day == trade_date:
                return 'skipped', 'unclassified', 'unclassified', {
                    'reason': 'insufficient_history',
                    'index_bars_available': len(idx)}
            continue
        raw_states.append(mr.classify_day(inputs, policy))
        last_inputs = inputs
    smoothed = mr.apply_hysteresis(
        raw_states, days=int(policy.get('hysteresis_days', 2)))
    return 'ok', raw_states[-1], smoothed[-1], last_inputs


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-sqlite', required=True)
    parser.add_argument('--date', required=True)
    parser.add_argument('--dry-run', action='store_true')
    args = parser.parse_args(argv)
    policy = json.loads(POLICY_PATH.read_text(encoding='utf8'))
    row = {'status': 'failed', 'trade_date': args.date,
           'regime_raw': 'unclassified', 'regime': 'unclassified',
           'inputs': {}, 'policy_version': policy.get('policy_version')}
    try:
        datetime.strptime(args.date, '%Y-%m-%d')
        if not Path(args.market_sqlite).exists():
            raise FileNotFoundError('market_sqlite_not_found')
        conn = sqlite3.connect(args.market_sqlite)
        try:
            status, raw, regime, inputs = compute(conn, args.date, policy)
            row.update(status=status, regime_raw=raw, regime=regime,
                       inputs=inputs)
            if status == 'ok' and not args.dry_run:
                row['computed_at'] = write_regime_row(conn, row)
        finally:
            conn.close()
    except Exception as exc:  # one JSON line even on failure
        row['inputs'] = {'error': type(exc).__name__}
    print(json.dumps(row, sort_keys=True))
    return 0 if row['status'] in ('ok', 'skipped') else 1


if __name__ == '__main__':
    raise SystemExit(main())
