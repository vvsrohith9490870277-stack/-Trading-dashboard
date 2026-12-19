"""Deterministic portfolio replay for the shadow sleeve.

Entry: next session open after the signal date, slipped adversely; skipped
on >1.5% gap above the signal reference/max-entry, on sizing rejection, on
slot/sector/risk/cooldown/drawdown-pause allocation, or insufficient cash.
Exits: stop intraday with gap-through fill ``min(stop, open) - slippage``;
target intraday; strategy EOD rules exit at that close (fixture convention,
documented -- a live shadow would exit next open); trailing stops update at
EOD.  Integer shares only.  Fixture replay is a smoke test of mechanics,
never real-history proof; real archive replay waits for post-1-Jan export.
"""
from __future__ import annotations

from .charges import round_trip_charges
from .config import CONFIG, SleeveConfig
from .guards import candidate_rejections, gap_skip
from .indicators import rsi, sma
from .metrics import summarise
from .ranking import allocate
from .sizing import size_position


def _eod_exit_reason(strategy, pos, bar, bars_so_far, day_index):
    """day_index is 1-based sessions held including today."""
    r_now = (bar.close - pos["entry"]) / pos["per_share_risk"]
    if strategy == "S15K-A":
        if day_index >= 20:
            return "time_stop_day20"
        if day_index >= 15 and pos["max_r_close"] < 1.0:
            return "not_plus1r_by_day15"
        if day_index > 10:
            s20 = sma([b.close for b in bars_so_far], 20)
            if s20 and bar.close < s20:
                return "close_below_sma20_after_day10"
    elif strategy == "S15K-B":
        if day_index >= 20:
            return "time_stop_day20"
        r = rsi([b.close for b in bars_so_far], 14)
        if r is not None and r > 70:
            return "rsi_above_70"
        if day_index >= 15 and r_now < 1.0:
            return "below_plus1r_day15"
        if day_index > 5:
            s10 = sma([b.close for b in bars_so_far], 10)
            if s10 and bar.close < s10:
                return "close_below_sma10_after_day5"
    elif strategy == "S15K-C":
        if day_index >= 20:
            return "review_day20_exit"
    return None


def _update_trail(strategy, pos, bar):
    r_close = (bar.close - pos["entry"]) / pos["per_share_risk"]
    pos["max_r_close"] = max(pos["max_r_close"], r_close)
    pos["highest_close"] = max(pos["highest_close"], bar.close)
    if strategy == "S15K-A" and pos["max_r_close"] >= 1.5:
        pos["stop"] = max(pos["stop"], pos["highest_close"] - 2.5 * pos["atr"])
    if strategy == "S15K-C" and pos["max_r_close"] >= 2.0:
        pos["stop"] = max(pos["stop"], pos["highest_close"] - 3.0 * pos["atr"])


