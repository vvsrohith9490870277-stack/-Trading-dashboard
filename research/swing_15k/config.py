"""Pre-registered configuration for the isolated Rs15k swing shadow sleeve.

VVS answers (19 Dec 2026): risk Rs200/trade, sleeve drawdown pause Rs1,500,
broker Groww/Angel or Fyers, Nifty 500 less-risk profile, avoid earnings
week, single entry only.  This package is shadow/replay only: it never
touches frozen Track A, never places orders, and reads no live database.
"""
from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class SleeveConfig:
    sleeve_capital_inr: float = 15_000.0
    risk_per_trade_inr: float = 200.0
    max_total_open_risk_inr: float = 500.0
    drawdown_pause_inr: float = 1_500.0
    min_ticket_inr: float = 3_000.0
    max_ticket_inr: float = 5_000.0
    max_open_positions: int = 3
    min_shares: int = 2
    stop_distance_pct_min: float = 3.5
    stop_distance_pct_max: float = 7.0
    # Less-risk universe: Nifty 500 point-in-time constituents, EQ only.
    universe: str = "NIFTY500_PIT"
    min_adv_inr: float = 20_00_00_000.0  # Rs20 crore average daily value
    atr_pct_min: float = 1.0
    atr_pct_max: float = 3.5
    gap_skip_pct: float = 1.5
    score_threshold: float = 70.0
    cooldown_sessions_after_stop: int = 5
    single_entry_only: bool = True
    avoid_earnings_week: bool = True
    # VVS broker choice; Upstox preset exists only for charge comparison.
    preferred_brokers: tuple = ("groww_angel", "fyers")
    slippage_bps_options: tuple = (5, 8, 15, 25)
    default_slippage_bps: float = 8.0


CONFIG = SleeveConfig()

# Regime -> maximum new entries that session.  Bear = cash, choppy = no
# entry (less-risk: charge drag on ~Rs3-5k tickets), unclassified fails closed.
REGIME_SLOT_CAPS = {
    "bear": 0,
    "choppy": 0,
    "pullback": 2,
    "bull": 3,
    "unclassified": 0,
}
