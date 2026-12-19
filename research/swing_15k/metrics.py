"""Replay metrics.  Charge drag = total charges / total buy turnover.
Calmar is period return% / max drawdown% (labelled period, not annualised,
for short replays).  Sortino uses daily equity returns, downside deviation
annualised with sqrt(252), risk-free rate 0."""
from __future__ import annotations

import math
import statistics


def max_drawdown(equity):
    peak, worst_inr, worst_pct = None, 0.0, 0.0
    for value in equity:
        peak = value if peak is None else max(peak, value)
        dd = peak - value
        if dd > worst_inr:
            worst_inr = dd
            worst_pct = dd / peak * 100.0 if peak else 0.0
    return worst_inr, worst_pct


def summarise(trades, equity_curve, starting_capital: float) -> dict:
    """Trades: dicts with net_pnl, charges, buy_turnover, r_multiple,
    mae_pct, mfe_pct, holding_sessions."""
    n = len(trades)
    net = sum(t["net_pnl"] for t in trades)
    charges = sum(t["charges"] for t in trades)
    buy_turnover = sum(t["buy_turnover"] for t in trades)
    wins = [t for t in trades if t["net_pnl"] > 0]
    gross_win = sum(t["net_pnl"] for t in wins)
    gross_loss = -sum(t["net_pnl"] for t in trades if t["net_pnl"] < 0)
    dd_inr, dd_pct = max_drawdown(equity_curve or [starting_capital])
    returns = [(b / a - 1.0) for a, b in zip(equity_curve, equity_curve[1:]) if a]
    downside = [min(0.0, r) for r in returns]
    sortino = None
    if returns and any(d < 0 for d in downside):
        dd_dev = math.sqrt(sum(d * d for d in downside) / len(downside))
        if dd_dev > 0:
            sortino = statistics.mean(returns) / dd_dev * math.sqrt(252)
    period_return_pct = net / starting_capital * 100.0 if starting_capital else 0.0
    return {
        "trades": n,
        "net_pnl_inr": round(net, 2),
        "total_charges_inr": round(charges, 2),
        "charge_drag_pct_of_buy_turnover": (round(charges / buy_turnover * 100.0, 4)
                                            if buy_turnover else 0.0),
        "win_rate_pct": round(len(wins) / n * 100.0, 2) if n else 0.0,
        "expectancy_inr": round(net / n, 2) if n else 0.0,
        "expectancy_r": round(sum(t["r_multiple"] for t in trades) / n, 4) if n else 0.0,
        "profit_factor": (round(gross_win / gross_loss, 4) if gross_loss else None),
        "max_drawdown_inr": round(dd_inr, 2),
        "max_drawdown_pct": round(dd_pct, 4),
        "calmar_period": (round(period_return_pct / dd_pct, 4) if dd_pct else None),
        "sortino_annualised": round(sortino, 4) if sortino is not None else None,
        "avg_mae_pct": round(sum(t["mae_pct"] for t in trades) / n, 4) if n else 0.0,
        "avg_mfe_pct": round(sum(t["mfe_pct"] for t in trades) / n, 4) if n else 0.0,
        "avg_holding_sessions": (round(sum(t["holding_sessions"] for t in trades) / n, 2)
                                 if n else 0.0),
    }
