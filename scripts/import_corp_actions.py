#!/usr/bin/env python3
"""Import corporate actions into the local warehouse from CSV.

Free historical CA feeds are not bundled offline, so the import
path is an explicit CSV (exported from NSE/BSE announcements by the
operator): isin,ex_date,kind,ratio_text[,factor,volume_factor,
dividend_inr,successor_isin].  Rows go through record_corp_action
(idempotent REPLACE) and adjusted bars are rebuilt for touched
ISINs.  Dry-run by default; --apply writes to the LOCAL warehouse
only, never Turso.
"""
import argparse
import csv
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import rebuild_adjusted
from research.backtest_lab.config import resolve_local_db

REQUIRED = ('isin', 'ex_date', 'kind', 'ratio_text')


def import_csv(conn, path, apply=False, log=print):
    with open(path, newline='', encoding='utf-8') as handle:
        rows = list(csv.DictReader(handle))
    touched = set()
    for row in rows:
        missing = [k for k in REQUIRED if not (row.get(k) or '').strip()]
        if missing:
            raise ValueError('corp action row missing %r: %r'
                             % (missing, row))
        touched.add(row['isin'].strip())
        if apply:
            def _float(key):
                value = (row.get(key) or '').strip()
                return float(value) if value else None
            warehouse.record_corp_action(
                conn, row['isin'].strip(), row['ex_date'].strip(),
                row['kind'].strip(), row['ratio_text'].strip(),
                factor=_float('factor'),
                volume_factor=_float('volume_factor'),
                dividend_inr=_float('dividend_inr'),
                successor_isin=(row.get('successor_isin')
                                or '').strip() or None,
                raw_text=(row.get('raw_text') or '').strip())
    if apply:
        for isin in sorted(touched):
            rebuild_adjusted(conn, isin=isin)
    log('%s rows=%d isins=%d' % ('applied' if apply else 'dry_run',
                                 len(rows), len(touched)))
    return {'rows': len(rows), 'isins': len(touched),
            'applied': bool(apply)}


def main(argv=None, conn=None, log=print):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('csv_path')
    parser.add_argument('--local-db', default=None)
    parser.add_argument('--apply', action='store_true')
    args = parser.parse_args(argv)
    own = conn is None
    try:
        if conn is None:
            conn = warehouse.connect(resolve_local_db(args.local_db))
        import_csv(conn, args.csv_path, apply=args.apply, log=log)
        return 0
    except Exception as exc:
        log('error: %s: %s' % (type(exc).__name__, exc))
        return 1
    finally:
        if own and conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
