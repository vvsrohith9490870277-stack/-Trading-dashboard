"""Untradeable stock handling (C6, Grok Decision 2, approved by VVS).

A stock that stops quoting is not assumed to be worthless, and it is never
exited on an assumed fill. The rule, from Grok's C6 answer (2026-11-26,
confirmed by VVS): N = 2 sessions. After 1 session with no accepted quote,
warning only. After 2 sessions with no accepted quote, flag the stock
'untradeable', freeze its mark at the last real price, alert for review.
The flag blocks new entries until the stock quotes cleanly again. A missing
mark shows as 'stale' on that one position and never blanks total P&L: the
frozen mark is the last real price, so the totals keep using it.

Live-book protection (unlike C1, which is shadow-only): the flag lives in
paper_untradeable_flags and is consulted by engine._fill for BUY signals.
The mark freeze itself needs no new code: the monitor already skips the
mark update when the quote is not valid, so the mark stays at the last
real price, and engine.pnl / automation.finance already list the symbol
in stale_mark_symbols while still computing the totals from it.

Sessions are counted at EOD from paper_quote_audit: a session counts as
missing for a symbol when the monitor ran that session but no quote was
accepted for the symbol. The evaluation is idempotent per session and
catches up missed EODs in order, so a clean session in between still
resets the count. A session the monitor never ran is skipped, never
counted: no evidence either way.

Outage guard (Grok C6 review, 2026-12-01): a feed outage must not count
as an untradeable stock. On 1 Dec 2026 the Fyers token was missing all
day, so every stock had quote-audit rows with no accepted quote; counting
those sessions would have warned all 13 open positions and flagged them
untradeable after one more bad day. A session counts only when several
other symbols did get accepted quotes that session (MIN_ACCEPTED_QUOTES
distinct symbols). When almost nothing quoted, the session is an outage:
it is skipped entirely — it neither counts toward a missing streak nor
resets one — and it is reported in the result as an outage session.
"""
import json
from datetime import timedelta
from pathlib import Path

import audit as al

ROOT = Path(__file__).resolve().parent
_POLICY = json.loads((ROOT / 'untradeable_policy_v1.json').read_text())
VERSION = str(_POLICY['version'])
WARN_AFTER = int(_POLICY['missing_sessions_to_warn'])
FLAG_AFTER = int(_POLICY['missing_sessions_to_flag'])
# A session is usable for missing-session counting only when at least
# this many distinct symbols got an accepted quote that session. Fewer
# means the feed itself was down (an outage), not that the stocks
# stopped quoting.
MIN_ACCEPTED_QUOTES = 3
# Fail closed on a malformed policy: the warn threshold must be at least 1
# session and the flag threshold must be strictly above it.
if not _POLICY.get('live') or WARN_AFTER < 1 or FLAG_AFTER <= WARN_AFTER:
    raise SystemExit('UNTRADEABLE_POLICY_INVALID')

SCHEMA = """CREATE TABLE IF NOT EXISTS paper_untradeable_flags(namespace TEXT NOT NULL,symbol TEXT NOT NULL,status TEXT NOT NULL CHECK(status IN('warning','untradeable')),missing_sessions INTEGER NOT NULL,first_missing_session TEXT NOT NULL,last_missing_session TEXT NOT NULL,last_evaluated_session TEXT NOT NULL,last_real_price REAL,flagged_at TEXT,cleared_at TEXT,PRIMARY KEY(namespace,symbol))"""
WATERMARK_KEY = 'untradeable_evaluated_through'


def ensure(db):
    """Create the flags table once per database (per process). The table
    is also created by the migrate path (engine.migrate), so this is a
    safety net for code paths that run before any migration. Memoised
    on the db object: the table is database-wide, not per-namespace."""
    if getattr(db, '_untradeable_table_ensured', False):
        return
    db.batch([(SCHEMA, ())])
    try:
        db._untradeable_table_ensured = True
    except Exception:
        pass


def _flag_row(db, ns, symbol):
    rows = db.query('SELECT * FROM paper_untradeable_flags WHERE namespace=? AND symbol=?', (ns, symbol))
    return rows[0] if rows else None


