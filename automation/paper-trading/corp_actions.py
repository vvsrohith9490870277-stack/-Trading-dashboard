"""Corporate-action price-jump guard (SM-5, W53).

Protects swing stop evaluation from mistaking a split/bonus/large
ex-dividend price step for a real stop hit. Library only: not wired into
the engine or Track A; ``corporate_actions.py`` (the existing position
adjuster) is untouched.

Ratio convention (same as reference_feeds.classify /
corporate_actions.py): ``ratio_num / ratio_den`` is the TOTAL number of
shares after the action per share before it. So a 1-share-becomes-2 split
and a 1:1 bonus are both stored as ratio_num=2, ratio_den=1, prices divide
by 2 and quantity doubles. Callers holding a raw "1:1 bonus" announcement
ratio must convert first ((1+1)/1), exactly as reference_feeds does.
"""
import sqlite3
from datetime import datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')

ACTION_TYPES = ('SPLIT', 'BONUS', 'DIVIDEND', 'RIGHTS')
# Overnight drop at/above this fraction is treated as a suspected
# unadjusted corporate action even with no action record on file.
LARGE_DROP_FRACTION = 0.25
# Next open within this fraction of the action-implied price counts as a
# match for that action.
RATIO_TOLERANCE = 0.03

SCHEMA = (
    'CREATE TABLE IF NOT EXISTS corp_actions_cache('
    'symbol TEXT NOT NULL, ex_date TEXT NOT NULL, '
    'action_type TEXT NOT NULL, ratio_num INTEGER, ratio_den INTEGER, '
    'dividend_inr REAL, source TEXT NOT NULL, fetched_at TEXT NOT NULL, '
    'PRIMARY KEY (symbol, ex_date, action_type))'
)


def ensure_corp_actions_cache(conn):
    """Create the cache table if absent (additive only)."""
    conn.execute(SCHEMA)
    conn.commit()


def _action_type(action):
    if not isinstance(action, dict):
        return ''
    raw = action.get('action_type') or action.get('kind') or ''
    kind = str(raw).strip().upper()
    if kind in ('CASH_DIVIDEND', 'EXTRAORDINARY_DIVIDEND'):
        return 'DIVIDEND'
    return kind


def _multiplier(action):
    """Shares-after per share-before for SPLIT/BONUS, else None."""
    if _action_type(action) not in ('SPLIT', 'BONUS'):
        return None
    num, den = action.get('ratio_num'), action.get('ratio_den')
    if isinstance(num, bool) or isinstance(den, bool):
        return None
    try:
        num, den = float(num), float(den)
    except (TypeError, ValueError):
        return None
    if num <= 0 or den <= 0:
        return None
    return num / den


def _dividend_inr(action):
    if _action_type(action) != 'DIVIDEND':
        return None
    value = action.get('dividend_inr')
    if value is None and action.get('cash_paise') is not None:
        try:
            value = float(action['cash_paise']) / 100.0
        except (TypeError, ValueError):
            return None
    try:
        value = float(value)
    except (TypeError, ValueError):
        return None
    return value if value > 0 else None


def upsert_corp_action(conn, symbol, ex_date, action_type, ratio_num=None,
                       ratio_den=None, dividend_inr=None, source='manual',
                       fetched_at=None):
    """Insert/update one cached action. Raises ValueError on a bad type so
    a typo cannot silently store an action the guard will ignore."""
    kind = _action_type({'action_type': action_type})
    if kind not in ACTION_TYPES:
        raise ValueError('unknown corp action_type: %r' % (action_type,))
    ensure_corp_actions_cache(conn)
    stamp = fetched_at or datetime.now(IST).isoformat(timespec='seconds')
    conn.execute(
        'INSERT INTO corp_actions_cache(symbol, ex_date, action_type, '
        'ratio_num, ratio_den, dividend_inr, source, fetched_at) '
        'VALUES(?,?,?,?,?,?,?,?) '
        'ON CONFLICT(symbol, ex_date, action_type) DO UPDATE SET '
        'ratio_num=excluded.ratio_num, ratio_den=excluded.ratio_den, '
        'dividend_inr=excluded.dividend_inr, source=excluded.source, '
        'fetched_at=excluded.fetched_at',
        (str(symbol).strip().upper(), str(ex_date), kind, ratio_num,
         ratio_den, dividend_inr, source, stamp))
    conn.commit()


