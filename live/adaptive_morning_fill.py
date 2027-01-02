"""Morning fill job for adaptive paper book (simulated only).

Fills yesterday's pending adaptive signals at today's opening quote into
namespace adaptive_paper_v1, mode='paper', simulated=1. Never broker,
never paper_v2. Fail-closed: requires ADAPTIVE_PAPER_LIVE exactly '1'
AND an explicit positive capital decision (ADAPTIVE_PAPER_CAPITAL_INR);
without either, nothing is written. Stale/missing quotes are skipped
with a reason, never filled at an invented price. Idempotent: the
adaptive_candidate_trades PK (namespace,strategy,symbol,entry_date)
plus an existing-open check make re-runs no-ops.
"""
import json
import math
import os
from datetime import datetime, timezone
from pathlib import Path

import candidate_shadow as cs

POLICY_PATH = Path(__file__).resolve().parent / 'adaptive_paper_policy.json'
CAPITAL_ENV = 'ADAPTIVE_PAPER_CAPITAL_INR'


def load_policy(path=None):
    return json.loads(Path(path or POLICY_PATH).read_text())


def capital_decision(env=None, policy=None):
    """Return (total_inr, reason). Capital must be chosen explicitly:
    env ADAPTIVE_PAPER_CAPITAL_INR, else policy total_paper_capital_inr.
    Simulator default (Rs5L x 17 = Rs85L) is NOT silently adopted."""
    env = os.environ if env is None else env
    raw = env.get(CAPITAL_ENV)
    if raw is None and policy is not None:
        raw = policy.get('total_paper_capital_inr')
    if raw is None:
        return None, 'capital_not_chosen'
    try:
        total = float(raw)
    except (TypeError, ValueError):
        return None, 'capital_invalid'
    if not math.isfinite(total) or total <= 0:
        return None, 'capital_invalid'
    return total, None


def run_morning_fill(db, signals, quotes, session_day, env=None,
                     policy=None, stamp=None):
    """signals: [{strategy,symbol,side,bar_date}]; quotes:
    {symbol:{price,quote_date}}. Returns summary dict; writes only
    adaptive_candidate_trades open rows (BUY) / closes open rows (SELL).
    """
    policy = load_policy() if policy is None else policy
    if not cs.paper_enabled(env):
        return {'status': 'disabled', 'reason': 'ADAPTIVE_PAPER_LIVE_not_1',
                'filled': 0, 'skipped': []}
    total, reason = capital_decision(env, policy)
    if total is None:
        return {'status': 'blocked', 'reason': reason, 'filled': 0,
                'skipped': []}
    # Only eligible strategies may fill. VVS approved 2027-01-01:
    # all 17 (101-109 and 201-208) are eligible in the policy from
    # Mon 2027-01-04, Rs15,000/sleeve, 1 slot each, Rs255,000 max.
    # The replay_only check below stays as a fail-closed guard: a
    # strategy listed there in policy never fills.
    strategies = [int(s) for s in (policy.get('eligible_strategies')
                                   or policy['strategies'])]
    replay_only = {int(s) for s in
                   (policy.get('replay_only_strategies') or [])}
    max_slots = int(policy.get('morning_fill_max_slots_per_sleeve') or 0)
    if max_slots <= 0:
        return {'status': 'blocked', 'reason': 'max_slots_not_configured',
                'filled': 0, 'skipped': []}
    # Per-stock cap is explicit (Rs15,000); deriving it from total/17
    # would silently change sizing if eligibility changes.
    cap = policy.get('per_stock_cap_inr')
    if cap is not None:
        per_trade_cap = float(cap)
        if not math.isfinite(per_trade_cap) or per_trade_cap <= 0:
            return {'status': 'blocked', 'reason': 'per_stock_cap_invalid',
                    'filled': 0, 'skipped': []}
        sleeve = per_trade_cap * max_slots
    else:
        sleeve = total / len(policy['strategies'])
        per_trade_cap = sleeve / max_slots
    stamp = stamp or datetime.now(timezone.utc).isoformat()
    cs.init(db)
    existing = {(int(r['strategy']), r['symbol']): r for r in db.query(
        'SELECT strategy,symbol,entry_date,qty,entry_price FROM '
        'adaptive_candidate_trades WHERE namespace=? AND mode=? '
        'AND exit_date IS NULL LIMIT 5000',
        (cs.PAPER_NAMESPACE, cs.PAPER_MODE))}
    open_count = {}
    for (sid, _sym) in existing:
        open_count[sid] = open_count.get(sid, 0) + 1
    stmts, filled, skipped = [], 0, []
    for sig in signals or []:
        sid, sym = int(sig['strategy']), str(sig['symbol'])
        side = str(sig.get('side') or 'BUY').upper()
        def skip(why):
            skipped.append({'strategy': sid, 'symbol': sym, 'side': side,
                            'reason': why})
        if sid in replay_only:
            skip('replay_only_not_promoted'); continue
        if sid not in strategies:
            skip('unknown_strategy'); continue
        q = (quotes or {}).get(sym)
        if not q or q.get('price') is None:
            skip('quote_missing'); continue
        if str(q.get('quote_date')) != str(session_day):
            skip('quote_stale'); continue
        price = float(q['price'])
        if not math.isfinite(price) or price <= 0:
            skip('quote_invalid'); continue
        if side == 'BUY':
            if (sid, sym) in existing:
                skip('already_open'); continue
            if open_count.get(sid, 0) >= max_slots:
                skip('sleeve_slots_full'); continue
            qty = int(per_trade_cap // price)
            if qty < 1:
                skip('not_affordable'); continue
            stmts.append((
                'INSERT OR IGNORE INTO adaptive_candidate_trades'
                '(namespace,strategy,symbol,entry_date,exit_date,qty,'
                'entry_price,exit_price,net_pnl_paise,mode,simulated,'
                'recorded_at) VALUES(?,?,?,?,NULL,?,?,NULL,0,?,1,?)',
                (cs.PAPER_NAMESPACE, sid, sym, str(session_day), qty,
                 price, cs.PAPER_MODE, stamp)))
            existing[(sid, sym)] = {'strategy': sid, 'symbol': sym}
            open_count[sid] = open_count.get(sid, 0) + 1
            filled += 1
        elif side == 'SELL':
            row = existing.get((sid, sym))
            if row is None or 'qty' not in row:
                skip('no_open_position'); continue
            net_paise = int(round((price - float(row['entry_price']))
                                  * int(row['qty']) * 100))
            stmts.append((
                'UPDATE adaptive_candidate_trades SET exit_date=?,'
                'exit_price=?,net_pnl_paise=?,recorded_at=? WHERE '
                'namespace=? AND strategy=? AND symbol=? AND '
                'entry_date=? AND mode=? AND exit_date IS NULL',
                (str(session_day), price, net_paise, stamp,
                 cs.PAPER_NAMESPACE, sid, sym, row['entry_date'],
                 cs.PAPER_MODE)))
            del existing[(sid, sym)]
            open_count[sid] -= 1
            filled += 1
        else:
            skip('unknown_side')
    if stmts:
        db.batch(stmts)
    return {'status': 'ok', 'session_day': str(session_day),
            'namespace': cs.PAPER_NAMESPACE, 'mode': cs.PAPER_MODE,
            'simulated': True, 'total_capital_inr': total,
            'sleeve_capital_inr': sleeve, 'per_trade_cap_inr': per_trade_cap,
            'filled': filled, 'skipped': skipped}
