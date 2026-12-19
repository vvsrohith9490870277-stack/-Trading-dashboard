# Post-1-Jan execution runbook — Gate G3, WP-52.1, archive export (N5)

Ordered sequence for the one-off Turso jobs that wait for the
1 Jan 2027 free-plan quota reset (500M rows read / 10M rows written
per month). Estimator: `scripts/estimate_jan1_quota.py`.
**Nothing in this runbook runs without VVS's explicit yes for that
step.** No step runs during market hours (09:15–15:30 IST).

## Hard stop-rules (every step)

- Run the estimator before each job with the *current* Turso
  dashboard usage. **HOLD = stop**: projected reads > 80% (400M)
  or projected writes > 85% (8.5M) means the job does not start.
- A missing table count in the estimator output (warning) means
  the GO is not trustworthy — get the real count first.
- One job at a time. After each job, re-read the Turso dashboard
  usage and compare against the estimate before the next job.
  If actual burn is > 2× the estimate, stop and report to VVS.
- Abort immediately on any Turso quota/block error; do not retry
  in a loop. Report rows actually read/written, not just "ok".

## Step 0 — Confirm the reset (VVS gate)

1. VVS sends the Turso dashboard screenshot for DB2
   (`trading-paper-v2-copy`) showing January usage near zero.
2. Confirm which database is live (DB1/DB2/DB3 rotation) before
   estimating — estimates are per-database.
3. Record current reads/writes, daily steady-state burn (last
   7 days), and days remaining in January.

## Step 1 — Estimate everything up front

```sh
python3 scripts/estimate_jan1_quota.py \
  --current-reads <dashboard> --current-writes <dashboard> \
  --table-counts-json '{"paper_qualifier_states": <count>, "daily_ohlcv": <count>}' \
  --ledger-rows <expected WP-52.1 rows> \
  --daily-reads <per-day> --daily-writes <per-day> \
  --as-of 2027-01-02 --json
```

- Exit 0 / `GO`: proceed step by step below.
- Exit 1 / `HOLD`: follow the printed batch split (daily batch
  cap) or defer past the next reset. Show VVS the verdict and
  hold reasons before doing anything.

## Step 2 — WP-52.1 bounded DB2 ledger extract (VVS gate)

- Scope: `paper_v2`, `>= 2026-11-19`, bounded extract only
  (loss post-mortem input). Read-only; export lands locally,
  zero writes.
- Cheapest job first: it validates the estimate-vs-actual burn
  before the expensive index build.
- Verify: exported row count matches the query bound; dashboard
  read delta ≈ estimate. Report both numbers to VVS.

## Step 3 — Gate G3 deferred index build (VVS gate, separate yes)

- Index: `paper_qualifier_states_ns_strategy_symbol_bar_idx`
  on `paper_qualifier_states(namespace,strategy,symbol,bar_date)`
  — `GATE_G3_DEFERRED_INDEXES` from S4
  (`perf/dashboard-reads-w52`,
  `automation/paper-trading/read_budget_indexes.py`), defined
  there but never ensured until VVS opens Gate G3.
- Cost: reads the table once + writes one index row per table
  row. This is the only step that spends write quota.
- Pre-checks: S4 merged/deployed (or the index DDL applied as
  its own reviewed step), estimator GO with the real table
  count, outside market hours, VVS's explicit Gate G3 yes.
- Verify: index exists, exit-plan query uses it (seek, not
  scan), dashboard deltas ≈ estimate. If the build fails
  part-way, stop — do not re-run blindly; report state first.

## Step 4 — Historical OHLCV archive export (VVS gate)

- Scope: `2024-07-08..present`, 692 symbols
  (WP-52.2/WP-52.8). Read-only export; zero writes.
- If the estimator says HOLD for the full export, export in
  the printed daily batches (e.g. by symbol ranges / date
  windows), re-running the estimator before each batch.
- Verify per batch: rows exported, date/symbol coverage,
  dashboard read delta. Never mark the archive complete on
  exit code alone — coverage counts decide.

## Step 5 — Close-out report to VVS (for Grok)

- Per job: estimate vs actual reads/writes, rows exported /
  index built, dashboard usage before/after, any abort.
- Updated steady-state daily burn and projected month-end
  usage after the one-off jobs.
- Anything deferred, with the next safe date (batch plan or
  next reset).
