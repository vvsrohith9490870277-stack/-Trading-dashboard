#!/usr/bin/env python3
"""Nightly 1-day delta for the local 18y NSE Bhavcopy warehouse.

Ingests from the day after the latest stored bar through today IST
(idempotent: rerunning the same evening writes nothing).  Never reads
or writes Turso.  Use --source-dir to ingest pre-downloaded zips.

Exit codes: 0 ok / already current, 1 ingest failure, 2 bad arguments.
"""
import argparse
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, file_transport, http_transport, ingest_delta)
from research.backtest_lab.config import DEFAULT_CONFIG, resolve_local_db


def main(argv=None, transport=None, today=None, sleep=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--local-db', default=None,
                        help='SQLite path (default $LOCAL_OHLCV_DB or '
                             '~/trading-data/nse_18y.sqlite)')
    parser.add_argument('--days', type=int, default=None,
                        help='lookback on an empty warehouse')
    parser.add_argument('--source-dir', default=None,
                        help='ingest zips from this directory offline')
    args = parser.parse_args(argv)

    if transport is None:
        transport = file_transport(args.source_dir) \
            if args.source_dir else http_transport
    conn = warehouse.connect(resolve_local_db(args.local_db))
    try:
        kwargs = {'today': today, 'max_days': args.days,
                  'transport': transport, 'config': DEFAULT_CONFIG}
        if sleep is not None:
            kwargs['sleep'] = sleep
        summary = ingest_delta(conn, **kwargs)
    except (IngestError, ValueError) as exc:
        print('delta sync failed: %s' % exc, file=sys.stderr)
        return 1
    finally:
        conn.close()
    print(json.dumps(summary, sort_keys=True))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
