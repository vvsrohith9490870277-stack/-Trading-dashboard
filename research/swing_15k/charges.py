"""Per-broker delivery charge calculator (exact arithmetic, paise rounding).

Presets (pre-registered; verify against broker tariff before any real use):
  groww_angel: brokerage/side min(Rs20, 0.1% turnover), minimum Rs5; DP Rs23.60
  fyers:       brokerage/side min(Rs20, 0.3% turnover);               DP Rs14.75
  upstox:      brokerage/side Rs20 flat;                              DP Rs23.60
Common: STT 0.1% both sides, stamp duty 0.015% buy side, exchange txn
0.00297% both sides, SEBI 0.0001% both sides, GST 18% on
(brokerage + exchange + SEBI).  DP is charged once on the sell side and is
treated as GST-inclusive as quoted.  Slippage is a separate configurable
estimate (bps of turnover, both sides) and is NOT added by the replay,
which instead slips the fill prices, to avoid double counting.
"""
from __future__ import annotations

from dataclasses import dataclass
from decimal import ROUND_HALF_UP, Decimal

BROKERS = {
    "groww_angel": {"rate": 0.001, "cap": 20.0, "floor": 5.0, "flat": None, "dp": 23.60},
    "fyers": {"rate": 0.003, "cap": 20.0, "floor": 0.0, "flat": None, "dp": 14.75},
    "upstox": {"rate": None, "cap": None, "floor": 0.0, "flat": 20.0, "dp": 23.60},
}

STT_RATE = 0.001
STAMP_RATE = 0.00015
EXCHANGE_RATE = 0.0000297
SEBI_RATE = 0.000001
GST_RATE = 0.18


def _paise(value: float) -> float:
    return float(Decimal(str(value)).quantize(Decimal("0.01"), rounding=ROUND_HALF_UP))


def _brokerage(broker: str, turnover: float) -> float:
    spec = BROKERS[broker]
    if spec["flat"] is not None:
        return float(spec["flat"])
    return max(spec["floor"], min(spec["cap"], turnover * spec["rate"]))


@dataclass(frozen=True)
class ChargeBreakdown:
    broker: str
    brokerage: float
    stt: float
    stamp: float
    exchange: float
    sebi: float
    gst: float
    dp: float
    slippage_estimate: float
    total: float  # charges only, excluding slippage estimate


def delivery_charges(broker: str, buy_turnover: float, sell_turnover: float,
                     slippage_bps: float = 0.0) -> ChargeBreakdown:
    if broker not in BROKERS:
        raise ValueError(f"unknown broker preset: {broker!r}")
    if buy_turnover < 0 or sell_turnover < 0:
        raise ValueError("turnover must be non-negative")
    brokerage = _paise(_brokerage(broker, buy_turnover) + _brokerage(broker, sell_turnover))
    stt = _paise((buy_turnover + sell_turnover) * STT_RATE)
    stamp = _paise(buy_turnover * STAMP_RATE)
    exchange = _paise((buy_turnover + sell_turnover) * EXCHANGE_RATE)
    sebi = _paise((buy_turnover + sell_turnover) * SEBI_RATE)
    gst = _paise((brokerage + exchange + sebi) * GST_RATE)
    dp = _paise(BROKERS[broker]["dp"]) if sell_turnover > 0 else 0.0
    slippage = _paise((buy_turnover + sell_turnover) * slippage_bps / 10_000.0)
    total = _paise(brokerage + stt + stamp + exchange + sebi + gst + dp)
    return ChargeBreakdown(broker, brokerage, stt, stamp, exchange, sebi, gst,
                           dp, slippage, total)


def round_trip_charges(broker: str, qty: int, entry: float, exit_price: float,
                       slippage_bps: float = 0.0) -> ChargeBreakdown:
    return delivery_charges(broker, qty * entry, qty * exit_price, slippage_bps)
