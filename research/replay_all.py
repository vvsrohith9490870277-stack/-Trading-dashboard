"""WP-52.8 replay-all: all 24 strategies, overlays on vs off.

Fixture window only for now: the local market archive is absent (Q5),
so the full-history run stays pending and no real-history numbers are
claimed. Strategies: frozen 1-7, shadow candidates 101-109 and
replay-only A1-A8 (201-208, provisional until Gate G1). Each strategy
is replayed at Rs50,000 parity and Rs15,000 manual notionals, with the
five adaptive overlays off and on. Regime split compares the J1
fitness expectation against measured fixture expectancy. Survival
verdicts are propose-only.

Safety: A-pack (201-208) simulation runs in a child process only
(--child-a-pack); the parent measures its peak RSS. Live trading is
disabled here: nothing is ordered, written to a database, or promoted.
Signal code is imported (engine.indicator for 1-7,
adaptive_candidates.candidate_signals for 101-208,
adaptive_overlays, market_regime, fill charges) and never edited.

CLI:
  python -m research.replay_all --fixture [--out-json P] [--out-md P]
  python -m research.replay_all --market-sqlite P   (missing -> exit 2,
      archive_missing, full run pending; present archives are not yet
      replayed by this harness and also report full_run_pending)
"""
import argparse
import hashlib
import json
import math
import resource
import subprocess
import sys
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
PAPER = ROOT / 'automation' / 'paper-trading'
STRATEGY_IDS = list(range(1, 8)) + list(range(101, 110)) \
    + list(range(201, 209))
A_PACK_IDS = list(range(201, 209))
NOTIONALS = (15000, 50000)
WARMUP_SESSIONS = 280
FIXTURE_SESSIONS = 480
FIXTURE_SYMBOLS = 36
MAX_OPEN = 9
GAPS = [
    'archive absent (Q5): fixture window only, full-history run pending '
    'a bounded local archive export; no real-history conclusion',
    'fixture universe is synthetic (36 symbols, 480 sessions) and proves '
    'the harness, not any strategy',
    'entry/exit at next session open, charges only, no slippage model',
    'corporate actions, circuit/surveillance/series rules not modelled',
    'A1-A8 parameters, overlay levers, regime thresholds, fitness matrix '
    'and survival rules are provisional until VVS approves Gate G1',
    'sector cap uses the Rs50,000 parity notional and the Rs5L sleeve '
    'capital base from the overlay policy',
]

_LIVE = None


def _load_live():
    global _LIVE
    if _LIVE is not None:
        return _LIVE
    if str(PAPER) not in sys.path:
        sys.path.insert(0, str(PAPER))
    import adaptive_candidates
    import adaptive_engine
    import adaptive_overlays
    import engine
    import market_regime
    from types import SimpleNamespace
    _LIVE = SimpleNamespace(ac=adaptive_candidates, ae=adaptive_engine,
                            ov=adaptive_overlays, engine=engine,
                            regime=market_regime)
    return _LIVE


def _sessions(n=FIXTURE_SESSIONS):
    out, d = [], date(2023, 1, 2)
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d += timedelta(days=1)
    return out


def _regime_adjust(i):
    """Cumulative log adjustment: pullback, choppy, recovery phases in
    the signal window (sessions 280+)."""
    if i < 280:
        return 0.0
    if i < 320:
        return -0.0016 * (i - 280)
    if i < 360:
        return -0.064 + 0.01 * math.sin((i - 320) / 5.0)
    if i < 420:
        return -0.064 + 0.0018 * (i - 360)
    return 0.044 - 0.0022 * (i - 420)


