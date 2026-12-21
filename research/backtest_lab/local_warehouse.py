"""Local-only SQLite warehouse for 18y NSE Bhavcopy history.

Identity is ISIN; symbol is a time-varying attribute kept in
symbol_alias so renames (MOTHERSUMI -> MOTHERSON, ZOMATO -> ETERNAL)
stay one continuous series.  Mergers terminate an ISIN; the successor
series is never spliced onto the predecessor.

This database is a local file (default ~/trading-data/nse_18y.sqlite).
It is never Turso, never Render, and individual backtest trades stored
here are never published to DB1/DB2/DB3.
"""
import sqlite3
from datetime import date, timedelta
from pathlib import Path

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS raw_bhavcopy (
  trade_date TEXT NOT NULL,
  isin TEXT NOT NULL,
  symbol TEXT NOT NULL,
  series TEXT NOT NULL,
  open REAL NOT NULL, high REAL NOT NULL,
  low REAL NOT NULL, close REAL NOT NULL,
  prev_close REAL, volume INTEGER NOT NULL, turnover REAL,
  source TEXT NOT NULL, source_sha256 TEXT,
  PRIMARY KEY (trade_date, isin, series)
);
CREATE INDEX IF NOT EXISTS raw_bhavcopy_isin_date_idx
  ON raw_bhavcopy(isin, trade_date);
CREATE INDEX IF NOT EXISTS raw_bhavcopy_series_date_idx
  ON raw_bhavcopy(series, trade_date, isin, volume, turnover);
CREATE TABLE IF NOT EXISTS symbol_alias (
  isin TEXT NOT NULL, symbol TEXT NOT NULL,
  valid_from TEXT NOT NULL, valid_to TEXT, source TEXT NOT NULL,
  PRIMARY KEY (isin, symbol, valid_from)
);
CREATE INDEX IF NOT EXISTS symbol_alias_symbol_idx
  ON symbol_alias(symbol, valid_from);
CREATE TABLE IF NOT EXISTS corp_actions (
  isin TEXT NOT NULL, ex_date TEXT NOT NULL, kind TEXT NOT NULL,
  ratio_text TEXT NOT NULL, factor REAL, volume_factor REAL,
  dividend_inr REAL, successor_isin TEXT,
  status TEXT NOT NULL, raw_text TEXT NOT NULL DEFAULT '',
  PRIMARY KEY (isin, ex_date, kind, ratio_text)
);
CREATE TABLE IF NOT EXISTS adjusted_bars (
  trade_date TEXT NOT NULL, isin TEXT NOT NULL,
  symbol TEXT NOT NULL, series TEXT NOT NULL,
  adj_open REAL NOT NULL, adj_high REAL NOT NULL,
  adj_low REAL NOT NULL, adj_close REAL NOT NULL,
  adj_volume REAL NOT NULL, raw_close REAL NOT NULL,
  factor REAL NOT NULL, tr_close REAL NOT NULL,
  break_flag INTEGER NOT NULL DEFAULT 0,
  PRIMARY KEY (trade_date, isin, series)
);
CREATE INDEX IF NOT EXISTS adjusted_bars_isin_date_idx
  ON adjusted_bars(isin, trade_date);
