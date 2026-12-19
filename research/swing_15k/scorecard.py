"""Walk-forward replay scorecard + VVS go-live gate (SM-6, W53).

Grades trade logs (from ``research.swing_15k.replay`` or an exported
shadow/Track-A trade table) per strategy, per entry regime and per broker
against VVS's exact go-live bar.  Deterministic: the bootstrap drawdown
stress test is seeded (default ``seed=42``, ``n=1000``).

Conventions (pre-registered here so Grok review can challenge them):
  * Input trades carry UNSLIPPED entry/exit prices; this module applies
    broker charges (``charges.round_trip_charges``) and slippage
    (``slippage_bps`` of buy+sell turnover) itself.  Do not feed it trades
    whose fill prices were already slipped, or slippage double-counts.
  * ``gross_pnl`` per trade is ``qty * (exit - entry)`` unless supplied.
  * Charge drag = total broker charges / sum of POSITIVE gross trade
    P&Ls ("gross profit").  With no gross profit the drag is ``None``
    and Gate 3 fails closed.
  * Equity: caller-supplied daily series when available (Sharpe/Sortino/
    drawdown are then daily).  Otherwise a step curve of cumulative net
    P&L by exit date is derived and labelled ``derived_from_trades``;
    its Sharpe/Sortino are per-trade, not daily -- never compare the two.
  * CAGR uses the equity-series span (or first entry to last exit) in
    calendar years; ``None`` when the span is not positive.
  * Regime is the ENTRY regime, normalised to upper case; missing regime
    buckets as ``UNKNOWN`` (never silently counted as a safe regime).
"""
from __future__ import annotations

import math
import random
import statistics
from datetime import date

from .charges import delivery_charges
from .config import CONFIG

REGIMES = ("BULL", "PULLBACK", "CHOPPY", "BEAR")
BROKER_PRESETS = ("groww_angel", "fyers", "upstox")
# CLI/user aliases -> charge preset.  Groww and Angel share one preset.
BROKER_ALIASES = {"groww": "groww_angel", "angel": "groww_angel",
                  "groww_angel": "groww_angel", "fyers": "fyers",
                  "upstox": "upstox"}

GO_LIVE_MAX_DRAWDOWN_INR = 1_500.0     # VVS sleeve pause threshold
GO_LIVE_MAX_CHARGE_DRAG_PCT = 25.0     # of gross profit
GO_LIVE_MIN_CLOSED_TRADES = 15
GO_LIVE_SLIPPAGE_BPS = 15.0


def normalise_broker(broker: str) -> str:
    preset = BROKER_ALIASES.get(str(broker).strip().lower())
    if preset is None:
        raise ValueError(f"unknown broker: {broker!r}")
    return preset


def _parse_date(value):
    if value is None:
        return None
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def enrich_trade(trade: dict, broker: str, slippage_bps: float) -> dict:
    """Return a copy with broker charges/slippage/net applied."""
    preset = normalise_broker(broker)
    qty = float(trade.get("qty") or 0)
    entry = float(trade.get("entry", trade.get("entry_price")) or 0)
    exit_price = float(trade.get("exit", trade.get("exit_price")) or 0)
    gross = trade.get("gross_pnl", trade.get("gross_pnl_inr"))
    if gross is None:
        gross = qty * (exit_price - entry)
    buy_turnover = float(trade.get("buy_turnover") or qty * entry)
    sell_turnover = float(trade.get("sell_turnover") or qty * exit_price)
    if buy_turnover > 0 or sell_turnover > 0:
        charges = delivery_charges(preset, buy_turnover, sell_turnover).total
    else:
        charges = float(trade.get("charges") or 0.0)
    slippage = (buy_turnover + sell_turnover) * slippage_bps / 10_000.0
    net = float(gross) - charges - slippage
    risk = trade.get("risk_inr")
    r_multiple = trade.get("r_multiple")
    if r_multiple is None and risk:
        r_multiple = net / float(risk)
    holding = trade.get("holding_sessions", trade.get("holding_days"))
    if holding is None:
        start, end = _parse_date(trade.get("entry_date")), _parse_date(
            trade.get("exit_date"))
        holding = (end - start).days if start and end else 0
    regime = str(trade.get("regime") or "UNKNOWN").strip().upper()
    return {**trade, "broker": preset, "gross_pnl": round(float(gross), 2),
            "charges": round(charges, 2),
            "slippage_inr": round(slippage, 2),
            "net_pnl": round(net, 2),
            "buy_turnover": round(buy_turnover, 2),
            "sell_turnover": round(sell_turnover, 2),
            "turnover": round(buy_turnover + sell_turnover, 2),
            "r_multiple": round(float(r_multiple), 4)
            if r_multiple is not None else None,
            "holding_days": float(holding or 0), "regime": regime}


