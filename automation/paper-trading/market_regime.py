"""WP-52.6a market regime classifier + strategy fitness lookup (contract C1).

Pure functions only: no database client, no network, no broker, no orders.
Thresholds live in regime_policy.json and the fitness matrix in
strategy_fitness.json; both are provisional until VVS approves Gate G1.

Inputs dict for classify_day (all floats, computed by the caller from bars
on or before the trade date):
  index_close, sma50, sma200        NIFTY50-INDEX close and its SMAs
  sma200_slope_20                   SMA200 today / SMA200 20 sessions ago - 1
  breadth_above_sma50               share of universe with close > SMA50 (0-1)
  breadth_above_sma200              share of universe with close > SMA200 (0-1)
  vol_20_ann                        20-session annualised index volatility
  vol_1y_median_ann                 median of that vol over the past year

Rules run Bear -> Bull -> Pullback -> Choppy; if nothing matches (or any
input is missing/invalid) the day is "unclassified", never guessed.
"""
import math

REGIMES = ('bull', 'pullback', 'choppy', 'bear', 'unclassified')
FITNESS = ('best', 'partial', 'not', 'unclassified')
_REQUIRED = ('index_close', 'sma50', 'sma200', 'sma200_slope_20',
             'breadth_above_sma50', 'breadth_above_sma200',
             'vol_20_ann', 'vol_1y_median_ann')


def _valid(inputs):
    if not isinstance(inputs, dict):
        return False
    for key in _REQUIRED:
        value = inputs.get(key)
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            return False
        if not math.isfinite(value):
            return False
    if inputs['index_close'] <= 0 or inputs['sma50'] <= 0 \
            or inputs['sma200'] <= 0:
        return False
    for key in ('breadth_above_sma50', 'breadth_above_sma200'):
        if not 0.0 <= inputs[key] <= 1.0:
            return False
    return inputs['vol_20_ann'] >= 0 and inputs['vol_1y_median_ann'] > 0


def classify_day(inputs, policy):
    """One day's raw regime from inputs + policy thresholds (contract C1)."""
    if not _valid(inputs) or not isinstance(policy, dict):
        return 'unclassified'
    close, sma50, sma200 = (inputs['index_close'], inputs['sma50'],
                            inputs['sma200'])
    slope = inputs['sma200_slope_20']
    b50, b200 = inputs['breadth_above_sma50'], inputs['breadth_above_sma200']
    vol_ratio = inputs['vol_20_ann'] / inputs['vol_1y_median_ann']
    try:
        bear, bull = policy['bear'], policy['bull']
        pull, chop = policy['pullback'], policy['choppy']
        if close < sma200 and slope <= bear['sma200_slope_20_max'] \
                and b200 <= bear['breadth_above_sma200_max']:
            return 'bear'
        if close > sma50 and sma50 > sma200 \
                and slope >= bull['sma200_slope_20_min'] \
                and b50 >= bull['breadth_above_sma50_min'] \
                and b200 >= bull['breadth_above_sma200_min'] \
                and vol_ratio <= bull['vol_ratio_max']:
            return 'bull'
        if close < sma50 and close > sma200 \
                and slope >= pull['sma200_slope_20_min'] \
                and b200 >= pull['breadth_above_sma200_min']:
            return 'pullback'
        if abs(close / sma200 - 1.0) <= chop['close_vs_sma200_abs_max'] \
                and abs(slope) <= chop['sma200_slope_20_abs_max'] \
                and chop['breadth_above_sma50_min'] <= b50 \
                <= chop['breadth_above_sma50_max']:
            return 'choppy'
    except (KeyError, TypeError):
        return 'unclassified'
    return 'unclassified'


def apply_hysteresis(raw_states, days=2):
    """Smooth raw regimes: a change needs `days` consecutive raw days.

    The first raw state seeds the smoothed series. "unclassified" is a
    state like any other, so one odd day never flips the published regime.
    """
    if days < 1:
        raise ValueError('hysteresis_days_must_be_positive')
    out, current, pending, count = [], None, None, 0
    for raw in raw_states:
        if current is None:
            current = raw
        elif raw == current:
            pending, count = None, 0
        elif raw == pending:
            count += 1
            if count >= days:
                current, pending, count = raw, None, 0
        else:
            pending, count = raw, 1
            if count >= days:  # days == 1
                current, pending, count = raw, None, 0
        out.append(current)
    return out


def fitness_for(strategy_id, regime, matrix):
    """best|partial|not for a strategy in a regime (contract C1).

    Unknown strategy, unknown regime or an unclassified regime returns
    "unclassified" -- the UI must show that, never a guessed badge.
    """
    if regime not in REGIMES or regime == 'unclassified':
        return 'unclassified'
    try:
        value = matrix['strategies'][str(int(strategy_id))][regime]
    except (KeyError, TypeError, ValueError):
        return 'unclassified'
    return value if value in FITNESS else 'unclassified'