CREATE TABLE IF NOT EXISTS index_bars (
  index_name TEXT NOT NULL, trade_date TEXT NOT NULL,
  close REAL NOT NULL, tri_close REAL,
  PRIMARY KEY (index_name, trade_date)
);
CREATE TABLE IF NOT EXISTS quarantine_jumps (
  isin TEXT NOT NULL, trade_date TEXT NOT NULL,
  prev_date TEXT, prev_adj_close REAL, adj_close REAL,
  jump_pct REAL, reason TEXT NOT NULL,
  status TEXT NOT NULL DEFAULT 'open',
  PRIMARY KEY (isin, trade_date, reason)
);
CREATE TABLE IF NOT EXISTS pit_universe_membership (
  index_name TEXT NOT NULL, isin TEXT NOT NULL, symbol TEXT NOT NULL,
  valid_from TEXT NOT NULL, valid_to TEXT,
  source TEXT NOT NULL, confidence TEXT NOT NULL,
  PRIMARY KEY (index_name, isin, valid_from)
);
CREATE TABLE IF NOT EXISTS ingest_manifest (
  source_key TEXT PRIMARY KEY, sha256 TEXT NOT NULL,
  trade_date TEXT, row_count INTEGER NOT NULL,
  fetched_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS local_backtest_trades (
  run_id TEXT NOT NULL, trade_no INTEGER NOT NULL,
  isin TEXT NOT NULL, symbol TEXT NOT NULL,
  entry_date TEXT NOT NULL, entry_price REAL NOT NULL,
  exit_date TEXT, exit_price REAL, qty INTEGER NOT NULL,
  exit_reason TEXT, gross_pnl REAL, charges REAL, net_pnl REAL,
  return_pct REAL, mae_pct REAL, mfe_pct REAL, bars_held INTEGER,
  PRIMARY KEY (run_id, trade_no)
);
"""


def connect(path):
    """Open (creating if needed) the local warehouse at ``path``.

    ``:memory:`` is supported for tests.  Parent directories are
    created for real paths.
    """
    if str(path) != ':memory:':
        Path(path).expanduser().parent.mkdir(parents=True,
                                             exist_ok=True)
        path = str(Path(path).expanduser())
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    init_schema(conn)
    return conn


def init_schema(conn):
    conn.executescript(SCHEMA_SQL)
    conn.commit()


def _day_before(iso_date):
    return (date.fromisoformat(iso_date) - timedelta(days=1)).isoformat()


def record_alias(conn, isin, symbol, trade_date, source='bhavcopy'):
    """Record that ``isin`` traded as ``symbol`` on ``trade_date``.

    Ingest is expected in ascending date order (seed then nightly
    delta).  A rename closes the previous open alias the day before
    the first bar under the new symbol and opens the new one.
    """
    symbol = symbol.upper()
    rows = conn.execute(
        'SELECT symbol, valid_from, valid_to FROM symbol_alias '
        'WHERE isin = ? ORDER BY valid_from', (isin,)).fetchall()
    for row in rows:
        if row['symbol'] == symbol and row['valid_from'] <= trade_date \
                and (row['valid_to'] is None
                     or row['valid_to'] >= trade_date):
            return
    open_rows = [r for r in rows if r['valid_to'] is None
                 and r['valid_from'] <= trade_date]
    for row in open_rows:
        if row['symbol'] != symbol:
            conn.execute(
                'UPDATE symbol_alias SET valid_to = ? WHERE isin = ? '
                'AND symbol = ? AND valid_from = ?',
                (_day_before(trade_date), isin, row['symbol'],
                 row['valid_from']))
    conn.execute(
        'INSERT OR IGNORE INTO symbol_alias'
        '(isin, symbol, valid_from, valid_to, source) '
        'VALUES (?, ?, ?, NULL, ?)',
        (isin, symbol, trade_date, source))


def upsert_bars(conn, bars, source='bhavcopy', source_sha256=None):
    """Idempotent upsert of parsed bars.  Returns rows written.

    Re-ingesting the same day replaces identical primary keys, so a
    nightly delta rerun never duplicates bars.
    """
    count = 0
    for bar in bars:
        conn.execute(
            'INSERT OR REPLACE INTO raw_bhavcopy'
            '(trade_date, isin, symbol, series, open, high, low, '
            'close, prev_close, volume, turnover, source, '
            'source_sha256) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, '
            '?, ?)',
            (bar.trade_date, bar.isin, bar.symbol, bar.series,
             bar.open, bar.high, bar.low, bar.close, bar.prev_close,
             bar.volume, bar.turnover, source, source_sha256))
        record_alias(conn, bar.isin, bar.symbol, bar.trade_date, source)
        count += 1
    conn.commit()
    return count


def symbol_on(conn, isin, on_date):
    row = conn.execute(
        'SELECT symbol FROM symbol_alias WHERE isin = ? '
        'AND valid_from <= ? AND (valid_to IS NULL OR valid_to >= ?) '
        'ORDER BY valid_from DESC LIMIT 1',
        (isin, on_date, on_date)).fetchone()
    return row['symbol'] if row is not None else None


def isin_for_symbol(conn, symbol, on_date):
    row = conn.execute(
        'SELECT isin FROM symbol_alias WHERE symbol = ? '
        'AND valid_from <= ? AND (valid_to IS NULL OR valid_to >= ?) '
        'ORDER BY valid_from DESC LIMIT 1',
        (symbol.upper(), on_date, on_date)).fetchone()
    return row['isin'] if row is not None else None


def record_corp_action(conn, isin, ex_date, kind, ratio_text,
                       factor=None, volume_factor=None,
                       dividend_inr=None, successor_isin=None,
                       status='parsed', raw_text=''):
    conn.execute(
        'INSERT OR REPLACE INTO corp_actions'
        '(isin, ex_date, kind, ratio_text, factor, volume_factor, '
        'dividend_inr, successor_isin, status, raw_text) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        (isin, ex_date, kind, ratio_text, factor, volume_factor,
         dividend_inr, successor_isin, status, raw_text))
    conn.commit()


def record_merger(conn, isin, successor_isin, ex_date, raw_text=''):
    """Merger = ISIN termination.  No price factor, no splicing."""
    record_corp_action(
        conn, isin, ex_date, 'merger',
        '%s->%s' % (isin, successor_isin), factor=None,
        successor_isin=successor_isin, status='termination',
        raw_text=raw_text)


def termination(conn, isin):
    """(ex_date, successor_isin) if this ISIN terminated, else None."""
    row = conn.execute(
        "SELECT ex_date, successor_isin FROM corp_actions "
        "WHERE isin = ? AND status = 'termination' "
        'ORDER BY ex_date LIMIT 1', (isin,)).fetchone()
    if row is None:
        return None
    return row['ex_date'], row['successor_isin']


def upsert_pit_membership(conn, index_name, isin, symbol, valid_from,
                          valid_to, source, confidence):
    conn.execute(
        'INSERT OR REPLACE INTO pit_universe_membership'
        '(index_name, isin, symbol, valid_from, valid_to, source, '
        'confidence) VALUES (?, ?, ?, ?, ?, ?, ?)',
        (index_name, isin, symbol.upper(), valid_from, valid_to,
         source, confidence))
    conn.commit()


def pit_members_on(conn, index_name, on_date):
    rows = conn.execute(
        'SELECT isin, symbol, confidence FROM pit_universe_membership '
        'WHERE index_name = ? AND valid_from <= ? '
        'AND (valid_to IS NULL OR valid_to >= ?) ORDER BY symbol',
        (index_name, on_date, on_date)).fetchall()
    return [dict(r) for r in rows]


def upsert_index_bar(conn, index_name, trade_date, close,
                     tri_close=None):
    if close is None or close <= 0:
        raise ValueError('index close must be > 0')
    conn.execute(
        'INSERT OR REPLACE INTO index_bars'
        '(index_name, trade_date, close, tri_close) VALUES (?, ?, ?, ?)',
        (index_name, trade_date, close, tri_close))
    conn.commit()


def latest_trade_date(conn):
    row = conn.execute(
        'SELECT MAX(trade_date) AS d FROM raw_bhavcopy').fetchone()
    return row['d'] if row is not None else None


def bar_count(conn):
    return conn.execute(
        'SELECT COUNT(*) AS n FROM raw_bhavcopy').fetchone()['n']


def manifest_sha(conn, source_key):
    row = conn.execute(
        'SELECT sha256 FROM ingest_manifest WHERE source_key = ?',
        (source_key,)).fetchone()
    return row['sha256'] if row is not None else None


def record_manifest(conn, source_key, sha256, trade_date, row_count,
                    fetched_at):
    conn.execute(
        'INSERT OR REPLACE INTO ingest_manifest'
        '(source_key, sha256, trade_date, row_count, fetched_at) '
        'VALUES (?, ?, ?, ?, ?)',
        (source_key, sha256, trade_date, row_count, fetched_at))
    conn.commit()


def open_quarantine(conn):
    rows = conn.execute(
        "SELECT * FROM quarantine_jumps WHERE status = 'open' "
        'ORDER BY trade_date, isin').fetchall()
    return [dict(r) for r in rows]
