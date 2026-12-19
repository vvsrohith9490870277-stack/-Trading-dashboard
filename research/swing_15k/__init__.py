"""Isolated Rs15k multi-week swing shadow/replay sleeve (SM-4, W53).

Shadow/replay only: no orders, no live DB writes, zero Track A impact.
Pre-registered rules in README.md; fixture tests are smoke tests of
mechanics, never real-history proof.
"""
from .charges import BROKERS, delivery_charges, round_trip_charges
from .config import CONFIG, REGIME_SLOT_CAPS, SleeveConfig
from .guards import candidate_rejections, gap_skip
from .indicators import Bar, back_adjust, unadjusted_split_suspected
from .ranking import allocate, composite_score, risk_efficiency
from .regime import classify_regime, slot_cap
from .replay import replay, replay_all_brokers
from .sizing import size_position
from .strategies import (Signal, c_review_keep, evaluate_a, evaluate_b,
                         evaluate_c, sector_relative_rank)

__all__ = [
    "BROKERS", "CONFIG", "REGIME_SLOT_CAPS", "Bar", "Signal", "SleeveConfig",
    "allocate", "back_adjust", "c_review_keep", "candidate_rejections",
    "classify_regime", "composite_score", "delivery_charges", "evaluate_a",
    "evaluate_b", "evaluate_c", "gap_skip", "replay", "replay_all_brokers",
    "risk_efficiency", "round_trip_charges", "sector_relative_rank",
    "size_position", "slot_cap", "unadjusted_split_suspected",
]
