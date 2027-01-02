"""Shared helpers for the realmoney read-only layer.

Every module takes either a DB connection-like object (sqlite3
connection, or an object with .query(sql, args) -> list[dict] such as
live/ro_client.TursoRO) or plain row dicts, plus a date, and returns
a JSON-serialisable dict with a dashboard-ready summary.

Read-only enforcement: query() refuses anything that is not a single
SELECT/WITH statement, so a bug here can never write to paper_v1,
DB1 or any other database.
"""
import json
import re
import sqlite3
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
HERE = Path(__file__).resolve().parent
REPO = HERE.parent
CONFIG_PATH = HERE / 'config.json'
CHARGE_RATES_PATH = REPO / 'automation' / 'paper-trading' / 'charge_rates.json'

_SERIES_SUFFIXES = ('-EQ', '-BE', '-BZ', '-SM', '-ST', '-T2T')


def load_config(path=None, overrides=None):
    cfg = {}
    p = Path(path) if path else CONFIG_PATH
    if p.exists():
        cfg = json.loads(p.read_text(encoding='utf-8'))
    if overrides:
        cfg.update(overrides)
    return cfg


def parse_date(value):
    """date for a date/datetime/'YYYY-MM-DD' input, else None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value.strip()[:10], '%Y-%m-%d').date()
        except ValueError:
            return None
    return None


def parse_dt_ist(value):
    """Aware datetime in IST for ISO strings / datetimes, else None.

    Naive timestamps are interpreted as IST (the app's job tables
    record IST wall-clock); offset-aware ones are converted.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        text = value.strip().replace('Z', '+00:00')
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            d = parse_date(text)
            if d is None:
                return None
            dt = datetime(d.year, d.month, d.day)
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=IST)
    return dt.astimezone(IST)


def parse_dt_utc_naive(value):
    """Aware IST datetime where naive values are UTC.

    Job-run tables (paper_job_runs / render_job_runs) store naive
    UTC timestamps (render_jobs.py, render_full_schedule._parse_ts);
    offset-aware values convert normally. Use ONLY for those tables.
    """
    if value is None:
        return None
    if isinstance(value, datetime):
        dt = value
    elif isinstance(value, str):
        try:
            dt = datetime.fromisoformat(value.strip().replace(
                'Z', '+00:00'))
        except ValueError:
            return None
    else:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(IST)


APP_CONFIG_PATH = (REPO / 'automation' / 'paper-trading'
                   / 'config.json')


def load_calendar(config=None):
    """Trading calendar dict: injected config['calendar'] for
    fixtures, else the app's config.json (read-only)."""
    if config and isinstance(config.get('calendar'), dict):
        return config['calendar']
    try:
        return json.loads(APP_CONFIG_PATH.read_text(encoding='utf-8'))
    except Exception:
        return None


def is_trading_day(day, calendar):
    """Mirror render_full_schedule.is_trading_day_config."""
    if calendar is None or day is None:
        return None
    key = day.isoformat()
    if not (calendar.get('calendar_valid_from', '') <= key
            <= calendar.get('calendar_valid_through', '')):
        return None
    if key in (calendar.get('special_sessions') or {}):
        return True
    if day.weekday() >= 5 or key in (calendar.get('holidays') or []):
        return False
    return True


def prev_trading_session(day, calendar):
    """Previous trading session, or None if calendar cannot say."""
    d = day
    for _ in range(30):
        d -= timedelta(days=1)
        verdict = is_trading_day(d, calendar)
        if verdict is None:
            return None
        if verdict:
            return d
    return None


def next_trading_session(day, calendar):
    d = day
    for _ in range(30):
        d += timedelta(days=1)
        verdict = is_trading_day(d, calendar)
        if verdict is None:
            return None
        if verdict:
            return d
    return None


def base_symbol(symbol):
    """'NSE:BAJAJ-AUTO-EQ' -> 'BAJAJ-AUTO'; None for empty input."""
    if not isinstance(symbol, str):
        return None
    text = symbol.strip().upper()
    if not text:
        return None
    if ':' in text:
        text = text.rsplit(':', 1)[1]
    for suffix in _SERIES_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[:-len(suffix)]
            break
    return text or None


