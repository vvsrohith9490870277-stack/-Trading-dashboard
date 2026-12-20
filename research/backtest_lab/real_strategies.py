"""Real frozen S1-S7 entry/exit conditions for the backtest lab.

Entry/exit conditions are computed read-only: S2-S7 call the frozen
``strategy_indicators`` functions (never edited), S1 uses the exact
formula in engine.py indicator() (close > prior 20-session high,
exit close < prior 10-session low).  The lab engine has no
exit-condition hook, so the first exit-condition session after the
signal is encoded as ``max_hold_sessions`` (time_exit at that bar's
close); stop/target percentages remain the config risk overlay, not
frozen Track A exits.  Prefilter, sleeve caps, pauses and live fill
rules are NOT reproduced here -- this is a per-strategy research
backtest, disclosed as such in run notes.
"""
import sys
from pathlib import Path

from .config import DEFAULT_CONFIG
from .engine import SignalIntent

_PAPER = Path(__file__).resolve().parents[2] / 'automation' \
    / 'paper-trading'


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
    signals = {}
    for isin, bars in bars_by_isin.items():
        if not bars:
            continue
        entry, exit_ = _conditions(strategy_id, bars)
        per_day = {}
        for i, bar in enumerate(bars):
            if not entry[i] or bar.quarantined or bar.break_flag:
                continue
            hold = config.max_hold_sessions
            for j in range(i + 1, len(bars)):
                if exit_[j]:
                    hold = max(1, j - i)
                    break
            per_day[bar.trade_date] = (bar.adj_close, hold)
        signals[isin] = per_day

    def strategy(day, history, busy_isins):
        intents = []
        for isin in sorted(signals):
            if isin in busy_isins:
                continue
            hit = signals[isin].get(day)
            if hit is None:
                continue
            trigger, hold = hit
            intents.append(SignalIntent(
                isin=isin, trigger_adj=trigger,
                stop_adj=trigger * (1.0 - config.stop_pct),
                target_adj=trigger * (1.0 + config.target_pct),
                max_hold_sessions=hold))
        return intents
    return strategy
