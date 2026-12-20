"""Window metrics, monthly equity, regime/yearly breakdowns and the
canonical summary hash.

Honesty rules baked in:
- profit_factor is None when gross_loss == 0 (never Infinity/NaN);
- Sharpe/Sortino are None with fewer than config.sharpe_min_months
  monthly returns;
- max drawdown is reported close-to-close AND intrabar, with
  peak/trough dates;
- the summary hash is canonical (sorted keys, fixed float precision)
  so Primary (Junior) and Failover (Grok) produce byte-identical
  hashes for identical inputs.
"""
import hashlib
import json
import math
import statistics
from collections import defaultdict

from .config import DEFAULT_CONFIG, REGIMES
from .windows import slice_equity, slice_trades, window_start


def _round(value, precision):
    if value is None:
        return None
    if isinstance(value, float):
        if not math.isfinite(value):
            raise ValueError('non-finite metric must never publish')
        return round(value, precision)
    return value


def canonical_hash(payload, config=DEFAULT_CONFIG):
    """SHA-256 of canonical JSON: sorted keys, rounded floats."""
    def clean(value):
        if isinstance(value, dict):
            return {k: clean(value[k]) for k in sorted(value)}
        if isinstance(value, (list, tuple)):
            return [clean(v) for v in value]
        if isinstance(value, float):
            return _round(value, config.hash_float_precision)
        return value
    text = json.dumps(clean(payload), sort_keys=True,
                      separators=(',', ':'))
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def monthly_equity(equity, benchmark_by_month=None):
    """Month-end equity + drawdown rows for backtest_equity_monthly.

    ``equity`` is [(date, close_equity, intra_equity)] ascending.
    Drawdown is close-equity vs its running peak (<= 0 fraction).
    """
    benchmark_by_month = benchmark_by_month or {}
    month_end = {}
    for day, close_eq, _intra in equity:
        month_end[day[:7]] = close_eq  # last point in month wins
    rows = []
    peak = None
    for month in sorted(month_end):
        value = month_end[month]
        peak = value if peak is None else max(peak, value)
        drawdown = value / peak - 1.0 if peak else 0.0
        rows.append({'month': month, 'equity': value,
                     'drawdown': drawdown,
                     'benchmark': benchmark_by_month.get(month)})
    return rows


def _monthly_returns(equity):
    rows = monthly_equity(equity)
    returns = []
    for prev, cur in zip(rows, rows[1:]):
        if prev['equity'] > 0:
            returns.append(cur['equity'] / prev['equity'] - 1.0)
    return returns


def sharpe_ratio(equity, risk_free, config=DEFAULT_CONFIG):
    """TradingView-style monthly Sharpe, annualised by sqrt(12).

    None when there are fewer than config.sharpe_min_months monthly
    returns or volatility is zero.  Note: exact TradingView
    annualisation is still unverified (W54 research addendum); the
    convention used here is stated, not hidden.
    """
    returns = _monthly_returns(equity)
    if len(returns) < config.sharpe_min_months:
        return None
    std = statistics.pstdev(returns)
    if std == 0:
        return None
    excess = [r - risk_free / 12.0 for r in returns]
    return statistics.mean(excess) / std * math.sqrt(12)


def sortino_ratio(equity, risk_free, config=DEFAULT_CONFIG):
    returns = _monthly_returns(equity)
    if len(returns) < config.sharpe_min_months:
        return None
    downside = [min(0.0, r - risk_free / 12.0) for r in returns]
    deviation = math.sqrt(
        sum(d * d for d in downside) / len(downside))
    if deviation == 0:
        return None
    excess_mean = statistics.mean(returns) - risk_free / 12.0
    return excess_mean / deviation * math.sqrt(12)


def max_drawdown(equity, intra=False):
    """(max_dd_fraction <= 0, peak_date, trough_date)."""
    peak_value = None
    peak_date = None
    worst = (0.0, None, None)
    for day, close_eq, intra_eq in equity:
        value = intra_eq if intra else close_eq
        if peak_value is None or close_eq > peak_value:
            peak_value = close_eq
            peak_date = day
        if peak_value and peak_value > 0:
            dd = value / peak_value - 1.0
            if dd < worst[0]:
                worst = (dd, peak_date, day)
    return worst