def fixture_frames():
    """Deterministic synthetic universe: (sessions, frames, index,
    sector_map). 36 symbols, 4 sectors, varied drift/cycle archetypes,
    periodic gap-and-volume days for the gap/breakout families."""
    import pandas as pd
    sessions = _sessions()
    sectors = ('Bank', 'Pharma', 'Auto', 'Energy')
    frames, sector_map = {}, {}
    for k in range(FIXTURE_SYMBOLS):
        symbol = f'FIX{k:02d}-EQ'
        sector_map[symbol] = sectors[k % 4]
        start = 100.0 + 25.0 * k
        drift = 0.0026 if k % 9 == 8 else 0.0004 + 0.00016 * (k % 5)
        amp = 0.02 + 0.012 * (k % 4)
        period = 9.0 + 3.0 * (k % 4)
        rows, prev = [], None
        jump_days = {300, 350, 400} if k % 6 == 0 else set()
        for i, day in enumerate(sessions):
            jumps = 0.045 * sum(1 for j in jump_days if j <= i)
            close = start * math.exp(
                drift * i + amp * math.sin(i / period + k * 1.3)
                + _regime_adjust(i) * (0.7 + 0.1 * (k % 4)) + jumps)
            open_px = prev if prev is not None else close
            if i in jump_days and prev is not None:
                open_px = prev * 1.03
                close = max(close, prev * 1.045)
            volume = int(400000 * (1 + 0.7 * max(0.0, math.sin(i / 13 + k)))
                         * (3.0 if i in jump_days else
                            2.2 if i % 37 == k % 37 else 1.0))
            rows.append({'symbol': symbol, 'trade_date': day,
                         'open': round(open_px, 2),
                         'high': round(max(open_px, close) * 1.003, 2),
                         'low': round(min(open_px, close) * 0.997, 2),
                         'close': round(close, 2), 'volume': volume})
            prev = close
        frames[symbol] = pd.DataFrame(rows)
    rows, prev = [], None
    for i, day in enumerate(sessions):
        close = 20000.0 * math.exp(0.0007 * i + _regime_adjust(i))
        open_px = prev if prev is not None else close
        rows.append({'symbol': 'NIFTY50-INDEX', 'trade_date': day,
                     'open': round(open_px, 2),
                     'high': round(max(open_px, close) * 1.002, 2),
                     'low': round(min(open_px, close) * 0.998, 2),
                     'close': round(close, 2), 'volume': 1000000})
        prev = close
    return sessions, frames, pd.DataFrame(rows), sector_map


def _regime_series(sessions, frames, index):
    """J1 regime per session from fixture bars (classifier + hysteresis
    imported from market_regime; thresholds provisional G1)."""
    import numpy as np
    live = _load_live()
    policy = json.loads((PAPER / 'regime_policy.json').read_text())
    closes = index['close'].astype(float).reset_index(drop=True)
    sma50 = closes.rolling(50).mean()
    sma200 = closes.rolling(200).mean()
    slope = sma200 / sma200.shift(20) - 1.0
    logret = np.log(closes / closes.shift(1))
    vol20 = logret.rolling(20).std(ddof=0) * math.sqrt(252)
    vol_median = vol20.rolling(252).median()
    breadth = {}
    for window in (50, 200):
        above = [0] * len(sessions)
        total = [0] * len(sessions)
        for frame in frames.values():
            c = frame['close'].astype(float).reset_index(drop=True)
            sma = c.rolling(window).mean()
            for i in range(len(sessions)):
                if sma.iloc[i] == sma.iloc[i]:
                    total[i] += 1
                    above[i] += int(c.iloc[i] > sma.iloc[i])
        breadth[window] = [above[i] / total[i] if total[i] else None
                           for i in range(len(sessions))]
    raw, computable = [], []
    for i in range(len(sessions)):
        inputs = None
        if i >= 271 and breadth[50][i] is not None \
                and breadth[200][i] is not None \
                and vol_median.iloc[i] == vol_median.iloc[i]:
            inputs = {'index_close': float(closes.iloc[i]),
                      'sma50': float(sma50.iloc[i]),
                      'sma200': float(sma200.iloc[i]),
                      'sma200_slope_20': float(slope.iloc[i]),
                      'breadth_above_sma50': breadth[50][i],
                      'breadth_above_sma200': breadth[200][i],
                      'vol_20_ann': float(vol20.iloc[i]),
                      'vol_1y_median_ann': float(vol_median.iloc[i])}
        raw.append(live.regime.classify_day(inputs, policy) if inputs
                   else 'unclassified')
        computable.append(inputs is not None)
    window = int(policy.get('hysteresis_window_sessions', 10))
    days_needed = int(policy.get('hysteresis_days', 2))
    out = {}
    for i, day in enumerate(sessions):
        states = [raw[j] for j in range(max(0, i - window + 1), i + 1)
                  if computable[j]]
        out[day] = live.regime.apply_hysteresis(
            states, days=days_needed)[-1] if states else 'unclassified'
    return out


def _fitness_matrix():
    return json.loads((PAPER / 'strategy_fitness.json').read_text())


