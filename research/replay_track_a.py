"""WP-52.2 Track A replay harness (research only, local archive only).

Replays the frozen Track A scan over a local SQLite market archive
(daily_ohlcv + index_ohlcv) and answers, per strategy: what would the
rank-1 top pick have done, at the paper Rs50,000 notional (parity) and
re-costed at the Rs15,000 manual limit, net of charges?

Rules (all provisional until VVS approves Gate G1; see
research/survival_rules.json):
  * Signal generation for session D uses bars on/before D only. The
    live prefilter, indicator, ranking and charge code is IMPORTED
    (prefilter.evaluate, engine.indicator, top_picks.*, capital.*,
    adaptive_engine.fill_charges_paise, protective_stops.*,
    market_regime.*) -- never copied or edited here.
  * Rank 1 per strategy per session after the Rs15,000 demotion of
    unfillable candidates (top_picks.order_for_manual_buy), skipping
    symbols already held by that strategy and the 9-position sleeve.
  * Entry at the D+1 session open. No bar on D+1 -> no trade (the live
    signal expires); never a fabricated price.
  * Primary exit is the live indicator exit (close signal, next
    session open), the S7 10% close high-water trail, or the live
    252-session stale-held exit, whichever signals first.
  * The S1-S6 protective stop (strategy_rules_stops_v1.json) is
    EVIDENCE ONLY: recorded per trade with its counterfactual delta,
    it never exits the primary trade. Track A has no fixed target;
    if one is ever configured, a bar touching both stop and target
    exits at the stop (stop_before_target).
  * Windows: whole, thirds of the signal sessions, last 3 months vs
    prior 6 months (by signal date). Regime split uses the J1
    market_regime classifier + hysteresis.
  * Survival verdicts are propose-only. Nothing here promotes,
    demotes, pauses, orders or writes to any database.

Safety: the archive is opened read-only (SQLite mode=ro). Live modules
are imported lazily in _load_live(); importing engine pulls in the DB
helper module but no connection is opened and only the pure functions
listed above are called. Tests patch engine.DB.call, the DB helper
and socket.create_connection to raise and assert zero calls. Never
bulk-reads Turso, never calls Fyers.

CLI:
  python -m research.replay_track_a --market-sqlite <path>
      [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--warmup-sessions N]
      [--out-json path] [--out-md path]
Missing archive -> status archive_missing, full_run_pending, exit 2.
"""
import argparse
import hashlib
import json
import math
import sqlite3
import sys
from datetime import date
from pathlib import Path
from types import SimpleNamespace

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / 'automation' / 'paper-trading'
SURVIVAL_PATH = Path(__file__).resolve().parent / 'survival_rules.json'
STRATEGIES = tuple(range(1, 8))

GAPS = [
    'archive: full run pending a local market archive export; this '
    'harness is proven on a synthetic fixture only until then',
    'slippage: no ADV participation / tiered slippage model; entry and '
    'exit at the raw session open, charges only (fill_charges_paise)',
    'corporate actions: not applied (archive has no actions table); '
    'raw prices, so a split/bonus can cause a false indicator exit '
    'and the prefilter fails closed on >50% raw jumps',
    'circuit / surveillance / ASM-GSM / BE-BZ series / ISIN cap / '
    'sector cap / pauses: not modelled; every rank-1 pick is assumed '
    'fillable at the open if a bar exists',
    'S7 trail: daily-close high-water approximation; live exit is an '
    'intraday cross of the prior-close trail level',
    'session inputs: closed_dates are removed via '
    'session_inputs.filter_history, but the live unverified-session '
    'gate and Muhurat special-session handling are not replayed; '
    'archive index sessions define D and D+1',
    'universe: symbols present in the archive (point-in-time '
    'membership / survivorship of the archive itself is not checked)',
    'ranking population: live top picks rank only new BUY signals of '
    'symbols not already held; replay ranks all gate-PASS entry '
    'signals, then skips held symbols when choosing the pick',
    'capital: per-trade notionals only; no sleeve cash, overlap '
    'capital or compounding constraint beyond 9 open per strategy',
    'regime inputs mirror live/regime_daily.py formulas and are '
    'checked against it in tests; thresholds are J1 provisional',
]

_LIVE = None


