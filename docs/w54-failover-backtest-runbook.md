# W54 Backtest Lab — Primary / Failover Ops Runbook (IST)

Paper/research only. No broker orders. Individual trades stay in local
SQLite; only compact summary rows are published to Turso. Identical code
from GitHub on both computers; never edit one copy locally.

| Time (IST) | Who | Step |
|---|---|---|
| 18:30 (prev evening) | Both computers | Local SQLite delta sync (Senior-owned sync scripts). Verify row counts match; if a sync fails, note it — do not hand-edit the DB. |
| 08:52 | Junior Muse computer (Primary) | Morning signal backtest run. Publishes `backtest_runs/windows/equity_monthly` + `signal_backtest_snapshots` with `runner_id=junior-muse`. Idempotent per trade date: rerunning must not duplicate rows. |
| 09:02 | Grok Bot computer (Failover) | Same run with `--if-missing`: publishes only if today's snapshots are absent, with `runner_id=grok`. If Primary already published, exit cleanly without writing. |
| 09:11 | Primary (or Failover if Primary down) | After `scan_finalise`, `--only-new-symbols` delta for any pick symbol not covered at 08:52. |
| After publish | db_sync (Senior-owned) | Replicates summary rows to DB1/DB3. Dashboard reads DB2 summary tables only (≤52 rows/overview, ≤50 signal snapshots). |

## Checks before 09:15 digest

1. Action Sheet badge shows runner provenance: `junior-muse` (Primary)
   or `grok (failover)`. "Backtest pending" means neither published —
   picks still show; do not delay the digest for the badge.
2. `Low sample (N < 5)` is a warning, not a block: stock averages are
   hidden, strategy-level edge still shows in Backtest Lab.
3. If both runners published conflicting hashes for the same date, trust
   neither badge until Grok checks; first publisher wins by design.

## Failure handling

- Primary down at 08:52 → Failover covers at 09:02 automatically.
- Both down → dashboard returns `awaiting_first_run` (HTTP 200), never
  500; morning workflow continues without badges.
- Never publish individual `backtest_trades` to Turso; trade CSVs are
  generated locally on the runner and viewed client-side (0 Turso reads).
- Secrets/tokens stay in each machine's env, never in chat or Git.
