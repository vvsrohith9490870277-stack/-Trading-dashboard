"""Wiring: signal source + quote source for adaptive paper morning fill.

Signal source: adaptive_top_picks rank-1 fillable picks, latest bar_date
before session_day (namespace adaptive_v1), plus SELL signals for open
adaptive_paper_v1 positions whose own strategy exit rule fired on stored
daily_ohlcv closes since entry (live/adaptive_paper_exits.py, owner
decision 1 Jan 2027). SELLs are listed before BUYs. Quote source: adapter over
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
    buys = pending_signals(db, session_day, policy=policy)
    # Exits first, then entries -- the shadow engine fills pending SELLs
    # before BUYs at the open (adaptive_engine.py:1320-1322), so a sleeve
    # slot freed by its strategy's exit rule can be refilled by that
    # sleeve's rank-1 pick in the same 09:16 run.
    import adaptive_paper_exits as ape
    try:
        sells, exit_checks = ape.exit_signals(db, session_day)
    except Exception as e:  # exits unavailable: hold positions, still do BUYs
        sells, exit_checks = [], [{'exit': False,
                                   'reason': 'exit_evaluation_unavailable',
                                   'error': type(e).__name__}]
    signals = sells + buys
    quotes = adapt_quotes(quote_fn(sorted({s['symbol'] for s in signals}))) \
        if signals else {}
    out = amf.run_morning_fill(db, signals, quotes, session_day,
                               env=env, policy=policy)
    out['exit_checks'] = exit_checks
    out['exit_signals'] = len(sells)
    return out
