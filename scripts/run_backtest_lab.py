#!/usr/bin/env python3
"""Real Backtest Lab matrix runner: publish compact summary rows.

Runs one frozen strategy (1-7) over a bounded local-warehouse
universe, computes all window metrics + monthly equity (benchmark
scaled to initial capital, regime from actual Nifty index_bars),
stores trades locally only, and publishes backtest_runs /
backtest_windows / backtest_equity_monthly via publish_run.

Fail-closed: without --publish it is a dry run (prints summary,
writes nothing to any store); --dry-run makes that explicit and
conflicts with --publish.  --publish-db <sqlite path> publishes
to a local SQLite store (tests / staging) and requires --publish
(without it the CLI refuses instead of silently dry-running, B22);
--publish with no --publish-db uses the Turso store from the
environment (DB2: backtest_runs / backtest_windows /
backtest_equity_monthly summary rows only) and refuses the archive
DB by URL denylist.  A missing local warehouse file is an error
naming the seed step; it is never created empty by a refresh run.
No live DB is touched by tests.
"""
import argparse
import dataclasses
import os
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.config import (
    BROKER_KEYS, DEFAULT_CONFIG, assert_db_url_allowed,
    config_hash, pit_confidence_note, resolve_local_db)
from research.backtest_lab.engine import (
    benchmark_returns, load_bars, run_backtest)
from research.backtest_lab.metrics import (
    all_window_metrics, benchmark_by_month_scaled, canonical_hash,
    monthly_equity, regime_by_date_from_index, summary_hash)
from research.backtest_lab.publisher import (
    SqliteStore, ensure_schema, publish_run, schema_present,
    store_trades_local)
from research.backtest_lab.real_strategies import real_strategy

IST = ZoneInfo('Asia/Kolkata')


def _index_bars(conn, config):
    return [(r['trade_date'], r['close']) for r in conn.execute(
        'SELECT trade_date, close FROM index_bars '
        'WHERE index_name = ? ORDER BY trade_date',
        (config.index_name,))]


# Recent-window span for universe liquidity ranking.  Ranking over
# the full 10-18y history joined adjusted_bars x raw_bhavcopy across
# ~5M rows each (32+ min, 21 GB read on Junior Muse's warehouse);
# the last 365 calendar days decide current liquidity just as well.
UNIVERSE_WINDOW_DAYS = 365


def _universe_query(config):
    placeholders = ','.join('?' for _ in config.tradeable_series)
    return (
        'SELECT isin, COUNT(*) AS bars, '
        'AVG(COALESCE(turnover, 0)) AS avg_turnover '
        'FROM raw_bhavcopy '
        'WHERE series IN (%s) AND trade_date >= ? '
        'AND trade_date <= ? AND volume > 0 '
        'GROUP BY isin HAVING bars >= ? '
        'ORDER BY avg_turnover DESC, isin LIMIT ?' % placeholders)


def _universe(conn, symbols, config):
    if symbols:
        isins = []
        latest = warehouse.latest_trade_date(conn)
        for symbol in symbols:
            isin = warehouse.isin_for_symbol(
                conn, symbol.upper(), latest)
            if isin is None:
                raise ValueError('no ISIN for %s' % symbol)
            isins.append(isin)
        return sorted(set(isins))
    # Universe = liquid tradeable-series (EQ) ISINs only, most
    # liquid first, ranked on the recent window only (single-table
    # indexed query on raw_bhavcopy; no adjusted_bars join).  Bhavcopy
    # also carries govt-debt/T-bill rows whose ISINs (IN0...) sort
    # before equity INE... ISINs, so an alphabetical universe was
    # mostly non-EQ debt that can never fill (W55 trades=0).
    latest = warehouse.latest_trade_date(conn)
    if latest is None:
        return []
    latest_day = date.fromisoformat(latest)
    window_start = latest_day - timedelta(
        days=UNIVERSE_WINDOW_DAYS - 1)
    earliest_row = conn.execute(
        'SELECT MIN(trade_date) AS d FROM raw_bhavcopy').fetchone()
    earliest = earliest_row['d'] if earliest_row is not None else None
    if earliest is not None and date.fromisoformat(earliest) \
            > window_start:
        # Warehouse span shorter than the window: rank over all of it.
        window_start = date.fromisoformat(earliest)
    rows = conn.execute(
        _universe_query(config),
        tuple(config.tradeable_series)
        + (window_start.isoformat(), latest,
           config.min_lab_bars, config.max_lab_symbols)).fetchall()
    return [r['isin'] for r in rows]

