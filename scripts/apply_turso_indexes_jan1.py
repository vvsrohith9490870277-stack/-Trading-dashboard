#!/usr/bin/env python3
"""Deferred 1-Jan index migration pack (SM-7, W53). Dry-run by default.

Prints the exact CREATE INDEX IF NOT EXISTS statements for the hot query
paths plus their estimated impact, and executes NOTHING unless both
``--apply`` and ``--confirm-jan1-quota`` are passed. Even then it only
applies to a local SQLite file given with ``--db``: building an index on
live Turso reads and writes the whole table once, so the live application
stays a separate reviewed step after the 1 Jan 2027 quota reset (this
script refuses to apply to a remote target URL). A ``--target-url`` may be
passed for the denylist check / dry-run labelling; it is never printed
(it may carry credentials) and never connected to.

Denylist: any target containing paper-v1, paper_v1 or tradinghistory
aborts with exit code 2, in dry-run and apply alike, so the archive DB
can never be indexed (or even planned against) by accident.

Table-name mapping: the brief named daily_bars / signals /
market_regime_daily / support_findings(status, detected_at); the actual
schema has daily_ohlcv(symbol, trade_date), paper_signals(bar_date,
status) and support_findings(status, recorded_at), and no regime-daily
table on main yet. The plan therefore carries BOTH the brief-named
indexes and their real-schema equivalents, and apply skips any index
whose table/columns do not exist (reported, never an error), so the pack
is correct on today's DB and still covers the brief's names if those
tables land before 1 Jan.
"""
import argparse
import sqlite3
import sys

FORBIDDEN_SUBSTRINGS = ('paper-v1', 'paper_v1', 'tradinghistory')

# (index_name, table, columns, estimated impact)
INDEX_PLAN = (
    ('daily_bars_symbol_bar_date_idx', 'daily_bars', ('symbol', 'bar_date'),
     'per-symbol bar history becomes an index seek, not a table scan'),
    ('daily_ohlcv_symbol_trade_date_idx', 'daily_ohlcv',
     ('symbol', 'trade_date'),
     'real-schema equivalent of daily_bars(symbol, bar_date); may already '
     'exist via read_budget_indexes (IF NOT EXISTS makes this a no-op)'),
    ('signals_signal_date_status_idx', 'signals', ('signal_date', 'status'),
     'daily signal listing by status becomes a seek'),
    ('paper_signals_bar_date_status_idx', 'paper_signals',
     ('bar_date', 'status'),
     'real-schema equivalent of signals(signal_date, status)'),
    ('support_findings_status_detected_idx', 'support_findings',
     ('status', 'detected_at'),
     'open-findings-by-age listing becomes a seek'),
    ('support_findings_status_recorded_idx', 'support_findings',
     ('status', 'recorded_at'),
     'real-schema equivalent of support_findings(status, detected_at)'),
    ('market_regime_daily_regime_date_idx', 'market_regime_daily',
     ('regime_date',),
     'regime lookup by date becomes a seek (table not on main yet; '
     'skipped until it exists)'),
    ('render_job_runs_started_at_idx', 'render_job_runs', ('started_at',),
     'job-run history by start time becomes a seek; also feeds the '
     'turso_budget_guard month sum'),
)


def ddl_for(entry):
    name, table, columns, _ = entry
    return ('CREATE INDEX IF NOT EXISTS %s ON %s(%s)'
            % (name, table, ', '.join(columns)))


def build_index_plan():
    """[{'name', 'table', 'columns', 'ddl', 'impact'}] in plan order."""
    return [{'name': name, 'table': table, 'columns': list(columns),
             'ddl': ddl_for((name, table, columns, impact)),
             'impact': impact}
            for name, table, columns, impact in INDEX_PLAN]


def forbidden_target(target):
    """The matched denylist substring for a target string, else None."""
    lowered = str(target or '').lower()
    return next((bad for bad in FORBIDDEN_SUBSTRINGS if bad in lowered),
                None)


def _table_columns(conn, table):
    return {row[1] for row in conn.execute(
        'PRAGMA table_info(%s)' % table).fetchall()}


def apply_indexes(conn):
    """Apply the plan to a local SQLite connection, idempotently.

    Indexes whose table or columns are missing are skipped and reported.
    Returns {'applied': [names], 'skipped': {name: reason}}.
    """
    applied, skipped = [], {}
    for entry in build_index_plan():
        columns = _table_columns(conn, entry['table'])
        if not columns:
            skipped[entry['name']] = 'missing_table:%s' % entry['table']
            continue
        missing = [c for c in entry['columns'] if c not in columns]
        if missing:
            skipped[entry['name']] = 'missing_columns:%s' % ','.join(missing)
            continue
        conn.execute(entry['ddl'])
        applied.append(entry['name'])
    conn.commit()
    return {'applied': applied, 'skipped': skipped}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Deferred 1-Jan index pack (dry-run by default).')
    parser.add_argument('--db', default=None,
                        help='local SQLite path (apply target)')
    parser.add_argument('--target-url', default=None,
                        help='target label for denylist check only; '
                             'never printed or connected to')
    parser.add_argument('--apply', action='store_true',
                        help='execute (requires --confirm-jan1-quota)')
    parser.add_argument('--confirm-jan1-quota', action='store_true',
                        help='confirm the 1 Jan quota reset has happened')
    args = parser.parse_args(argv)

    for target in (args.target_url, args.db):
        bad = forbidden_target(target)
        if bad:
            print('ABORT: forbidden target (matched %r); archive DBs are '
                  'never indexed.' % bad, file=sys.stderr)
            return 2

    plan = build_index_plan()
    if not args.apply:
        print('DRY RUN (default): nothing executed. Re-run with '
              '--apply --confirm-jan1-quota --db <local sqlite> to apply '
              'locally; live Turso application is a separate reviewed '
              'step after the 1 Jan 2027 quota reset.')
        for entry in plan:
            print('%s;' % entry['ddl'])
            print('  -- impact: %s' % entry['impact'])
        return 0

    if not args.confirm_jan1_quota:
        print('ABORT: --apply requires --confirm-jan1-quota as well; '
              'nothing executed.', file=sys.stderr)
        return 2
    if not args.db:
        print('ABORT: --apply needs --db <local sqlite>; applying to a '
              'remote Turso target from this script is refused.',
              file=sys.stderr)
        return 2

    conn = sqlite3.connect(args.db)
    try:
        result = apply_indexes(conn)
    finally:
        conn.close()
    for name in result['applied']:
        print('applied-or-present: %s' % name)
    for name, reason in sorted(result['skipped'].items()):
        print('skipped: %s (%s)' % (name, reason))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
