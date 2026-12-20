"""Real frozen S1-S7 entry/exit conditions for the backtest lab.

Entry/exit conditions are computed read-only: S2-S7 call the frozen
``strategy_indicators`` functions (never edited), S1 uses the exact
formula in engine.py indicator() (close > prior 20-session high,
exit close < prior 10-session low).  Exits are the frozen
exit_condition, plus for S7 its frozen 10% trailing stop
(read-only fraction, validated against the frozen rule text):
whichever triggers first exits, trail_gap before a queued SMA50
signal_exit at the same open, then trail_touch.  S1-S6 keep pure
next-session-open 'signal_exit'; stop/target are None for all
(no overlay exits).  Prefilter,
sleeve caps, pauses and live fill
rules are NOT reproduced here -- this is a per-strategy research
backtest, disclosed as such in run notes.
"""
import json
import sys
from pathlib import Path

from .config import DEFAULT_CONFIG
from .engine import SignalIntent

_PAPER = Path(__file__).resolve().parents[2] / 'automation' \
    / 'paper-trading'


def s7_trailing_stop_pct():
    """Frozen S7 trailing distance as a fraction (0.10).

    Read-only: the fraction comes from config.json
    ``strategy_07_trail_fraction`` and is validated against the
    frozen strategy_rules.json trailing_update text, exactly as
    the live engine refuses to start on disagreement.  Fail
    closed on any mismatch -- never silently default.
    """
    config = json.loads((_PAPER / 'config.json').read_text())
    rules = json.loads(
        (_PAPER / 'strategy_rules.json').read_text())
    fraction = config.get('strategy_07_trail_fraction')
    if fraction is None or not 0.0 < float(fraction) < 1.0:
        raise ValueError(
            'strategy_07_trail_fraction missing/invalid: %r'
            % (fraction,))
    fraction = float(fraction)
    token = ('%g' % fraction).lstrip('0') + '*H'
    if token not in rules['7']['trailing_update']:
        raise ValueError(
            'strategy_07_trail_fraction %r disagrees with frozen '
            'S7 trailing_update' % (fraction,))
    return 1.0 - fraction


def _conditions(strategy_id, bars):
    """(entry_flags, exit_flags) aligned with bars (adjusted OHLC)."""
    import pandas as pd
    frame = pd.DataFrame({
        'open': [b.adj_open for b in bars],
        'high': [b.adj_high for b in bars],
        'low': [b.adj_low for b in bars],
        'close': [b.adj_close for b in bars],
        'volume': [b.volume for b in bars],
    })
    sid = int(strategy_id)
    if sid == 1:
        entry = frame.close > frame.high.shift().rolling(20).max()
        exit_ = frame.close < frame.low.shift().rolling(10).min()
    elif 2 <= sid <= 7:
        if str(_PAPER) not in sys.path:
            sys.path.insert(0, str(_PAPER))
        import strategy_indicators
        out = getattr(strategy_indicators, 'strategy_%d' % sid)(frame)
        entry, exit_ = out['entry_condition'], out['exit_condition']
    else:
        raise ValueError('strategy_id must be 1..7, got %r'
                         % (strategy_id,))
    return ([bool(x) for x in entry.fillna(False)],
            [bool(x) for x in exit_.fillna(False)])


def real_strategy(strategy_id, bars_by_isin, config=DEFAULT_CONFIG):
    """Engine strategy callable using real S1-S7 conditions.

    Signals are precomputed once per ISIN from adjusted bars; the
    callable only emits an intent on a signal date (no look-ahead:
    conditions at t use bars <= t, fill is t+1 open in the engine).
    """
    trailing_pct = (s7_trailing_stop_pct()
                    if int(strategy_id) == 7 else None)
    signals = {}
    exit_dates = {}
    for isin, bars in bars_by_isin.items():
        if not bars:
            continue
        entry, exit_ = _conditions(strategy_id, bars)
        exit_dates[isin] = {bar.trade_date
                            for bar, flag in zip(bars, exit_) if flag}
        per_day = {}
        for i, bar in enumerate(bars):
            if not entry[i] or bar.quarantined or bar.break_flag:
                continue
            per_day[bar.trade_date] = bar.adj_close
        signals[isin] = per_day

    def strategy(day, history, busy_isins):
        intents = []
        for isin in sorted(signals):
            if isin in busy_isins:
                continue
            trigger = signals[isin].get(day)
            if trigger is None:
                continue
            intents.append(SignalIntent(
                isin=isin, trigger_adj=trigger,
                stop_adj=None, target_adj=None,
                trailing_stop_pct=trailing_pct))
        return intents
    strategy.exit_dates_by_isin = exit_dates
    return strategy