def _equity_points(equity_series, trades, starting_capital):
    """Return ([(date|None, equity)], source_label)."""
    if equity_series:
        points = []
        for item in equity_series:
            if isinstance(item, (tuple, list)):
                points.append((_parse_date(item[0]), float(item[1])))
            elif isinstance(item, dict):
                points.append((_parse_date(item.get("date")),
                               float(item["equity"])))
            else:
                points.append((None, float(item)))
        return points, "supplied_daily"
    points = [(None, float(starting_capital))]
    equity = float(starting_capital)
    for trade in sorted(trades, key=lambda t: str(t.get("exit_date") or "")):
        equity += trade["net_pnl"]
        points.append((_parse_date(trade.get("exit_date")), round(equity, 2)))
    return points, "derived_from_trades"


def _max_drawdown(values):
    peak, worst_inr, worst_pct = None, 0.0, 0.0
    for value in values:
        peak = value if peak is None else max(peak, value)
        dd = peak - value
        if dd > worst_inr:
            worst_inr = dd
            worst_pct = dd / peak * 100.0 if peak else 0.0
    return worst_inr, worst_pct


def compute_metrics(trades, equity_series=None,
                    starting_capital: float = CONFIG.sleeve_capital_inr,
                    broker: str = "groww_angel",
                    slippage_bps: float = GO_LIVE_SLIPPAGE_BPS) -> dict:
    """Overall metrics for one trade log under one broker/slippage."""
    enriched = [enrich_trade(t, broker, slippage_bps) for t in trades]
    points, equity_source = _equity_points(equity_series, enriched,
                                           starting_capital)
    values = [v for _, v in points]
    net = sum(t["net_pnl"] for t in enriched)
    gross_profit = sum(t["gross_pnl"] for t in enriched if t["gross_pnl"] > 0)
    charges = sum(t["charges"] for t in enriched)
    wins = [t for t in enriched if t["net_pnl"] > 0]
    gross_win = sum(t["net_pnl"] for t in wins)
    gross_loss = -sum(t["net_pnl"] for t in enriched if t["net_pnl"] < 0)
    dd_inr, dd_pct = _max_drawdown(values or [starting_capital])
    returns = [(b / a - 1.0) for a, b in zip(values, values[1:]) if a]
    sharpe = sortino = None
    if len(returns) >= 2 and statistics.pstdev(returns) > 0:
        sharpe = statistics.mean(returns) / statistics.pstdev(returns) \
            * math.sqrt(252)
    if returns:
        downside = [min(0.0, r) for r in returns]
        if any(d < 0 for d in downside):
            dev = math.sqrt(sum(d * d for d in downside) / len(downside))
            if dev > 0:
                sortino = statistics.mean(returns) / dev * math.sqrt(252)
    dated = [d for d, _ in points if d]
    if len(dated) < 2 or max(dated) == min(dated):
        entry_dates = [_parse_date(t.get("entry_date")) for t in enriched]
        exit_dates = [_parse_date(t.get("exit_date")) for t in enriched]
        dated = [d for d in entry_dates + exit_dates if d]
    years = ((max(dated) - min(dated)).days / 365.25) if len(dated) >= 2 else 0
    end_equity = values[-1] if values else starting_capital
    cagr = None
    if years >= 30 / 365.25 and starting_capital > 0 and end_equity > 0:
        cagr = ((end_equity / starting_capital) ** (1.0 / years) - 1.0) * 100.0
    r_values = [t["r_multiple"] for t in enriched if t["r_multiple"] is not None]
    n = len(enriched)
    return {
        "broker": normalise_broker(broker),
        "slippage_bps": slippage_bps,
        "starting_capital_inr": starting_capital,
        "closed_trades": n,
        "net_pnl_inr": round(net, 2),
        "net_pnl_pct": round(net / starting_capital * 100.0, 4)
        if starting_capital else 0.0,
        "gross_profit_inr": round(gross_profit, 2),
        "total_charges_inr": round(charges, 2),
        "total_slippage_inr": round(sum(t["slippage_inr"] for t in enriched), 2),
        "charge_drag_pct_of_gross_profit":
            round(charges / gross_profit * 100.0, 4) if gross_profit > 0 else None,
        "cagr_pct": round(cagr, 4) if cagr is not None else None,
        "sharpe_annualised": round(sharpe, 4) if sharpe is not None else None,
        "sortino_annualised": round(sortino, 4) if sortino is not None else None,
        "calmar": round(cagr / dd_pct, 4)
        if cagr is not None and dd_pct else None,
        "max_drawdown_inr": round(dd_inr, 2),
        "max_drawdown_pct": round(dd_pct, 4),
        "win_rate_pct": round(len(wins) / n * 100.0, 2) if n else 0.0,
        "profit_factor": round(gross_win / gross_loss, 4) if gross_loss else None,
        "expectancy_inr": round(net / n, 2) if n else 0.0,
        "expectancy_r": round(sum(r_values) / len(r_values), 4)
        if r_values else None,
        "avg_holding_days": round(
            sum(t["holding_days"] for t in enriched) / n, 2) if n else 0.0,
        "total_turnover_inr": round(sum(t["turnover"] for t in enriched), 2),
        "equity_source": equity_source,
        "end_equity_inr": round(end_equity, 2),
    }


