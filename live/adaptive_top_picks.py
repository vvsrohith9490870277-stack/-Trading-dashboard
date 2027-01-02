"""Adaptive Top Picks backend (WP-52.9a, contracts C5/C6).

Ranks each live-shadow Adaptive strategy's new entry signals on bar D
with the IMPORTED Track A ranking maths (top_picks.compute_inputs /
apply_filters / rank_candidates / adv_check / display_values — no
copy), shares at the Rs15,000 manual-buy limit, regime + fitness
attached through the guarded C1 import ("unclassified" while Junior
Muse WP-52.6a is pending). A8 red -> zero picks, cash_gate "red".

Writes ONLY adaptive_top_picks (namespace adaptive_v1), DDL
IF NOT EXISTS, Gate G1: publish_picks is never called against a real
DB until VVS opens Gate G1 (the runner step is env-gated off by
default). Never writes paper_top_picks or paper_signals. Picks are
paper research at Rs15,000 per pick, never advice.

Strength note: top_picks.strength_measure only knows Track A 1-7, so
for Adaptive ids compute_inputs reports strength_unavailable; the
signal's own strength (from the candidate evaluator) then fills that
one component and clears that one exclusion. Every other input,
filter and the ranking itself are the imported functions unchanged.
"""
import sys
from datetime import datetime, timezone
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
for _p in (str(HERE), str(LIB)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import top_picks as tp  # noqa: E402

NAMESPACE = 'adaptive_v1'
LIMIT_INR = 15000
TOP_N = 3
# Contract C5 registry: all 17 live shadow from Mon 2027-01-04
# (VVS 2027-01-01): 101-109 in the main shadow child, A1-A8
# (201-208) in the pack child (live/adaptive_runner.pack_step).
REGISTRY = {sid: {'status': 'live_shadow'}
            for sid in list(range(101, 110)) + list(range(201, 209))}
DDL = ('CREATE TABLE IF NOT EXISTS adaptive_top_picks'
       '(namespace TEXT NOT NULL,bar_date TEXT NOT NULL,'
       'strategy INTEGER NOT NULL,rank INTEGER NOT NULL,symbol TEXT,'
       'ref_close REAL,shares_at_limit INTEGER,fillable INTEGER,'
       'fill_note TEXT,fitness TEXT,regime TEXT,computed_at TEXT,'
       'PRIMARY KEY(namespace,bar_date,strategy,rank))')
INSERT_SQL = ('INSERT OR REPLACE INTO adaptive_top_picks'
              '(namespace,bar_date,strategy,rank,symbol,ref_close,'
              'shares_at_limit,fillable,fill_note,fitness,regime,'
              'computed_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?)')


def live_shadow_pack_ids(registry=None):
    """A-pack ids (201-208) whose registry status is live_shadow."""
    reg = REGISTRY if registry is None else registry
    return [sid for sid in range(201, 209)
            if (reg.get(sid) or {}).get('status') == 'live_shadow']


def _regime_fitness(strategy, regime):
    """Guarded C1: fitness_for when market_regime has merged, else
    'unclassified' — never guessed."""
    if not regime or regime == 'unclassified':
        return 'unclassified'
    try:
        import market_regime
        return market_regime.fitness_for(strategy, regime, {})
    except Exception:  # noqa: BLE001 - pending WP-52.6a
        return 'unclassified'


def build_picks(signals_by_strategy, frames, bar_date, *,
                adv_floor_inr, weights=None, cash_gate='unknown',
                regime='unclassified', target_notional_inr=50000):
    """Pure ranking: {strategy: [signal]} + {symbol: frame} -> rows.

    Only live_shadow strategies are ranked. cash_gate 'red' (A8)
    returns zero picks. Each row carries the C6 keys."""
    if cash_gate == 'red':
        return {'rows': [], 'cash_gate': 'red', 'bar_date': str(bar_date)}
    weights = weights or tp.DEFAULT_WEIGHTS
    rows = []
    for strategy in sorted(signals_by_strategy or {}):
        sid = int(strategy)
        if (REGISTRY.get(sid) or {}).get('status') != 'live_shadow':
            continue
        candidates = []
        for signal in signals_by_strategy[strategy] or []:
            symbol = signal.get('symbol')
            frame = (frames or {}).get(symbol)
            if not symbol or frame is None:
                continue
            inputs = tp.compute_inputs(sid, frame, signal.get('gate'),
                                       bar_date)
            if inputs.get('strength') is None \
                    and signal.get('strength') is not None:
                inputs['strength'] = float(signal['strength'])
                inputs['missing_inputs'] = [
                    m for m in inputs.get('missing_inputs', [])
                    if m != 'strength']
                if inputs.get('excluded_reason') == 'strength_unavailable' \
                        and inputs.get('ref_close') is not None:
                    inputs['excluded_reason'] = None
            inputs['symbol'] = symbol
            # Liquidity is checked explicitly (adv_check) and again
            # inside apply_filters, mirroring the Track A order.
            adv = tp.adv_check(frame, adv_floor_inr)
            reason = tp.apply_filters(inputs, frame, adv_floor_inr,
                                      target_notional_inr)
            if reason is None and not adv['ok']:
                reason = adv['reason']
            if reason is not None:
                continue
            candidates.append(inputs)
        ranked = tp.rank_candidates(candidates, weights)[:TOP_N]
        for rank, cand in enumerate(ranked, start=1):
            shares, not_affordable = tp.display_values(
                cand.get('ref_close'), LIMIT_INR)
            fillable = 1 if shares and shares >= 1 else 0
            rows.append({
                'bar_date': str(bar_date), 'strategy': sid, 'rank': rank,
                'symbol': cand.get('symbol'),
                'ref_close': cand.get('ref_close'),
                'shares_at_limit': shares, 'fillable': fillable,
                'fill_note': (None if fillable else
                              'not fillable: one share above '
                              'Rs15,000 limit'),
                'fitness': _regime_fitness(sid, regime),
                'regime': regime or 'unclassified',
                'score': cand.get('score'),
            })
    return {'rows': rows,
            'cash_gate': cash_gate if cash_gate in ('green', 'red')
            else 'unknown',
            'bar_date': str(bar_date)}


def publish_picks(db, rows, bar_date, computed_at=None):
    """Guarded DDL + idempotent replace of one bar date's picks.

    db needs batch(statements) (live/turso_write.py interface, or a
    local SQLite fake in tests). Gate G1 code only."""
    stamp = computed_at or datetime.now(timezone.utc).isoformat()
    stmts = [(DDL, ()),
             ('DELETE FROM adaptive_top_picks WHERE namespace=? '
              'AND bar_date=?', (NAMESPACE, str(bar_date)))]
    for r in rows or []:
        stmts.append((INSERT_SQL, (
            NAMESPACE, str(r['bar_date']), int(r['strategy']),
            int(r['rank']), r.get('symbol'), r.get('ref_close'),
            r.get('shares_at_limit'), int(r.get('fillable') or 0),
            r.get('fill_note'), r.get('fitness') or 'unclassified',
            r.get('regime') or 'unclassified', stamp)))
    db.batch(stmts)
    return {'status': 'ok', 'written': len(rows or []),
            'bar_date': str(bar_date), 'namespace': NAMESPACE}