def run_lab(conn, store, strategy_id, symbols=None, publish=False,
            host_role='senior-muse', created_at=None, code_sha='local',
            db_url=None, config=DEFAULT_CONFIG, log=print):
    assert_db_url_allowed(db_url)
    sid = str(int(strategy_id))
    if sid not in tuple(str(i) for i in range(1, 8)):
        raise ValueError('strategy_id must be 1..7')
    isins = _universe(conn, symbols, config)
    if not isins:
        raise ValueError('empty local universe; seed warehouse first')
    bars_by_isin = load_bars(conn, isins)
    all_dates = sorted({b.trade_date for bars in
                        bars_by_isin.values() for b in bars})
    if not all_dates:
        raise ValueError('no local bars for universe')
    result = run_backtest(
        bars_by_isin, real_strategy(sid, bars_by_isin, config),
        config)
    end_date = all_dates[-1]
    index_bars = _index_bars(conn, config)
    windows = all_window_metrics(
        result.trades, result.equity, end_date, config,
        benchmark_by_window=benchmark_returns(
            index_bars, end_date, config),
        regime_by_date=regime_by_date_from_index(index_bars),
        exposure_by_window=result.exposure_by_window(end_date))
    equity_rows = monthly_equity(
        result.equity,
        benchmark_by_month_scaled(index_bars,
                                  config.initial_capital))
    # Monthly rows must fit the publish cap; keep the most recent.
    max_equity = config.max_publish_rows_per_run - 1 - len(windows)
    equity_rows = equity_rows[-max_equity:]
    unadjusted = conn.execute(
        "SELECT COUNT(*) AS n FROM quarantine_jumps "
        "WHERE status = 'open'").fetchone()['n']
    note = pit_confidence_note(all_dates[0])
    if unadjusted:
        note += ('; data_quality: %d open quarantine jumps '
                 '(possible unadjusted corporate actions <35%% '
                 'may remain if no CA feed imported)' % unadjusted)
    run_meta = {
        'strategy_id': sid, 'config_hash': config_hash(config),
        'code_sha': code_sha, 'data_snapshot_date': end_date,
        'universe': 'local:%d-isins' % len(isins),
        'start_date': all_dates[0], 'end_date': end_date,
        'initial_capital': config.initial_capital,
        'charges_model': config.charges_model,
        'slippage_bps': config.slippage_bps,
        'created_at': created_at or datetime.now(IST).isoformat(),
        'host_role': host_role, 'pit_confidence_note': note,
    }
    run_meta['summary_hash'] = summary_hash(run_meta, windows, config)
    run_meta['run_id'] = canonical_hash({
        'strategy_id': sid, 'summary_hash': run_meta['summary_hash'],
        'data_snapshot_date': end_date})[:32]
    if not publish:
        log('dry_run run_id=%s strategy=%s trades=%d open=%d '
            'signals=%d entries=%d skipped_gap=%d skipped_qty=%d '
            'blocked_series=%d index_bars=%d windows=%d '
            'equity_months=%d (nothing published)'
            % (run_meta['run_id'], sid, len(result.trades),
               len(result.open_trades), result.counters['signals'],
               result.counters['entries'],
               result.counters['skipped_gap'],
               result.counters['skipped_qty'],
               result.counters['blocked_series'], len(index_bars),
               len(windows), len(equity_rows)))
        return {'status': 'dry_run', 'run': run_meta,
                'windows': windows, 'equity': equity_rows,
                'trades': len(result.trades),
                'counters': result.counters,
                'index_bars': len(index_bars)}
    if store is None:
        raise ValueError('publish requires a store')
    if not schema_present(store):
        ensure_schema(store)
    published = publish_run(store, run_meta, windows, equity_rows,
                            db_url=db_url, config=config)
    store_trades_local(conn, run_meta['run_id'], result.trades)
    log('published run_id=%s rows=%d trades_local=%d'
        % (run_meta['run_id'], published['rows_written'],
           len(result.trades)))
    return {'status': 'published', 'run': run_meta,
            'windows': windows, 'equity': equity_rows,
            'trades': len(result.trades),
            'counters': result.counters,
            'index_bars': len(index_bars),
            'rows_written': published['rows_written']}


