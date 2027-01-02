"""Rules 1 + 3: pre-registered go/no-go + cost hurdle (N4).

Implements docs/real-money/go-no-go-preregistration.md (locked
2 Jan 2027, merged unchanged): GO only when ALL hold on the paper
record of the single pre-registered pick rule --

1. expectancy per trade AFTER costs > 0 and the lower bound of
   its 95% bootstrap CI (fixed seed, 10,000 resamples) > 0;
2. strategy return beats FD (configurable, default 7.0% p.a.) and
   beats Nifty 50 over the same dates;
3. live paper results sit inside the backtest range for the
   current regime.

Costs at a Rs10-15k ticket: brokerage, STT, exchange, SEBI, stamp,
GST, DP charge on sell, and slippage. Rates are read (only) from
automation/paper-trading/charge_rates.json. Output GO/NO_GO plus
failing items, and a cost-hurdle table: minimum % move per trade
to break even at Rs10k / 12.5k / 15k.

Missing evidence (no trades, no Nifty series, no backtest range)
is a failing item flagged UNVERIFIED -- never a silent GO.
"""
import argparse
import json
import math
import random
import statistics
from pathlib import Path

from .common import (CHARGE_RATES_PATH, cli_json, dashboard_summary,
                     load_config, open_sqlite_readonly, parse_date,
                     safe_query)


def load_charge_rates(path=None):
    p = Path(path) if path else CHARGE_RATES_PATH
    return json.loads(p.read_text(encoding='utf-8'))


def _frac(spec):
    return float(spec['num']) / float(spec['den'])


def round_trip_costs(buy_notional, sell_notional=None, rates=None,
                     slippage_bps_per_side=5.0):
    """Full delivery round-trip cost in Rs for one buy + one sell
    (overnight holding, so DP applies on the sell)."""
    rates = rates or load_charge_rates()
    buy = float(buy_notional)
    sell = float(sell_notional if sell_notional is not None else buy)
    brokerage_cap = float(rates['brokerage'].get('cap_paise', 2000)) / 100
    brokerage = min(brokerage_cap, _frac(rates['brokerage']) * buy) \
        + min(brokerage_cap, _frac(rates['brokerage']) * sell)
    stt_rate = _frac(rates['stt'])
    # STT rounded to nearest rupee per side (account/day cumulative
    # in the paper engine; per-trade here is the conservative view).
    stt = round(stt_rate * buy) + round(stt_rate * sell)
    exchange = _frac(rates['exchange']) * (buy + sell)
    sebi = _frac(rates['sebi']) * (buy + sell)
    ipft = _frac(rates.get('ipft', {'num': 0, 'den': 1})) * (buy + sell)
    stamp = _frac(rates['stamp']) * buy
    gst = _frac(rates['gst']) * (brokerage + exchange + sebi + ipft)
    dp = (float(rates['dp']['charge_paise'])
          + float(rates['dp'].get('gst_paise', 0))) / 100.0
    slippage = float(slippage_bps_per_side) / 10000.0 * (buy + sell)
    parts = {'brokerage': brokerage, 'stt': float(stt),
             'exchange': exchange, 'sebi': sebi, 'ipft': ipft,
             'stamp': stamp, 'gst': gst, 'dp': dp,
             'slippage': slippage}
    parts = {k: round(v, 2) for k, v in parts.items()}
    return {'total_rs': round(sum(parts.values()), 2), 'parts': parts,
            'buy_notional': buy, 'sell_notional': sell}


def cost_hurdle_table(config=None, rates=None):
    cfg = load_config(overrides=config)
    rows = []
    for ticket in cfg.get('ticket_sizes_inr', [10000, 12500, 15000]):
        # Break-even move m: sell = ticket*(1+m); gross gain
        # ticket*m must cover round-trip costs at that sell value.
        m = 0.01
        for _ in range(50):
            costs = round_trip_costs(
                ticket, ticket * (1 + m), rates,
                cfg.get('slippage_bps_per_side', 5.0))['total_rs']
            new_m = costs / float(ticket)
            if abs(new_m - m) < 1e-9:
                m = new_m
                break
            m = new_m
        costs = round_trip_costs(ticket, ticket * (1 + m), rates,
                                 cfg.get('slippage_bps_per_side', 5.0))
        rows.append({'ticket_inr': ticket,
                     'round_trip_cost_rs': costs['total_rs'],
                     'cost_parts': costs['parts'],
                     'min_move_pct_to_break_even': round(m * 100, 3)})
    return rows


