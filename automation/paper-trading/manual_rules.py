"""Shared manual-execution rules (W53).

Single source: manual_rules.json beside this file (source: W53
brief, VVS locked rules). JM-2's Action Sheet imports the identical
JSON file, so Python alerts/digest and the UI can never drift on
gap-skip %, GTT factor, risk/ticket/sleeve/slots. No hardcoded
fallback: a missing/invalid config fails loud at import.
"""
import json
from pathlib import Path

_CONFIG = Path(__file__).with_name('manual_rules.json')
with _CONFIG.open(encoding='utf-8') as _fh:
    _RULES = json.load(_fh)

GAP_SKIP_PCT = float(_RULES['gap_skip_pct'])
GTT_LIMIT_FACTOR = float(_RULES['gtt_limit_factor'])
MANUAL_RISK_INR = int(_RULES['risk_per_trade_inr'])
TICKET_MIN_INR = int(_RULES['ticket_min_inr'])
MANUAL_TICKET_INR = int(_RULES['ticket_max_inr'])
SLEEVE_INR = int(_RULES['sleeve_inr'])
MANUAL_SLOTS = int(_RULES['max_slots'])
PAPER_TICKET_INR = int(_RULES['paper_ticket_inr'])
