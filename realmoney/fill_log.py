"""Rule 11: paper-vs-real fill log (N3).

CSV/JSON schema and append tool for real fills entered by hand:
date, symbol, side, qty, intended price (= paper fill), real fill
price, time, slippage in Rs and bps, charges. Summary: mean/median
slippage, worst fill, paper-vs-real P&L gap, and the VVS stage-2
limit (average paper-vs-real fill gap at most 0.5% per trade).

Storage: realmoney/data/fill_log.csv (gitignored; only
fill_log.sample.csv is committed). No broker orders, no DB writes.
Sign convention: positive slippage = worse than paper
(buy above intended / sell below intended).
"""
import argparse
import csv
import json
import statistics
from pathlib import Path

from .common import HERE, base_symbol, cli_json, dashboard_summary, \
    load_config, parse_date

FIELDS = ['date', 'symbol', 'side', 'qty', 'intended_price',
          'real_fill_price', 'time', 'slippage_rs', 'slippage_bps',
          'charges_rs', 'notes']
DEFAULT_PATH = HERE / 'data' / 'fill_log.csv'


def compute_slippage(side, qty, intended_price, real_fill_price):
    """(slippage_rs_total, slippage_bps) positive = worse."""
    side = str(side).upper()
    diff = float(real_fill_price) - float(intended_price)
    if side == 'SELL':
        diff = -diff
    elif side != 'BUY':
        raise ValueError('side must be BUY or SELL')
    bps = diff / float(intended_price) * 10000.0
    return round(diff * int(qty), 2), round(bps, 2)


def make_fill(date, symbol, side, qty, intended_price,
              real_fill_price, time='', charges_rs=0.0, notes=''):
    if parse_date(date) is None:
        raise ValueError('bad date: %r' % (date,))
    if not base_symbol(symbol or ''):
        raise ValueError('bad symbol: %r' % (symbol,))
    if int(qty) <= 0 or float(intended_price) <= 0 \
            or float(real_fill_price) <= 0:
        raise ValueError('qty and prices must be positive')
    slippage_rs, slippage_bps = compute_slippage(
        side, qty, intended_price, real_fill_price)
    return {'date': parse_date(date).isoformat(),
            'symbol': base_symbol(symbol),
            'side': str(side).upper(), 'qty': int(qty),
            'intended_price': float(intended_price),
            'real_fill_price': float(real_fill_price),
            'time': str(time or ''), 'slippage_rs': slippage_rs,
            'slippage_bps': slippage_bps,
            'charges_rs': float(charges_rs or 0), 'notes': notes or ''}


def append_fill(path, fill):
    """Append one validated fill dict to the CSV (creates header)."""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    exists = path.exists() and path.stat().st_size > 0
    with open(path, 'a', newline='', encoding='utf-8') as fh:
        writer = csv.DictWriter(fh, fieldnames=FIELDS)
        if not exists:
            writer.writeheader()
        writer.writerow({k: fill.get(k, '') for k in FIELDS})
    return fill


def load_fills(path):
    path = Path(path)
    if not path.exists():
        return []
    with open(path, newline='', encoding='utf-8') as fh:
        rows = list(csv.DictReader(fh))
    fills = []
    for row in rows:
        if not row.get('symbol'):
            continue
        fills.append(make_fill(
            row['date'], row['symbol'], row['side'], int(float(
                row['qty'])), float(row['intended_price']),
            float(row['real_fill_price']), row.get('time', ''),
            float(row.get('charges_rs') or 0), row.get('notes', '')))
    return fills


def _round_trip_gaps(fills):
    """Paper-vs-real P&L gap per completed round trip (FIFO per
    symbol): real net P&L minus paper net P&L, charges included
    on the real side only (paper P&L here is gross of charges;
    go_no_go applies full costs separately)."""
    open_buys, gaps = {}, []
    for fill in sorted(fills, key=lambda f: (f['date'], f['time'])):
        sym = fill['symbol']
        if fill['side'] == 'BUY':
            open_buys.setdefault(sym, []).append(dict(fill))
            continue
        remaining = fill['qty']
        while remaining > 0 and open_buys.get(sym):
            buy = open_buys[sym][0]
            qty = min(remaining, buy['qty'])
            paper_pnl = qty * (fill['intended_price']
                               - buy['intended_price'])
            real_pnl = qty * (fill['real_fill_price']
                              - buy['real_fill_price']) \
                - buy['charges_rs'] * qty / buy['qty'] \
                - fill['charges_rs'] * qty / fill['qty']
            gaps.append({'symbol': sym, 'qty': qty,
                         'buy_date': buy['date'],
                         'sell_date': fill['date'],
                         'paper_pnl_rs': round(paper_pnl, 2),
                         'real_pnl_rs': round(real_pnl, 2),
                         'gap_rs': round(real_pnl - paper_pnl, 2)})
            buy['qty'] -= qty
            remaining -= qty
            if buy['qty'] == 0:
                open_buys[sym].pop(0)
    return gaps


