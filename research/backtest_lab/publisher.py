"""Compact DB2 publisher for backtest summaries.

Only four summary tables are ever written (backtest_runs,
backtest_windows, backtest_equity_monthly,
signal_backtest_snapshots), at most config.max_publish_rows_per_run
rows per run.  Individual trades stay in local SQLite (plus optional
CSV export); this module refuses to write any other table, refuses
the archive DB by URL denylist, and rejects a summary_hash conflict
for an existing run_id instead of overwriting another host's result.

Store protocol (same shape as daily_db_sync stores):
  store.query(sql, args) -> [dict]
  store.batch([{'sql': ..., 'args': [...]}, ...])
Tests use SqliteStore on temp files; production passes
daily_db_sync.TursoStore.  No live DB is touched by tests.
"""
import csv
import math
import re
import sqlite3
from pathlib import Path

from .config import DEFAULT_CONFIG, WINDOWS, assert_db_url_allowed

SCHEMA_PATH = Path(__file__).resolve().parent / 'schema_db2.sql'

RUN_COLUMNS = (
    'run_id', 'strategy_id', 'config_hash', 'code_sha',
    'data_snapshot_date', 'universe', 'start_date', 'end_date',
    'initial_capital', 'charges_model', 'slippage_bps', 'created_at',
    'host_role', 'summary_hash', 'pit_confidence_note')
WINDOW_COLUMNS = (
    'run_id', 'window', 'net_pnl', 'gross_profit', 'gross_loss',
    'profit_factor', 'closed_trades', 'win_pct', 'expectancy',
    'avg_win', 'avg_loss', 'largest_win', 'largest_loss',
    'max_dd_close', 'max_dd_intra', 'max_dd_peak_date',
    'max_dd_trough_date', 'cagr', 'sharpe', 'sharpe_rf0', 'sortino',
    'calmar', 'exposure_pct', 'avg_bars_held', 'charges_total',
    'benchmark_return', 'alpha', 'regime_json', 'yearly_json')
EQUITY_COLUMNS = ('run_id', 'month', 'equity', 'drawdown', 'benchmark')
SNAPSHOT_COLUMNS = (
    'trade_date', 'symbol', 'isin', 'strategy_id', 'scan_hash',
    'runner_id', 'strategy_run_id', 'stock_trades_n', 'stock_win_pct',
    'stock_avg_r', 'stock_net_pnl_inr', 'stock_max_dd_inr',
    'stock_listing_year', 'low_sample_flag', 'computed_at')

# The complete write whitelist.  Anything else (in particular any
# trades table) is refused before a statement is built.
TABLE_COLUMNS = {
    'backtest_runs': RUN_COLUMNS,
    'backtest_windows': WINDOW_COLUMNS,
    'backtest_equity_monthly': EQUITY_COLUMNS,
    'signal_backtest_snapshots': SNAPSHOT_COLUMNS,
}

_MONTH_RE = re.compile(r'^\d{4}-\d{2}$')


class PublishError(RuntimeError):
    """Publish refused or failed; caller must surface it."""


class SummaryHashConflict(PublishError):
    """Existing rows for this run/snapshot carry a different hash."""


class SqliteStore:
    """Store protocol over a local SQLite file/connection (tests)."""

    def __init__(self, path=':memory:'):
        self.conn = sqlite3.connect(path)
        self.conn.row_factory = sqlite3.Row

    def query(self, sql, args=()):
        return [dict(r) for r in self.conn.execute(sql, list(args))]

    def batch(self, statements):
        with self.conn:
            for statement in statements:
                self.conn.execute(statement['sql'],
                                  list(statement['args']))


def schema_statements():
    text = SCHEMA_PATH.read_text(encoding='utf-8')
    lines = [line for line in text.splitlines()
             if not line.strip().startswith('--')]
    return [s.strip() for s in '\n'.join(lines).split(';') if s.strip()]


def ensure_schema(store):
    """Create the 4 summary tables if absent (idempotent DDL)."""
    store.batch([{'sql': sql, 'args': []}
                 for sql in schema_statements()])


def schema_present(store):
    rows = store.query(
        "SELECT name FROM sqlite_master WHERE type = 'table' "
        'AND name IN (?, ?, ?, ?)', tuple(TABLE_COLUMNS))
    return len(rows) == len(TABLE_COLUMNS)


def _validate_row(table, row):
    columns = TABLE_COLUMNS[table]
    unknown = set(row) - set(columns)
    if unknown:
        raise PublishError('%s: unknown columns %r'
                           % (table, sorted(unknown)))
    for column in columns:
        value = row.get(column)
        if isinstance(value, float) and not math.isfinite(value):
            raise PublishError('%s.%s is not finite (NaN/Infinity '
                               'must never publish)' % (table, column))


def _insert_statement(table, row):
    if table not in TABLE_COLUMNS:
        raise PublishError('refusing to write non-summary table %r'
                           % (table,))
    _validate_row(table, row)
    columns = TABLE_COLUMNS[table]
    sql = 'INSERT OR REPLACE INTO %s (%s) VALUES (%s)' % (
        table, ', '.join(columns),
        ', '.join('?' for _ in columns))
    return {'sql': sql, 'args': [row.get(c) for c in columns]}


