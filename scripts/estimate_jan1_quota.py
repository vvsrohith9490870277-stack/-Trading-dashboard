#!/usr/bin/env python3
"""Post-1-Jan Turso quota estimator (N5, ops/post-jan1-quota-plan-w52).

Deterministic, offline, read-only: no network, no Turso calls, no writes.
Given current monthly usage plus local table row counts, estimates the
rows read/written by the post-reset one-off jobs and the steady-state
burn for the rest of the month, then returns a hard GO / HOLD verdict:

  HOLD if projected monthly reads  > 80% of the read quota  (400M / 500M)
  HOLD if projected monthly writes > 85% of the write quota (8.5M / 10M)

Jobs modelled (see docs/jan1-execution-runbook.md):
  * Gate G3 deferred index builds -- one index per entry in
    GATE_G3_DEFERRED_INDEXES below, mirroring S4
    (origin/perf/dashboard-reads-w52,
    automation/paper-trading/read_budget_indexes.py). Building an index
    reads the table once and writes one index row per table row.
  * WP-52.1 bounded DB2 ledger extract (paper_v2, >= 2026-11-19):
    reads = rows extracted, writes = 0 (export lands locally).
  * Historical OHLCV archive export (2024-07-08..present, 692 symbols):
    reads = rows exported, writes = 0.
  * Daily steady-state burn x days remaining in the month.

Exit code: 0 = GO, 1 = HOLD, 2 = bad input.
"""
import argparse
import calendar
import json
import math
import sqlite3
import sys
from datetime import date

READ_QUOTA = 500_000_000          # free-plan monthly rows read
WRITE_QUOTA = 10_000_000          # free-plan monthly rows written
READ_HOLD_FRACTION = 0.80         # HOLD above 400M projected reads
WRITE_HOLD_FRACTION = 0.85        # HOLD above 8.5M projected writes

# Mirror of GATE_G3_DEFERRED_INDEXES from S4 (perf/dashboard-reads-w52,
# automation/paper-trading/read_budget_indexes.py): defined there, never
# ensured until VVS opens Gate G3 after the 1 Jan 2027 quota reset.
# (index_name, table) -- keep in sync with S4 when it merges.
GATE_G3_DEFERRED_INDEXES = (
    ("paper_qualifier_states_ns_strategy_symbol_bar_idx",
     "paper_qualifier_states"),
)

LEDGER_EXTRACT_SINCE = "2026-11-19"   # WP-52.1, namespace paper_v2
ARCHIVE_EXPORT_SINCE = "2024-07-08"   # WP-52.2/WP-52.8, 692 symbols
ARCHIVE_SYMBOLS = 692


def days_remaining_in_month(as_of):
    """Whole days after `as_of` (ISO date str or date) in its month."""
    d = date.fromisoformat(as_of) if isinstance(as_of, str) else as_of
    return calendar.monthrange(d.year, d.month)[1] - d.day


def table_counts_from_sqlite(path, tables):
    """Row counts for `tables` in a local SQLite file, opened read-only.

    Missing tables are omitted (caller warns); never creates/writes."""
    counts = {}
    conn = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        present = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        for table in tables:
            if table in present:
                counts[table] = conn.execute(
                    f'SELECT COUNT(*) FROM "{table}"').fetchone()[0]
    finally:
        conn.close()
    return counts


def _non_negative(name, value):
    if value is None or int(value) != value or value < 0:
        raise ValueError(f"{name} must be a non-negative integer, got {value!r}")
    return int(value)