def is_flagged(e, db, symbol):
    """The flag row for a symbol, or None when the stock is tradeable."""
    ensure(db)
    return _flag_row(db, e.NS, symbol)


def watched_symbols(e, db):
    """Symbols the flag watches, with the earliest date each was held or
    signalled: open positions (the mark at risk) and pending BUY signals
    (the entries the flag must block)."""
    out = {}
    for p in db.positions():
        day = str(p.get('entry_at') or '')[:10]
        if day and (p['symbol'] not in out or day < out[p['symbol']]):
            out[p['symbol']] = day
    for s in db.query("SELECT symbol,created_at FROM paper_signals WHERE namespace=? AND side='BUY' AND status='pending'", (e.NS,)):
        day = str(s.get('created_at') or '')[:10]
        if day and (s['symbol'] not in out or day < out[s['symbol']]):
            out[s['symbol']] = day
    return out


def _day_bounds(session_day):
    """IST day bounds in the stored observed_at format.

    The engine writes observed_at as an IST-aware isoformat
    ('2026-11-11T10:00:00+05:30', engine.py quote audit insert), so
    the session day is the half-open range
    [dayT00:00:00+05:30, next-dayT00:00:00+05:30). A range seek on
    paper_quote_audit_ns_observed_idx replaces the old
    substr(observed_at,1,10)=? predicate, which defeated every index
    and scanned the whole quote-audit table per query (B27 cause 3:
    1.2-1.5M rows/day across the per-symbol/per-session queries)."""
    d = _parse_day(session_day)
    if d is None:
        return (str(session_day), str(session_day))
    return ('%sT00:00:00+05:30' % d.isoformat(),
            '%sT00:00:00+05:30' % (d + timedelta(days=1)).isoformat())


def _accepted_quote_on(db, ns, symbol, session_day):
    lo, hi = _day_bounds(session_day)
    rows = db.query('SELECT 1 FROM paper_quote_audit WHERE namespace=? AND symbol=? AND accepted=1 AND observed_at>=? AND observed_at<? LIMIT 1', (ns, symbol, lo, hi))
    return bool(rows)


def _monitor_ran(db, ns, session_day):
    lo, hi = _day_bounds(session_day)
    rows = db.query('SELECT 1 FROM paper_quote_audit WHERE namespace=? AND observed_at>=? AND observed_at<? LIMIT 1', (ns, lo, hi))
    return bool(rows)


def _accepted_quote_count(db, ns, session_day):
    """Distinct symbols with an accepted quote on a session day."""
    lo, hi = _day_bounds(session_day)
    rows = db.query('SELECT COUNT(DISTINCT symbol) AS n FROM paper_quote_audit WHERE namespace=? AND observed_at>=? AND observed_at<? AND accepted=1', (ns, lo, hi))
    return int(rows[0]['n']) if rows else 0


def _quote_sessions(db, ns, start_day, end_day):
    """One batch query for a whole evaluation window (B27).

    Returns {session_day: {'monitor_ran': bool,
    'accepted_symbols': set}} for every day in [start_day, end_day]
    that has quote-audit rows. The observed_at range seek bounds the
    scan to the window's rows (one session normally); grouping by
    the IST day prefix then collapses them to at most one row per
    (day, symbol, accepted). This replaces one full-table scan for
    monitor-ran, one for the accepted count and one per watched
    symbol, per session."""
    lo = _day_bounds(start_day)[0]
    hi = _day_bounds(end_day)[1]
    rows = db.query(
        'SELECT substr(observed_at,1,10) AS session_day, symbol, accepted'
        ' FROM paper_quote_audit'
        ' WHERE namespace=? AND observed_at>=? AND observed_at<?'
        ' GROUP BY session_day, symbol, accepted', (ns, lo, hi))
    out = {}
    for r in rows:
        slot = out.setdefault(str(r['session_day']),
                              {'monitor_ran': True,
                               'accepted_symbols': set()})
        if int(r['accepted'] or 0) == 1:
            slot['accepted_symbols'].add(r['symbol'])
    return out


def _session_usable(db, ns, session_day):
    """True when the session had enough accepted quotes to tell a
    stock-specific miss from a feed outage. When almost nothing quoted,
    the session is an outage and must be skipped, not counted."""
    return _accepted_quote_count(db, ns, session_day) >= MIN_ACCEPTED_QUOTES