def _regime_breakdown(trades, regime_by_date):
    # Contract: exactly BULL/PULLBACK/CHOPPY/BEAR, each
    # {trades, win_pct, net_pnl}.  Unclassified/missing regime days
    # are excluded, never dumped into UNKNOWN (fail-closed honesty:
    # regime counts may sum below closed_trades, never above).
    breakdown = {regime: {'trades': 0, 'win_pct': None,
                          'net_pnl': 0.0, '_wins': 0}
                 for regime in REGIMES}
    for trade in trades:
        regime = str((regime_by_date or {}).get(
            trade.exit_date) or '').upper()
        if regime not in breakdown:
            continue
        bucket = breakdown[regime]
        bucket['trades'] += 1
        bucket['net_pnl'] += trade.net_pnl
        if trade.net_pnl > 0:
            bucket['_wins'] += 1
    for bucket in breakdown.values():
        wins = bucket.pop('_wins')
        bucket['win_pct'] = (100.0 * wins / bucket['trades']
                             if bucket['trades'] else None)
    return breakdown


def regime_by_date_from_index(index_bars):
    """Actual Nifty regime history from [(date, close)] index bars.

    Index-only rules (breadth unavailable in local warehouse):
    BEAR close<SMA200 and SMA200 slope20<=0; BULL close>SMA50>SMA200
    and slope>=0; PULLBACK close<SMA50 and close>SMA200; else CHOPPY.
    Days without 220 sessions of history are omitted (unclassified).
    """
    ordered = sorted(index_bars)
    closes = [c for _d, c in ordered]
    result = {}
    for i, (day, close) in enumerate(ordered):
        if i < 219 or close is None or close <= 0:
            continue
        sma50 = sum(closes[i - 49:i + 1]) / 50.0
        sma200 = sum(closes[i - 199:i + 1]) / 200.0
        sma200_prev = sum(closes[i - 219:i - 19]) / 200.0
        slope = sma200 / sma200_prev - 1.0 if sma200_prev > 0 else 0.0
        if close < sma200 and slope <= 0:
            regime = 'BEAR'
        elif close > sma50 > sma200 and slope >= 0:
            regime = 'BULL'
        elif close < sma50 and close > sma200:
            regime = 'PULLBACK'
        else:
            regime = 'CHOPPY'
        result[day] = regime
    return result


def benchmark_by_month_scaled(index_bars, initial_capital):
    """Month-end benchmark in rupees scaled to initial_capital.

    First index close maps to initial_capital so benchmark plots on
    the same axis as equity (never raw Nifty points).
    """
    ordered = sorted(index_bars)
    if not ordered or not initial_capital:
        return {}
    base = ordered[0][1]
    if base is None or base <= 0:
        return {}
    by_month = {}
    for day, close in ordered:
        if close is not None and close > 0:
            by_month[day[:7]] = initial_capital * close / base
    return by_month


def _yearly_breakdown(trades, config=DEFAULT_CONFIG):
    # Contract: {"2025": return_pct, ...} numeric percent of
    # initial_capital, matching the UI yearly bars.
    yearly = defaultdict(float)
    for trade in trades:
        yearly[trade.exit_date[:4]] += trade.net_pnl
    return {year: 100.0 * pnl / config.initial_capital
            for year, pnl in sorted(yearly.items())}


