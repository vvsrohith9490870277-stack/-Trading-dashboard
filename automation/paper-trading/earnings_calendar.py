"""Earnings-week guard (SM-5, W53): local cache + fail-closed window check.

Automates the "avoid earnings week" rule for new swing entries. This module
is a library only: nothing here is wired into the engine or Track A, and it
never makes a live network call unless the caller injects a fetcher.

Cache contract:
  earnings_calendar_cache(symbol, results_date, source, fetched_at,
                          PRIMARY KEY (symbol, results_date))
The table is strictly additive (CREATE TABLE IF NOT EXISTS).

Fail-closed safety: if the cache is empty, missing, unreadable, or its most
recent fetch is older than ``fail_closed_if_stale_days`` relative to
``as_of_date``, new entries are blocked by default. A caller may explicitly
pass ``allow_stale=True`` to downgrade staleness to a warning flag; a known
results date inside the window blocks regardless of ``allow_stale``.

Staleness is judged from the newest ``fetched_at`` in the whole cache, so a
refresh is expected to cover the traded universe: after a fresh universe
refresh, "no row for this symbol" means "no known results date", not
"unknown". Refreshing only a subset and then querying outside that subset
would understate staleness; callers must not do that.

Window: a results date in [as_of - 1 day, as_of + window_trading_days]
calendar days blocks. Calendar days are used (not exchange trading days)
because this guard must stay correct without a holiday calendar; with the
default window of 5 that blocks at least as much as 5 trading days.
"""
import csv
import io
import sqlite3
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')

SCHEMA = (
    'CREATE TABLE IF NOT EXISTS earnings_calendar_cache('
    'symbol TEXT NOT NULL, results_date TEXT NOT NULL, '
    'source TEXT NOT NULL, fetched_at TEXT NOT NULL, '
    'PRIMARY KEY (symbol, results_date))'
)

_DATE_FORMATS = ('%Y-%m-%d', '%d-%b-%Y', '%d-%B-%Y', '%d-%m-%Y',
                 '%d/%m/%Y', '%Y/%m/%d')
_SYMBOL_KEYS = ('symbol', 'SYMBOL', 'Symbol', 'scrip', 'ticker')
_DATE_KEYS = ('results_date', 'meetingDate', 'meeting_date', 'date',
              'boardMeetingDate', 'resultsDate', 'DATE')
_PURPOSE_KEYS = ('purpose', 'Purpose', 'subject', 'description', 'agenda')


def ensure_earnings_cache(conn):
    """Create the cache table if absent (additive only)."""
    conn.execute(SCHEMA)
    conn.commit()


def _norm_symbol(symbol):
    return str(symbol or '').strip().upper()


def parse_date(value):
    """Best-effort date parse -> ISO 'YYYY-MM-DD' or None. Never raises."""
    if value is None:
        return None
    if isinstance(value, datetime):
        return value.date().isoformat()
    if isinstance(value, date):
        return value.isoformat()
    text = str(value).strip()
    if not text:
        return None
    # ISO datetime / date with a time suffix.
    head = text.replace('T', ' ').split(' ')[0]
    for candidate in (head, text):
        for fmt in _DATE_FORMATS:
            try:
                return datetime.strptime(candidate, fmt).date().isoformat()
            except ValueError:
                continue
    return None


def _row_to_entry(row):
    """One payload row (dict) -> (symbol, results_date) or None if malformed
    or clearly not a results/board-meeting-for-results announcement."""
    if not isinstance(row, dict):
        return None
    symbol = next((_norm_symbol(row[k]) for k in _SYMBOL_KEYS
                   if row.get(k)), '')
    raw_date = next((row[k] for k in _DATE_KEYS if row.get(k)), None)
    results_date = parse_date(raw_date)
    if not symbol or not results_date:
        return None
    purpose = next((str(row[k]) for k in _PURPOSE_KEYS if row.get(k)), '')
    if purpose:
        lowered = purpose.lower()
        # A board meeting for something else (e.g. only a dividend or a
        # fund-raise) is not an earnings date. Meetings that mention
        # results/financials count even if they also cover other items.
        if not any(word in lowered for word in
                   ('result', 'financial', 'earning', 'quarterly')):
            return None
    return symbol, results_date


def parse_nse_payload(payload, symbols=None):
    """Parse an NSE board-meeting style payload.

    Accepts a list of row dicts or a dict wrapping one under
    data/results/rows. Returns (entries, skipped) where entries is a list
    of {'symbol', 'results_date'} dicts (deduplicated, sorted) and skipped
    counts malformed / non-results / out-of-universe rows. Never raises on
    malformed rows.
    """
    rows = payload
    if isinstance(payload, dict):
        rows = next((payload[k] for k in ('data', 'results', 'rows')
                     if isinstance(payload.get(k), list)), [])
    if not isinstance(rows, list):
        return [], 0
    wanted = None
    if symbols is not None:
        wanted = {_norm_symbol(s) for s in symbols if _norm_symbol(s)}
    entries, seen, skipped = [], set(), 0
    for row in rows:
        entry = _row_to_entry(row)
        if entry is None or (wanted is not None and entry[0] not in wanted):
            skipped += 1
            continue
        if entry in seen:
            continue
        seen.add(entry)
        entries.append({'symbol': entry[0], 'results_date': entry[1]})
    entries.sort(key=lambda e: (e['symbol'], e['results_date']))
    return entries, skipped


