#!/usr/bin/env python3
"""Morning signal backtest runner: Primary / Failover identical CLI.

Primary (Junior Muse, 08:52 IST) runs without flags and publishes
per-signal stock backtest snapshots to DB2.  Failover (Grok Bot,
09:02 IST) runs the identical code with --if-missing: if Primary
already published this scan it logs already_published_by=<runner>
and exits 0 without touching local SQLite or re-writing DB2 --
including --publish-lab, which is skipped too (zero DB2 writes)
unless --force-lab is passed explicitly.
--only-new-symbols after the 09:10 scan_finalise processes only
candidates not yet snapshotted for the trade date.

Reads: today's BUY candidates only (<50 Turso rows, hard cap) plus
bounded snapshot existence checks.  Historical bars come from the
local warehouse only (0 Turso bar reads).  Per-stock stats use the
real frozen S1-S7 entry/exit conditions (read-only
strategy_indicators), signal exits at next session open, no
stop/target overlay (S7 also carries its frozen 10% trailing
stop).  Optional --publish-lab also publishes the
Backtest Lab summary runs (strategies 1..7) to the same store.

--dry-run (B22) computes snapshots (and lab runs with
--publish-lab) and writes nothing: no schema DDL, no snapshot
rows, no lab rows.  Candidates are still read (bounded) from the
store, so a dry run against DB2 is read-only, never a publish.
A missing local warehouse file is an error naming the seed step
and is checked before any store write; it is never created empty.

Exit codes: 0 published / already published / nothing new /
dry run, 2 missing input data, 3 summary-hash conflict,
1 other failure.
"""
import argparse
import importlib.util
import os
import sys
from datetime import datetime, timedelta, date
from pathlib import Path
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.config import (
    BROKER_KEYS, DEFAULT_CONFIG, assert_db_url_allowed,
    config_hash, resolve_local_db)
from research.backtest_lab.engine import load_bars, run_backtest
from research.backtest_lab.real_strategies import real_strategy
from research.backtest_lab.metrics import canonical_hash
from research.backtest_lab.publisher import (
    PublishError, SummaryHashConflict, ensure_schema,
    publish_snapshots, schema_present)

IST = ZoneInfo('Asia/Kolkata')
RUNNER_IDS = ('junior-muse', 'grok', 'senior-muse')
DEFAULT_NAMESPACE = 'paper_v2'
_SERIES_SUFFIXES = ('-EQ', '-BE', '-BZ', '-SM', '-ST')


class MissingDataError(RuntimeError):
    """Candidate cannot be backtested from local data (fail closed)."""


def normalize_symbol(symbol):
    text = str(symbol or '').strip().upper()
    for suffix in _SERIES_SUFFIXES:
        if text.endswith(suffix):
            return text[:-len(suffix)]
    return text


def fetch_candidates(store, trade_date, namespace=DEFAULT_NAMESPACE,
                     config=DEFAULT_CONFIG):
    """Today's BUY candidates, bounded to <50 rows (hard fail above)."""
    rows = store.query(
        'SELECT id, strategy, symbol FROM paper_signals '
        'WHERE namespace = ? AND eligible_date = ? AND side = ? '
        'ORDER BY strategy, symbol LIMIT ?',
        (namespace, trade_date, 'BUY',
         config.max_candidate_signals + 1))
    if len(rows) > config.max_candidate_signals:
        raise MissingDataError(
            'candidate count exceeds cap %d; refusing unbounded read'
            % config.max_candidate_signals)
    return [{'signal_id': r['id'], 'strategy': r['strategy'],
             'symbol': normalize_symbol(r['symbol'])} for r in rows]


def scan_hash(candidates, trade_date):
    payload = {'trade_date': trade_date,
               'candidates': sorted(
                   (c['strategy'], c['symbol'], c['signal_id'])
                   for c in candidates)}
    return canonical_hash(payload)


def _max_dd_inr(equity):
    peak = None
    worst = 0.0
    for _day, close_eq, _intra in equity:
        peak = close_eq if peak is None else max(peak, close_eq)
        worst = min(worst, close_eq - peak)
    return worst


def _avg_r(closed):
    values = [t.r_multiple for t in closed
              if t.r_multiple is not None]
    return sum(values) / len(values) if values else None