def _last_real_price(db, ns, symbol):
    """The frozen mark: the latest mark on any open position for the symbol
    (the last real price). None when the symbol has no marked position."""
    rows = db.query('SELECT mark_price FROM paper_positions WHERE namespace=? AND symbol=? AND qty>0 AND mark_price IS NOT NULL ORDER BY mark_at DESC LIMIT 1', (ns, symbol))
    return rows[0]['mark_price'] if rows else None


def _clear(e, db, symbol, t, reason='stock_tradeable_again'):
    """Delete the flag row and emit the cleared event. Only when a row
    exists, so the event fires once per flag episode."""
    row = _flag_row(db, e.NS, symbol)
    if not row:
        return False
    db.batch([('DELETE FROM paper_untradeable_flags WHERE namespace=? AND symbol=?', (e.NS, symbol))])
    try:
        al.emit(e, db, 'stock_tradeable_again', outcome='ok', severity='INFO', symbol=symbol, reason=reason,
                missing_sessions=int(row['missing_sessions']), first_missing_session=row['first_missing_session'],
                last_missing_session=row['last_missing_session'], status='ok')
    except Exception:
        pass
    return True


def clear_if_clean(e, db, symbol, q, t):
    """Clear the flag when the stock quotes cleanly again (a fresh valid
    quote). Returns True when a flag was cleared."""
    ensure(db)
    if not _flag_row(db, e.NS, symbol):
        return False
    ok, _why = e.valid_quote(q, t)
    if not ok:
        return False
    return _clear(e, db, symbol, t)


def refresh(e, db, quotes, t):
    """Clear the flag for every flagged symbol with a valid quote in this
    poll. Called by the monitor after quotes are fetched, before fills,
    so a stock that quotes cleanly again can be entered in the same poll.
    Never raises: a bookkeeping failure must not break the monitor."""
    ensure(db)
    cleared = []
    try:
        rows = db.query("SELECT symbol FROM paper_untradeable_flags WHERE namespace=?", (e.NS,))
    except Exception:
        return cleared
    for r in rows:
        q = (quotes or {}).get(r['symbol'])
        if q is None:
            continue
        try:
            if clear_if_clean(e, db, r['symbol'], q, t):
                cleared.append(r['symbol'])
        except Exception:
            continue
    return cleared


def blocked(e, db, symbol, q, t):
    """The entry gate for a BUY: the reason to skip, or None when the
    entry may proceed. Only an 'untradeable' flag blocks, and only while
    the quote is not valid. A valid quote means the stock quotes cleanly
    again: the flag (warning or untradeable) is cleared and the entry
    proceeds. A warning alone never blocks."""
    ensure(db)
    row = _flag_row(db, e.NS, symbol)
    if not row:
        return None
    ok, _why = e.valid_quote(q, t)
    if ok:
        _clear(e, db, symbol, t)
        return None
    if row['status'] == 'untradeable':
        return 'UNTRADEABLE_STOCK'
    return None