def window_metrics(trades, equity, end_date, window,
                   config=DEFAULT_CONFIG, benchmark_return=None,
                   regime_by_date=None, exposure_pct=None):
    """One backtest_windows row (dict) for ``window``.

    Trades slice by exit date; equity slices by date and rebases
    implicitly through returns/drawdown fractions.
    """
    closed = slice_trades(trades, end_date, window)
    points = slice_equity(equity, end_date, window)
    wins = [t for t in closed if t.net_pnl > 0]
    losses = [t for t in closed if t.net_pnl < 0]
    def _gross(t):
        return t.gross_pnl if t.gross_pnl is not None \
            else t.net_pnl + t.charges
    # Pure gross sorting: a gross win whose charges exceed it is a
    # net loss but still belongs in gross_profit, never gross_loss.
    gross_vals = [_gross(t) for t in closed]
    gross_wins = [g for g in gross_vals if g > 0]
    gross_losses = [g for g in gross_vals if g < 0]
    gross_profit = sum(gross_wins)
    gross_loss = sum(gross_losses)  # <= 0, pre-charge
    net_pnl = sum(t.net_pnl for t in closed)
    charges_total = sum(t.charges for t in closed)
    profit_factor = (gross_profit / abs(gross_loss)
                     if gross_loss != 0 else None)
    dd_close, peak_date, trough_date = max_drawdown(points)
    dd_intra, _p, _t = max_drawdown(points, intra=True)
    cagr = None
    if len(points) >= 2 and points[0][1] > 0 and points[-1][1] > 0:
        from datetime import date
        span_days = (date.fromisoformat(points[-1][0])
                     - date.fromisoformat(points[0][0])).days
        if span_days > 0:
            years = span_days / 365.25
            cagr = (points[-1][1] / points[0][1]) ** (1.0 / years) - 1.0
    calmar = (cagr / abs(dd_close)
              if cagr is not None and dd_close != 0 else None)
    total_return = None
    if len(points) >= 2 and points[0][1] > 0:
        total_return = points[-1][1] / points[0][1] - 1.0
    alpha = (total_return - benchmark_return
             if total_return is not None
             and benchmark_return is not None else None)
    return {
        'window': window,
        'net_pnl': net_pnl,
        'gross_profit': gross_profit,
        'gross_loss': gross_loss,
        'profit_factor': profit_factor,
        'closed_trades': len(closed),
        'win_pct': (100.0 * len(wins) / len(closed)
                    if closed else None),
        'expectancy': net_pnl / len(closed) if closed else None,
        'avg_win': (gross_profit / len(gross_wins)
                    if gross_wins else None),
        'avg_loss': (gross_loss / len(gross_losses)
                     if gross_losses else None),
        'largest_win': max((t.net_pnl for t in closed), default=None),
        'largest_loss': min((t.net_pnl for t in closed), default=None),
        'max_dd_close': dd_close if points else None,
        'max_dd_intra': dd_intra if points else None,
        'max_dd_peak_date': peak_date,
        'max_dd_trough_date': trough_date,
        'cagr': cagr,
        'sharpe': sharpe_ratio(points, config.sharpe_rf, config),
        'sharpe_rf0': sharpe_ratio(points, 0.0, config),
        'sortino': sortino_ratio(points, config.sharpe_rf, config),
        'calmar': calmar,
        'exposure_pct': exposure_pct,
        'avg_bars_held': (sum(t.bars_held for t in closed) / len(closed)
                          if closed else None),
        'charges_total': charges_total,
        'benchmark_return': benchmark_return,
        'alpha': alpha,
        'regime_json': json.dumps(
            _regime_breakdown(closed, regime_by_date), sort_keys=True),
        'yearly_json': json.dumps(_yearly_breakdown(closed, config),
                                  sort_keys=True),
    }


def all_window_metrics(trades, equity, end_date, config=DEFAULT_CONFIG,
                       benchmark_by_window=None, regime_by_date=None,
                       exposure_by_window=None):
    benchmark_by_window = benchmark_by_window or {}
    exposure_by_window = exposure_by_window or {}
    return [window_metrics(
        trades, equity, end_date, window, config,
        benchmark_return=benchmark_by_window.get(window),
        regime_by_date=regime_by_date,
        exposure_pct=exposure_by_window.get(window))
        for window in config.windows]


def summary_hash(run_meta, window_rows, config=DEFAULT_CONFIG):
    """Canonical hash over run identity + window rows.

    Host role and created_at are deliberately excluded: Primary and
    Failover must hash identically for identical inputs.
    """
    identity = {k: run_meta[k] for k in (
        'strategy_id', 'config_hash', 'code_sha', 'data_snapshot_date',
        'universe', 'start_date', 'end_date', 'initial_capital',
        'charges_model', 'slippage_bps') if k in run_meta}
    return canonical_hash({'run': identity, 'windows': window_rows},
                          config)
