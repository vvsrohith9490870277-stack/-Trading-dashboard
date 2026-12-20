# W54 Backtest Lab — Primary / Failover Ops Runbook (IST)

Paper/research only. No broker orders. Individual trades stay in local
SQLite; only compact summary rows are published to Turso. Identical code
from GitHub on both computers; never edit one copy locally.

| Time (IST) | Who | Step |
|---|---|---|
| 18:30 (prev evening) | Both computers | Local SQLite delta sync (Senior-owned sync scripts). Verify row counts match; if a sync fails, note it — do not hand-edit the DB. |
| 08:52 | Junior Muse computer (Primary) | Morning signal backtest run with `--publish-lab`: publishes `signal_backtest_snapshots` + Backtest Lab `backtest_runs/windows/equity_monthly` (strategies 1..7) with `runner_id=junior-muse`. Idempotent per trade date: rerunning must not duplicate rows. |
| 09:02 | Grok Bot computer (Failover) | Same run with `--if-missing --publish-lab`: publishes only if today's snapshots are absent, with `runner_id=grok`. If Primary already published, exit cleanly with **zero DB2 writes** — `--publish-lab` is skipped too (only an explicit `--force-lab` overrides). |
| 09:11 | Primary (or Failover if Primary down) | After `scan_finalise`, `--only-new-symbols` delta for any pick symbol not covered at 08:52. |
| After publish | db_sync (Senior-owned) | Replicates summary rows to DB1/DB3. Dashboard reads DB2 summary tables only (≤52 rows/overview, ≤50 signal snapshots). |

## Exact commands (identical code, both computers)

These match `docs/w54-backtest-lab-runbook.md` exactly; if the two
ever disagree, stop and fix the docs before running.

```bash
# Primary 08:52 IST — snapshots + Backtest Lab summaries 1..7
python3 scripts/morning_signal_backtest.py --runner-id junior-muse \
    --publish-lab --broker groww
# (all 6 brokers instead: --publish-lab --all-brokers)

# Failover 09:02 IST — zero DB2 writes if Primary already published
python3 scripts/morning_signal_backtest.py --runner-id grok \
    --if-missing --publish-lab --broker groww

# 09:11 IST delta after scan_finalise
python3 scripts/morning_signal_backtest.py --runner-id junior-muse \
    --only-new-symbols

# Manual full lab publish (all 7 strategies x all 6 brokers,
# idempotent by summary_hash run_id; dry-run without --publish)
python3 scripts/run_backtest_lab.py --strategy all --all-brokers --publish
```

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
- Primary published but lab rows look stale → do NOT rerun Failover
  hoping to refresh them; it writes nothing by design. Use the
  manual `run_backtest_lab.py --strategy all --all-brokers
  --publish` command (or `--force-lab` on the morning runner).
- Both down → dashboard returns `awaiting_first_run` (HTTP 200), never
  500; morning workflow continues without badges.
- Never publish individual `backtest_trades` to Turso; trade CSVs are
  generated locally on the runner and viewed client-side (0 Turso reads).
- Secrets/tokens stay in each machine's env, never in chat or Git.