def evaluate_session(e, db, session_day, t=None):
    """Count one completed session (and any earlier unevaluated completed
    sessions) for every watched symbol, from paper_quote_audit. A session
    with no accepted quote for a symbol is a missing session for it; a
    session with an accepted quote clears the flag. After WARN_AFTER
    missing sessions a WARNING event is emitted; after FLAG_AFTER the
    stock is flagged 'untradeable' and an ERROR event alerts for review.
    A further missing session updates the count but does not re-alert:
    the review is already open. Idempotent per session; a session the
    monitor never ran is skipped, never counted. Returns a report dict."""
    t = t or e.now()
    ensure(db)
    day = str(session_day)
    try:
        wm = db.query('SELECT value FROM paper_meta WHERE namespace=? AND key=?', (e.NS, WATERMARK_KEY))
        if wm:
            prior = _parse_day(wm[0]['value'])
            start = prior + timedelta(days=1) if prior else _parse_day(day)
        else:
            start = _parse_day(day)
    except Exception:
        start = _parse_day(day)
    d = start
    end = _parse_day(day)
    if d is None or end is None:
        return {'status': 'invalid_session_day', 'sessions_evaluated': [], 'outage_sessions': [], 'warnings': [], 'flagged': [], 'cleared': []}
    if d > end:
        return {'status': 'already_evaluated', 'sessions_evaluated': [], 'outage_sessions': [], 'warnings': [], 'flagged': [], 'cleared': []}
    sessions = []
    outages = []
    watched = watched_symbols(e, db)
    # B27: one range-bounded batch query for the whole window instead
    # of per-session/per-symbol substr scans of paper_quote_audit.
    quote_sessions = _quote_sessions(db, e.NS, d, end)
    warnings, flagged, cleared = [], [], []
    while d <= end:
        s = e.session(d)
        if s is None:
            break
        if s:
            sessions.append(str(d))
            quote_day = quote_sessions.get(str(d))
            if quote_day is not None:
                if len(quote_day['accepted_symbols']) < MIN_ACCEPTED_QUOTES:
                    # Feed outage (e.g. the Fyers token missing all day):
                    # almost nothing quoted, so this session proves
                    # nothing about any stock. Skip it entirely — it
                    # neither counts toward a missing streak nor resets
                    # one. The watermark still advances past it.
                    outages.append(str(d))
                else:
                    for symbol, entry_day in sorted(watched.items()):
                        if entry_day > str(d):
                            continue
                        if symbol in quote_day['accepted_symbols']:
                            if _clear(e, db, symbol, t):
                                cleared.append(symbol)
                            continue
                        row = _flag_row(db, e.NS, symbol)
                        if row and str(row['last_evaluated_session']) >= str(d):
                            continue
                        missing = int(row['missing_sessions']) + 1 if row else 1
                        first = row['first_missing_session'] if row else str(d)
                        status = 'untradeable' if missing >= FLAG_AFTER else 'warning'
                        flagged_at = row.get('flagged_at') if row and row.get('flagged_at') else (t.isoformat() if status == 'untradeable' else None)
                        price = _last_real_price(db, e.NS, symbol)
                        if price is None and row:
                            price = row.get('last_real_price')
                        db.batch([('INSERT INTO paper_untradeable_flags(namespace,symbol,status,missing_sessions,first_missing_session,last_missing_session,last_evaluated_session,last_real_price,flagged_at,cleared_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(namespace,symbol) DO UPDATE SET status=excluded.status,missing_sessions=excluded.missing_sessions,last_missing_session=excluded.last_missing_session,last_evaluated_session=excluded.last_evaluated_session,last_real_price=excluded.last_real_price,flagged_at=excluded.flagged_at,cleared_at=NULL',
                                   (e.NS, symbol, status, missing, first, str(d), str(d), price, flagged_at, None))])
                        if missing == WARN_AFTER:
                            try:
                                al.emit(e, db, 'stock_quote_missing', outcome='warning', severity='WARNING', symbol=symbol,
                                        reason='quote_missing_session', missing_sessions=missing, first_missing_session=first,
                                        last_missing_session=str(d), last_real_price=price, threshold=FLAG_AFTER,
                                        bar_date=str(d), status=status)
                            except Exception:
                                pass
                            warnings.append(symbol)
                        elif missing == FLAG_AFTER:
                            try:
                                al.emit(e, db, 'stock_untradeable', outcome='failed', severity='ERROR', symbol=symbol,
                                        reason='untradeable_stock', missing_sessions=missing, first_missing_session=first,
                                        last_missing_session=str(d), last_real_price=price, threshold=FLAG_AFTER,
                                        bar_date=str(d), status=status)
                            except Exception:
                                pass
                            flagged.append(symbol)
        d += timedelta(days=1)
    try:
        db.batch([('INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?) ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value', (e.NS, WATERMARK_KEY, day))])
    except Exception:
        pass
    return {'status': 'ok', 'sessions_evaluated': sessions, 'outage_sessions': sorted(set(outages)), 'watched_symbols': len(watched),
            'warnings': sorted(set(warnings)), 'flagged': sorted(set(flagged)), 'cleared': sorted(set(cleared))}


def _parse_day(value):
    try:
        from datetime import date as _date
        return _date.fromisoformat(str(value))
    except (TypeError, ValueError):
        return None
