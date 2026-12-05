"""Sector cap overlay (Decision 6, Grok Decision 6, approved by VVS).

Shadow only: the cap is evaluated in engine._scan for each BUY signal and a
breach is recorded in paper_sector_cap_skips + an audit event; it never
blocks a live signal, fill or position. Live rules change only after VVS
approves and Grok reviews shadow results.

The rule set lives in sector_cap_policy_v1.json (NOT in any frozen file):
at most 3 open positions per sector in each sleeve, and at most 25% of total
deployed capital in any one sector across the book. The sector is the
industry column in universe.csv. Deployed capital is qty * entry price
(cost basis); a new signal's notional is the target-notional share count
(cap.integer_shares) times the close price. The capital-share cap applies
only when the book already has deployed capital (an empty book cannot be
25% concentrated); the count cap always applies. A symbol with no industry
mapping, or an invalid notional, is not evaluable and is never blocked.
"""
import csv
import json
import math
from pathlib import Path

import capital as cap

ROOT = Path(__file__).resolve().parent
_RULES = json.loads((ROOT / 'sector_cap_policy_v1.json').read_text())
VERSION = str(_RULES['version'])
MAX_POSITIONS = int(_RULES['max_positions_per_sector_per_sleeve'])
MAX_SHARE = float(_RULES['max_sector_share_of_deployed_capital'])
# Fail closed on a malformed rule set: the count cap must be a positive
# integer, the share cap a fraction, and the overlay must be shadow-only.
if MAX_POSITIONS < 1 or not 0 < MAX_SHARE <= 1 or not _RULES.get('shadow') or _RULES.get('live'):
    raise SystemExit('SECTOR_CAP_RULE_SET_INVALID')

# The skips table, identical to the CREATE TABLE in schema.sql (which
# engine.init applies). Kept here so ensure() can create it on a DB whose
# deploy never ran engine.init — the Render supervisor never runs init.
SCHEMA = """CREATE TABLE IF NOT EXISTS paper_sector_cap_skips(namespace TEXT NOT NULL,signal_id TEXT NOT NULL,strategy INTEGER NOT NULL,symbol TEXT NOT NULL,sector TEXT NOT NULL,bar_date TEXT NOT NULL,reason TEXT NOT NULL,sector_positions INTEGER NOT NULL,sector_deployed_paise INTEGER NOT NULL,total_deployed_paise INTEGER NOT NULL,new_notional_paise INTEGER NOT NULL,cap_detail TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(namespace,signal_id))"""


def ensure(db):
    """Create the skips table once per database (per process). The table
    is also created by engine.init (schema.sql), so this is a safety net
    for code paths that run before any init — the Render supervisor never
    runs engine init, so a deployed sector cap gets its table here, on
    the first scan. Memoised on the db object: the table is
    database-wide, not per-namespace. Mirrors untradeable.ensure."""
    if getattr(db, '_sector_cap_table_ensured', False):
        return
    db.batch([(SCHEMA, ())])
    try:
        db._sector_cap_table_ensured = True
    except Exception:
        pass


def sector_map():
    """db_symbol -> industry from universe.csv. Returns {} when the file is
    unreadable or has no Industry column (the cap then evaluates nothing)."""
    try:
        with (ROOT / 'universe.csv').open() as fh:
            rows = csv.DictReader(fh)
            return {r['db_symbol']: r['Industry'] for r in rows if r.get('db_symbol') and r.get('Industry')}
    except Exception:
        return {}


def to_paise(rupees):
    """Rupees to integer paise. None for a missing, non-finite or negative value."""
    try:
        v = float(rupees)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(v) or v < 0:
        return None
    return int(round(v * 100))


def notional_paise(price):
    """The notional (paise) a BUY at `price` would deploy: the target-notional
    share count times the price. The price is rounded to paise first, matching
    the fill's paise precision (history closes can carry excess decimals after
    back-adjustment, which price_paise rejects). None for an invalid price or
    a price that cannot buy one share (the fill would skip it as unaffordable
    anyway)."""
    try:
        p = round(float(price), 2)
    except (TypeError, ValueError):
        return None
    if not math.isfinite(p) or p <= 0:
        return None
    try:
        qty = cap.integer_shares(p)
        pp = cap.price_paise(p)
    except ValueError:
        return None
    if qty < 1:
        return None
    return qty * pp


def book_state(positions, sector_by_symbol):
    """Open-position state for the cap: per-(sleeve, sector) counts,
    per-sector deployed capital (paise, cost basis), and total deployed
    capital (paise). Positions without an industry mapping count in the
    total but in no sector."""
    count = {}
    deployed = {}
    total = 0
    for p in positions or []:
        try:
            qty = int(p['qty'])
            entry = float(p['entry_price'])
            strategy = int(p['strategy'])
        except (TypeError, ValueError, KeyError):
            continue
        if qty <= 0 or entry <= 0:
            continue
        value = to_paise(qty * entry)
        if value is None:
            continue
        total += value
        sector = (sector_by_symbol or {}).get(p.get('symbol'))
        if sector is None:
            continue
        count[(strategy, sector)] = count.get((strategy, sector), 0) + 1
        deployed[sector] = deployed.get(sector, 0) + value
    return {'count': count, 'deployed': deployed, 'total': total}


def evaluate(strategy, symbol, new_notional_paise, sector_by_symbol, state, queued_count=None, queued_notional=None):
    """Evaluate the sector cap for a BUY signal against the open book plus
    BUYs already queued earlier in this scan (queued_*). Returns a dict with
    blocked (bool), reason ('sector_cap' | 'not_evaluable' | 'ok'), detail
    ('sector_position_count' | 'sector_capital_share' | None), sector,
    sector_positions (open + queued count in this sleeve/sector),
    sector_deployed_paise and total_deployed_paise (both before the new
    signal), and new_notional_paise. The count cap is checked first: a
    breach of either cap blocks with reason 'sector_cap'. A symbol with no
    industry mapping, or an invalid notional, is not evaluable and never
    blocked."""
    queued_count = queued_count or {}
    queued_notional = queued_notional or {}
    sector = (sector_by_symbol or {}).get(symbol)
    result = {'blocked': False, 'reason': 'ok', 'detail': None, 'sector': sector,
              'sector_positions': 0, 'sector_deployed_paise': 0, 'total_deployed_paise': 0,
              'new_notional_paise': new_notional_paise}
    if sector is None or new_notional_paise is None or new_notional_paise <= 0:
        result['reason'] = 'not_evaluable'
        return result
    count = state['count'].get((int(strategy), sector), 0) + queued_count.get((int(strategy), sector), 0)
    sector_dep = state['deployed'].get(sector, 0) + queued_notional.get(sector, 0)
    total_dep = state['total'] + sum(queued_notional.values())
    result.update({'sector_positions': count, 'sector_deployed_paise': sector_dep, 'total_deployed_paise': total_dep})
    if count >= MAX_POSITIONS:
        result.update({'blocked': True, 'reason': 'sector_cap', 'detail': 'sector_position_count'})
        return result
    if total_dep > 0 and (sector_dep + new_notional_paise) / (total_dep + new_notional_paise) > MAX_SHARE:
        result.update({'blocked': True, 'reason': 'sector_cap', 'detail': 'sector_capital_share'})
        return result
    return result