def summarise_fills(fills, config=None):
    cfg = load_config(overrides=config)
    limit_pct = float(cfg.get('fill_gap_limit_pct', 0.5))
    if not fills:
        return {'module': 'fill_log', 'rule': 11, 'fills': 0,
                'mean_slippage_bps': None, 'median_slippage_bps': None,
                'mean_slippage_rs': None, 'worst_fill': None,
                'total_charges_rs': 0.0, 'round_trips': [],
                'paper_vs_real_pnl_gap_rs': None,
                'average_fill_gap_pct': None,
                'fill_gap_limit_pct': limit_pct,
                'fill_gap_within_limit': None,
                'unverified': ['no_real_fills_logged'],
                'dashboard_summary': dashboard_summary(
                    'Fill log: no real fills yet', 'unknown',
                    'stage-2 fill-gap check UNVERIFIED')}
    bps = [f['slippage_bps'] for f in fills]
    worst = max(fills, key=lambda f: f['slippage_bps'])
    gaps = _round_trip_gaps(fills)
    avg_gap_pct = statistics.mean(abs(b) for b in bps) / 100.0
    return {
        'module': 'fill_log', 'rule': 11, 'fills': len(fills),
        'mean_slippage_bps': round(statistics.mean(bps), 2),
        'median_slippage_bps': round(statistics.median(bps), 2),
        'mean_slippage_rs': round(statistics.mean(
            f['slippage_rs'] for f in fills), 2),
        'total_slippage_rs': round(sum(
            f['slippage_rs'] for f in fills), 2),
        'worst_fill': worst,
        'total_charges_rs': round(sum(
            f['charges_rs'] for f in fills), 2),
        'round_trips': gaps,
        'paper_vs_real_pnl_gap_rs': round(sum(
            g['gap_rs'] for g in gaps), 2) if gaps else None,
        'average_fill_gap_pct': round(avg_gap_pct, 4),
        'fill_gap_limit_pct': limit_pct,
        'fill_gap_within_limit': avg_gap_pct <= limit_pct,
        'unverified': [] if gaps else ['no_completed_round_trip'],
        'dashboard_summary': dashboard_summary(
            'Fill log: %d fills, avg gap %.3f%% (limit %.1f%%)'
            % (len(fills), avg_gap_pct, limit_pct),
            'ok' if avg_gap_pct <= limit_pct else 'blocked'),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rule 11 fill log')
    ap.add_argument('--path', default=str(DEFAULT_PATH))
    sub = ap.add_subparsers(dest='cmd', required=True)
    add = sub.add_parser('add')
    add.add_argument('--date', required=True)
    add.add_argument('--symbol', required=True)
    add.add_argument('--side', required=True, choices=['BUY', 'SELL'])
    add.add_argument('--qty', required=True, type=int)
    add.add_argument('--intended-price', required=True, type=float)
    add.add_argument('--real-fill-price', required=True, type=float)
    add.add_argument('--time', default='')
    add.add_argument('--charges-rs', type=float, default=0.0)
    add.add_argument('--notes', default='')
    sub.add_parser('summary')
    sub.add_parser('list')
    args = ap.parse_args(argv)
    if args.cmd == 'add':
        fill = make_fill(args.date, args.symbol, args.side, args.qty,
                         args.intended_price, args.real_fill_price,
                         args.time, args.charges_rs, args.notes)
        append_fill(args.path, fill)
        return cli_json({'appended': fill,
                         'summary': summarise_fills(
                             load_fills(args.path))})
    fills = load_fills(args.path)
    if args.cmd == 'list':
        return cli_json({'fills': fills})
    return cli_json(summarise_fills(fills))


if __name__ == '__main__':
    raise SystemExit(main())
