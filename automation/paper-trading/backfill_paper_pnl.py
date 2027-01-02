"""B16 backfill: rebuild a missing paper_pnl row from paper_eod.

Overview dailyHistory reads paper_pnl, which only the worker's
periodic pnl() wrote; on 31 Dec 2026 the crash loop meant no row
was written and EOD/revalue (paper_eod only) could not restore it.
This script derives the paper_pnl snapshot for one day from that
day's stored paper_eod report. Idempotent (INSERT OR IGNORE; an
existing row is reported, never overwritten). Dry-run by default:
prints exactly what would be written and writes nothing.

Usage (Trading Bot runs this; Muse does not run it live):
  python3 backfill_paper_pnl.py --day 2026-12-31            # dry-run
  python3 backfill_paper_pnl.py --day 2026-12-31 --apply    # write

If paper_eod for the day is also missing, nothing is written:
first restore it with the historical revalue, e.g.
  python3 engine.py revalue-eod --session 2026-12-31 --historical
then rerun this script. No prices or P&L are invented: figures
come from the stored EOD report, unknowns stay null.
"""
import argparse
import json
import sys
from datetime import datetime
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent))
import automation as au


class _EngineShim:
    """Minimal engine surface write_pnl_snapshot needs (NS, js)."""

    def __init__(self, namespace):
        self.NS = namespace

    @staticmethod
    def js(obj):
        return json.dumps(obj, sort_keys=True)


def backfill(db, namespace, day, apply=False, now=None):
    """Rebuild paper_pnl(day) from paper_eod(day).

    Returns a status dict; writes only when apply=True and the row
    is missing and paper_eod exists. Idempotent."""
    if namespace == 'paper_v1':
        raise ValueError(
            'paper_v1 is refused: backfill targets paper_v2 only')
    day = str(day)
    existing = db.query(
        'SELECT day,as_of FROM paper_pnl WHERE namespace=? AND day=?',
        (namespace, day))
    if existing:
        return {'status': 'already_present', 'day': day,
                'written': False, 'would_write': False,
                'as_of': existing[0]['as_of']}
    eod = db.query(
        'SELECT as_of,report_json FROM paper_eod'
        ' WHERE namespace=? AND day=?', (namespace, day))
    if not eod:
        return {'status': 'paper_eod_missing', 'day': day,
                'written': False, 'would_write': False,
                'next_step': 'restore paper_eod first: python3'
                             ' engine.py revalue-eod --session '
                             f'{day} --historical'}
    report = json.loads(eod[0]['report_json'])
    report.setdefault('namespace', namespace)
    snapshot = au.pnl_snapshot_report(
        report, day, 'backfill_from_paper_eod')
    if snapshot.get('realized_on_closures_today_INR') is None:
        snapshot['realized_on_closures_today_INR'] = \
            au.realized_on_day(db, namespace, day)
    snapshot['backfilled_from'] = 'paper_eod'
    if not apply:
        return {'status': 'dry_run', 'day': day, 'written': False,
                'would_write': True, 'report': snapshot}
    t = now or datetime.fromisoformat(eod[0]['as_of'])
    au.write_pnl_snapshot(_EngineShim(namespace), db, day, t, report,
                          'backfill_from_paper_eod', insert_only=True)
    return {'status': 'written', 'day': day, 'written': True,
            'would_write': True, 'report': snapshot}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--day', required=True,
                        help='session day, e.g. 2026-12-31')
    parser.add_argument('--namespace', default='paper_v2')
    parser.add_argument('--apply', action='store_true',
                        help='actually write (default: dry-run)')
    args = parser.parse_args(argv)
    if args.namespace == 'paper_v1':
        parser.error('paper_v1 is refused: use paper_v2')
    import engine
    db = engine.DB()
    out = backfill(db, args.namespace, args.day, apply=args.apply,
                   now=None)  # stored paper_eod as_of
    print(json.dumps(out, indent=2, sort_keys=True))
    return 0 if out['status'] in (
        'dry_run', 'written', 'already_present') else 1


if __name__ == '__main__':
    raise SystemExit(main())