def estimate(current_reads, current_writes, table_counts=None,
             ledger_extract_rows=0, archive_rows=None,
             daily_reads=0, daily_writes=0, days_remaining=0,
             read_quota=READ_QUOTA, write_quota=WRITE_QUOTA,
             deferred_indexes=GATE_G3_DEFERRED_INDEXES):
    """Return the deterministic estimate dict (JSON-serialisable)."""
    if not read_quota or read_quota <= 0:
        raise ValueError(f"read_quota must be positive, got {read_quota!r}")
    if not write_quota or write_quota <= 0:
        raise ValueError(f"write_quota must be positive, got {write_quota!r}")
    current_reads = _non_negative("current_reads", current_reads)
    current_writes = _non_negative("current_writes", current_writes)
    ledger_extract_rows = _non_negative("ledger_extract_rows",
                                        ledger_extract_rows)
    daily_reads = _non_negative("daily_reads", daily_reads)
    daily_writes = _non_negative("daily_writes", daily_writes)
    days_remaining = _non_negative("days_remaining", days_remaining)
    table_counts = dict(table_counts or {})
    warnings = []

    # Gate G3: each deferred index reads + writes its whole table once.
    g3_detail = {}
    for index_name, table in deferred_indexes:
        rows = table_counts.get(table)
        if rows is None:
            warnings.append(
                f"missing table count for {table} ({index_name}): "
                "counted as 0 -- supply a real count before trusting GO")
            rows = 0
        rows = _non_negative(f"table_counts[{table}]", rows)
        g3_detail[index_name] = {"table": table, "rows": rows,
                                 "reads": rows, "writes": rows}
    g3_reads = sum(v["reads"] for v in g3_detail.values())
    g3_writes = sum(v["writes"] for v in g3_detail.values())

    if archive_rows is None:
        archive_rows = table_counts.get("daily_ohlcv")
        if archive_rows is None:
            warnings.append(
                "missing archive row count (daily_ohlcv): counted as 0 -- "
                "supply a real count before trusting GO")
            archive_rows = 0
    archive_rows = _non_negative("archive_rows", archive_rows)

    tasks = {
        "gate_g3_indexes": {"reads": g3_reads, "writes": g3_writes,
                            "indexes": g3_detail},
        "wp52_1_ledger_extract": {
            "reads": ledger_extract_rows, "writes": 0,
            "namespace": "paper_v2", "since": LEDGER_EXTRACT_SINCE},
        "archive_export": {
            "reads": archive_rows, "writes": 0,
            "since": ARCHIVE_EXPORT_SINCE, "symbols": ARCHIVE_SYMBOLS},
        "steady_state": {"reads": daily_reads * days_remaining,
                         "writes": daily_writes * days_remaining,
                         "daily_reads": daily_reads,
                         "daily_writes": daily_writes,
                         "days_remaining": days_remaining},
    }
    task_reads = sum(t["reads"] for k, t in tasks.items()
                     if k != "steady_state")
    projected_reads = current_reads + sum(t["reads"] for t in tasks.values())
    projected_writes = current_writes + sum(t["writes"]
                                            for t in tasks.values())
    read_threshold = int(read_quota * READ_HOLD_FRACTION)
    write_threshold = int(write_quota * WRITE_HOLD_FRACTION)

    hold_reasons = []
    if projected_reads > read_threshold:
        hold_reasons.append(
            f"projected reads {projected_reads:,} > 80% threshold "
            f"{read_threshold:,} of {read_quota:,}")
    if projected_writes > write_threshold:
        hold_reasons.append(
            f"projected writes {projected_writes:,} > 85% threshold "
            f"{write_threshold:,} of {write_quota:,}")
    verdict = "HOLD" if hold_reasons else "GO"

    # Batch/day split: spread one-off task reads over the daily headroom
    # left under the read threshold after current + steady-state burn.
    headroom = read_threshold - current_reads - tasks["steady_state"]["reads"]
    if task_reads == 0:
        recommended_days, batch_per_day = 0, 0
    elif headroom <= 0 or days_remaining == 0:
        recommended_days, batch_per_day = None, 0
    else:
        batch_per_day = max(1, headroom // days_remaining)
        recommended_days = math.ceil(task_reads / batch_per_day)
    if verdict == "GO":
        recommendation = (
            f"GO: one-off tasks ({task_reads:,} reads) fit under both "
            "thresholds; still run them one at a time in runbook order, "
            "re-checking the Turso dashboard between jobs.")
    elif recommended_days is None:
        recommendation = (
            "HOLD: no read headroom left this month -- defer the one-off "
            "batch jobs to next month (after the quota reset); do not "
            "split them into this month.")
    else:
        recommendation = (
            f"HOLD: split one-off tasks into daily batches of at most "
            f"{batch_per_day:,} reads/day over {recommended_days} day(s), "
            "or defer the remainder past the quota reset; re-run this "
            "estimator before each batch.")

    return {
        "verdict": verdict,
        "hold_reasons": hold_reasons,
        "warnings": warnings,
        "current_reads": current_reads,
        "current_writes": current_writes,
        "read_quota": read_quota,
        "write_quota": write_quota,
        "read_hold_threshold": read_threshold,
        "write_hold_threshold": write_threshold,
        "tasks": tasks,
        "one_off_task_reads": task_reads,
        "projected_reads": projected_reads,
        "projected_writes": projected_writes,
        "projected_reads_pct": round(100.0 * projected_reads / read_quota, 2),
        "projected_writes_pct": round(
            100.0 * projected_writes / write_quota, 2),
        "recommended_batch_reads_per_day": batch_per_day,
        "recommended_days_for_tasks": recommended_days,
        "recommendation": recommendation,
    }


def main(argv=None):
    p = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    p.add_argument("--current-reads", type=int, required=True,
                   help="rows read so far this month (Turso dashboard)")
    p.add_argument("--current-writes", type=int, required=True,
                   help="rows written so far this month (Turso dashboard)")
    p.add_argument("--table-counts-json",
                   help='JSON object of table row counts, e.g. '
                        '\'{"paper_qualifier_states": 2000000}\'')
    p.add_argument("--sqlite",
                   help="local SQLite file to count tables from (read-only)")
    p.add_argument("--ledger-rows", type=int, default=0,
                   help="WP-52.1 ledger extract rows (paper_v2, >=2026-11-19)")
    p.add_argument("--archive-rows", type=int, default=None,
                   help="archive export rows (default: daily_ohlcv count)")
    p.add_argument("--daily-reads", type=int, default=0,
                   help="steady-state rows read per day")
    p.add_argument("--daily-writes", type=int, default=0,
                   help="steady-state rows written per day")
    p.add_argument("--days-remaining", type=int, default=None,
                   help="days left in the quota month (default: from --as-of)")
    p.add_argument("--as-of", default=None,
                   help="ISO date for days-remaining (default: today)")
    p.add_argument("--read-quota", type=int, default=READ_QUOTA)
    p.add_argument("--write-quota", type=int, default=WRITE_QUOTA)
    p.add_argument("--json", action="store_true", help="JSON output")
    args = p.parse_args(argv)

    table_counts = {}
    if args.sqlite:
        wanted = [t for _, t in GATE_G3_DEFERRED_INDEXES] + ["daily_ohlcv"]
        table_counts.update(table_counts_from_sqlite(args.sqlite, wanted))
    if args.table_counts_json:
        table_counts.update(json.loads(args.table_counts_json))
    days = args.days_remaining
    if days is None:
        days = days_remaining_in_month(args.as_of or date.today())
    try:
        result = estimate(
            current_reads=args.current_reads,
            current_writes=args.current_writes,
            table_counts=table_counts,
            ledger_extract_rows=args.ledger_rows,
            archive_rows=args.archive_rows,
            daily_reads=args.daily_reads,
            daily_writes=args.daily_writes,
            days_remaining=days,
            read_quota=args.read_quota,
            write_quota=args.write_quota)
    except ValueError as ex:
        print(f"error: {ex}", file=sys.stderr)
        return 2
    if args.json:
        print(json.dumps(result, indent=2, sort_keys=True))
    else:
        print(f"{result['verdict']}: projected reads "
              f"{result['projected_reads']:,} "
              f"({result['projected_reads_pct']}% of quota), writes "
              f"{result['projected_writes']:,} "
              f"({result['projected_writes_pct']}%)")
        for reason in result["hold_reasons"]:
            print(f"  HOLD: {reason}")
        for warning in result["warnings"]:
            print(f"  warning: {warning}")
        print(f"  {result['recommendation']}")
    return 0 if result["verdict"] == "GO" else 1


if __name__ == "__main__":
    raise SystemExit(main())
