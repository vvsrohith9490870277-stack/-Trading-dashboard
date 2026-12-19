"""WP-52.8 adaptive overlay levers (provisional until Gate G1).

Five pure, independently switchable levers, pre-registered in
adaptive_overlay_policy.json before any replay run:
  regime_gate  block entries whose J1 fitness in the current regime
               is "not" (unclassified is allowed, never guessed);
  vol_sizing   qty from a risk budget (10% of notional) over
               2 x ATR(14), capped at the notional;
  sector_cap   at most 3 open positions per sector and at most 25%
               of the Rs5L sleeve deployed in one sector (Decision 6);
  time_stop    exit after 20 sessions if not profitable;
  trail        exit when close falls 2.5 x ATR(14 at entry) below the
               highest close since entry.
No database, no network, no orders. Overlays never promote or demote a
strategy; replay compares overlays on vs off as evidence only.
"""
import json
import math
from pathlib import Path

POLICY_PATH = Path(__file__).resolve().parent / 'adaptive_overlay_policy.json'
LEVERS = ('regime_gate', 'vol_sizing', 'sector_cap', 'time_stop', 'trail')


def load_overlay_policy(path=None):
    return json.loads(Path(path or POLICY_PATH).read_text())


def _lever(policy, name):
    return (policy or {}).get('levers', {}).get(name, {})


def regime_gate_allows(fitness, regime, policy, enabled=True):
    if not enabled:
        return True
    cfg = _lever(policy, 'regime_gate')
    if fitness == 'unclassified' or regime == 'unclassified':
        return cfg.get('unclassified', 'allow') == 'allow'
    return fitness in cfg.get('allow_fitness', ['best', 'partial'])


def vol_sized_qty(notional_inr, entry_price, atr14, policy, enabled=True):
    """Whole shares for a notional. Off (or missing ATR): the plain
    notional size. On: min(notional size, risk budget / (2 x ATR))."""
    price = float(entry_price)
    if price <= 0:
        return 0
    qty_cap = math.floor(float(notional_inr) / price)
    if not enabled or atr14 is None:
        return int(qty_cap)
    try:
        atr = float(atr14)
    except (TypeError, ValueError):
        return int(qty_cap)
    if not (atr > 0) or not math.isfinite(atr):
        return int(qty_cap)
    cfg = _lever(policy, 'vol_sizing')
    risk_budget = float(notional_inr) * float(
        cfg.get('risk_pct_of_notional', 0.10))
    qty_risk = math.floor(risk_budget
                          / (float(cfg.get('stop_atr_mult', 2.0)) * atr))
    return int(max(0, min(qty_cap, qty_risk)))


def sector_cap_allows(open_positions, sector, candidate_notional_inr,
                      policy, enabled=True):
    if not enabled or not sector:
        return True
    cfg = _lever(policy, 'sector_cap')
    same = [p for p in (open_positions or [])
            if p.get('sector') == sector]
    if len(same) >= int(cfg.get('max_open_per_sector', 3)):
        return False
    deployed = sum(float(p.get('notional_inr') or 0) for p in same)
    cap = float(cfg.get('capital_base_inr', 500000)) \
        * float(cfg.get('max_sector_deployed_pct', 25.0)) / 100.0
    return deployed + float(candidate_notional_inr) <= cap


def overlay_exit_reason(policy, enabled, sessions_held, entry_price, close,
                        high_water_close, atr14_at_entry):
    """First overlay exit that fires, or None. `enabled` is a set of
    lever names (or True for all). Trail is checked before time stop."""
    if enabled is True:
        enabled = set(LEVERS)
    enabled = set(enabled or ())
    if 'trail' in enabled and atr14_at_entry:
        cfg = _lever(policy, 'trail')
        level = float(high_water_close) \
            - float(cfg.get('atr_mult', 2.5)) * float(atr14_at_entry)
        if float(close) <= level:
            return 'overlay_trail'
    if 'time_stop' in enabled:
        cfg = _lever(policy, 'time_stop')
        if int(sessions_held) >= int(cfg.get('sessions', 20)) and (
                not cfg.get('only_if_not_profitable', True)
                or float(close) <= float(entry_price)):
            return 'overlay_time_stop'
    return None


def entry_decision(fitness, regime, sector, open_positions, notional_inr,
                   entry_price, atr14, policy, enabled=True):
    """Combined entry-side overlay decision: regime gate, sector cap
    and vol sizing. enabled=True applies all entry levers, False none;
    a set applies only the named levers."""
    if enabled is True:
        levers = set(LEVERS)
    elif enabled:
        levers = set(enabled)
    else:
        levers = set()
    if not regime_gate_allows(fitness, regime, policy,
                              enabled='regime_gate' in levers):
        return {'allowed': False, 'blocked_reason': 'regime_gate', 'qty': 0}
    if not sector_cap_allows(open_positions, sector, notional_inr, policy,
                             enabled='sector_cap' in levers):
        return {'allowed': False, 'blocked_reason': 'sector_cap', 'qty': 0}
    qty = vol_sized_qty(notional_inr, entry_price, atr14, policy,
                        enabled='vol_sizing' in levers)
    if qty < 1:
        return {'allowed': False, 'blocked_reason': 'zero_shares', 'qty': 0}
    return {'allowed': True, 'blocked_reason': None, 'qty': qty}
