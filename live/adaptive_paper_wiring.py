"""Wiring: signal source + quote source for adaptive paper morning fill.

Signal source: adaptive_top_picks rank-1 fillable picks, latest bar_date
before session_day (namespace adaptive_v1). Quote source: adapter over
engine MarketData.quotes() output {symbol:{price,quote_at}} -> morning
fill {symbol:{price,quote_date}}. Disabled by default: run_wired_fill
requires ADAPTIVE_PAPER_LIVE=1 (checked in morning fill) and schedule
job enabled=false until VVS enables. Capital Rs15k/stock in policy.
"""
import adaptive_morning_fill as amf
import candidate_shadow as cs


def pending_signals(db, session_day, limit=100, policy=None):
    # Eligible strategies only (101-109): replay-only 201-208 picks,
    # if any ever appear, are never offered to the morning fill.
    policy = amf.load_policy() if policy is None else policy
    eligible = [int(s) for s in (policy.get('eligible_strategies')
                                 or policy['strategies'])]
    marks = ','.join('?' * len(eligible))
    rows = db.query(
        'SELECT strategy,symbol,bar_date FROM adaptive_top_picks '
        'WHERE namespace=? AND rank=1 AND fillable=1 AND symbol IS NOT NULL '
        f'AND strategy IN ({marks}) '
        'AND bar_date<? AND bar_date=(SELECT MAX(bar_date) FROM '
        'adaptive_top_picks WHERE namespace=? AND bar_date<?) '
        'ORDER BY strategy LIMIT ?', ('adaptive_v1', *eligible,
        str(session_day), 'adaptive_v1', str(session_day), int(limit)))
    return [{'strategy': int(r['strategy']), 'symbol': r['symbol'],
             'side': 'BUY', 'bar_date': r['bar_date']} for r in rows]


def adapt_quotes(raw):
    out = {}
    for sym, q in (raw or {}).items():
        if not q or q.get('price') is None:
            continue
        at = str(q.get('quote_at') or '')
        out[sym] = {'price': q['price'], 'quote_date': at[:10] or None}
    return out


def run_wired_fill(db, session_day, quote_fn, env=None, policy=None):
    if not cs.paper_enabled(env):
        return {'status': 'disabled', 'reason': 'ADAPTIVE_PAPER_LIVE_not_1',
                'filled': 0, 'skipped': []}
    signals = pending_signals(db, session_day, policy=policy)
    quotes = adapt_quotes(quote_fn(sorted({s['symbol'] for s in signals}))) \
        if signals else {}
    return amf.run_morning_fill(db, signals, quotes, session_day,
                                env=env, policy=policy)
