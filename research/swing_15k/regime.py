"""Market-regime gate.  Bear = cash (0 entries), choppy = no entry,
pullback = max 2, bull = max 3, unclassified/missing data = fail closed.

Classifier (pre-registered assumption for Grok review; brief fixed only the
bear definition and the slot caps):
  bear:     nifty < SMA200 and SMA200 slope <= 0 and breadth <= 40%
  bull:     nifty > SMA200 and slope > 0 and breadth >= 60%
  pullback: nifty > SMA200 and slope > 0 and 45% <= breadth < 60%
  choppy:   everything else with complete data (incl. below SMA200 but not
            bear, and weak breadth above SMA200) -> no entry, less-risk.
"""
from __future__ import annotations

from .config import REGIME_SLOT_CAPS


def classify_regime(nifty_close=None, nifty_sma200=None, sma200_slope=None,
                    breadth_pct=None) -> str:
    if None in (nifty_close, nifty_sma200, sma200_slope, breadth_pct):
        return "unclassified"
    if nifty_close < nifty_sma200 and sma200_slope <= 0 and breadth_pct <= 40.0:
        return "bear"
    if nifty_close > nifty_sma200 and sma200_slope > 0:
        if breadth_pct >= 60.0:
            return "bull"
        if breadth_pct >= 45.0:
            return "pullback"
    return "choppy"


def slot_cap(regime: str) -> int:
    return REGIME_SLOT_CAPS.get(regime, 0)
