"""Exit signals for the simulated adaptive paper book (adaptive_paper_v1).

Owner decision 1 Jan 2027: an adaptive paper position (all 17
strategies, 101-109 and 201-208) closes
when THAT strategy's own existing exit rule fires -- the same
exit_condition the shadow engine evaluates (candidate_shadow.make_evaluator
-> adaptive_candidates.candidate_signals). No new rule, no parameter change.

When: the 09:16 IST morning fill. Bars are the stored daily_ohlcv rows
with trade_date < session_day, i.e. completed sessions only; the newest
one is the previous session. The shadow engine checks exit_condition on
each close while a symbol is held and fills the SELL at the next open
(adaptive_engine.py:1507-1544, 1320-1322). The morning fill is that next
open, so a SELL emitted here fills at the session quote, exactly like the
shadow book. Because adaptive_eod missed sessions, every stored close from
the position's entry_date (first close while held: filled at that open)
through the newest stored close is checked, not only the newest one, so a
one-day exit event (e.g. C104 cross-down) on a missed day is not lost.

Data: stored daily_ohlcv only (never shadow rows, which are empty while
the NSE archive is blocked). Corporate-action back-adjustment is applied
point-in-time as the simulator does (adaptive_engine.back_adjust_ohlc_pit).
If the data the rule needs is missing (no bars, the held symbol has no bar
on the newest stored session, unreadable table), no SELL is emitted for
that position and the reason is reported -- never guessed.
"""
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
for _p in (str(HERE), str(LIB)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import candidate_shadow as cs

# Calendar days of history loaded before the earliest entry: covers the
# 252-session windows of the rank rules plus warm-up for SMA200/EMA.
LOOKBACK_CALENDAR_DAYS = 700
# Only 105/106 exits need the whole-universe panel (cross-sectional
# ranks); 101's exit is single-symbol (close < SMA50).
UNIVERSE_STRATEGIES = (105, 106)


def _rows(db, sql, args=()):
    return [dict(r) for r in db.query(sql, args)]


def open_paper_positions(db):
    return _rows(
        db,
        'SELECT strategy,symbol,entry_date,qty,entry_price FROM '
        'adaptive_candidate_trades WHERE namespace=? AND mode=? '
        'AND exit_date IS NULL ORDER BY strategy,symbol LIMIT 500',
        (cs.PAPER_NAMESPACE, cs.PAPER_MODE))


def _latest_stored_session(db, session_day):
    rows = _rows(db, 'SELECT MAX(trade_date) AS d FROM daily_ohlcv '
                     'WHERE trade_date<?', (str(session_day),))
    d = rows[0]['d'] if rows else None
    return str(d)[:10] if d else None


def _load_symbol(db, symbol, start, latest):
    return _rows(
        db,
        'SELECT symbol,trade_date,open,high,low,close,volume FROM daily_ohlcv '
        'WHERE symbol=? AND trade_date>=? AND trade_date<=? '
        'ORDER BY trade_date LIMIT 2000',
        (symbol, start, latest + 'T23:59:59' if len(latest) == 10 else latest))


def _load_universe(db, start, latest):
    # Whole-universe closes for the cross-sectional ranks (105/106).
    # Only the columns the rank pivot reads (symbol/trade_date/close),
    # one bounded range read, cached across positions in exit_signals.
    return _rows(
        db,
        'SELECT symbol,trade_date,close FROM daily_ohlcv '
        'WHERE trade_date>=? AND trade_date<=? ORDER BY trade_date,symbol '
        'LIMIT 600000',
        (start, latest + 'T23:59:59' if len(latest) == 10 else latest))


def _corp_actions(db, symbol, latest):
    try:
        return _rows(
            db,
            'SELECT symbol,ex_date,kind,ratio_num,ratio_den FROM '
            'paper_corporate_actions WHERE symbol=? AND ex_date<=? LIMIT 100',
            (symbol, latest))
    except Exception as e:  # table absent -> no recorded actions
        if 'no such table' in str(e).lower():
            return []
        raise


def _frame(rows, columns=('symbol', 'trade_date', 'open', 'high',
                           'low', 'close', 'volume')):
    import pandas as pd
    df = pd.DataFrame(rows, columns=list(columns))
    df['trade_date'] = df['trade_date'].astype(str).str[:10]
    return df


def evaluate_position(db, pos, latest, universe_cache):
    """Return dict(exit: bool, reason, exit_bar, checked_from)."""
    import adaptive_candidates as ac
    import adaptive_engine as ae
    sid, sym = int(pos['strategy']), str(pos['symbol'])
    entry_date = str(pos['entry_date'])[:10]
    if sid not in ac.CANDIDATE_STRATEGIES:
        return {'exit': False, 'reason': 'unknown_strategy'}
    if latest < entry_date:
        # Stored bars end before this position was entered (stale
        # archive): no close while held exists to check. Hold.
        return {'exit': False,
                'reason': 'exit_data_unavailable_bars_before_entry',
                'checked_through': latest}
    start = (date.fromisoformat(entry_date)
             - timedelta(days=LOOKBACK_CALENDAR_DAYS)).isoformat()
    bars = _load_symbol(db, sym, start, latest)
    if not bars:
        return {'exit': False, 'reason': 'exit_data_unavailable_no_bars'}
    df = _frame(bars)
    if str(df['trade_date'].iloc[-1]) != latest:
        return {'exit': False, 'reason': 'exit_data_unavailable_symbol_bar_missing',
                'symbol_latest_bar': str(df['trade_date'].iloc[-1])}
    cas = _corp_actions(db, sym, latest)
    if cas:
        df = ae.back_adjust_ohlc_pit(df, cas, latest)
    universe = None
    sector_map = None
    if sid in UNIVERSE_STRATEGIES:
        if 'u' not in universe_cache:
            universe_cache['u'] = _frame(
                _load_universe(db, start, latest),
                columns=('symbol', 'trade_date', 'close'))
        universe = universe_cache['u']
        if sid == 106:
            sector_map = cs.load_universe_sector_map()
            universe = cs.with_sector_column(universe, sector_map)
    out = ac.candidate_signals(sid, df, universe=universe, sector_map=sector_map)
    held = out[(out['trade_date'] >= entry_date) & (out['trade_date'] <= latest)]
    fired = held[held['exit_condition'].astype(bool)]
    if len(fired):
        return {'exit': True, 'reason': 'strategy_exit_rule',
                'exit_bar': str(fired['trade_date'].iloc[0]),
                'checked_from': entry_date, 'checked_through': latest}
    return {'exit': False, 'reason': 'exit_rule_not_fired',
            'checked_from': entry_date, 'checked_through': latest}


def exit_signals(db, session_day):
    """SELL signals for open adaptive paper positions whose own strategy
    exit rule fired on a stored close since entry. Returns (signals, checks)."""
    positions = open_paper_positions(db)
    checks = []
    if not positions:
        return [], checks
    try:
        latest = _latest_stored_session(db, session_day)
    except Exception as e:
        latest = None
        err = type(e).__name__
    if latest is None:
        for p in positions:
            checks.append({'strategy': int(p['strategy']), 'symbol': p['symbol'],
                           'exit': False,
                           'reason': 'exit_data_unavailable_no_stored_session'})
        return [], checks
    signals, cache = [], {}
    for p in positions:
        sid, sym = int(p['strategy']), str(p['symbol'])
        try:
            res = evaluate_position(db, p, latest, cache)
        except Exception as e:  # never guess: report and hold
            res = {'exit': False, 'reason': 'exit_evaluation_error',
                   'error': type(e).__name__}
        checks.append({'strategy': sid, 'symbol': sym,
                       'entry_date': str(p['entry_date'])[:10],
                       'latest_stored_session': latest, **res})
        if res.get('exit'):
            signals.append({'strategy': sid, 'symbol': sym, 'side': 'SELL',
                            'bar_date': res.get('exit_bar'),
                            'reason': 'strategy_exit_rule'})
    return signals, checks