def symbol_variants(symbol):
    """Base plus series-qualified forms, for matching DB symbol keys
    (daily_ohlcv uses e.g. RELIANCE-EQ; reference tables use bare)."""
    base = base_symbol(symbol)
    if base is None:
        return []
    out = [base]
    raw = str(symbol).strip().upper().rsplit(':', 1)[-1]
    if raw not in out:
        out.append(raw)
    for suffix in ('-EQ', '-BE', '-BZ'):
        if base + suffix not in out:
            out.append(base + suffix)
    return out


_WRITE_RE = re.compile(
    r'\b(insert|update|delete|drop|alter|create|replace|truncate|'
    r'vacuum|attach|detach|pragma|reindex)\b', re.IGNORECASE)


def assert_read_only(sql):
    text = str(sql).strip()
    head = text.split(None, 1)[0].upper() if text else ''
    if head not in ('SELECT', 'WITH') or ';' in text.rstrip(';') \
            or _WRITE_RE.search(text):
        raise PermissionError('realmoney_read_only_violation: %s' % text[:80])
    return text


def query(conn, sql, args=()):
    """SELECT-only query -> list[dict]. Supports sqlite3 connections
    and .query(sql, args) clients (TursoRO). Missing tables raise
    sqlite3.Error / RuntimeError for the caller to flag UNVERIFIED;
    use safe_query() when absence itself is the signal."""
    assert_read_only(sql)
    if conn is None:
        raise ValueError('no_connection')
    if hasattr(conn, 'query'):
        rows = conn.query(sql, tuple(args))
        return [dict(r) for r in rows]
    cur = conn.execute(sql, tuple(args))
    cols = [d[0] for d in cur.description] if cur.description else []
    return [dict(zip(cols, row)) for row in cur.fetchall()]


def safe_query(conn, sql, args=()):
    """(rows, error): rows=[] and error=str on any failure, so callers
    flag UNVERIFIED/UNKNOWN instead of crashing or silently passing."""
    try:
        return query(conn, sql, args), None
    except Exception as ex:  # noqa: BLE001 - absence is data here
        return [], '%s: %s' % (type(ex).__name__, ex)


def table_exists(conn, name):
    rows, err = safe_query(
        conn,
        "SELECT name FROM sqlite_master WHERE type IN ('table','view') "
        'AND name=?', (name,))
    if err:
        # TursoRO/libSQL also exposes sqlite_master; if even that
        # fails, probe the table directly with a bounded SELECT.
        _, err2 = safe_query(conn, 'SELECT 1 FROM %s LIMIT 1' % name)
        return err2 is None
    return bool(rows)


def known_by_cutoff(row, cutoff_ist, *fields):
    """True unless a timestamp field proves the row was recorded
    after cutoff_ist (point-in-time guard: only data known by
    09:00 IST that morning may drive the no-trade gate). Rows with
    no timestamp are kept; the caller decides completeness."""
    for field in fields:
        dt = parse_dt_ist(row.get(field)) if isinstance(row, dict) else None
        if dt is not None and dt > cutoff_ist:
            return False
    return True


def dashboard_summary(headline, status, detail=''):
    return {'headline': headline, 'status': status, 'detail': detail}


def next_weekday(day):
    d = day + timedelta(days=1)
    while d.weekday() >= 5:
        d += timedelta(days=1)
    return d


def prev_weekday(day):
    d = day - timedelta(days=1)
    while d.weekday() >= 5:
        d -= timedelta(days=1)
    return d


def add_weekdays(day, n):
    """day shifted by n weekdays (n may be negative). Approximation
    of trading sessions when no exchange calendar is supplied;
    callers that have session lists should pass them instead."""
    step = 1 if n >= 0 else -1
    d, left = day, abs(n)
    while left:
        d += timedelta(days=step)
        if d.weekday() < 5:
            left -= 1
    return d


def round2(value):
    return None if value is None else round(float(value), 2)


def cli_json(payload):
    print(json.dumps(payload, indent=2, sort_keys=True, default=str))
    return 0


def open_sqlite_readonly(path):
    """Local SQLite file opened read-only (mode=ro); never creates."""
    uri = 'file:%s?mode=ro' % Path(path).expanduser()
    conn = sqlite3.connect(uri, uri=True)
    conn.row_factory = sqlite3.Row
    return conn