def publish_run(store, run_row, window_rows, equity_rows,
                db_url=None, config=DEFAULT_CONFIG):
    """Idempotently publish one run (1 + <=6 + monthly rows).

    Double-publish of the same run_id + summary_hash replaces the
    same primary keys (0 duplicates).  A different summary_hash for
    an existing run_id raises SummaryHashConflict and writes nothing.
    """
    assert_db_url_allowed(db_url)
    total = 1 + len(window_rows) + len(equity_rows)
    if total > config.max_publish_rows_per_run:
        raise PublishError(
            'publish row cap exceeded: %d > %d (summary only, trades '
            'stay local)' % (total, config.max_publish_rows_per_run))
    windows_seen = [r.get('window') for r in window_rows]
    if sorted(windows_seen) != sorted(WINDOWS):
        raise PublishError('window rows must be exactly %r, got %r'
                           % (WINDOWS, windows_seen))
    for row in equity_rows:
        if not _MONTH_RE.match(str(row.get('month') or '')):
            raise PublishError('bad equity month %r'
                               % (row.get('month'),))
    run_id = run_row.get('run_id')
    if not run_id or not run_row.get('summary_hash'):
        raise PublishError('run_id and summary_hash are required')
    existing = store.query(
        'SELECT summary_hash FROM backtest_runs WHERE run_id = ? '
        'LIMIT 1', (run_id,))
    if existing and existing[0]['summary_hash'] \
            != run_row['summary_hash']:
        raise SummaryHashConflict(
            'run_id %s already published with summary_hash %s, '
            'refusing different hash %s'
            % (run_id, existing[0]['summary_hash'],
               run_row['summary_hash']))
    statements = [_insert_statement('backtest_runs', run_row)]
    for row in window_rows:
        statements.append(_insert_statement(
            'backtest_windows', dict(row, run_id=run_id)))
    for row in equity_rows:
        statements.append(_insert_statement(
            'backtest_equity_monthly', dict(row, run_id=run_id)))
    store.batch(statements)
    return {'run_id': run_id, 'rows_written': len(statements),
            'already_present': bool(existing)}


def publish_snapshots(store, rows, db_url=None, config=DEFAULT_CONFIG):
    """Idempotently publish signal_backtest_snapshots rows.

    A row whose primary key already exists with a different
    strategy_run_id is a conflict (two hosts computed different
    results for the same scan): raise before writing anything.
    """
    assert_db_url_allowed(db_url)
    if len(rows) > config.max_snapshot_rows_per_run:
        raise PublishError('snapshot row cap exceeded: %d > %d'
                           % (len(rows),
                              config.max_snapshot_rows_per_run))
    for row in rows:
        _validate_row('signal_backtest_snapshots', row)
        existing = store.query(
            'SELECT strategy_run_id FROM signal_backtest_snapshots '
            'WHERE trade_date = ? AND symbol = ? AND strategy_id = ? '
            'AND scan_hash = ? LIMIT 1',
            (row['trade_date'], row['symbol'], row['strategy_id'],
             row['scan_hash']))
        if existing and existing[0]['strategy_run_id'] \
                != row['strategy_run_id']:
            raise SummaryHashConflict(
                'snapshot %s %s %s already published with '
                'strategy_run_id %s, refusing %s'
                % (row['trade_date'], row['symbol'],
                   row['strategy_id'],
                   existing[0]['strategy_run_id'],
                   row['strategy_run_id']))
    store.batch([_insert_statement('signal_backtest_snapshots', row)
                 for row in rows])
    return {'rows_written': len(rows)}


def store_trades_local(conn, run_id, trades):
    """Persist full trade list in the LOCAL warehouse only."""
    conn.executemany(
        'INSERT OR REPLACE INTO local_backtest_trades'
        '(run_id, trade_no, isin, symbol, entry_date, entry_price, '
        'exit_date, exit_price, qty, exit_reason, gross_pnl, charges, '
        'net_pnl, return_pct, mae_pct, mfe_pct, bars_held) '
        'VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)',
        [(run_id, i + 1, t.isin, t.symbol, t.entry_date,
          t.entry_price, t.exit_date, t.exit_price, t.qty,
          t.exit_reason, t.gross_pnl, t.charges, t.net_pnl,
          (t.net_pnl / (t.entry_price * t.qty)
           if t.net_pnl is not None and t.entry_price and t.qty
           else None),
          t.mae_pct, t.mfe_pct, t.bars_held)
         for i, t in enumerate(trades)])
    conn.commit()
    return len(trades)


def export_trades_csv(trades, path):
    """Optional local CSV export of the full trade list."""
    fields = ('isin', 'symbol', 'entry_date', 'entry_price', 'qty',
              'exit_date', 'exit_price', 'exit_reason', 'gross_pnl',
              'charges', 'net_pnl', 'r_multiple', 'mae_pct', 'mfe_pct',
              'bars_held', 'deferrals')
    with open(path, 'w', newline='', encoding='utf-8') as handle:
        writer = csv.DictWriter(handle, fieldnames=fields)
        writer.writeheader()
        for trade in trades:
            writer.writerow({f: getattr(trade, f) for f in fields})
    return str(path)