BROKERS = BROKER_KEYS


def run_matrix(conn, store, strategies, brokers, symbols=None,
               publish=False, host_role='senior-muse',
               code_sha='local', db_url=None,
               config=DEFAULT_CONFIG, log=print):
    """Publish/dry-run every strategy x broker, idempotently.

    run_id derives from summary_hash, whose identity includes
    charges_model + config_hash, so brokers coexist as distinct
    runs and an identical rerun upserts the same run_id.
    """
    results = []
    for broker in brokers:
        broker_config = dataclasses.replace(
            config, charges_model=broker)
        for sid in strategies:
            results.append(run_lab(
                conn, store, sid, symbols=symbols, publish=publish,
                host_role=host_role, code_sha=code_sha,
                db_url=db_url, config=broker_config, log=log))
    return results


def main(argv=None, conn=None, store=None, log=print):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--strategy', required=False, default=None,
                        choices=[str(i) for i in range(1, 8)] + ['all'],
                        help="1..7 or 'all'")
    parser.add_argument('--all-strategies', action='store_true',
                        help='publish strategies 1..7')
    parser.add_argument('--broker', default='groww',
                        choices=list(BROKERS))
    parser.add_argument('--all-brokers', action='store_true',
                        help='publish all 6 broker presets')
    parser.add_argument('--symbols', default=None,
                        help='comma-separated; default bounded '
                             'local universe')
    parser.add_argument('--local-db', default=None)
    parser.add_argument('--publish', action='store_true')
    parser.add_argument('--dry-run', action='store_true',
                        help='explicit dry run (default without '
                             '--publish); writes nothing')
    parser.add_argument('--publish-db', default=None,
                        help='local SQLite publish target (staging); '
                             'requires --publish')
    parser.add_argument('--host-role', default='senior-muse')
    parser.add_argument('--code-sha', default='local')
    args = parser.parse_args(argv)
    db_url = os.environ.get('TURSO_DATABASE_URL')
    own_conn = conn is None
    try:
        assert_db_url_allowed(db_url)
        if args.dry_run and args.publish:
            log('error: --dry-run and --publish conflict; '
                'nothing was published')
            return 2
        if args.publish_db and not args.publish:
            # B22: never let a staging refresh look successful
            # while silently publishing nothing.
            log('error: --publish-db requires --publish; '
                'nothing was published (add --publish, or drop '
                '--publish-db for a dry run)')
            return 2
        if conn is None:
            local_db = resolve_local_db(args.local_db)
            if str(local_db) != ':memory:' \
                    and not local_db.exists():
                # B22: warehouse.connect() would create an empty
                # DB on the wrong host and mask the missing seed.
                log('error: local warehouse not found: %s; seed it '
                    'first (scripts/seed_local_18y_ohlcv.py) or '
                    'pass --local-db; nothing was published'
                    % local_db)
                return 2
            conn = warehouse.connect(local_db)
        if args.publish and store is None:
            if args.publish_db:
                store = SqliteStore(args.publish_db)
            elif db_url:
                import daily_db_sync
                store = daily_db_sync.TursoStore(
                    root=ROOT / 'automation' / 'paper-trading')
            else:
                log('error: --publish needs --publish-db or '
                    'TURSO_DATABASE_URL')
                return 2
        symbols = ([s for s in args.symbols.split(',') if s.strip()]
                   if args.symbols else None)
        if args.all_strategies or args.strategy == 'all':
            strategies = [str(i) for i in range(1, 8)]
        elif args.strategy is not None:
            strategies = [args.strategy]
        else:
            log('error: --strategy or --all-strategies required')
            return 2
        brokers = list(BROKERS) if args.all_brokers else [args.broker]
        run_matrix(conn, store, strategies, brokers,
                   symbols=symbols, publish=args.publish,
                   host_role=args.host_role, code_sha=args.code_sha,
                   db_url=db_url, log=log)
        return 0
    except Exception as exc:  # surface, never swallow
        log('error: %s: %s' % (type(exc).__name__, exc))
        return 1
    finally:
        if own_conn and conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