def compute_snapshot(conn, candidate, trade_date, scan, runner_id,
                     computed_at, config=DEFAULT_CONFIG):
    """Per-signal stock stats from local bars strictly before
    trade_date (no same-day look-ahead)."""
    symbol = candidate['symbol']
    isin = warehouse.isin_for_symbol(conn, symbol, trade_date)
    if isin is None:
        raise MissingDataError(
            'no ISIN in local warehouse for %s on %s; seed/sync the '
            'local warehouse first' % (symbol, trade_date))
    day_before = (date.fromisoformat(trade_date)
                  - timedelta(days=1)).isoformat()
    bars_by_isin = load_bars(conn, [isin], end_date=day_before)
    bars = bars_by_isin.get(isin) or []
    if not bars:
        raise MissingDataError(
            'no local adjusted bars for %s (%s) before %s'
            % (symbol, isin, trade_date))
    result = run_backtest(bars_by_isin,
                          real_strategy(candidate['strategy'],
                                        bars_by_isin, config),
                          config)
    closed = result.trades
    wins = [t for t in closed if t.net_pnl > 0]
    strategy_id = str(int(candidate['strategy']))
    strategy_run_id = canonical_hash({
        'isin': isin, 'strategy_id': strategy_id,
        'config_hash': config_hash(config),
        'data_snapshot_date': bars[-1].trade_date,
        'summary_hash': result.summary_hash()})
    return {
        'trade_date': trade_date,
        'symbol': symbol,
        'isin': isin,
        'strategy_id': strategy_id,
        'scan_hash': scan,
        'runner_id': runner_id,
        'strategy_run_id': strategy_run_id,
        'stock_trades_n': len(closed),
        'stock_win_pct': (100.0 * len(wins) / len(closed)
                          if closed else None),
        'stock_avg_r': _avg_r(closed),
        'stock_net_pnl_inr': (sum(t.net_pnl for t in closed)
                              if closed else None),
        'stock_max_dd_inr': _max_dd_inr(result.equity),
        'stock_listing_year': int(bars[0].trade_date[:4]),
        'low_sample_flag': 1 if len(closed) \
            < config.low_sample_min_trades else 0,
        'computed_at': computed_at,
    }


def _load_lab_runner():
    spec = importlib.util.spec_from_file_location(
        'run_backtest_lab', ROOT / 'scripts' / 'run_backtest_lab.py')
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def publish_lab(store, conn, brokers=('groww',), host_role='senior-muse',
                db_url=None, config=DEFAULT_CONFIG, log=print,
                publish=True):
    """Publish (or dry-run) Backtest Lab runs 1..7 x brokers.

    Idempotent (run_id from summary_hash); trades stay local.
    publish=False is the B22 dry-run path: computes every run and
    writes nothing to the store.
    """
    lab = _load_lab_runner()
    return lab.run_matrix(
        conn, store, [str(i) for i in range(1, 8)], list(brokers),
        publish=publish, host_role=host_role, db_url=db_url,
        config=config, log=log)


def run_morning(store, conn, trade_date, runner_id, computed_at,
                if_missing=False, only_new_symbols=False,
                namespace=DEFAULT_NAMESPACE, db_url=None,
                config=DEFAULT_CONFIG, log=print,
                publish_lab_flag=False, brokers=('groww',),
                force_lab=False, dry_run=False):
    """Core runner.  Returns a result dict; raises on conflict /
    missing data so the CLI can map exit codes.

    dry_run=True (B22) writes nothing at all: no schema DDL, no
    snapshot publish, lab runs computed with publish=False.
    """
    assert_db_url_allowed(db_url)

    def _lab(result):
        if publish_lab_flag:
            result = dict(result)
            result['lab_runs'] = publish_lab(
                store, conn, brokers=brokers, host_role=runner_id,
                db_url=db_url, config=config, log=log,
                publish=not dry_run)
        return result

    if runner_id not in RUNNER_IDS:
        raise ValueError('runner_id must be one of %r' % (RUNNER_IDS,))
    have_schema = schema_present(store)
    if not have_schema and not dry_run:
        ensure_schema(store)
        have_schema = True
    candidates = fetch_candidates(store, trade_date, namespace, config)
    scan = scan_hash(candidates, trade_date)
    if if_missing and not only_new_symbols:
        existing = store.query(
            'SELECT runner_id FROM signal_backtest_snapshots '
            'WHERE trade_date = ? AND scan_hash = ? LIMIT 1',
            (trade_date, scan)) if have_schema else []
        if existing:
            log('already_published_by=%s' % existing[0]['runner_id'])
            result = {'status': 'already_published',
                      'published_by': existing[0]['runner_id'],
                      'scan_hash': scan, 'rows_written': 0}
            # Failover no-write guard (W55): Primary already did
            # the work, so --publish-lab must not re-write DB2.
            # Only an explicit --force-lab overrides this.
            if force_lab:
                return _lab(result)
            if publish_lab_flag:
                log('publish_lab skipped: already published '
                    '(pass --force-lab to override)')
                result['lab_runs'] = []
            return result
    if only_new_symbols:
        existing_rows = store.query(
            'SELECT symbol, strategy_id FROM '
            'signal_backtest_snapshots WHERE trade_date = ? LIMIT ?',
            (trade_date, config.max_snapshot_rows_per_run)) \
            if have_schema else []
        done = {(r['symbol'], r['strategy_id'])
                for r in existing_rows}
        candidates = [c for c in candidates
                      if (c['symbol'], str(int(c['strategy'])))
                      not in done]
        if not candidates:
            log('nothing_new trade_date=%s' % trade_date)
            return _lab({'status': 'nothing_new', 'scan_hash': scan,
                    'rows_written': 0})
    if not candidates:
        log('no_candidates trade_date=%s' % trade_date)
        return _lab({'status': 'no_candidates', 'scan_hash': scan,
                'rows_written': 0})
    rows = [compute_snapshot(conn, candidate, trade_date, scan,
                             runner_id, computed_at, config)
            for candidate in candidates]
    if dry_run:
        log('dry_run rows=%d scan_hash=%s runner=%s '
            '(nothing published)'
            % (len(rows), scan, runner_id))
        return _lab({'status': 'dry_run', 'scan_hash': scan,
                'rows_written': 0, 'rows_computed': len(rows)})
    published = publish_snapshots(store, rows, db_url=db_url,
                                  config=config)
    log('published rows=%d scan_hash=%s runner=%s'
        % (published['rows_written'], scan, runner_id))
    return _lab({'status': 'published', 'scan_hash': scan,
            'rows_written': published['rows_written']})


