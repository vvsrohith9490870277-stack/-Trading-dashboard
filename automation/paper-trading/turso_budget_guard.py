"""Turso monthly read-budget guard (SM-7, W53).

Reads ``render_job_runs`` (read-only) for the current calendar month in IST
and sums the per-job ``rows_read`` telemetry (job_telemetry.py, N2/W52) so a
runaway query is surfaced days before the 500M/month free-plan row-read
quota is exhausted, instead of as a surprise block.

Thresholds are against the configurable soft cap
``TURSO_MONTHLY_READ_CAP`` (default 400,000,000 = 80% of 500M):
  CRITICAL  projected month-end >= 90% of cap, or month-to-date >= 80%
  WARN      projected month-end >= 70% of cap, or month-to-date >= 60%
  OK        otherwise
Projection is the brief's linear burn rate:
  projected = (month_to_date / day_of_month) * days_in_month
On day 1 that multiplies one day by the whole month, so a heavy 1st can
WARN/CRITICAL on projection alone; that is deliberate (early warning) and
the ``reason`` field says which leg fired.

Missing table / missing ``rows_read`` column returns status ``UNKNOWN``
with ``data_available=False`` rather than a false OK: no telemetry must
never read as "budget fine". An existing-but-empty table is a real zero
and returns OK. This module never writes and never opens a network
connection; the CLI below only opens a local SQLite file read-only.
"""
import argparse
import calendar
import json
import os
import sqlite3
from datetime import date, datetime
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
CAP_ENV = 'TURSO_MONTHLY_READ_CAP'
DEFAULT_MONTHLY_CAP = 400_000_000


def monthly_read_cap(env=None):
    """Soft cap from TURSO_MONTHLY_READ_CAP; invalid/non-positive -> default."""
    env = os.environ if env is None else env
    try:
        cap = int(str(env.get(CAP_ENV, '')).strip())
    except (TypeError, ValueError):
        return DEFAULT_MONTHLY_CAP
    return cap if cap > 0 else DEFAULT_MONTHLY_CAP


def _as_date(value):
    if value is None:
        return datetime.now(IST).date()
    if isinstance(value, datetime):
        return value.astimezone(IST).date() \
            if value.tzinfo else value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value).strip()[:10])


def _table_columns(conn, table):
    try:
        return {row[1] for row in conn.execute(
            'PRAGMA table_info(%s)' % table).fetchall()}
    except sqlite3.Error:
        return set()


def budget_status(conn, as_of=None, cap=None, env=None):
    """Structured budget verdict for the IST month containing ``as_of``.

    Returns {status, reason, data_available, month, as_of, monthly_cap,
    month_to_date_reads, projected_month_end_reads, used_pct,
    projected_pct, day_of_month, days_in_month, top_jobs:[{job,
    rows_read}]}. Percentages are of the soft cap, rounded to 2dp.
    """
    as_of = _as_date(as_of)
    cap = int(cap) if cap else monthly_read_cap(env)
    days_in_month = calendar.monthrange(as_of.year, as_of.month)[1]
    base = {'month': as_of.strftime('%Y-%m'), 'as_of': as_of.isoformat(),
            'monthly_cap': cap, 'day_of_month': as_of.day,
            'days_in_month': days_in_month}
    columns = _table_columns(conn, 'render_job_runs')
    if not columns:
        return dict(base, status='UNKNOWN', data_available=False,
                    reason='render_job_runs_missing',
                    month_to_date_reads=None,
                    projected_month_end_reads=None, used_pct=None,
                    projected_pct=None, top_jobs=[])
    if 'rows_read' not in columns or 'job' not in columns:
        return dict(base, status='UNKNOWN', data_available=False,
                    reason='rows_read_column_missing',
                    month_to_date_reads=None,
                    projected_month_end_reads=None, used_pct=None,
                    projected_pct=None, top_jobs=[])
    # trade_date is the IST session date; started_at is the fallback.
    date_col = 'trade_date' if 'trade_date' in columns else \
        ('started_at' if 'started_at' in columns else None)
    if date_col is None:
        return dict(base, status='UNKNOWN', data_available=False,
                    reason='no_date_column', month_to_date_reads=None,
                    projected_month_end_reads=None, used_pct=None,
                    projected_pct=None, top_jobs=[])
    try:
        rows = conn.execute(
            'SELECT job, COALESCE(SUM(rows_read), 0) FROM render_job_runs '
            'WHERE substr(%s, 1, 7) = ? GROUP BY job '
            'ORDER BY 2 DESC, job ASC' % date_col,
            (base['month'],)).fetchall()
    except sqlite3.Error:
        return dict(base, status='UNKNOWN', data_available=False,
                    reason='render_job_runs_unreadable',
                    month_to_date_reads=None,
                    projected_month_end_reads=None, used_pct=None,
                    projected_pct=None, top_jobs=[])
    per_job = [(str(job), int(total or 0)) for job, total in rows]
    month_to_date = sum(total for _, total in per_job)
    projected = (month_to_date / as_of.day) * days_in_month
    used_pct = month_to_date / cap * 100
    projected_pct = projected / cap * 100
    if projected_pct >= 90 or used_pct >= 80:
        status = 'CRITICAL'
        reason = ('projected_ge_90pct_of_cap' if projected_pct >= 90
                  else 'used_ge_80pct_of_cap')
    elif projected_pct >= 70 or used_pct >= 60:
        status = 'WARN'
        reason = ('projected_ge_70pct_of_cap' if projected_pct >= 70
                  else 'used_ge_60pct_of_cap')
    else:
        status, reason = 'OK', 'within_budget'
    return dict(base, status=status, reason=reason, data_available=True,
                month_to_date_reads=month_to_date,
                projected_month_end_reads=int(round(projected)),
                used_pct=round(used_pct, 2),
                projected_pct=round(projected_pct, 2),
                top_jobs=[{'job': job, 'rows_read': total}
                          for job, total in per_job[:5]])


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Turso monthly read-budget guard (read-only).')
    parser.add_argument('--db', required=True,
                        help='local SQLite path (opened read-only)')
    parser.add_argument('--as-of', default=None, help='YYYY-MM-DD (IST)')
    parser.add_argument('--cap', type=int, default=None,
                        help='soft cap override (default env or 400M)')
    args = parser.parse_args(argv)
    conn = sqlite3.connect('file:%s?mode=ro' % args.db, uri=True)
    try:
        verdict = budget_status(conn, as_of=args.as_of, cap=args.cap)
    finally:
        conn.close()
    print(json.dumps(verdict, indent=2, sort_keys=True))
    return {'OK': 0, 'WARN': 1}.get(verdict['status'], 2)


if __name__ == '__main__':
    raise SystemExit(main())