def bootstrap_drawdown(trades, starting_capital: float = CONFIG.sleeve_capital_inr,
                       broker: str = "groww_angel",
                       slippage_bps: float = GO_LIVE_SLIPPAGE_BPS,
                       seed: int = 42, n: int = 1000) -> dict:
    """Trade-order reshuffle stress: 95th-percentile max drawdown (Rs).

    Deterministic for a given seed.  Reshuffling only reorders realised
    trade P&Ls; it is a sequencing stress test, not a return forecast.
    """
    nets = [enrich_trade(t, broker, slippage_bps)["net_pnl"] for t in trades]
    if not nets or n <= 0:
        return {"seed": seed, "n": n, "p95_max_drawdown_inr": 0.0,
                "median_max_drawdown_inr": 0.0, "worst_max_drawdown_inr": 0.0}
    rng = random.Random(seed)
    drawdowns = []
    for _ in range(n):
        order = nets[:]
        rng.shuffle(order)
        equity, peak, worst = float(starting_capital), float(starting_capital), 0.0
        for pnl in order:
            equity += pnl
            peak = max(peak, equity)
            worst = max(worst, peak - equity)
        drawdowns.append(worst)
    drawdowns.sort()
    p95 = drawdowns[min(n - 1, math.ceil(0.95 * n) - 1)]
    return {"seed": seed, "n": n,
            "p95_max_drawdown_inr": round(p95, 2),
            "median_max_drawdown_inr": round(drawdowns[n // 2], 2),
            "worst_max_drawdown_inr": round(drawdowns[-1], 2)}


def go_live_verdict(metrics: dict, trades) -> dict:
    """VVS's 5-gate bar.  FAIL reasons are exact; never passes thin data."""
    regimes = [str(t.get("regime") or "UNKNOWN").strip().upper() for t in trades]
    forbidden = sum(1 for r in regimes if r in ("BEAR", "CHOPPY"))
    drag = metrics.get("charge_drag_pct_of_gross_profit")
    gates = [
        {"gate": 1, "name": "positive_net_after_charges_and_15bps_slippage",
         "pass": metrics["net_pnl_inr"] > 0,
         "detail": f"net_pnl_inr={metrics['net_pnl_inr']}"},
        {"gate": 2, "name": "max_drawdown_below_1500_inr",
         "pass": metrics["max_drawdown_inr"] < GO_LIVE_MAX_DRAWDOWN_INR,
         "detail": f"max_drawdown_inr={metrics['max_drawdown_inr']}"},
        {"gate": 3, "name": "charge_drag_below_25pct_of_gross_profit",
         "pass": drag is not None and drag < GO_LIVE_MAX_CHARGE_DRAG_PCT,
         "detail": f"charge_drag_pct_of_gross_profit={drag}"},
        {"gate": 4, "name": "zero_bear_or_choppy_entries",
         "pass": forbidden == 0,
         "detail": f"bear_or_choppy_entries={forbidden}"},
        {"gate": 5, "name": "minimum_15_closed_trades",
         "pass": metrics["closed_trades"] >= GO_LIVE_MIN_CLOSED_TRADES,
         "detail": f"closed_trades={metrics['closed_trades']}"},
    ]
    reasons = []
    for gate in gates:
        if not gate["pass"]:
            reasons.append("INSUFFICIENT_SAMPLE" if gate["gate"] == 5
                           else gate["name"])
    return {"verdict": "PASS" if not reasons else "FAIL",
            "reasons": reasons, "gates": gates}


def scorecard(trades_by_strategy: dict, equity_by_strategy: dict | None = None,
              brokers=BROKER_PRESETS,
              starting_capital: float = CONFIG.sleeve_capital_inr,
              slippage_bps: float = GO_LIVE_SLIPPAGE_BPS,
              bootstrap_seed: int = 42, bootstrap_n: int = 1000) -> dict:
    """Per-strategy x per-broker metrics, regime slices, bootstrap, verdict.

    A pooled ``COMBINED`` sleeve entry is added when more than one strategy
    is supplied (its equity is derived from pooled trades unless supplied
    under the ``COMBINED`` key).
    """
    equity_by_strategy = equity_by_strategy or {}
    groups = dict(trades_by_strategy)
    if len(groups) > 1 and "COMBINED" not in groups:
        # Combined sleeve pools the S15K strategies only, never Track A.
        sleeve = {k: v for k, v in trades_by_strategy.items()
                  if k.startswith("S15K")}
        pool = sleeve or trades_by_strategy
        groups["COMBINED"] = [t for trades in pool.values() for t in trades]
    out = {}
    for strategy, trades in groups.items():
        out[strategy] = {}
        for broker in brokers:
            preset = normalise_broker(broker)
            metrics = compute_metrics(
                trades, equity_by_strategy.get(strategy), starting_capital,
                preset, slippage_bps)
            regime_slices = {}
            for regime in REGIMES + ("UNKNOWN",):
                subset = [t for t in trades
                          if str(t.get("regime") or "UNKNOWN").strip().upper()
                          == regime]
                if subset:
                    regime_slices[regime] = compute_metrics(
                        subset, None, starting_capital, preset, slippage_bps)
            out[strategy][preset] = {
                "metrics": metrics,
                "regimes": regime_slices,
                "bootstrap_drawdown": bootstrap_drawdown(
                    trades, starting_capital, preset, slippage_bps,
                    bootstrap_seed, bootstrap_n),
                "go_live": go_live_verdict(metrics, trades),
            }
    return out
