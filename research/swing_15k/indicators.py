"""EOD indicators and split/bonus adjustment guard (stdlib only)."""
from __future__ import annotations

from dataclasses import dataclass, replace


@dataclass(frozen=True)
class Bar:
    date: str
    open: float
    high: float
    low: float
    close: float
    volume: float = 0.0


def sma(values, period: int):
    if period <= 0 or len(values) < period:
        return None
    return sum(values[-period:]) / period


def atr(bars, period: int = 14):
    """Simple mean true range over the last ``period`` bars (pre-registered)."""
    if len(bars) < period + 1:
        return None
    trs = []
    for prev, cur in zip(bars[-(period + 1):-1], bars[-period:]):
        trs.append(max(cur.high - cur.low, abs(cur.high - prev.close),
                       abs(cur.low - prev.close)))
    return sum(trs) / period


def rsi(closes, period: int = 14):
    """Wilder RSI over the full series."""
    if len(closes) < period + 1:
        return None
    gains = losses = 0.0
    for prev, cur in zip(closes[:period], closes[1:period + 1]):
        delta = cur - prev
        gains += max(delta, 0.0)
        losses += max(-delta, 0.0)
    avg_gain, avg_loss = gains / period, losses / period
    for prev, cur in zip(closes[period:-1], closes[period + 1:]):
        delta = cur - prev
        avg_gain = (avg_gain * (period - 1) + max(delta, 0.0)) / period
        avg_loss = (avg_loss * (period - 1) + max(-delta, 0.0)) / period
    if avg_loss == 0:
        return 100.0 if avg_gain > 0 else 50.0
    return 100.0 - 100.0 / (1.0 + avg_gain / avg_loss)


def pct_return(closes, sessions: int):
    if len(closes) < sessions + 1 or closes[-sessions - 1] == 0:
        return None
    return (closes[-1] / closes[-sessions - 1] - 1.0) * 100.0


def unadjusted_split_suspected(prev_close: float, close: float) -> bool:
    """A close at <=50% (or >=200%) of the prior close is a split/bonus
    signature, not a tradeable move: flag it, never signal on raw prices."""
    if prev_close <= 0 or close <= 0:
        return True
    ratio = close / prev_close
    return ratio <= 0.5 or ratio >= 2.0


def back_adjust(bars, ex_date: str, factor: float):
    """Back-adjust bars before ``ex_date`` by ``factor`` (e.g. 0.5 for 1:1
    bonus): prices x factor, volume / factor (split-adjusted volume).
    Factor must be in (0, 1]; <=0.5 is accepted only as an explicit
    split/bonus factor supplied by the caller, never inferred silently."""
    if not (0.0 < factor <= 1.0):
        raise ValueError("adjustment factor must be in (0, 1]")
    out = []
    for bar in bars:
        if bar.date < ex_date:
            out.append(replace(bar, open=bar.open * factor, high=bar.high * factor,
                               low=bar.low * factor, close=bar.close * factor,
                               volume=bar.volume / factor))
        else:
            out.append(bar)
    return out
