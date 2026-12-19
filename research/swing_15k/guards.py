"""Universe and event hygiene guards (fail closed).

Earnings: every candidate carries an explicit ``earnings_week`` field.
Until a results-calendar feed is wired the value is ``"unknown"`` and the
guard SKIPS the candidate (VVS: avoid earnings).  Only an explicit
``False`` (calendar checked, no results that week) passes; ``True`` and
``"unknown"``/missing both skip.  Documented here so nobody silently
treats unknown as safe.

Universe: designed for Nifty 500 point-in-time constituents.  When the PIT
list is absent the candidate is flagged ``pit_universe_absent`` and skipped
(fail closed) rather than assumed to be a constituent.
"""
from __future__ import annotations

from .config import CONFIG, SleeveConfig
from .indicators import unadjusted_split_suspected

BLOCKED_SERIES = {"ASM", "GSM", "BE", "BZ"}


def candidate_rejections(candidate: dict, config: SleeveConfig = CONFIG) -> list:
    """Return rejection reasons; empty list means the candidate may proceed."""
    reasons = []
    if not candidate.get("in_nifty500_pit"):
        reasons.append("pit_universe_absent_or_not_constituent")
    series = str(candidate.get("series", "EQ")).upper()
    if series != "EQ" or series in BLOCKED_SERIES or candidate.get("asm_gsm"):
        reasons.append("series_or_surveillance_blocked")
    if (candidate.get("adv_inr") or 0) < config.min_adv_inr:
        reasons.append("adv_below_20cr")
    atr_pct = candidate.get("atr_pct")
    if atr_pct is None or not (config.atr_pct_min <= atr_pct <= config.atr_pct_max):
        reasons.append("atr_pct_out_of_band")
    earnings = candidate.get("earnings_week", "unknown")
    if earnings is not False:
        reasons.append("earnings_week_or_unknown")
    prev_close, close = candidate.get("prev_close"), candidate.get("close")
    if prev_close and close and unadjusted_split_suspected(prev_close, close):
        reasons.append("unadjusted_split_suspected")
    return reasons


def gap_skip(entry_open: float, reference: float,
             config: SleeveConfig = CONFIG) -> bool:
    """Skip if the entry open gaps >1.5% above pivot/signal reference."""
    if reference <= 0:
        return True
    return entry_open > reference * (1.0 + config.gap_skip_pct / 100.0) + 1e-9
