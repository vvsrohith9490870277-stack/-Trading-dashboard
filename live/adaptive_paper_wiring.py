"""Wiring: signal source + quote source for adaptive paper morning fill.

Signal source: adaptive_top_picks rank-1 fillable picks for the
previous regular session only (namespace adaptive_v1), plus SELL
signals for open adaptive_paper_v1 positions whose own strategy exit
rule fired on stored daily_ohlcv closes since entry
(live/adaptive_paper_exits.py, owner decision 1 Jan 2027). SELLs are
listed before BUYs. All 17 strategies (101-109, 201-208) are eligible
from Mon 2027-01-04 (VVS 2027-01-01), Rs15,000/sleeve, 1 slot each.

Stale-input safety: if adaptive_archive/adaptive_eod was
BLOCKED_STALE_INPUT and no picks were published for the previous
regular session, BUYs are withheld (picks_stale in the report) --
an older pick is never filled as if fresh. Exits do not depend on
shadow rows or picks: they read stored daily_ohlcv directly, so open
positions can still close on a stale-input morning. Quote source:
adapter over engine MarketData.quotes() output
{symbol:{price,quote_at}} -> morning fill {symbol:{price,quote_date}}.
Disabled by default: run_wired_fill requires ADAPTIVE_PAPER_LIVE=1.
"""
from datetime import date, timedelta

import adaptive_morning_fill as amf
import candidate_shadow as cs


def previous_regular_session(session_day):
    """Previous regular trading session before session_day (config
    calendar via adaptive_observation), or None when it cannot be
    determined within 15 calendar days."""
    try:
        import adaptive_observation as aobs
        is_regular = aobs.is_regular_session_date
    except Exception:  # calendar unavailable: weekday-only fallback
        def is_regular(d):
            return date.fromisoformat(str(d)[:10]).weekday() < 5
    day = date.fromisoformat(str(session_day)[:10])
    for _ in range(15):
        day -= timedelta(days=1)
        if is_regular(day.isoformat()):
            return day.isoformat()
    return None


def _pending(db, session_day, limit=100, policy=None):
    """(BUY signals, meta). Only picks whose bar_date is exactly the
    previous regular session are offered; older picks are stale."""
    policy = amf.load_policy() if policy is None else policy
    eligible = [int(s) for s in (policy.get('eligible_strategies')
                                 or policy['strategies'])]
    replay_only = {int(s) for s in
                   (policy.get('replay_only_strategies') or [])}
    eligible = [s for s in eligible if s not in replay_only]
    expected = previous_regular_session(session_day)
    rows = db.query(
        'SELECT MAX(bar_date) AS bar_date FROM adaptive_top_picks '
        'WHERE namespace=? AND bar_date<? LIMIT 1',
        ('adaptive_v1', str(session_day)))
    latest = str(rows[0]['bar_date'])[:10] if rows and rows[0].get(
        'bar_date') else None
    meta = {'picks_bar_date': latest,
            'picks_expected_bar_date': expected,
            'picks_stale': bool(latest and expected and latest != expected)}
    if not latest or (expected and latest != expected):
        return [], meta
    marks = ','.join('?' * len(eligible))
    rows = db.query(
        'SELECT strategy,symbol,bar_date FROM adaptive_top_picks '
        'WHERE namespace=? AND rank=1 AND fillable=1 AND symbol IS NOT NULL '
        f'AND strategy IN ({marks}) AND bar_date=? '
        'ORDER BY strategy LIMIT ?',
        ('adaptive_v1', *eligible, latest, int(limit)))
    return [{'strategy': int(r['strategy']), 'symbol': r['symbol'],
             'side': 'BUY', 'bar_date': r['bar_date']} for r in rows], meta


def pending_signals(db, session_day, limit=100, policy=None):
    return _pending(db, session_day, limit=limit, policy=policy)[0]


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
    buys, picks_meta = _pending(db, session_day, policy=policy)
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
    out.update(picks_meta)
    return out