def get_corp_actions(conn, symbol, ex_date):
    """Cached actions for (symbol, ex_date) as dicts; [] if none/unreadable."""
    try:
        rows = conn.execute(
            'SELECT symbol, ex_date, action_type, ratio_num, ratio_den, '
            'dividend_inr, source, fetched_at FROM corp_actions_cache '
            'WHERE symbol=? AND ex_date=? ORDER BY action_type',
            (str(symbol).strip().upper(), str(ex_date))).fetchall()
    except sqlite3.Error:
        return []
    keys = ('symbol', 'ex_date', 'action_type', 'ratio_num', 'ratio_den',
            'dividend_inr', 'source', 'fetched_at')
    return [dict(zip(keys, row)) for row in rows]


def detect_unadjusted_price_jump(prev_close, next_open, corp_action=None):
    """Is this overnight step a corporate action rather than a real move?

    Returns {'is_corp_action_jump': bool, 'drop_pct': float,
    'adjusted_reference_price': float, 'reason': str}.

    Flagged when (a) the open matches the price implied by a known
    split/bonus ratio or dividend within 3%, or (b) the overnight drop is
    >= 25% with no matching record (suspected unadjusted action — a real
    crash of that size is also flagged, deliberately: downstream must
    verify before treating it as a stop hit). An ordinary gap-down
    (e.g. -8%) is not flagged. ``adjusted_reference_price`` is the
    pre-action price restated on the post-action basis, so a stop
    comparison can use it directly.
    """
    try:
        prev_close, next_open = float(prev_close), float(next_open)
    except (TypeError, ValueError):
        return {'is_corp_action_jump': False, 'drop_pct': 0.0,
                'adjusted_reference_price': 0.0, 'reason': 'invalid_price'}
    if prev_close <= 0 or next_open <= 0:
        return {'is_corp_action_jump': False, 'drop_pct': 0.0,
                'adjusted_reference_price': prev_close,
                'reason': 'invalid_price'}
    drop = (prev_close - next_open) / prev_close
    result = {'is_corp_action_jump': False, 'drop_pct': round(drop * 100, 4),
              'adjusted_reference_price': prev_close,
              'reason': 'ordinary_move'}
    multiplier = _multiplier(corp_action)
    if multiplier is not None and multiplier != 1:
        implied = prev_close / multiplier
        if abs(next_open - implied) <= RATIO_TOLERANCE * implied:
            result.update(is_corp_action_jump=True,
                          adjusted_reference_price=implied,
                          reason='matches_%s_ratio' % _action_type(corp_action).lower())
            return result
    dividend = _dividend_inr(corp_action)
    if dividend is not None:
        implied = prev_close - dividend
        if implied > 0 and abs(next_open - implied) <= \
                RATIO_TOLERANCE * prev_close:
            result.update(is_corp_action_jump=True,
                          adjusted_reference_price=implied,
                          reason='matches_dividend')
            return result
    if drop >= LARGE_DROP_FRACTION:
        # No matching record: restate the reference at the open so a stop
        # check does not fire on the unadjusted step until verified.
        result.update(is_corp_action_jump=True,
                      adjusted_reference_price=next_open,
                      reason='unexplained_drop_ge_25pct_suspected_corp_action')
    return result


def adjust_stop_for_corp_action(stop_price, qty, action):
    """Restate (stop_price, qty) on the post-action basis.

    SPLIT/BONUS: stop divides by the share multiplier, qty multiplies by
    it and floors (fractional shares are a cash-credit matter for the
    existing corporate_actions.py path, not invented here). DIVIDEND:
    stop reduces by the dividend per share, never to/below zero; qty
    unchanged. RIGHTS/unknown/no action: unchanged (manual review).
    """
    stop_price, qty = float(stop_price), int(qty)
    multiplier = _multiplier(action)
    if multiplier is not None:
        return stop_price / multiplier, int(qty * multiplier)
    dividend = _dividend_inr(action)
    if dividend is not None:
        return max(stop_price - dividend, 0.01), qty
    return stop_price, qty