def bootstrap_ci(values, seed=20270102, resamples=10000, level=0.95):
    """Percentile bootstrap CI for the mean, fixed seed."""
    values = [float(v) for v in values]
    if not values:
        return None, None
    if len(values) == 1:
        return values[0], values[0]
    rng = random.Random(seed)
    n = len(values)
    means = []
    for _ in range(int(resamples)):
        means.append(sum(values[rng.randrange(n)]
                         for _ in range(n)) / n)
    means.sort()
    alpha = (1 - level) / 2
    lo = means[max(0, int(alpha * len(means)))]
    hi = means[min(len(means) - 1,
                   int((1 - alpha) * len(means)) - 1)]
    return lo, hi


def _trade_net_pnl(trade, cfg, rates):
    """Net P&L after costs for one paper trade dict. Accepts either
    gross_pnl_rs + notional, entry/exit price + qty, or a pre-costed
    net_pnl_rs (then costs are not double-counted)."""
    if trade.get('net_pnl_rs') is not None and \
            trade.get('costs_already_applied'):
        return float(trade['net_pnl_rs']), 0.0
    if trade.get('entry_price') and trade.get('exit_price') \
            and trade.get('qty'):
        qty = float(trade['qty'])
        buy = qty * float(trade['entry_price'])
        sell = qty * float(trade['exit_price'])
        gross = sell - buy
    elif trade.get('gross_pnl_rs') is not None:
        gross = float(trade['gross_pnl_rs'])
        buy = float(trade.get('notional_rs')
                    or trade.get('buy_notional') or 12500)
        sell = buy + gross
    elif trade.get('net_pnl_paise') is not None:
        # paper_closed_trades: already net of paper charges; still
        # deduct slippage, which paper fills do not carry.
        buy = float(trade.get('notional_rs') or 12500)
        slip = float(cfg.get('slippage_bps_per_side', 5.0)) \
            / 10000.0 * 2 * buy
        return float(trade['net_pnl_paise']) / 100.0 - slip, slip
    else:
        return None, None
    costs = round_trip_costs(buy, sell, rates,
                             cfg.get('slippage_bps_per_side', 5.0))
    return gross - costs['total_rs'], costs['total_rs']


def _nifty_return(conn, start, end, inputs):
    series = inputs.get('nifty_closes')
    if series:
        by_date = {parse_date(d): float(c) for d, c in series
                   if parse_date(d)}
        if start in by_date and end in by_date \
                and by_date[start] > 0:
            return by_date[end] / by_date[start] - 1, None
        return None, 'nifty_start_or_end_close_missing'
    rows, err = safe_query(
        conn, 'SELECT trade_date, close FROM index_ohlcv '
              'WHERE symbol=? AND trade_date>=? AND trade_date<=? '
              'ORDER BY trade_date',
        ('NIFTY50-INDEX', start.isoformat(), end.isoformat()))
    rows = [r for r in rows if r.get('close')]
    by_date = {str(r['trade_date'])[:10]: float(r['close'])
               for r in rows}
    # Exact start and end closes required; any two rows inside
    # the period do not establish the period return.
    if start.isoformat() in by_date and end.isoformat() in by_date \
            and by_date[start.isoformat()] > 0:
        return (by_date[end.isoformat()]
                / by_date[start.isoformat()] - 1, None)
    return None, err or 'nifty_start_or_end_close_missing'


