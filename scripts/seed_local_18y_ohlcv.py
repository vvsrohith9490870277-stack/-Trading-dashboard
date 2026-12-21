#!/usr/bin/env python3
"""Seed the local 18y NSE Bhavcopy warehouse (one-time / resumable).

Downloads legacy + CM-UDiFF Bhavcopy zips politely (throttled, SHA
manifest cache, idempotent upserts) into the local SQLite file.
Never reads or writes Turso.  Rerunning resumes: manifested days are
skipped.  Use --source-dir to ingest pre-downloaded zips offline.

Exit codes: 0 ok, 1 ingest failure, 2 bad arguments.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, file_transport, http_transport, ingest_index_range,
    ingest_range)
from research.backtest_lab.config import DEFAULT_CONFIG, resolve_local_db


def main(argv=None, transport=None, sleep=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-db', default=None,
                        help='SQLite path (default $LOCAL_OHLCV_DB or '
                             '~/trading-data/nse_18y.sqlite)')
    parser.add_argument('--start', default=DEFAULT_CONFIG.seed_start)
    parser.add_argument('--end', default=None,
                        help='YYYY-MM-DD (default: today IST)')
    parser.add_argument('--source-dir', default=None,
                        help='ingest zips from this directory offline')
    parser.add_argument('--throttle-seconds', type=float, default=None)
    parser.add_argument('--max-consecutive-errors', type=int,
                        default=None,
                        help='abort after this many consecutive '
                             'ingest errors (default %d)'
                             % DEFAULT_CONFIG.max_consecutive_errors)
    parser.add_argument('--skip-index', action='store_true',
                        help='do not seed NIFTY50 index_bars')
    parser.add_argument('--index-only', action='store_true',
                        help='seed only NIFTY50 index_bars')
    parser.add_argument('--force-refetch', action='store_true',
                        help='re-download already-manifested days '
                             'and re-check their SHA (default: '
                             'manifested days make zero HTTP calls)')
    parser.add_argument('--allow-partial', action='store_true',
                        help='exit 0 with errors listed in the JSON '
                             'summary when some days ingested; still '
                             'fails if zero days ingested')
    args = parser.parse_args(argv)

    from dataclasses import replace
    from datetime import datetime
    from zoneinfo import ZoneInfo
    config = DEFAULT_CONFIG
    if args.throttle_seconds is not None:
        config = replace(config,
                         http_throttle_seconds=args.throttle_seconds)
    if args.max_consecutive_errors is not None:
        if args.max_consecutive_errors < 1:
            parser.error('--max-consecutive-errors must be >= 1')
        config = replace(
            config, max_consecutive_errors=args.max_consecutive_errors)
    end = args.end or datetime.now(ZoneInfo('Asia/Kolkata')) \
        .date().isoformat()
    if transport is None:
        transport = file_transport(args.source_dir) \
            if args.source_dir else http_transport
    conn = warehouse.connect(resolve_local_db(args.local_db))
    try:
        kwargs = {'transport': transport, 'config': config,
                  'force_refetch': args.force_refetch}
        if sleep is not None:
            kwargs['sleep'] = sleep
        summary = {}
        if not args.index_only:
            summary.update(ingest_range(
                conn, args.start, end,
                allow_partial=args.allow_partial, **kwargs))
        if not args.skip_index:
            summary['index'] = ingest_index_range(
                conn, args.start, end,
                allow_partial=args.allow_partial, **kwargs)
    except (IngestError, ValueError) as exc:
        print('seed failed: %s' % exc, file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
