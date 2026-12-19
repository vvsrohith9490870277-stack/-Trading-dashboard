"""Three pre-registered EOD-computable candidates, 1-4 week holds.

S15K-A Leader Base Breakout, S15K-B Uptrend Pullback Reclaim,
S15K-C Sector-Relative Vol-Adjusted Momentum.  Each evaluator returns a
Signal (or None) plus the failed checks, so rejections are auditable.
RS63 percentile is a universe-level input supplied by the caller (it cannot
be computed from one symbol's bars); absent RS fails the check.
"""
from __future__ import annotations

import statistics
from dataclasses import dataclass, field

from .indicators import atr, pct_return, rsi, sma


@dataclass(frozen=True)
class Signal:
    strategy: str
    symbol: str
    sector: str
    date: str
    reference_price: float          # pivot (A) or signal close (B/C)
    max_entry: float                # gap-skip ceiling for next open
    raw_stop: float
    target: float | None
    atr: float
    setup_score: float              # 0-100, feeds cross-strategy ranking
    rs63_percentile: float | None
    volume_ratio: float | None
    features: dict = field(default_factory=dict)


def compute_features(bars, benchmark_bars=None) -> dict:
    closes = [b.close for b in bars]
    a = atr(bars, 14)
    f = {
        "close": closes[-1] if closes else None,
        "sma10": sma(closes, 10), "sma20": sma(closes, 20),
        "sma50": sma(closes, 50), "sma200": sma(closes, 200),
        "sma50_10d_ago": sma(closes[:-10], 50) if len(closes) > 60 else None,
        "sma200_10d_ago": sma(closes[:-10], 200) if len(closes) > 210 else None,
        "atr": a,
        "atr_pct": (a / closes[-1] * 100.0) if a and closes else None,
        "rsi": rsi(closes, 14),
        "ret63_pct": pct_return(closes, 63),
        "high252": max((b.high for b in bars[-252:]), default=None),
        "high63_prior": max((b.high for b in bars[-64:-1]), default=None),
    }
    if benchmark_bars:
        bench_ret = pct_return([b.close for b in benchmark_bars], 63)
        f["rs63_excess_pct"] = (None if bench_ret is None or f["ret63_pct"] is None
                                else f["ret63_pct"] - bench_ret)
    return f


def _rising(now, before):
    return now is not None and before is not None and now > before