def _db_trades(conn, cfg):
    """Reconstruct capped paper_v2 closed trades (postmortem join):
    paper_closed_trades.trade_id = SELL signal_id in paper_fills,
    entry = latest earlier BUY fill same strategy+symbol. Primary
    pick = BUY signal_id in paper_top_picks FINAL rank=1 (the app's
    TOP_PICK_SIGNAL_IDS rule, server/ledger-read.mjs). Returns
    (primary_trades, exploratory_count, unverified_reasons).
    Each primary trade is rescaled to the Rs10-15k ticket (config
    capital_base / mid ticket) before costs: qty scaled so buy
    notional = ticket, preserving entry/exit prices."""
    namespace = cfg.get('namespace') or 'paper_v2'
    ticket = float(cfg.get('capital_base_rs') or 12500)
    closed, err = safe_query(
        conn, 'SELECT trade_id, strategy, net_pnl_paise, closed_at '
              'FROM paper_closed_trades WHERE namespace=? '
              "AND book='capped' ORDER BY closed_at", (namespace,))
    if err:
        return [], 0, ['closed_trades_unverified']
    fills, ferr = safe_query(
        conn, 'SELECT signal_id, strategy, symbol, side, qty, price, '
              'filled_at FROM paper_fills WHERE namespace=? '
              'ORDER BY filled_at', (namespace,))
    picks, perr = safe_query(
        conn, 'SELECT signal_id FROM paper_top_picks '
              'WHERE namespace=? AND state=? AND rank=1 '
              'AND signal_id IS NOT NULL', (namespace, 'FINAL'))
    if ferr or perr or not picks:
        return [], len(closed), ['primary_pick_unverified']
    primary_ids = {r['signal_id'] for r in picks}
    sells = {}
    for f in fills:
        if str(f.get('side')).upper() == 'SELL':
            sells.setdefault(f.get('signal_id'), f)
    primary, exploratory, unverified = [], 0, []
    for row in closed:
        sell = sells.get(row.get('trade_id'))
        if sell is None:
            unverified.append('trade_unmatched_sell_fill')
            continue
        buys = [f for f in fills
                if str(f.get('side')).upper() == 'BUY'
                and f.get('strategy') == sell.get('strategy')
                and f.get('symbol') == sell.get('symbol')
                and str(f.get('filled_at'))
                <= str(sell.get('filled_at'))]
        if not buys:
            unverified.append('trade_unmatched_entry_fill')
            continue
        buy = buys[-1]
        if buy.get('signal_id') not in primary_ids:
            exploratory += 1
            continue
        if row.get('net_pnl_paise') is None:
            unverified.append('primary_trade_net_pnl_unverified')
            continue
        entry, exit_ = float(buy['price']), float(sell['price'])
        if entry <= 0 or exit_ <= 0:
            unverified.append('trade_price_unverified')
            continue
        primary.append({
            'trade_id': row.get('trade_id'),
            'strategy': row.get('strategy'),
            'symbol': sell.get('symbol'),
            'entry_price': entry, 'exit_price': exit_,
            'qty': ticket / entry,
            'paper_qty': sell.get('qty'),
            'rescaled_ticket_rs': ticket,
            'entry_date': str(buy.get('filled_at'))[:10],
            'exit_date': str(sell.get('filled_at'))[:10],
        })
    return primary, exploratory, unverified



