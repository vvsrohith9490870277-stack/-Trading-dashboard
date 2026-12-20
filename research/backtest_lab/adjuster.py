"""Corporate-action adjustment engine (per ISIN, never per symbol).

Price series adjusts for split / bonus / rights only.  Dividends feed
a separate total-return series (tr_close) so indicator prices are not
silently rewritten by dividend history.  Volume inverse-adjusts on
split/bonus only.

Fail-closed rules:
- an unparsed corporate action is quarantined, never guessed;
- after adjustment, a >35% close-to-close jump (config.jump_gate)
  quarantines that symbol-date instead of being silently kept;
- a demerger marks a series break: no factor is invented and the
  return across the ex-date is excluded from the jump gate;
- a merger terminates the ISIN (see local_warehouse.record_merger).
"""
import re
from dataclasses import dataclass

from .config import DEFAULT_CONFIG


@dataclass(frozen=True)
class ParsedAction:
    kind: str            # split|bonus|rights|dividend|demerger|merger
    ratio_text: str
    factor: float        # price factor, None when not applicable
    volume_factor: float # multiplier for pre-ex volume, None if n/a
    dividend_inr: float  # set for dividends only
    status: str          # parsed|quarantined|break|termination


def split_factor(old_face_value, new_face_value):
    """Split FV X -> Y: pre-ex prices multiply by Y/X."""
    if old_face_value <= 0 or new_face_value <= 0:
        raise ValueError('face values must be > 0')
    if new_face_value >= old_face_value:
        raise ValueError('split must reduce face value')
    return new_face_value / old_face_value


def bonus_factor(new_shares, held_shares):
    """Bonus A new per B held: factor B/(A+B)."""
    if new_shares <= 0 or held_shares <= 0:
        raise ValueError('bonus ratio parts must be > 0')
    return held_shares / (new_shares + held_shares)


def rights_factor(offered, held, issue_price, cum_close):
    """Rights N per O at issue P, cum close C, capped at 1."""
    if offered <= 0 or held <= 0 or issue_price < 0 or cum_close <= 0:
        raise ValueError('bad rights terms')
    factor = (held * cum_close + offered * issue_price) / \
        ((held + offered) * cum_close)
    return min(1.0, factor)


def dividend_factor(dividend_inr, prior_close):
    """Total-return factor (C-D)/C using the prior close."""
    if dividend_inr < 0 or prior_close <= 0:
        raise ValueError('bad dividend terms')
    if dividend_inr >= prior_close:
        raise ValueError('dividend >= prior close: quarantine, '
                         'do not adjust')
    return (prior_close - dividend_inr) / prior_close


_SPLIT_RE = re.compile(
    r'split.*?from\s*(?:rs\.?|inr)?\s*([0-9]+(?:\.[0-9]+)?)\s*'
    r'(?:to|/-?\s*to)\s*(?:rs\.?|inr)?\s*([0-9]+(?:\.[0-9]+)?)',
    re.IGNORECASE)
_BONUS_RE = re.compile(r'bonus\s*([0-9]+)\s*[:/]\s*([0-9]+)',
                       re.IGNORECASE)
_DIVIDEND_RE = re.compile(
    r'dividend[^0-9]*?(?:rs\.?|inr)?\s*([0-9]+(?:\.[0-9]+)?)',
    re.IGNORECASE)
_RIGHTS_RE = re.compile(r'rights?\s*([0-9]+)\s*[:/]\s*([0-9]+)',
                        re.IGNORECASE)


def parse_corp_action_text(text, cum_close=None, issue_price=None):
    """Parse NSE purpose text into a ParsedAction.

    Anything unrecognised returns status='quarantined' with no factor:
    the caller must surface it, never apply a guessed adjustment.
    Rights need an issue price and cum close; without them the action
    quarantines instead of assuming par.
    """
    raw = (text or '').strip()
    lowered = raw.lower()
    if 'demerger' in lowered or 'spin' in lowered:
        return ParsedAction('demerger', raw, None, None, None, 'break')
    if 'amalgamation' in lowered or 'merger' in lowered:
        return ParsedAction('merger', raw, None, None, None,
                            'termination')
    match = _SPLIT_RE.search(raw)
    if match:
        old_fv, new_fv = float(match.group(1)), float(match.group(2))
        factor = split_factor(old_fv, new_fv)
        return ParsedAction('split', '%g:%g' % (old_fv, new_fv),
                            factor, 1.0 / factor, None, 'parsed')
    match = _BONUS_RE.search(raw)
    if match:
        new, held = int(match.group(1)), int(match.group(2))
        factor = bonus_factor(new, held)
        return ParsedAction('bonus', '%d:%d' % (new, held), factor,
                            1.0 / factor, None, 'parsed')
    match = _RIGHTS_RE.search(raw)
    if match:
        offered, held = int(match.group(1)), int(match.group(2))
        if cum_close is None or issue_price is None:
            return ParsedAction('rights', '%d:%d' % (offered, held),
                                None, None, None, 'quarantined')
        factor = rights_factor(offered, held, issue_price, cum_close)
        return ParsedAction('rights', '%d:%d' % (offered, held),
                            factor, 1.0, None, 'parsed')
    match = _DIVIDEND_RE.search(raw)
    if match:
        dividend = float(match.group(1))
        return ParsedAction('dividend', 'rs%g' % dividend, None, 1.0,
                            dividend, 'parsed')
    return ParsedAction('unknown', raw, None, None, None, 'quarantined')