def replay(bars_by_symbol, signals, broker="groww_angel",
           config: SleeveConfig = CONFIG, slippage_bps=None):
    """signals: dicts with date/symbol/sector/strategy/score/reference_price/
    max_entry/raw_stop/target/atr/regime plus guard fields (see guards.py)
    and optional sessions_since_stop.  Returns dict with trades, skipped,
    equity_curve, metrics, broker."""
    slip = config.default_slippage_bps if slippage_bps is None else slippage_bps
    slip_frac = slip / 10_000.0
    dates = sorted({b.date for bars in bars_by_symbol.values() for b in bars})
    bar_on = {sym: {b.date: b for b in bars} for sym, bars in bars_by_symbol.items()}
    history = {sym: sorted(bars, key=lambda b: b.date)
               for sym, bars in bars_by_symbol.items()}
    signals_by_date = {}
    for sig in signals:
        signals_by_date.setdefault(sig["date"], []).append(sig)

    cash = config.sleeve_capital_inr
    peak_equity = cash
    open_pos = {}          # symbol -> position dict
    pending = []           # accepted signals awaiting next-session entry
    trades, skipped, equity_curve = [], [], []
    last_stop_index = {}   # symbol -> session index of last stop exit

    def close_position(pos, exit_price, date, reason, day_index):
        nonlocal cash
        charges = round_trip_charges(broker, pos["qty"], pos["entry"], exit_price)
        gross = pos["qty"] * (exit_price - pos["entry"])
        net = gross - charges.total
        cash += pos["qty"] * exit_price - charges.total
        trades.append({
            "symbol": pos["symbol"], "strategy": pos["strategy"],
            "sector": pos["sector"], "entry_date": pos["entry_date"],
            "exit_date": date, "qty": pos["qty"], "entry": round(pos["entry"], 4),
            "exit": round(exit_price, 4), "exit_reason": reason,
            "gross_pnl": round(gross, 2), "charges": charges.total,
            "net_pnl": round(net, 2),
            "r_multiple": round(net / pos["risk_inr"], 4) if pos["risk_inr"] else 0.0,
            "buy_turnover": pos["qty"] * pos["entry"],
            "mae_pct": round(pos["mae_pct"], 4), "mfe_pct": round(pos["mfe_pct"], 4),
            "holding_sessions": day_index,
        })
        if reason.startswith("stop"):
            last_stop_index[pos["symbol"]] = dates.index(date)

    for idx, date in enumerate(dates):
        # 1) Entries from yesterday's accepted signals at today's open.
        still_pending = []
        for sig in pending:
            bar = bar_on.get(sig["symbol"], {}).get(date)
            if bar is None:
                still_pending.append(sig)
                continue
            if gap_skip(bar.open, sig["reference_price"], config) or \
                    bar.open > sig["max_entry"]:
                skipped.append((sig["symbol"], date, "gap_skip_1.5pct"))
                continue
            entry = bar.open * (1.0 + slip_frac)
            # Re-anchor stop distance to actual entry, preserving raw offset.
            raw_stop = entry - (sig["reference_price"] - sig["raw_stop"]) \
                if sig["strategy"] != "S15K-A" else sig["raw_stop"]
            sizing = size_position(entry, raw_stop, config)
            if not sizing.ok:
                skipped.append((sig["symbol"], date, sizing.reasons[-1]))
                continue
            if sizing.ticket_inr > cash:
                skipped.append((sig["symbol"], date, "insufficient_cash"))
                continue
            cash -= sizing.ticket_inr
            open_pos[sig["symbol"]] = {
                "symbol": sig["symbol"], "sector": sig["sector"],
                "strategy": sig["strategy"], "qty": sizing.qty, "entry": entry,
                "entry_date": date, "entry_index": idx, "stop": sizing.stop,
                "target": sig.get("target"), "atr": sig["atr"],
                "per_share_risk": entry - sizing.stop, "risk_inr": sizing.risk_inr,
                "highest_close": bar.close, "max_r_close": 0.0,
                "mae_pct": 0.0, "mfe_pct": 0.0,
            }
        pending = still_pending

        # 2) Exits / marks for open positions.
        for symbol in list(open_pos):
            pos = open_pos[symbol]
            bar = bar_on.get(symbol, {}).get(date)
            if bar is None:
                continue
            day_index = idx - pos["entry_index"] + 1
            pos["mae_pct"] = min(pos["mae_pct"],
                                 (bar.low / pos["entry"] - 1.0) * 100.0)
            pos["mfe_pct"] = max(pos["mfe_pct"],
                                 (bar.high / pos["entry"] - 1.0) * 100.0)
            if bar.low <= pos["stop"]:
                fill = min(pos["stop"], bar.open) * (1.0 - slip_frac)
                close_position(pos, fill, date, "stop_gap_through"
                               if bar.open < pos["stop"] else "stop", day_index)
                del open_pos[symbol]
                continue
            if pos["target"] and bar.high >= pos["target"]:
                fill = max(pos["target"], bar.open) * (1.0 - slip_frac) \
                    if bar.open > pos["target"] else pos["target"] * (1.0 - slip_frac)
                close_position(pos, fill, date, "target", day_index)
                del open_pos[symbol]
                continue
            bars_so_far = [b for b in history[symbol] if b.date <= date]
            reason = _eod_exit_reason(pos["strategy"], pos, bar, bars_so_far, day_index)
            if reason:
                close_position(pos, bar.close * (1.0 - slip_frac), date, reason,
                               day_index)
                del open_pos[symbol]
                continue
            _update_trail(pos["strategy"], pos, bar)

        # 3) Today's signals: guards, then allocation for tomorrow's entry.
        todays = signals_by_date.get(date, [])
        if todays:
            equity_now = cash + sum(
                p["qty"] * bar_on[p["symbol"]][date].close
                for p in open_pos.values() if date in bar_on.get(p["symbol"], {}))
            peak_equity = max(peak_equity, equity_now)
            drawdown = peak_equity - equity_now
            candidates = []
            for sig in todays:
                rejections = candidate_rejections(sig, config)
                if rejections:
                    skipped.append((sig["symbol"], date, rejections[0]))
                    continue
                est = size_position(sig["reference_price"], sig["raw_stop"], config)
                cand = {**sig, "risk_inr": est.risk_inr if est.ok else 0.0}
                if sig["symbol"] in last_stop_index:
                    cand["sessions_since_stop"] = idx - last_stop_index[sig["symbol"]]
                candidates.append(cand)
            regime = todays[0].get("regime", "unclassified")
            accepted, rejected = allocate(
                candidates, regime,
                open_positions=[{"symbol": p["symbol"], "sector": p["sector"],
                                 "risk_inr": p["risk_inr"]}
                                for p in open_pos.values()] +
                               [{"symbol": s["symbol"], "sector": s["sector"],
                                 "risk_inr": s.get("risk_inr", 0.0)} for s in pending],
                sleeve_drawdown_inr=drawdown, config=config)
            pending.extend(accepted)
            skipped.extend((c["symbol"], date, r) for c, r in rejected)

        equity = cash + sum(
            p["qty"] * bar_on[p["symbol"]][date].close
            for p in open_pos.values() if date in bar_on.get(p["symbol"], {}))
        peak_equity = max(peak_equity, equity)
        equity_curve.append(round(equity, 2))

    # Force-close anything still open at the last available close.
    if dates:
        for symbol in list(open_pos):
            pos = open_pos[symbol]
            last_bar = history[symbol][-1]
            close_position(pos, last_bar.close * (1.0 - slip_frac), last_bar.date,
                           "replay_end_close",
                           dates.index(last_bar.date) - pos["entry_index"] + 1)
            del open_pos[symbol]
        if equity_curve:
            equity_curve[-1] = round(cash, 2)

    return {"broker": broker, "trades": trades, "skipped": skipped,
            "equity_curve": equity_curve, "final_cash": round(cash, 2),
            "metrics": summarise(trades, equity_curve, config.sleeve_capital_inr)}


def replay_all_brokers(bars_by_symbol, signals, config: SleeveConfig = CONFIG,
                       slippage_bps=None):
    """Net P&L per broker for the same signals (VVS: Groww/Angel or Fyers;
    Upstox included for comparison)."""
    return {broker: replay(bars_by_symbol, signals, broker, config, slippage_bps)
            for broker in ("groww_angel", "fyers", "upstox")}