def evaluate_go_no_go(conn=None, config=None, inputs=None, rates=None):
    cfg = load_config(overrides=config)
    inputs = inputs or {}
    rates = rates or load_charge_rates()
    trades = inputs.get('trades')
    exploratory, db_unverified = 0, []
    if trades is None and conn is not None:
        trades, exploratory, db_unverified = _db_trades(conn, cfg)
    trades = trades or []
    failing, unverified = [], list(db_unverified)
    if db_unverified:
        failing.append('primary_trades_unverified')
    nets, total_costs = [], 0.0
    for trade in trades:
        net, costs = _trade_net_pnl(trade, cfg, rates)
        if net is None:
            unverified.append('trade_without_pnl_fields')
            failing.append('trade_without_pnl_fields')
            continue
        nets.append(net)
        total_costs += costs or 0.0
    expectancy = statistics.mean(nets) if nets else None
    lo, hi = bootstrap_ci(nets, cfg.get('bootstrap_seed', 20270102),
                          cfg.get('bootstrap_resamples', 10000)) \
        if nets else (None, None)
    if len(nets) < 2:
        failing.append('insufficient_trades')
        if not nets:
            failing.append('no_paper_trades')
        unverified.append('expectancy_unverified')
    else:
        if expectancy <= 0:
            failing.append('expectancy_after_costs_not_above_zero')
        if lo is None or lo <= 0:
            failing.append('expectancy_ci_lower_bound_not_above_zero')
    # Strategy vs FD vs Nifty over the same dates.
    dates = [parse_date(t.get('entry_date') or t.get('exit_date')
                        or t.get('closed_at')) for t in trades]
    dates = [d for d in dates if d]
    exit_dates = [parse_date(t.get('exit_date') or t.get('closed_at'))
                  for t in trades]
    exit_dates = [d for d in exit_dates if d]
    start = parse_date(inputs.get('start_date')) or (
        min(dates) if dates else None)
    end = parse_date(inputs.get('end_date')) or (
        max(exit_dates or dates) if (exit_dates or dates) else None)
    capital = float(inputs.get('capital_base_rs')
                    or cfg.get('capital_base_rs') or 12500)
    strategy_return = (sum(nets) / capital) if nets else None
    fd_return = nifty_return = None
    if start and end and end > start:
        days = (end - start).days
        fd_return = (1 + float(cfg.get('fd_annual_rate_pct', 7.0))
                     / 100.0) ** (days / 365.0) - 1
        nifty_return, nerr = _nifty_return(conn, start, end, inputs)
        if nifty_return is None:
            unverified.append('nifty_return_unverified')
    else:
        unverified.append('period_unverified')
    if strategy_return is None or fd_return is None \
            or strategy_return <= fd_return:
        failing.append('does_not_beat_fd')
    if strategy_return is None or nifty_return is None \
            or strategy_return <= nifty_return:
        failing.append('does_not_beat_nifty50')
    # Live vs backtest range for the current regime.
    regime = inputs.get('current_regime')
    bt = inputs.get('backtest_range') or {}
    live_metric = inputs.get('live_metric', expectancy)
    range_ok = None
    if bt.get('low') is not None and bt.get('high') is not None \
            and live_metric is not None:
        if not bt.get('regime') or not regime:
            unverified.append('backtest_range_regime_missing')
        elif bt['regime'] != regime:
            unverified.append('backtest_range_regime_mismatch')
        else:
            range_ok = float(bt['low']) <= float(live_metric) \
                <= float(bt['high'])
    else:
        unverified.append('backtest_range_unverified')
    if not range_ok:
        failing.append('live_outside_backtest_range_for_regime')
    decision = 'GO' if not failing else 'NO_GO'
    return {
        'module': 'go_no_go', 'rules': [1, 3],
        'decision': decision, 'failing_items': failing,
        'unverified': sorted(set(unverified)),
        'trades': len(nets),
        'exploratory_trades_excluded': exploratory,
        'expectancy_after_costs_rs': None if expectancy is None
        else round(expectancy, 2),
        'expectancy_ci95_rs': [None if lo is None else round(lo, 2),
                               None if hi is None else round(hi, 2)],
        'bootstrap': {'seed': cfg.get('bootstrap_seed', 20270102),
                      'resamples': cfg.get('bootstrap_resamples',
                                           10000)},
        'total_costs_rs': round(total_costs, 2),
        'period': {'start': start.isoformat() if start else None,
                   'end': end.isoformat() if end else None},
        'capital_base_rs': capital,
        'strategy_return_pct': None if strategy_return is None
        else round(strategy_return * 100, 3),
        'fd_return_pct': None if fd_return is None
        else round(fd_return * 100, 3),
        'fd_annual_rate_pct': cfg.get('fd_annual_rate_pct', 7.0),
        'nifty50_return_pct': None if nifty_return is None
        else round(nifty_return * 100, 3),
        'current_regime': regime,
        'backtest_range': bt or None,
        'live_metric': live_metric,
        'live_inside_backtest_range': range_ok,
        'cost_hurdle_table': cost_hurdle_table(cfg, rates),
        'charge_policy_version': rates.get('charge_policy_version'),
        'dashboard_summary': dashboard_summary(
            'Go/no-go: %s' % decision,
            'ok' if decision == 'GO' else 'blocked',
            '; '.join(failing) or 'all pre-registered items pass'),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rules 1+3 go/no-go')
    ap.add_argument('--db', help='local SQLite path (opened read-only)')
    ap.add_argument('--inputs-json',
                    help='JSON: trades, nifty_closes, backtest_range, '
                         'current_regime, start/end dates')
    args = ap.parse_args(argv)
    inputs = None
    if args.inputs_json:
        with open(args.inputs_json, encoding='utf-8') as fh:
            inputs = json.load(fh)
    conn = open_sqlite_readonly(args.db) if args.db else None
    try:
        return cli_json(evaluate_go_no_go(conn, inputs=inputs))
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