def _suffix_products(actions, bar_dates, key):
    """For each bar date, product of action[key] over ex_date > date."""
    ordered = sorted(actions, key=lambda a: a['ex_date'], reverse=True)
    result = {}
    product = 1.0
    idx = 0
    for day in sorted(bar_dates, reverse=True):
        while idx < len(ordered) and ordered[idx]['ex_date'] > day:
            value = ordered[idx][key]
            if value is not None:
                product *= value
            idx += 1
        result[day] = product
    return result


def rebuild_adjusted(conn, isin=None, config=DEFAULT_CONFIG):
    """Rebuild adjusted_bars from raw_bhavcopy + corp_actions.

    Idempotent: existing adjusted rows and open jump-quarantine rows
    for the rebuilt ISINs are replaced, so rerunning after a new
    corporate action lands produces the same table every time.
    Returns a stats dict; quarantined actions/jumps are counted and
    stored, never swallowed.
    """
    if isin is not None:
        isins = [isin]
    else:
        isins = [r['isin'] for r in conn.execute(
            'SELECT DISTINCT isin FROM raw_bhavcopy ORDER BY isin')]
    stats = {'isins': 0, 'bars': 0, 'quarantined_jumps': 0,
             'quarantined_actions': 0, 'breaks': 0}
    for one_isin in isins:
        bars = conn.execute(
            'SELECT * FROM raw_bhavcopy WHERE isin = ? '
            'ORDER BY trade_date, series', (one_isin,)).fetchall()
        if not bars:
            continue
        actions = [dict(r) for r in conn.execute(
            'SELECT * FROM corp_actions WHERE isin = ? '
            'ORDER BY ex_date', (one_isin,))]
        price_actions = [a for a in actions
                         if a['status'] == 'parsed'
                         and a['factor'] is not None]
        volume_actions = [a for a in actions
                          if a['status'] == 'parsed'
                          and a['kind'] in ('split', 'bonus')
                          and a['volume_factor'] is not None]
        break_dates = sorted(a['ex_date'] for a in actions
                             if a['status'] == 'break')
        quarantined = [a for a in actions
                       if a['status'] == 'quarantined']
        stats['quarantined_actions'] += len(quarantined)

        dates = sorted({b['trade_date'] for b in bars})
        price_factor = _suffix_products(price_actions, dates, 'factor')
        volume_factor = _suffix_products(volume_actions, dates,
                                         'volume_factor')
        # Dividend total-return factors need the prior raw close.
        close_by_date = {}
        for bar in bars:
            close_by_date.setdefault(bar['trade_date'], bar['close'])
        dividend_actions = []
        for action in actions:
            if action['kind'] != 'dividend' \
                    or action['status'] != 'parsed' \
                    or action['dividend_inr'] is None:
                continue
            prior = [d for d in dates if d < action['ex_date']]
            if not prior:
                stats['quarantined_actions'] += 1
                continue
            try:
                factor = dividend_factor(
                    action['dividend_inr'],
                    close_by_date[prior[-1]])
            except ValueError:
                stats['quarantined_actions'] += 1
                continue
            dividend_actions.append(
                {'ex_date': action['ex_date'], 'factor': factor})
        tr_factor = _suffix_products(dividend_actions, dates, 'factor')

        conn.execute('DELETE FROM adjusted_bars WHERE isin = ?',
                     (one_isin,))
        conn.execute(
            "DELETE FROM quarantine_jumps WHERE isin = ? "
            "AND reason = 'jump_gate'", (one_isin,))
        # First bar on/after each demerger ex-date carries the break.
        break_bar_dates = set()
        for ex_date in break_dates:
            after = [d for d in dates if d >= ex_date]
            if after:
                break_bar_dates.add(after[0])
        prev = None  # (trade_date, adj_close)
        for bar in bars:
            day = bar['trade_date']
            factor = price_factor[day]
            adj_close = bar['close'] * factor
            is_break = 1 if day in break_bar_dates else 0
            if is_break:
                stats['breaks'] += 1
            if prev is not None and prev[0] < day and not is_break \
                    and prev[1] > 0:
                jump = adj_close / prev[1] - 1.0
                if abs(jump) > config.jump_gate:
                    conn.execute(
                        'INSERT OR REPLACE INTO quarantine_jumps'
                        '(isin, trade_date, prev_date, prev_adj_close, '
                        'adj_close, jump_pct, reason, status) '
                        "VALUES (?, ?, ?, ?, ?, ?, 'jump_gate', 'open')",
                        (one_isin, day, prev[0], prev[1], adj_close,
                         jump))
                    stats['quarantined_jumps'] += 1
            conn.execute(
                'INSERT OR REPLACE INTO adjusted_bars'
                '(trade_date, isin, symbol, series, adj_open, '
                'adj_high, adj_low, adj_close, adj_volume, raw_close, '
                'factor, tr_close, break_flag) '
                'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
                (day, one_isin, bar['symbol'], bar['series'],
                 bar['open'] * factor, bar['high'] * factor,
                 bar['low'] * factor, adj_close,
                 bar['volume'] * volume_factor[day], bar['close'],
                 factor, adj_close * tr_factor[day], is_break))
            stats['bars'] += 1
            if prev is None or day > prev[0]:
                prev = (day, adj_close)
        stats['isins'] += 1
    conn.commit()
    return stats
