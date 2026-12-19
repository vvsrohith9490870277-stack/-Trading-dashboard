"""Risk-first sizing: qty = floor(200 / (entry - stop)), ticket capped Rs5,000.

Stop-distance band 3.5%-7.0%: a technical stop closer than 3.5% is widened
to 3.5% (noise guard); a stop farther than 7.0% rejects the trade rather
than clamping inward, which would understate true risk (less-risk profile).
Risk cap is supreme over the Rs3,000 minimum ticket: at a 7% stop the
risk-first ticket is ~Rs2,857 and is flagged ``below_min_ticket`` instead of
adding a share and breaching Rs200 risk.  Ticket therefore ranges
~Rs2,857 (7% stop) to Rs5,000 capped (3.5% stop would be ~Rs5,714 uncapped)
-- never a Rs15,000 single-name position.
"""
from __future__ import annotations

import math
from dataclasses import dataclass

from .config import CONFIG, SleeveConfig


@dataclass(frozen=True)
class Sizing:
    ok: bool
    qty: int
    entry: float
    stop: float
    stop_distance_pct: float
    ticket_inr: float
    risk_inr: float
    reasons: tuple = ()


def size_position(entry: float, raw_stop: float,
                  config: SleeveConfig = CONFIG) -> Sizing:
    if entry <= 0 or raw_stop <= 0 or raw_stop >= entry:
        return Sizing(False, 0, entry, raw_stop, 0.0, 0.0, 0.0, ("invalid_stop",))
    raw_pct = (entry - raw_stop) / entry * 100.0
    if raw_pct > config.stop_distance_pct_max + 1e-9:
        return Sizing(False, 0, entry, raw_stop, raw_pct, 0.0, 0.0,
                      ("stop_too_wide",))
    reasons = []
    stop = raw_stop
    if raw_pct < config.stop_distance_pct_min - 1e-9:
        stop = entry * (1.0 - config.stop_distance_pct_min / 100.0)
        reasons.append("stop_widened_to_band_min")
    per_share_risk = entry - stop
    qty = math.floor(config.risk_per_trade_inr / per_share_risk)
    qty = min(qty, math.floor(config.max_ticket_inr / entry))
    if qty < config.min_shares:
        return Sizing(False, 0, entry, stop, (entry - stop) / entry * 100.0,
                      0.0, 0.0, tuple(reasons + ["below_min_shares"]))
    ticket = qty * entry
    if ticket < config.min_ticket_inr:
        reasons.append("below_min_ticket_risk_cap_wins")
    return Sizing(True, qty, entry, stop, (entry - stop) / entry * 100.0,
                  ticket, qty * per_share_risk, tuple(reasons))