def parse_csv_text(text, symbols=None):
    """CSV fallback import: header row with symbol + a date column
    (results_date/meetingDate/date). Same return shape as parse_nse_payload.
    """
    if not text:
        return [], 0
    try:
        rows = list(csv.DictReader(io.StringIO(str(text))))
    except csv.Error:
        return [], 0
    return parse_nse_payload(rows, symbols=symbols)


def refresh_earnings_calendar(conn, symbols, fetcher=None, timeout=10,
                              source='nse', fetched_at=None):
    """Refresh the cache for ``symbols`` via an injected fetcher.

    ``fetcher(symbols, timeout)`` must return an NSE-style payload (list or
    dict) or CSV text. With no fetcher this makes NO network call and
    reports ``no_fetcher_configured`` so the cache simply stays stale and
    the guard keeps failing closed; wiring a real feed is a separate,
    reviewed step. Returns a summary dict; never raises for a fetcher
    failure (the failure is reported and nothing is written).
    """
    symbols = [_norm_symbol(s) for s in (symbols or []) if _norm_symbol(s)]
    ensure_earnings_cache(conn)
    if fetcher is None:
        return {'ok': False, 'reason': 'no_fetcher_configured',
                'inserted': 0, 'skipped': 0, 'symbols': len(symbols)}
    try:
        payload = fetcher(symbols, timeout)
    except Exception as ex:  # noqa: BLE001 - feed failure must fail closed
        return {'ok': False, 'reason': 'fetcher_failed:%s' % type(ex).__name__,
                'inserted': 0, 'skipped': 0, 'symbols': len(symbols)}
    if isinstance(payload, (str, bytes)):
        text = payload.decode('utf-8', 'replace') \
            if isinstance(payload, bytes) else payload
        entries, skipped = parse_csv_text(text, symbols=symbols)
        source = source if source != 'nse' else 'csv'
    else:
        entries, skipped = parse_nse_payload(payload, symbols=symbols)
    stamp = fetched_at or datetime.now(IST).isoformat(timespec='seconds')
    conn.executemany(
        'INSERT INTO earnings_calendar_cache'
        '(symbol, results_date, source, fetched_at) VALUES(?,?,?,?) '
        'ON CONFLICT(symbol, results_date) DO UPDATE SET '
        'source=excluded.source, fetched_at=excluded.fetched_at',
        [(e['symbol'], e['results_date'], source, stamp) for e in entries])
    conn.commit()
    return {'ok': True, 'reason': 'refreshed', 'inserted': len(entries),
            'skipped': skipped, 'symbols': len(symbols),
            'fetched_at': stamp, 'source': source}


def _cache_state(conn, symbol, as_of):
    """(nearest in-window results_date or None, newest fetched date or None).
    Missing/unreadable cache -> (None, None)."""
    try:
        rows = conn.execute(
            'SELECT results_date FROM earnings_calendar_cache '
            'WHERE symbol=? ORDER BY results_date', (symbol,)).fetchall()
        newest = conn.execute(
            'SELECT MAX(fetched_at) FROM earnings_calendar_cache').fetchone()
    except sqlite3.Error:
        return None, None
    dates = [parse_date(r[0]) for r in rows]
    dates = [d for d in dates if d]
    fetched = parse_date(newest[0]) if newest else None
    return dates, fetched


def is_in_earnings_window(conn, symbol, as_of_date, window_trading_days=5,
                          fail_closed_if_stale_days=7, allow_stale=False):
    """Earnings-window verdict for a prospective new entry.

    Returns {'blocked': bool, 'reason': str, 'results_date': str | None,
    'cache_stale': bool}. Blocks when a known results date falls in
    [as_of - 1, as_of + window_trading_days] calendar days, and (unless
    ``allow_stale``) when the cache is missing/empty/stale.
    """
    symbol = _norm_symbol(symbol)
    as_of_iso = parse_date(as_of_date)
    if not symbol or not as_of_iso:
        return {'blocked': True, 'reason': 'invalid_symbol_or_date',
                'results_date': None, 'cache_stale': True}
    as_of = date.fromisoformat(as_of_iso)
    dates, fetched_iso = _cache_state(conn, symbol, as_of)
    if dates is None or fetched_iso is None:
        stale = True
        dates = dates or []
    else:
        age_days = (as_of - date.fromisoformat(fetched_iso)).days
        stale = age_days > fail_closed_if_stale_days
    window_start = as_of - timedelta(days=1)
    window_end = as_of + timedelta(days=max(0, int(window_trading_days)))
    in_window = [d for d in dates
                 if window_start <= date.fromisoformat(d) <= window_end]
    if in_window:
        nearest = min(in_window,
                      key=lambda d: abs((date.fromisoformat(d) - as_of).days))
        return {'blocked': True,
                'reason': 'earnings_in_window:%s' % nearest,
                'results_date': nearest, 'cache_stale': stale}
    if stale and not allow_stale:
        return {'blocked': True, 'reason': 'earnings_cache_stale_fail_closed',
                'results_date': None, 'cache_stale': True}
    return {'blocked': False,
            'reason': 'earnings_cache_stale_allowed' if stale
                      else 'no_earnings_in_window',
            'results_date': None, 'cache_stale': stale}