def _signals(strategy, frame, universe, sector_map):
    live = _load_live()
    if strategy <= 7:
        out = live.engine.indicator(strategy, frame)
    else:
        out = live.ac.candidate_signals(strategy, frame, universe=universe,
                                        sector_map=sector_map)
    entry = [bool(v) for v in out['entry_condition'].fillna(False)]
    exit_ = [bool(v) for v in out['exit_condition'].fillna(False)]
    reasons = ([str(v) if v is not None else None
                for v in out['exit_reason']]
               if 'exit_reason' in out.columns else [None] * len(frame))
    return entry, exit_, reasons


def simulate_strategy(strategy, sessions, frames, universe, sector_map,
                      regime_by_date, overlays_on, policy, fitness,
                      signals=None):
    """Raw trades (costs added by the parent) for one strategy."""
    live = _load_live()
    if signals is None:
        signals = {sym: _signals(strategy, frame, universe, sector_map)
                   for sym, frame in sorted(frames.items())}
    trades, blocked = [], {}
    for idx in range(WARMUP_SESSIONS, len(sessions) - 1):
        day = sessions[idx]
        candidates = []
        for symbol, frame in sorted(frames.items()):
            entry, _, _ = signals[symbol]
            if not entry[idx]:
                continue
            close = float(frame['close'].iloc[idx])
            prev63 = float(frame['close'].iloc[idx - 63]) \
                if idx >= 63 else close
            candidates.append((-(close / prev63 - 1.0), symbol))
        for _, symbol in sorted(candidates):
            frame = frames[symbol]
            held = any(t['symbol'] == symbol
                       and (t['exit_date'] is None
                            or t['exit_date'] > day) for t in trades)
            open_now = [t for t in trades
                        if t['exit_date'] is None or t['exit_date'] > day]
            if held or len(open_now) >= MAX_OPEN:
                continue
            regime = regime_by_date.get(day, 'unclassified')
            fit = fitness.get(regime, 'unclassified') \
                if regime != 'unclassified' else 'unclassified'
            atr = live.ac.atr14_at_entry(frame, idx)
            atr = atr if atr == atr and atr > 0 else None
            decision = live.ov.entry_decision(
                fitness=fit, regime=regime, sector=sector_map.get(symbol),
                open_positions=[{'sector': t['sector'],
                                 'notional_inr': 50000} for t in open_now],
                notional_inr=50000,
                entry_price=float(frame['close'].iloc[idx]), atr14=atr,
                policy=policy, enabled=bool(overlays_on))
            if not decision['allowed']:
                reason = decision['blocked_reason']
                blocked[reason] = blocked.get(reason, 0) + 1
                continue
            entry_idx = idx + 1
            entry_price = round(float(frame['open'].iloc[entry_idx]), 2)
            _, exit_cond, exit_reasons = signals[symbol]
            high_water = None
            exit_date = exit_price = exit_reason = None
            holding = len(sessions) - entry_idx
            for j in range(entry_idx, len(sessions)):
                close = float(frame['close'].iloc[j])
                high_water = close if high_water is None \
                    else max(high_water, close)
                reason = None
                if overlays_on:
                    reason = live.ov.overlay_exit_reason(
                        policy, enabled=True,
                        sessions_held=j - entry_idx,
                        entry_price=entry_price, close=close,
                        high_water_close=high_water, atr14_at_entry=atr)
                if reason is None and exit_cond[j]:
                    reason = exit_reasons[j] or 'indicator_exit'
                if reason is not None:
                    holding = j - entry_idx + 1
                    exit_reason = reason
                    if j + 1 < len(sessions):
                        exit_date = sessions[j + 1]
                        exit_price = round(
                            float(frame['open'].iloc[j + 1]), 2)
                    break
            qty = {}
            for notional in NOTIONALS:
                qty[str(notional)] = live.ov.vol_sized_qty(
                    notional, entry_price, atr, policy,
                    enabled=bool(overlays_on))
            trades.append({
                'strategy': int(strategy), 'symbol': symbol,
                'sector': sector_map.get(symbol), 'signal_date': day,
                'entry_date': sessions[entry_idx],
                'entry_price': entry_price, 'exit_date': exit_date,
                'exit_price': exit_price, 'exit_reason': exit_reason,
                'holding_sessions': int(holding),
                'regime_at_entry': regime, 'fitness_at_entry': fit,
                'atr14_at_entry': atr, 'qty': qty,
                'source': 'fixture_replay'})
    return {'trades': trades, 'blocked': blocked}