def evaluate_a(symbol, sector, bars, rs63_percentile=None):
    """Leader Base Breakout.  Single pivot: 55-session closing high before
    today; consolidation = 40-session range before today <= 18%."""
    f = compute_features(bars)
    today = bars[-1]
    pivot = max(b.close for b in bars[-56:-1]) if len(bars) >= 56 else None
    base = bars[-41:-1]
    base_range_pct = ((max(b.high for b in base) - min(b.low for b in base))
                      / min(b.low for b in base) * 100.0) if len(base) == 40 else None
    avg_vol = (sum(b.volume for b in bars[-21:-1]) / 20.0) if len(bars) >= 21 else None
    vol_ratio = (today.volume / avg_vol) if avg_vol else None
    day_range = today.high - today.low
    upper_third = day_range > 0 and today.close >= today.low + 2.0 * day_range / 3.0
    checks = {
        "trend": bool(f["sma50"] and f["sma200"] and today.close > f["sma50"] > f["sma200"]
                      and _rising(f["sma50"], f["sma50_10d_ago"])
                      and _rising(f["sma200"], f["sma200_10d_ago"])),
        "rs63>=80": rs63_percentile is not None and rs63_percentile >= 80,
        "near_252d_high": bool(f["high252"] and today.close >= 0.85 * f["high252"]),
        "base_range<=18%": base_range_pct is not None and base_range_pct <= 18.0,
        "breakout": pivot is not None and today.close > pivot,
        "volume>=1.3x": vol_ratio is not None and vol_ratio >= 1.3,
        "upper_third_close": upper_third,
        "not_extended": bool(pivot and f["atr"] and today.close <= pivot + f["atr"]),
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed or not f["atr"]:
        return None, failed
    raw_stop = max(pivot - 0.5 * f["atr"], today.close - 2.0 * f["atr"])
    setup = 60.0 + min(20.0, (vol_ratio - 1.3) * 20.0) + (20.0 if base_range_pct <= 12 else 10.0)
    return Signal("S15K-A", symbol, sector, today.date, pivot, pivot * 1.015,
                  raw_stop, None, f["atr"], min(100.0, setup), rs63_percentile,
                  vol_ratio, {**f, "pivot": pivot, "base_range_pct": base_range_pct}), []


def evaluate_b(symbol, sector, bars, rs63_percentile=None, regime="bull"):
    """Uptrend Pullback Reclaim.  Bull and pullback regimes only."""
    f = compute_features(bars)
    today = bars[-1]
    if regime not in ("bull", "pullback"):
        return None, ["regime_not_bull_or_pullback"]
    high63 = f["high63_prior"]
    pullback_pct = ((high63 - min(b.low for b in bars[-15:])) / high63 * 100.0
                    if high63 else None)
    closes = [b.close for b in bars]
    rsi_trough = min((rsi(closes[:i + 1], 14) or 100.0)
                     for i in range(len(closes) - 10, len(closes))) if len(closes) >= 25 else None
    recent_low = min(b.low for b in bars[-5:])
    # Higher low: after the pullback trough, a later dip holds above it.
    window = bars[-15:]
    trough_idx = min(range(len(window)), key=lambda i: window[i].low)
    later_lows = [b.low for b in window[trough_idx + 1:-1]]
    higher_low = bool(later_lows) and min(later_lows) > window[trough_idx].low
    near_ma = bool(f["sma20"] and f["sma50"] and
                   min(abs(recent_low / f["sma20"] - 1), abs(recent_low / f["sma50"] - 1)) <= 0.03)
    pullback_low = min(b.low for b in bars[-15:])
    raw_stop = pullback_low - 0.25 * f["atr"] if f["atr"] else None
    reward_r = ((high63 - today.close) / (today.close - raw_stop)
                if high63 and raw_stop and today.close > raw_stop else None)
    checks = {
        "trend": bool(f["sma50"] and f["sma200"] and today.close > f["sma200"]
                      and f["sma50"] > f["sma200"]
                      and _rising(f["sma50"], f["sma50_10d_ago"])),
        "rs>=70": rs63_percentile is not None and rs63_percentile >= 70,
        "pullback_5_15%": pullback_pct is not None and 5.0 <= pullback_pct <= 15.0,
        "pullback_to_ma": near_ma,
        "rsi_trough<45": rsi_trough is not None and rsi_trough < 45,
        "higher_low": higher_low,
        "reclaim": bool(f["sma10"] and today.close > f["sma10"]
                        and today.close > bars[-2].high
                        and f["rsi"] is not None and f["rsi"] > 50),
        "target>=1.8R": reward_r is not None and reward_r >= 1.8,
    }
    failed = [k for k, ok in checks.items() if not ok]
    if failed or not f["atr"]:
        return None, failed
    setup = 60.0 + min(25.0, (reward_r - 1.8) * 10.0) + 15.0
    return Signal("S15K-B", symbol, sector, today.date, today.close,
                  today.close * 1.015, raw_stop, high63, f["atr"],
                  min(100.0, setup), rs63_percentile, None,
                  {**f, "pullback_pct": pullback_pct, "reward_r": reward_r}), []


def sector_relative_rank(rows):
    """S15K-C ranking.  Rows: dicts with symbol/sector/ret63_pct/atr_pct/
    close/sma20/sma50/sma200/rs_excess_pct.  Sectors with <8 names are
    skipped entirely.  Returns eligible rows annotated with score/rank."""
    by_sector = {}
    for row in rows:
        by_sector.setdefault(row["sector"], []).append(row)
    out = []
    for sector, members in by_sector.items():
        if len(members) < 8:
            continue
        median = statistics.median(m["ret63_pct"] for m in members)
        scored = []
        for m in members:
            if not (m["close"] > m["sma200"] and m["sma50"] > m["sma200"]
                    and m["rs_excess_pct"] > 0 and 0 < m["atr_pct"] <= 3.0
                    and m["close"] <= 1.08 * m["sma20"]):
                continue
            scored.append({**m, "sector_median_ret63": median,
                           "c_score": (m["ret63_pct"] - median) / m["atr_pct"]})
        scored.sort(key=lambda m: m["c_score"], reverse=True)
        for rank, m in enumerate(scored, start=1):
            m["sector_rank"] = rank
            m["sector_percentile"] = 100.0 * (1.0 - (rank - 1) / max(1, len(scored)))
            out.append(m)
    return out


def evaluate_c(row, date):
    """Signal only for top-3 sector rank with positive vol-adjusted score."""
    if row.get("sector_rank", 99) > 3 or row.get("c_score", 0) <= 0:
        return None, ["not_top3_or_score<=0"]
    atr_value = row["close"] * row["atr_pct"] / 100.0
    setup = min(100.0, 55.0 + row["c_score"] * 5.0)
    return Signal("S15K-C", row["symbol"], row["sector"], date, row["close"],
                  row["close"] * 1.015, row["close"] - 2.0 * atr_value, None,
                  atr_value, setup, row.get("rs63_percentile"), None, dict(row)), []


def c_review_keep(entry_percentile: float, review_percentile: float,
                  hysteresis_pp: float = 10.0) -> bool:
    """Day-10/20 review: keep unless percentile fell >10 points."""
    return review_percentile >= entry_percentile - hysteresis_pp
