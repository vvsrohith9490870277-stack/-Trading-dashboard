"""Cross-strategy ranking and slot allocation.

Score = 35% setup + 25% RS63 + 20% liquidity/volume + 20% risk efficiency;
threshold >= 70 else cash.  Max 1 position per sector, max 3 slots total,
regime slot cap, total open risk <= Rs500, sleeve drawdown pause at
Rs1,500, single entry only (no pyramiding/averaging: an open symbol is
never re-bought), no re-entry within 5 sessions after a stop.
"""
from __future__ import annotations

from .config import CONFIG, SleeveConfig
from .regime import slot_cap


def composite_score(setup: float, rs63_percentile, liquidity: float,
                    risk_efficiency: float) -> float:
    rs = 0.0 if rs63_percentile is None else max(0.0, min(100.0, rs63_percentile))
    return (0.35 * setup + 0.25 * rs + 0.20 * liquidity
            + 0.20 * risk_efficiency)


def risk_efficiency(stop_distance_pct: float, reward_r=None) -> float:
    """Tighter stop inside the band and higher reward/R score better."""
    base = 100.0 - max(0.0, stop_distance_pct - 3.5) / 3.5 * 60.0
    if reward_r is not None:
        base = 0.6 * base + 0.4 * min(100.0, reward_r / 3.0 * 100.0)
    return max(0.0, min(100.0, base))


def allocate(candidates, regime: str, open_positions=(), sleeve_drawdown_inr: float = 0.0,
             config: SleeveConfig = CONFIG):
    """Candidates: dicts with symbol/sector/score/risk_inr and optional
    sessions_since_stop.  Returns (accepted, rejected[(cand, reason)])."""
    accepted, rejected = [], []
    if sleeve_drawdown_inr >= config.drawdown_pause_inr:
        return [], [(c, "drawdown_pause") for c in candidates]
    cap = min(slot_cap(regime), config.max_open_positions)
    open_symbols = {p["symbol"] for p in open_positions}
    open_sectors = {p["sector"] for p in open_positions}
    open_risk = sum(p.get("risk_inr", 0.0) for p in open_positions)
    slots = cap - len(open_positions)
    for cand in sorted(candidates, key=lambda c: c["score"], reverse=True):
        reason = None
        if cand["score"] < config.score_threshold:
            reason = "score_below_70_cash"
        elif slots <= 0:
            reason = "regime_or_sleeve_slot_cap"
        elif cand["symbol"] in open_symbols or any(
                a["symbol"] == cand["symbol"] for a in accepted):
            reason = "single_entry_symbol_already_open"
        elif cand["sector"] in open_sectors or any(
                a["sector"] == cand["sector"] for a in accepted):
            reason = "sector_cap_1"
        elif (cand.get("sessions_since_stop") is not None
              and cand["sessions_since_stop"] <= config.cooldown_sessions_after_stop):
            reason = "cooldown_after_stop"
        elif open_risk + cand.get("risk_inr", 0.0) > config.max_total_open_risk_inr:
            reason = "max_total_open_risk_500"
        if reason:
            rejected.append((cand, reason))
        else:
            accepted.append(cand)
            slots -= 1
            open_risk += cand.get("risk_inr", 0.0)
    return accepted, rejected