def _add_costs(trades):
    live = _load_live()
    for trade in trades:
        costs = {}
        for notional in NOTIONALS:
            qty = int(trade['qty'][str(notional)])
            if trade['exit_price'] is None or qty < 1:
                costs[str(notional)] = {
                    'qty': qty, 'gross_pnl_paise': None,
                    'charges_paise': None, 'net_paise': None,
                    'reason': 'open_trade' if qty else 'zero_shares'}
                continue
            entry_paise = int(round(trade['entry_price'] * 100))
            exit_paise = int(round(trade['exit_price'] * 100))
            buy = live.ae.fill_charges_paise(qty * entry_paise, 'BUY')['total']
            sell = live.ae.fill_charges_paise(
                qty * exit_paise, 'SELL', overnight_dp=True)['total']
            gross = qty * (exit_paise - entry_paise)
            costs[str(notional)] = {
                'qty': qty, 'gross_pnl_paise': int(gross),
                'charges_paise': int(buy + sell),
                'net_paise': int(gross - buy - sell)}
        trade['costs'] = costs
    return trades


def _stats(trades, notional):
    closed = [t for t in trades if t['exit_date']
              and t['costs'][str(notional)]['net_paise'] is not None]
    nets = [t['costs'][str(notional)]['net_paise'] for t in closed]
    wins = [n for n in nets if n > 0]
    losses = [n for n in nets if n < 0]
    equity = peak = max_dd = 0
    for trade in sorted(closed, key=lambda t: (t['exit_date'], t['symbol'])):
        equity += trade['costs'][str(notional)]['net_paise']
        peak = max(peak, equity)
        max_dd = max(max_dd, peak - equity)
    return {
        'closed_trades': len(closed),
        'open_trades': len([t for t in trades if not t['exit_date']]),
        'win_rate': round(len(wins) / len(closed), 6) if closed else None,
        'net_paise': int(sum(nets)),
        'net_expectancy_paise': (round(sum(nets) / len(closed), 6)
                                 if closed else None),
        'profit_factor': (round(sum(wins) / -sum(losses), 6)
                          if losses else None),
        'max_drawdown_paise': int(max_dd)}


def _verdict(stats_manual, rules):
    closed = stats_manual['closed_trades']
    exp = stats_manual['net_expectancy_paise']
    pf = stats_manual['profit_factor']
    if closed < int(rules['min_closed_trades_whole']):
        verdict = 'insufficient_data'
    elif exp is not None and exp > 0 and (pf is None or pf >= 1.1):
        verdict = 'survive'
    elif exp is not None and exp > 0 and (pf is None or pf >= 1.0):
        verdict = 'watch'
    else:
        verdict = 'fail'
    return {'verdict': verdict, 'propose_only': True,
            'basis': 'overlays_on Rs15,000 fixture stats',
            'closed_trades': closed,
            'rules_version': rules.get('version')}


def _fit_vs_measured(trades, fitness):
    out = {}
    for regime in ('bull', 'pullback', 'choppy', 'bear', 'unclassified'):
        rows = [t for t in trades
                if t['regime_at_entry'] == regime and t['exit_date']
                and t['costs']['15000']['net_paise'] is not None]
        fit = fitness.get(regime, 'unclassified') \
            if regime != 'unclassified' else 'unclassified'
        exp = (round(sum(t['costs']['15000']['net_paise'] for t in rows)
                     / len(rows), 6) if rows else None)
        if fit == 'unclassified':
            assessment = 'not_assessed'
        elif len(rows) < 5:
            assessment = 'insufficient_data'
        elif (fit in ('best', 'partial')) == (exp is not None and exp > 0):
            assessment = 'consistent'
        else:
            assessment = 'contradicted'
        out[regime] = {'fitness': fit, 'closed_trades': len(rows),
                       'net_expectancy_paise_15000': exp,
                       'assessment': assessment}
    return out