def _real_store(db_url):
    import daily_db_sync
    return daily_db_sync.TursoStore(
        root=ROOT / 'automation' / 'paper-trading')


def main(argv=None, store=None, conn=None, log=print, now=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--trade-date', default=None,
                        help='YYYY-MM-DD (default today IST)')
    parser.add_argument('--runner-id', default=None,
                        choices=RUNNER_IDS,
                        help='default $BACKTEST_RUNNER_ID or senior-muse')
    parser.add_argument('--if-missing', action='store_true',
                        help='failover: skip if scan already published')
    parser.add_argument('--only-new-symbols', action='store_true',
                        help='only candidates not yet snapshotted')
    parser.add_argument('--local-db', default=None)
    parser.add_argument('--namespace', default=None)
    parser.add_argument('--publish-lab', action='store_true',
                        help='also publish Backtest Lab runs 1..7')
    parser.add_argument('--broker', default='groww',
                        choices=list(BROKER_KEYS))
    parser.add_argument('--all-brokers', action='store_true',
                        help='with --publish-lab: all 6 brokers')
    parser.add_argument('--force-lab', action='store_true',
                        help='with --if-missing --publish-lab: '
                             'publish lab runs even if Primary '
                             'already published (default: zero '
                             'DB2 writes on failover)')
    parser.add_argument('--dry-run', action='store_true',
                        help='compute only; write nothing (no '
                             'schema DDL, snapshots or lab rows)')
    args = parser.parse_args(argv)

    now = now or datetime.now(IST)
    trade_date = args.trade_date or now.date().isoformat()
    runner_id = args.runner_id or os.environ.get(
        'BACKTEST_RUNNER_ID', 'senior-muse')
    namespace = args.namespace or os.environ.get(
        'PAPER_NAMESPACE', DEFAULT_NAMESPACE)
    db_url = os.environ.get('TURSO_DATABASE_URL')
    own_conn = conn is None
    try:
        assert_db_url_allowed(db_url)
        if conn is None:
            # B22 preflight before any store contact: a missing
            # warehouse must not create an empty local DB or write
            # schema DDL to DB2 and then fail on missing ISINs.
            local_db = resolve_local_db(args.local_db)
            if str(local_db) != ':memory:' \
                    and not local_db.exists():
                log('error: local warehouse not found: %s; seed '
                    'it first (scripts/seed_local_18y_ohlcv.py) '
                    'or pass --local-db; nothing was published'
                    % local_db)
                return 2
            conn = warehouse.connect(local_db)
        if store is None:
            if not db_url:
                log('error: TURSO_DATABASE_URL is not set')
                return 2
            store = _real_store(db_url)
        brokers = (list(BROKER_KEYS) if args.all_brokers
                   else [args.broker])
        run_morning(store, conn, trade_date, runner_id,
                    now.isoformat(), if_missing=args.if_missing,
                    only_new_symbols=args.only_new_symbols,
                    namespace=namespace, db_url=db_url, log=log,
                    publish_lab_flag=args.publish_lab,
                    brokers=brokers, force_lab=args.force_lab,
                    dry_run=args.dry_run)
        return 0
    except SummaryHashConflict as exc:
        log('conflict: %s' % exc)
        return 3
    except (MissingDataError, ValueError) as exc:
        log('error: %s' % exc)
        return 2
    except PublishError as exc:
        log('publish failed: %s' % exc)
        return 1
    finally:
        if own_conn and conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