def _load_live():
    """Import the live pure functions once (guarded, lazy).

    Only these are called: prefilter.evaluate, engine.indicator,
    top_picks.compute_inputs/apply_filters/rank_candidates/
    order_for_manual_buy/load_policy, capital.integer_shares/
    price_paise/assert_freeze/current_lock/POLICY,
    adaptive_engine.fill_charges_paise, protective_stops.*,
    market_regime.classify_day/apply_hysteresis,
    session_inputs.filter_history. No DB object is constructed and
    no network call is made; tests prove it with raising patches.
    """
    global _LIVE
    if _LIVE is not None:
        return _LIVE
    if str(PAPER) not in sys.path:
        sys.path.insert(0, str(PAPER))
    import adaptive_engine
    import capital
    import engine
    import market_regime
    import prefilter
    import protective_stops
    import session_inputs
    import top_picks
    capital.assert_freeze()
    _LIVE = SimpleNamespace(
        adaptive=adaptive_engine, capital=capital, engine=engine,
        regime=market_regime, prefilter=prefilter,
        stops=protective_stops, session_inputs=session_inputs,
        top_picks=top_picks)
    return _LIVE


def _clean(value):
    if isinstance(value, dict):
        return {k: _clean(v) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [_clean(v) for v in value]
    if isinstance(value, float):
        if not math.isfinite(value):
            return None
        return round(value, 6)
    if hasattr(value, 'item'):
        return _clean(value.item())
    return value


def canonical_json(result):
    """Deterministic JSON of a result (result_sha256 excluded)."""
    body = {k: v for k, v in result.items() if k != 'result_sha256'}
    if isinstance(body.get('archive'), dict):
        # The hash is over replay content, not the archive file name.
        body = {**body, 'archive': {k: v for k, v in body['archive'].items()
                                    if k != 'path_name'}}
    return json.dumps(_clean(body), sort_keys=True,
                      separators=(',', ':'), ensure_ascii=False)


def _sha256(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def cost_trade(entry_price, exit_price, notional_inr):
    """Net paise for one hand trade at a notional, charges included.

    qty = floor(notional / entry) via capital.integer_shares; buy and
    sell charges via adaptive_engine.fill_charges_paise (sell pays the
    overnight DP charge). Zero shares -> qty 0, net None.
    """
    live = _load_live()
    entry_paise = live.capital.price_paise(round(float(entry_price), 2))
    exit_paise = live.capital.price_paise(round(float(exit_price), 2))
    qty = live.capital.integer_shares(entry_paise / 100, int(notional_inr))
    if qty < 1:
        return {'notional_inr': int(notional_inr), 'qty': 0,
                'buy_charges_paise': None, 'sell_charges_paise': None,
                'net_paise': None, 'return_on_deployed': None,
                'reason': 'zero_shares'}
    buy = live.adaptive.fill_charges_paise(qty * entry_paise, 'BUY')['total']
    sell = live.adaptive.fill_charges_paise(
        qty * exit_paise, 'SELL', overnight_dp=True)['total']
    net = qty * (exit_paise - entry_paise) - buy - sell
    return {'notional_inr': int(notional_inr), 'qty': int(qty),
            'buy_charges_paise': int(buy), 'sell_charges_paise': int(sell),
            'net_paise': int(net),
            'return_on_deployed': net / (qty * entry_paise)}


def simulate_exit_levels(bars, stop_level, target_level):
    """Intraday stop/target level exit over daily bars (evidence rule).

    A bar touching both stop and target exits at the STOP
    (stop_before_target): with daily bars the order inside the bar is
    unknowable, so the conservative fill wins. A gap open beyond a
    level fills at the open. Returns None if neither level is touched.
    """
    for bar in bars:
        o, h, l = float(bar['open']), float(bar['high']), float(bar['low'])
        stop_hit = stop_level is not None and l <= float(stop_level)
        target_hit = target_level is not None and h >= float(target_level)
        if stop_hit and target_hit:
            price = o if o < float(stop_level) else float(stop_level)
            return {'exit_date': bar['trade_date'], 'exit_price': price,
                    'reason': 'stop_before_target'}
        if stop_hit:
            price = o if o < float(stop_level) else float(stop_level)
            return {'exit_date': bar['trade_date'], 'exit_price': price,
                    'reason': 'stop'}
        if target_hit:
            price = o if o > float(target_level) else float(target_level)
            return {'exit_date': bar['trade_date'], 'exit_price': price,
                    'reason': 'target'}
    return None


def pick_rank1(ranked, limit_inr):
    """(rank-1 fillable candidate or None, skipped) after the manual
    limit demotion, using the live top_picks ordering."""
    live = _load_live()
    ordered, skipped = live.top_picks.order_for_manual_buy(ranked, limit_inr)
    for candidate in ordered:
        if live.top_picks.manual_buy_block_reason(candidate, limit_inr) is None:
            return candidate, skipped
    return None, skipped


def _load_archive(path, end):
    """Read-only archive load. Returns (sessions, benchmark, frames,
    counts) with frames {symbol: DataFrame} of bars on/before end."""
    import pandas as pd
    if not Path(path).exists():
        raise FileNotFoundError('archive_missing')
    conn = sqlite3.connect(f'file:{path}?mode=ro', uri=True)
    try:
        tables = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        if not {'daily_ohlcv', 'index_ohlcv'} <= tables:
            raise ValueError('archive_missing_tables')
        live = _load_live()
        index_symbol = live.prefilter.POLICY['benchmark_db_symbol']
        cols = 'symbol, trade_date, open, high, low, close, volume'
        bench = pd.read_sql_query(
            f'SELECT {cols} FROM index_ohlcv WHERE symbol=?'
            ' AND trade_date<=? ORDER BY trade_date',
            conn, params=(index_symbol, end or '9999-12-31'))
        raw = pd.read_sql_query(
            f'SELECT {cols} FROM daily_ohlcv WHERE trade_date<=?'
            ' ORDER BY symbol, trade_date',
            conn, params=(end or '9999-12-31',))
        extra_tables = sorted(tables - {'daily_ohlcv', 'index_ohlcv'})
    finally:
        conn.close()
    counts = {'archive_rows': int(len(raw)), 'index_rows': int(len(bench)),
              'extra_tables_ignored': extra_tables}
    if bench.empty or raw.empty:
        raise ValueError('archive_empty')
    for frame in (bench, raw):
        for col in ('open', 'high', 'low', 'close', 'volume'):
            frame[col] = pd.to_numeric(frame[col], errors='coerce')
    valid = ((raw[['open', 'high', 'low', 'close']] > 0).all(axis=1)
             & raw[['open', 'high', 'low', 'close']].notna().all(axis=1)
             & (raw.high >= raw[['open', 'close', 'low']].max(axis=1))
             & (raw.low <= raw[['open', 'close', 'high']].min(axis=1)))
    counts['invalid_bars_dropped'] = int((~valid).sum())
    raw = raw[valid]
    dup = raw.duplicated(subset=['symbol', 'trade_date'], keep='last')
    counts['duplicate_bars_dropped'] = int(dup.sum())
    raw = raw[~dup]
    # Live session-input filtering (closed dates) on the whole frame.
    raw, _details, audit = live.session_inputs.filter_history(raw, bench)
    counts['closed_date_rows_dropped'] = int(audit['excluded_rows'])
    sessions = bench['trade_date'].astype(str).tolist()
    non_session = ~raw['trade_date'].astype(str).isin(set(sessions))
    counts['non_session_bars_dropped'] = int(non_session.sum())
    raw = raw[~non_session]
    frames = {}
    for symbol, group in raw.groupby('symbol'):
        frames[str(symbol)] = group.sort_values('trade_date') \
            .reset_index(drop=True)
    counts['symbols'] = len(frames)
    counts['sessions'] = len(sessions)
    return sessions, bench, frames, counts


def _regime_series(sessions, bench, frames):
    """J1 regime per session: inputs mirror live/regime_daily.py,
    classification + hysteresis are the imported J1 functions."""
    import numpy as np
    import pandas as pd
    live = _load_live()
    policy = json.loads((PAPER / 'regime_policy.json').read_text())
    closes = bench['close'].astype(float).reset_index(drop=True)
    sma50 = closes.rolling(50).mean()
    sma200 = closes.rolling(200).mean()
    slope = sma200 / sma200.shift(20) - 1.0
    logret = np.log(closes / closes.shift(1))
    vol20 = logret.rolling(20).std(ddof=0) * math.sqrt(252)
    vol_median = vol20.rolling(252).median()
    above50 = pd.Series(0.0, index=sessions)
    total50 = pd.Series(0.0, index=sessions)
    above200 = pd.Series(0.0, index=sessions)
    total200 = pd.Series(0.0, index=sessions)
    for frame in frames.values():
        c = frame.set_index(frame['trade_date'].astype(str))['close'] \
            .astype(float)
        for window, above, total in ((50, above50, total50),
                                     (200, above200, total200)):
            sma = c.rolling(window).mean()
            ok = sma.notna()
            total.loc[c.index[ok]] += 1
            above.loc[c.index[ok & (c > sma)]] += 1
    raw_states, computable, rows = [], [], []
    for i, day in enumerate(sessions):
        inputs = None
        if i >= 271 and total50[day] > 0 and total200[day] > 0 \
                and pd.notna(vol_median.iloc[i]) \
                and pd.notna(vol20.iloc[i]):
            inputs = {
                'index_close': float(closes.iloc[i]),
                'sma50': float(sma50.iloc[i]),
                'sma200': float(sma200.iloc[i]),
                'sma200_slope_20': float(slope.iloc[i]),
                'breadth_above_sma50': float(above50[day] / total50[day]),
                'breadth_above_sma200': float(above200[day] / total200[day]),
                'vol_20_ann': float(vol20.iloc[i]),
                'vol_1y_median_ann': float(vol_median.iloc[i]),
            }
        raw = live.regime.classify_day(inputs, policy) if inputs \
            else 'unclassified'
        raw_states.append(raw)
        computable.append(inputs is not None)
        rows.append({'trade_date': day, 'regime_raw': raw, 'regime': raw})
    # Match live/regime_daily.py: hysteresis over the last
    # hysteresis_window_sessions raw states (insufficient-history days
    # skipped), so replay regime equals the J1 daily regime.
    window = int(policy.get('hysteresis_window_sessions', 10))
    days_needed = int(policy.get('hysteresis_days', 2))
    for i, row in enumerate(rows):
        states = [raw_states[j] for j in range(max(0, i - window + 1), i + 1)
                  if computable[j]]
        row['regime'] = live.regime.apply_hysteresis(
            states, days=days_needed)[-1] if states else 'unclassified'
    return rows, policy


def _stats(trades, notional_key):
    closed = [t for t in trades if t['exit_date']
              and t['costs'][notional_key]['net_paise'] is not None]
    nets = [t['costs'][notional_key]['net_paise'] for t in closed]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    equity = peak = max_dd = 0
    for trade in sorted(closed, key=lambda t: (t['exit_date'],
                                               t['strategy'],
                                               t['symbol'])):
        equity += trade['costs'][notional_key]['net_paise']
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        'closed_trades': len(closed),
        'open_trades': len([t for t in trades if not t['exit_date']]),
        'win_rate': (len(wins) / len(closed)) if closed else None,
        'net_paise': int(sum(nets)),
        'net_expectancy_paise': (sum(nets) / len(closed)) if closed else None,
        'profit_factor': (sum(wins) / -sum(losses)) if losses else None,
        'avg_win_paise': (sum(wins) / len(wins)) if wins else None,
        'avg_loss_paise': (sum(losses) / len(losses)) if losses else None,
        'max_drawdown_paise': int(max_dd),
        'avg_holding_sessions': (
            sum(t['holding_sessions'] for t in closed) / len(closed)
            if closed else None),
    }


def _window_bounds(signal_sessions):
    if not signal_sessions:
        return {}
    n = len(signal_sessions)
    if n < 3:
        return {'whole': (signal_sessions[0], signal_sessions[-1])}
    last = date.fromisoformat(signal_sessions[-1])

    def shift_months(d, months):
        month = d.month - months
        year = d.year + (month - 1) // 12
        month = (month - 1) % 12 + 1
        return date(year, month, min(d.day, 28)).isoformat()

    return {
        'whole': (signal_sessions[0], signal_sessions[-1]),
        'third_1': (signal_sessions[0], signal_sessions[n // 3 - 1]),
        'third_2': (signal_sessions[n // 3], signal_sessions[2 * n // 3 - 1]),
        'third_3': (signal_sessions[2 * n // 3], signal_sessions[-1]),
        'last_3m': (shift_months(last, 3), signal_sessions[-1]),
        'prior_6m': (shift_months(last, 9), shift_months(last, 3)),
    }


def run_replay(archive_path, start=None, end=None, warmup_sessions=280):
    live = _load_live()
    rules = json.loads(SURVIVAL_PATH.read_text())
    parity = int(rules['parity_notional_inr'])
    manual = int(rules['manual_notional_inr'])
    if parity != int(live.capital.POLICY['target_notional_inr']):
        raise ValueError('survival_parity_notional_drifted_from_capital_policy')
    policy = live.top_picks.load_policy()
    if manual != int(policy['real_money_limit_inr']):
        raise ValueError('survival_manual_notional_drifted_from_top_pick_policy')
    sessions, bench, frames, counts = _load_archive(archive_path, end)
    session_index = {day: i for i, day in enumerate(sessions)}
    signal_sessions = [d for i, d in enumerate(sessions)
                       if i >= int(warmup_sessions)
                       and (start is None or d >= start)
                       and (end is None or d <= end)]
    signal_set = set(signal_sessions)
    regime_rows, regime_policy = _regime_series(sessions, bench, frames)
    regime_by_date = {r['trade_date']: r['regime'] for r in regime_rows}

    # Candidate collection, one symbol at a time (bounded memory).
    # Indicator frames are causal (rolling/shift/EWM) and computed on
    # bars on/before end; the truncation test proves appending future
    # bars cannot change a pick on/before the cut. The prefilter gate
    # is evaluated with the live function, which itself slices to
    # bars on/before D, and only on days with an entry signal.
    candidates = {}          # (signal_date, strategy) -> [candidate]
    exit_series = {}         # (symbol, strategy) -> {date: bool}
    excluded_counts = {}
    gate_counts = {}
    for symbol in sorted(frames):
        frame = frames[symbol]
        dates = frame['trade_date'].astype(str).tolist()
        date_set = set(dates)
        gates = {}
        for strategy in STRATEGIES:
            ind = live.engine.indicator(strategy, frame)
            exit_series[(symbol, strategy)] = {
                str(d): bool(v) for d, v in zip(
                    ind['trade_date'].astype(str),
                    ind['exit_condition'].fillna(False))}
            entry_days = [str(d) for d, v in zip(
                ind['trade_date'].astype(str),
                ind['entry_condition'].fillna(False))
                if v and str(d) in signal_set and str(d) in date_set]
            for day in entry_days:
                if day not in gates:
                    gates[day] = live.prefilter.evaluate(frame, bench, day)
                    status = gates[day]['status']
                    gate_counts[status] = gate_counts.get(status, 0) + 1
                gate = gates[day]
                if gate['status'] != 'PASS':
                    continue
                inputs = live.top_picks.compute_inputs(
                    strategy, ind, gate, day)
                reason = live.top_picks.apply_filters(
                    inputs, ind,
                    live.capital.POLICY['adv_floor_inr'],
                    live.capital.POLICY['target_notional_inr'],
                    lookback=live.capital.POLICY['adv_lookback_sessions'],
                    excluded_sessions=live.engine.MUHURAT_INDICATOR_EXCLUDED)
                if reason:
                    key = f'{strategy}:{reason}'
                    excluded_counts[key] = excluded_counts.get(key, 0) + 1
                    continue
                candidates.setdefault((day, strategy), []).append(
                    {'symbol': symbol, 'signal_id': f'{strategy}|{symbol}|{day}',
                     **inputs})

    def next_open(symbol, after_date):
        """(date, open, delayed) of the first symbol bar in a session
        after after_date; delayed if it is not the next session."""
        idx = session_index.get(after_date)
        if idx is None or idx + 1 >= len(sessions):
            return None, None, False
        wanted = sessions[idx + 1]
        frame = frames[symbol]
        rows = frame[frame['trade_date'].astype(str) > after_date]
        if rows.empty:
            return None, None, False
        row = rows.iloc[0]
        return str(row['trade_date']), float(row['open']), \
            str(row['trade_date']) != wanted

    def simulate(strategy, symbol, signal_date, entry_date, entry_price):
        frame = frames[symbol]
        bars = frame[frame['trade_date'].astype(str) >= entry_date]
        exits = exit_series[(symbol, strategy)]
        high_water = None
        signal = None
        for pos, row in enumerate(bars.itertuples(index=False)):
            day = str(row.trade_date)
            reasons = []
            if strategy == 7:
                high_water = float(row.close) if high_water is None \
                    else max(high_water, float(row.close))
                if float(row.close) <= 0.9 * high_water:
                    reasons.append('s7_trail_close')
            if exits.get(day):
                reasons.append('indicator_exit')
            if pos + 1 >= int(live.engine.STALE_HELD_SESSIONS):
                reasons.append('stale_held')
            if reasons:
                signal = (day, reasons, pos + 1)
                break
        out = {'exit_signal_date': None, 'exit_date': None,
               'exit_price': None, 'exit_reason': None,
               'exit_reasons': [], 'exit_delayed': False,
               'holding_sessions': int(len(bars)),
               'mark_price': float(bars.iloc[-1]['close']) if len(bars)
               else None}
        if signal:
            day, reasons, held = signal
            exit_date, exit_price, delayed = next_open(symbol, day)
            out.update(exit_signal_date=day, exit_reasons=reasons,
                       exit_reason=reasons[0], holding_sessions=held)
            if exit_date:
                out.update(exit_date=exit_date,
                           exit_price=round(exit_price, 2),
                           exit_delayed=delayed, mark_price=None)
        # Shadow stop evidence (S1-S6 only, never exits the trade).
        shadow = None
        if strategy in live.stops.STOP_STRATEGIES:
            atr = live.stops.atr14_at_entry(frame, entry_date)
            level = live.stops.stop_level(entry_price, atr)
            shadow = {'applies': True, 'atr14_at_entry': atr,
                      'stop_level': level, 'triggered': False,
                      'trigger_date': None, 'exit_date': None,
                      'exit_price': None, 'reason': None}
            if level is not None:
                target_level = None
                if rules.get('target_pct') is not None:
                    target_level = entry_price * (1 + float(rules['target_pct']))
                for row in bars.itertuples(index=False):
                    day = str(row.trade_date)
                    stop_hit = float(row.close) <= level
                    target_hit = target_level is not None \
                        and float(row.high) >= target_level
                    if stop_hit or target_hit:
                        reason = ('stop_before_target'
                                  if stop_hit and target_hit
                                  else 'protective_stop_close' if stop_hit
                                  else 'target')
                        s_date, s_price, _ = next_open(symbol, day)
                        shadow.update(triggered=bool(stop_hit),
                                      trigger_date=day, reason=reason,
                                      exit_date=s_date,
                                      exit_price=(round(s_price, 2)
                                                  if s_price else None))
                        break
        out['shadow_stop'] = shadow
        return out

    # Rank, demote, choose the pick, simulate. One open trade per
    # (strategy, symbol); at most sleeve-size open per strategy.
    picks, trades = [], []
    open_intervals = []      # (strategy, symbol, entry_date, exit_date|None)
    sleeve_max = int(live.capital.POLICY['max_positions_per_sleeve'])
    for day in signal_sessions:
        for strategy in STRATEGIES:
            group = candidates.get((day, strategy), [])
            if not group:
                continue
            ranked = live.top_picks.rank_candidates(group, policy['weights'])
            ordered, skipped = live.top_picks.order_for_manual_buy(
                ranked, manual)
            pick_row = {'signal_date': day, 'strategy': strategy,
                        'symbol': None, 'score': None, 'ref_close': None,
                        'candidates_n': len(ranked),
                        'skipped_manual_buy': skipped,
                        'regime': regime_by_date.get(day, 'unclassified'),
                        'outcome': None}
            chosen = None
            for candidate in ordered:
                if live.top_picks.manual_buy_block_reason(
                        candidate, manual) is not None:
                    continue
                held = any(s == strategy and sym == candidate['symbol']
                           and entry <= day
                           and (exit_ is None or exit_ > day)
                           for s, sym, entry, exit_ in open_intervals)
                if held:
                    pick_row.setdefault('skipped_held', []).append(
                        candidate['symbol'])
                    continue
                chosen = candidate
                break
            if chosen is None:
                pick_row['outcome'] = 'no_fillable_candidate'
                picks.append(pick_row)
                continue
            open_now = sum(1 for s, _sym, entry, exit_ in open_intervals
                           if s == strategy and entry <= day
                           and (exit_ is None or exit_ > day))
            entry_date, entry_price, delayed = next_open(
                chosen['symbol'], day)
            pick_row.update(symbol=chosen['symbol'],
                            score=chosen.get('score'),
                            ref_close=chosen.get('ref_close'))
            if open_now >= sleeve_max:
                pick_row['outcome'] = 'sleeve_full'
                picks.append(pick_row)
                continue
            if entry_date is None or delayed:
                # Live signal expires after its eligible session.
                pick_row['outcome'] = 'no_entry_bar_next_session'
                picks.append(pick_row)
                continue
            entry_price = round(entry_price, 2)
            sim = simulate(strategy, chosen['symbol'], day, entry_date,
                           entry_price)
            costs = {}
            for notional in (manual, parity):
                if sim['exit_price'] is not None:
                    costs[str(notional)] = cost_trade(
                        entry_price, sim['exit_price'], notional)
                else:
                    qty = live.capital.integer_shares(
                        entry_price, notional)
                    costs[str(notional)] = {
                        'notional_inr': notional, 'qty': int(qty),
                        'buy_charges_paise': None,
                        'sell_charges_paise': None, 'net_paise': None,
                        'return_on_deployed': None, 'reason': 'open_trade'}
            shadow = sim.pop('shadow_stop')
            if shadow:
                shadow['triggered_before_primary'] = bool(
                    shadow.get('triggered') and (
                        sim['exit_signal_date'] is None
                        or shadow['trigger_date'] <= sim['exit_signal_date']))
            if shadow and shadow.get('triggered_before_primary') \
                    and shadow.get('exit_price') is not None \
                    and sim['exit_price'] is not None:
                for notional in (manual, parity):
                    s_cost = cost_trade(entry_price, shadow['exit_price'],
                                        notional)
                    p_cost = costs[str(notional)]
                    shadow[f'delta_net_paise_{notional}'] = (
                        s_cost['net_paise'] - p_cost['net_paise']
                        if s_cost['net_paise'] is not None
                        and p_cost['net_paise'] is not None else None)
            trade = {'strategy': strategy, 'symbol': chosen['symbol'],
                     'signal_date': day, 'entry_date': entry_date,
                     'entry_price': entry_price,
                     'ref_close': chosen.get('ref_close'),
                     'score': chosen.get('score'),
                     'regime_at_signal': regime_by_date.get(
                         day, 'unclassified'),
                     **sim, 'costs': costs, 'shadow_stop': shadow}
            trades.append(trade)
            open_intervals.append((strategy, chosen['symbol'], entry_date,
                                   sim['exit_date']))
            pick_row['outcome'] = 'traded'
            picks.append(pick_row)

    bounds = _window_bounds(signal_sessions)
    windows = {}
    for name, (lo, hi) in bounds.items():
        in_window = [t for t in trades if lo <= t['signal_date'] <= hi] \
            if name != 'prior_6m' else \
            [t for t in trades if lo < t['signal_date'] <= hi]
        windows[name] = {
            'from': lo, 'to': hi,
            'by_strategy': {
                str(s): {str(n): _stats(
                    [t for t in in_window if t['strategy'] == s], str(n))
                    for n in (manual, parity)}
                for s in STRATEGIES}}
    regime_split = {}
    for regime in sorted({t['regime_at_signal'] for t in trades}):
        in_regime = [t for t in trades if t['regime_at_signal'] == regime]
        regime_split[regime] = {
            str(s): {str(n): _stats(
                [t for t in in_regime if t['strategy'] == s], str(n))
                for n in (manual, parity)}
            for s in STRATEGIES}
    shadow_evidence = {}
    for strategy in STRATEGIES:
        rows = [t['shadow_stop'] for t in trades
                if t['strategy'] == strategy and t['shadow_stop']]
        triggered = [r for r in rows if r.get('triggered_before_primary')]
        shadow_evidence[str(strategy)] = {
            'trades_with_stop': len(rows),
            'triggered': len(triggered),
            'delta_net_paise_manual_total': sum(
                r.get(f'delta_net_paise_{manual}') or 0 for r in triggered),
            'delta_net_paise_parity_total': sum(
                r.get(f'delta_net_paise_{parity}') or 0 for r in triggered),
            'evidence_only': True}
    survival = {'rules_version': rules['version'],
                'status': rules['status'], 'propose_only': True,
                'by_strategy': {}}
    for strategy in STRATEGIES:
        whole = windows.get('whole', {}).get('by_strategy', {}) \
            .get(str(strategy), {}).get(str(manual), {})
        last3 = windows.get('last_3m', {}).get('by_strategy', {}) \
            .get(str(strategy), {}).get(str(manual), {})
        closed = whole.get('closed_trades') or 0
        exp = whole.get('net_expectancy_paise')
        pf = whole.get('profit_factor')
        pf_ok = lambda floor: pf is None or pf >= floor  # noqa: E731
        dd_pct = (whole.get('max_drawdown_paise', 0) / (manual * 100) * 100
                  if closed else None)
        if closed < int(rules['min_closed_trades_whole']):
            verdict = 'insufficient_data'
        elif exp is not None and exp > rules['survive'][
                'net_expectancy_paise_manual_min_exclusive'] \
                and pf_ok(rules['survive']['profit_factor_manual_min']) \
                and dd_pct is not None and dd_pct <= rules['survive'][
                    'max_drawdown_pct_of_manual_notional_max'] \
                and (last3.get('closed_trades') or 0) >= int(
                    rules['min_closed_trades_window']) \
                and (last3.get('net_expectancy_paise') or 0) > rules[
                    'survive']['last_3m_net_expectancy_paise_manual_min_exclusive']:
            verdict = 'survive'
        elif exp is not None and exp > rules['watch'][
                'net_expectancy_paise_manual_min_exclusive'] \
                and pf_ok(rules['watch']['profit_factor_manual_min']):
            verdict = 'watch'
        else:
            verdict = 'fail'
        survival['by_strategy'][str(strategy)] = {
            'verdict': verdict, 'closed_trades_whole': closed,
            'net_expectancy_paise_manual': exp,
            'profit_factor_manual': pf,
            'max_drawdown_pct_of_manual_notional': dd_pct,
            'last_3m_closed_trades': last3.get('closed_trades'),
            'last_3m_net_expectancy_paise_manual':
                last3.get('net_expectancy_paise')}
    lock = json.loads((PAPER / 'freeze_lock.json').read_text())
    result = {
        'status': 'ok', 'full_run_pending': False,
        'archive': {'path_name': Path(archive_path).name,
                    'first_session': sessions[0],
                    'last_session': sessions[-1],
                    'signal_first': signal_sessions[0] if signal_sessions
                    else None,
                    'signal_last': signal_sessions[-1] if signal_sessions
                    else None,
                    'warmup_sessions': int(warmup_sessions)},
        'counts': {**counts, 'gate_evaluations': gate_counts,
                   'excluded_candidates': dict(sorted(excluded_counts.items())),
                   'picks': len(picks), 'trades': len(trades),
                   'closed_trades': len([t for t in trades
                                         if t['exit_date']])},
        'provenance': {
            'freeze_lock_files': lock['files'],
            'capital_policy_version': live.capital.POLICY['version'],
            'prefilter_policy_version': live.prefilter.POLICY['version'],
            'top_pick_policy_version': policy.get('version'),
            'ranking_version': live.top_picks.RANKING_VERSION,
            'shadow_stop_version': live.stops.VERSION,
            'regime_policy_version': regime_policy.get('policy_version'),
            'survival_rules_version': rules['version'],
            'parity_notional_inr': parity, 'manual_notional_inr': manual},
        'picks': picks, 'trades': trades, 'windows': windows,
        'regime_split': regime_split,
        'regime_series': [r for r in regime_rows
                          if r['trade_date'] in signal_set],
        'shadow_stop_evidence': shadow_evidence,
        'survival': survival, 'gaps': GAPS,
    }
    result = _clean(result)
    result['result_sha256'] = _sha256(canonical_json(result))
    return result


def render_markdown(result):
    lines = ['# W52 Track A replay (WP-52.2)', '']
    if result.get('status') != 'ok':
        lines += [f"Status: {result.get('status')}",
                  'Full run pending a local market archive export.', '']
    else:
        a = result['archive']
        lines += [f"Sessions {a['first_session']} to {a['last_session']}; "
                  f"signals {a['signal_first']} to {a['signal_last']}.",
                  f"Result SHA256: {result['result_sha256']}", '',
                  '| Strategy | Closed | Win% | Net Rs15k | Expectancy '
                  'Rs15k | PF | Verdict |',
                  '|---|---|---|---|---|---|---|']
        manual = str(result['provenance']['manual_notional_inr'])
        for s in STRATEGIES:
            st = result['windows']['whole']['by_strategy'][str(s)][manual]
            verdict = result['survival']['by_strategy'][str(s)]['verdict']
            win = ('-' if st['win_rate'] is None
                   else f"{st['win_rate'] * 100:.1f}")
            exp = ('-' if st['net_expectancy_paise'] is None
                   else f"{st['net_expectancy_paise'] / 100:.2f}")
            pf = ('-' if st['profit_factor'] is None
                  else f"{st['profit_factor']:.2f}")
            lines.append(
                f"| S{s} | {st['closed_trades']} | {win} | "
                f"{st['net_paise'] / 100:.2f} | {exp} | {pf} | {verdict} |")
        lines.append('')
    lines += ['## Gaps', ''] + [f'- {g}' for g in result.get('gaps', GAPS)]
    lines += ['', 'Survival rules are provisional until VVS approves '
              'Gate G1. Verdicts are propose-only.']
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--market-sqlite', required=True)
    parser.add_argument('--start')
    parser.add_argument('--end')
    parser.add_argument('--warmup-sessions', type=int, default=280)
    parser.add_argument('--out-json')
    parser.add_argument('--out-md')
    args = parser.parse_args(argv)
    try:
        result = run_replay(args.market_sqlite, start=args.start,
                            end=args.end,
                            warmup_sessions=args.warmup_sessions)
        rc = 0
    except FileNotFoundError:
        result = {'status': 'archive_missing', 'full_run_pending': True,
                  'archive': {'path_name': Path(args.market_sqlite).name},
                  'gaps': GAPS,
                  'survival': {'status': 'provisional until VVS approves '
                                         'Gate G1', 'propose_only': True}}
        result['result_sha256'] = _sha256(canonical_json(result))
        rc = 2
    if args.out_json:
        Path(args.out_json).write_text(
            json.dumps(_clean(result), indent=2, sort_keys=True) + '\n')
    if args.out_md:
        Path(args.out_md).write_text(render_markdown(result))
    print(json.dumps({'status': result['status'],
                      'full_run_pending': result['full_run_pending'],
                      'result_sha256': result['result_sha256'],
                      'counts': result.get('counts')}, sort_keys=True))
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