def _run_a_pack_child():
    """Spawn the A-pack child; return (results, peak_rss_mb)."""
    proc = subprocess.run(
        [sys.executable, '-m', 'research.replay_all', '--child-a-pack'],
        cwd=str(ROOT), capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        raise RuntimeError(f'a_pack_child_failed:{proc.stderr[-500:]}')
    peak_kb = resource.getrusage(resource.RUSAGE_CHILDREN).ru_maxrss
    return json.loads(proc.stdout), round(peak_kb / 1024.0, 3)


def _simulate_ids(strategy_ids):
    import pandas as pd
    live = _load_live()
    sessions, frames, index, sector_map = fixture_frames()
    universe = pd.concat(frames.values(), ignore_index=True)
    regime_by_date = _regime_series(sessions, frames, index)
    policy = live.ov.load_overlay_policy()
    matrix = _fitness_matrix()
    out = {}
    for sid in strategy_ids:
        row = matrix['strategies'][str(sid)]
        fitness = {r: row[r] for r in ('bull', 'pullback', 'choppy', 'bear')}
        signals = {sym: _signals(sid, frame, universe, sector_map)
                   for sym, frame in sorted(frames.items())}
        out[str(sid)] = {
            overlay: simulate_strategy(
                sid, sessions, frames, universe, sector_map,
                regime_by_date, overlay == 'on', policy, fitness,
                signals=signals)
            for overlay in ('off', 'on')}
    return out, sessions, regime_by_date


def run_fixture_replay():
    live = _load_live()
    parent_ids = [s for s in STRATEGY_IDS if s not in A_PACK_IDS]
    raw, sessions, regime_by_date = _simulate_ids(parent_ids)
    child_raw, peak_rss_mb = _run_a_pack_child()
    raw.update(child_raw)
    matrix = _fitness_matrix()
    registry = live.ac.registry_summary()
    rules = json.loads((Path(__file__).parent
                        / 'survival_rules.json').read_text())
    families_1_7 = {1: 'donchian_breakout', 2: 'supertrend',
                    3: 'rsi_pullback', 4: 'dual_ma_crossover',
                    5: 'bollinger_reversion', 6: 'macd_trend',
                    7: 'high_momentum'}
    by_strategy = {}
    for sid in STRATEGY_IDS:
        row = matrix['strategies'][str(sid)]
        fitness = {r: row[r] for r in ('bull', 'pullback', 'choppy', 'bear')}
        overlays = {}
        for overlay in ('off', 'on'):
            trades = _add_costs(raw[str(sid)][overlay]['trades'])
            overlays[overlay] = {
                'trades': trades,
                'blocked': raw[str(sid)][overlay]['blocked'],
                'notionals': {str(n): _stats(trades, n) for n in NOTIONALS}}
        reg = registry.get(sid, {})
        by_strategy[str(sid)] = {
            'id': sid,
            'name': reg.get('name', row['name']),
            'family': reg.get('family', families_1_7.get(sid)),
            'status': reg.get('status', 'frozen'),
            'regime_fit': fitness,
            'overlays': overlays,
            'overlay_delta_net_paise_15000': (
                overlays['on']['notionals']['15000']['net_paise']
                - overlays['off']['notionals']['15000']['net_paise']),
            'fit_vs_measured': _fit_vs_measured(
                overlays['off']['trades'], fitness),
            'survival': _verdict(overlays['on']['notionals']['15000'],
                                 rules)}
    regime_counts = {}
    for day in sessions[WARMUP_SESSIONS:]:
        regime = regime_by_date.get(day, 'unclassified')
        regime_counts[regime] = regime_counts.get(regime, 0) + 1
    result = {
        'status': 'fixture_only', 'full_run_pending': True,
        'archive': {'status': 'archive_missing', 'question': 'Q5'},
        'window': {'sessions': len(sessions),
                   'warmup_sessions': WARMUP_SESSIONS,
                   'signal_first': sessions[WARMUP_SESSIONS],
                   'signal_last': sessions[-1],
                   'symbols': FIXTURE_SYMBOLS, 'regime_counts': regime_counts},
        'strategy_ids': STRATEGY_IDS,
        'notionals_inr': list(NOTIONALS),
        'overlay_policy_version': live.ov.load_overlay_policy().get(
            'policy_version'),
        'by_strategy': by_strategy,
        'child_process': {'a_pack': True, 'peak_rss_mb': peak_rss_mb},
        'gaps': GAPS,
        'survival': {'propose_only': True,
                     'status': rules.get('status')}}
    result['result_sha256'] = hashlib.sha256(
        canonical_json(result).encode('utf-8')).hexdigest()
    return result


def canonical_json(result):
    """Deterministic JSON; volatile child RSS and the hash excluded."""
    body = {k: v for k, v in result.items()
            if k not in ('result_sha256', 'child_process')}

    def clean(value):
        if isinstance(value, dict):
            return {k: clean(v) for k, v in value.items()}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        if isinstance(value, float):
            return round(value, 6) if math.isfinite(value) else None
        if hasattr(value, 'item'):
            return clean(value.item())
        return value
    return json.dumps(clean(body), sort_keys=True,
                      separators=(',', ':'), ensure_ascii=False)


def render_markdown(result):
    lines = ['# W52 replay-all: 24 strategies (WP-52.8)', '']
    if result.get('status') != 'fixture_only':
        lines += [f"Status: {result.get('status')}",
                  'Full run pending a local market archive export (Q5).',
                  '']
    else:
        w = result['window']
        lines += [
            'Fixture window only (synthetic universe); full-history run '
            'pending the local archive export (Q5). No real-history '
            'conclusion is claimed.',
            f"Sessions {w['sessions']}, signals {w['signal_first']} to "
            f"{w['signal_last']}, regime counts {w['regime_counts']}.",
            f"Result SHA256: {result['result_sha256']}",
            f"A-pack child peak RSS: "
            f"{result['child_process']['peak_rss_mb']} MB.",
            '',
            '| ID | Strategy | Status | Closed off/on | Net Rs15k off '
            '| Net Rs15k on | Net Rs50k on | Verdict |',
            '|---:|---|---|---:|---:|---:|---:|---|']
        for sid in result['strategy_ids']:
            row = result['by_strategy'][str(sid)]
            off = row['overlays']['off']['notionals']
            on = row['overlays']['on']['notionals']
            lines.append(
                f"| {sid} | {row['name']} | {row['status']} | "
                f"{off['15000']['closed_trades']}/"
                f"{on['15000']['closed_trades']} | "
                f"{off['15000']['net_paise'] / 100:.2f} | "
                f"{on['15000']['net_paise'] / 100:.2f} | "
                f"{on['50000']['net_paise'] / 100:.2f} | "
                f"{row['survival']['verdict']} |")
        lines += ['', 'Regime fit-vs-measured and per-trade detail are '
                  'in the JSON. A1-A8 are replay-only and excluded from '
                  'the live-shadow default.', '']
    lines += ['## Gaps', ''] + [f'- {g}' for g in result.get('gaps', GAPS)]
    lines += ['', 'Survival verdicts are propose-only. A1-A8, overlay, '
              'regime and fitness values are provisional until VVS '
              'approves Gate G1.']
    return '\n'.join(lines) + '\n'


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    group = parser.add_mutually_exclusive_group()
    group.add_argument('--fixture', action='store_true')
    group.add_argument('--market-sqlite')
    group.add_argument('--child-a-pack', action='store_true',
                       help='internal: simulate A1-A8 only, JSON to stdout')
    parser.add_argument('--out-json')
    parser.add_argument('--out-md')
    args = parser.parse_args(argv)
    if args.child_a_pack:
        raw, _, _ = _simulate_ids(A_PACK_IDS)
        print(json.dumps(raw, sort_keys=True))
        return 0
    if args.market_sqlite:
        present = Path(args.market_sqlite).exists()
        result = {'status': 'archive_missing' if not present
                  else 'archive_present_full_replay_pending',
                  'full_run_pending': True,
                  'archive': {'path_name': Path(args.market_sqlite).name},
                  'gaps': GAPS,
                  'survival': {'propose_only': True}}
        result['result_sha256'] = hashlib.sha256(
            canonical_json(result).encode('utf-8')).hexdigest()
        rc = 2
    else:
        result = run_fixture_replay()
        rc = 0
    if args.out_json:
        Path(args.out_json).write_text(
            json.dumps(result, indent=2, sort_keys=True) + '\n')
    if args.out_md:
        Path(args.out_md).write_text(render_markdown(result))
    print(json.dumps({'status': result['status'],
                      'full_run_pending': result['full_run_pending'],
                      'result_sha256': result['result_sha256']},
                     sort_keys=True))
    return rc


if __name__ == '__main__':
    raise SystemExit(main())
