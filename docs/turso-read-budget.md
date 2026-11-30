# Turso read budget (fix/turso-read-budget, 30 Nov 2026)

Turso bills **rows scanned**: a `LIMIT 1` without a usable index still reads the whole table. The Free plan allows
500 M rows read and 10 M rows written per month. The new DB went live on 23 Nov and used ~500 M reads in ~8 days
(~60 M/day). Since then it refuses all reads ("SQL read operations are forbidden").

This branch implements the approved changes 1-7 and 9 from the 30 Nov analysis. Item 8 (retention) was not approved
and is not included. Trading, stops, strategy rules and the frozen files are unchanged.

## What changed

| # | Consumer | Change |
|---|---|---|
| 1 | Vercel dashboard | The quote-audit and runs reads are index seeks with bounds. Their totals are counts capped at 5000 (`totalCapped` shows "5000+"). Auto-refresh only runs while the tab is visible and 09:15-15:30 IST Mon-Fri. Successful API responses carry `Cache-Control: public, s-maxage=60, stale-while-revalidate=300`; errors stay `no-store`. |
| 2 | Render /health refresh | The "last good quote" lookup uses `paper_events_type_idx` and reads 1 row. Refresh runs every 300 s in market hours and every 1800 s otherwise (`RENDER_HEALTH_REFRESH_S`, `RENDER_HEALTH_OFFHOURS_REFRESH_S`). |
| 3 | Scheduler tick (60 s) | Job state is cached in memory and re-read every 10 min (by the tick clock), after every job, and fresh right before any job starts. `last_run_times` is bounded by session_day. The day queries use the new day indexes. |
| 4 | record_outages | Uses timestamp ranges instead of `substr()`. A past session is checked once (`paper_outage_checks`, an additive table). |
| 5 | Support agent (Render) | Runs every 1800 s (was 900), on trading days only (unchanged window). `DetectorReadCache` gives the same detector inputs from incremental reads: events by rowid, the decision hash chain by seq with a full re-verify once per day, day-bounded decisions and fills, and signals by id. The price-band lookup now uses `paper_price_bands_date_idx`. |
| 6 | Support monitor | Still 5 min, inside its existing 09:10-15:40 trading-day window. Its day filters are index ranges instead of `substr()`. |
| 7 | Repo scripts | `live/support_runner.py` used `paper_events WHERE session_day=?`, a full table scan. It now reads per namespace through the indexes and returns the same rows. The engine/trading `SELECT *` reads were left alone (no trading change). `support_finding_verify.py` reads a local snapshot, not Turso. |
| 9 | Rows-read counter | `TursoHttpStore` sums Turso's own `rows_read` from every pipeline result (field documented in Turso's SQL-over-HTTP reference). It falls back to a read-statement count when responses carry none. `/health.store_rows_read` shows the IST-day total, its `rows_read_source` and `over_budget`. The total is persisted in `paper_runtime_kv` and survives restarts (lease holder only). One `turso_read_budget_exceeded` WARN event per day goes to `paper_events` over `RENDER_TURSO_ROWS_READ_WARN` (default 8,000,000). Scope: the supervisor process (health, scheduler, lease, monitor, agent). Engine children (worker, scan, eod) use `@libsql/client`, which does not expose rows_read, so they are not counted. |

### Indexes (all `CREATE INDEX IF NOT EXISTS`, additive)

They are listed in `schema.sql` (engine init) or `render_schema.sql`. `render_state.migrate()` also creates them through
`read_budget_indexes.ensure_read_indexes()`, because Render never runs the engine init. It creates one statement at a
time and never fails the boot.

- `paper_runs(namespace,at,id)`, `paper_runs(namespace,kind,at,id)`
- `paper_quote_audit(namespace,observed_at,id)`, `(namespace,accepted,observed_at,id)`, `(namespace,symbol,accepted,id)`
- `paper_events(namespace,event_type,recorded_at)`
- `paper_job_runs(namespace,session_day)`, `render_job_runs(namespace,trade_date)`
- `paper_price_bands(trade_date)`
- `paper_decisions(namespace,recorded_at)`, `paper_decisions(namespace,signal_id,decision_type)`

## Before / after (rows read per day, same method as the 30 Nov analysis)

Method: same as the analysis. Hot statements come from the code, `EXPLAIN QUERY PLAN` is run on the real schema
(sqlite 3.46), and table sizes are estimated because the DB refuses reads. Assumed sizes: paper_events ~45-60 k in the
live namespace (+~7 k/session), paper_quote_audit ~140-190 k, paper_runs ~5-10 k, paper_price_bands ~15 k, plus the
job tables. These are estimates. `/health.store_rows_read` gives real supervisor numbers once deployed.

| Consumer | Before (rows/day) | After (rows/day) | Why |
|---|---|---|---|
| Dashboard, one open tab | ~45 M (more as the tables grow) | ~1 M if visible all session; **0** when hidden, off-hours or at weekends | Overview reads ~10-15 k rows (indexed LIMIT reads; the remaining small COUNTs) × ≤75 refreshes. The CDN shares one read per minute per URL across tabs and users. Runs and Quotes tabs read ≤ ~5-7 k each when opened. |
| Render /health refresh | ~13 M (+~2 M per session) | ~45 k | ~400 rows per refresh (1-row quote seek, today's jobs, 31-day last-run range) × ~110 refreshes |
| record_outages | ~1.3-2.5 M per trading day | ~10 k | Past sessions are checked once. Today is checked by index range after 16:00. |
| Support agent | ~1 M | ~70-100 k | 16 cycles. One full read per day (~25 k), then incremental reads (~2-3 k). Bands use the index (~750 rows instead of ~15 k). |
| Jobs (scan, adaptive_eod, sync, eod/revalue, audit_export) | ~1.5-2 M per trading day | unchanged ~1.5-2 M | Out of scope (trading jobs). Mostly indexed already. |
| Support monitor | <0.5 M, growing | ~30 k | ~400 rows per cycle × ~77 |
| Scheduler tick | ~0.3 M (+~40 k/day, ~13 M/day in a year) | ~8 k, flat | ~200 reloads × 1-2 days of job rows |
| Worker / guardian / lease | ~0.1-0.2 M | unchanged | Already indexed |
| **Total, trading day** | **~17-20 M Render + ~45 M per open tab ≈ 60 M** | **~1.7-2.4 M Render + ≤1 M per visible tab ≈ 2-3.5 M** | ~60-100 M/month, under the 500 M Free quota |

On non-trading days the Render total is ~0.1-0.2 M.

One-time cost of building the indexes: each index reads its table once, and Turso likely bills the new index entries as
rows written. Estimate ~0.7-1 M rows read, and up to about the same rows written (paper_quote_audit ×3, paper_events,
paper_runs ×2, paper_price_bands, paper_decisions ×2, small job tables). That is ~10% of a month's write quota at worst.

## Deploy steps (nothing is deployed or merged by this branch)

1. **Wait for read capacity.** Either the monthly Turso reset or a plan upgrade (Developer, $4.99/month, 2.5 B reads)
   must come first. While reads are blocked, `CREATE INDEX` fails too (it reads the table). `migrate()` then logs the
   skipped indexes and boots normally, but the queries stay unindexed.
2. **Keep the dashboard tabs closed** until step 5.
3. **Create the indexes once, before the traffic.** Either:
   - deploy Render first (its boot runs `render_state.migrate()` → `ensure_read_indexes()` for all 11 indexes,
     dashboard ones included); or
   - run the one-off from a shell that holds the RW credentials in env (never printed):
     `python -c "import render_state as rs, read_budget_indexes as rbi; print(rbi.ensure_read_indexes(rs.open_store_from_env()))"`
     in `automation/paper-trading`.

   Confirm that `skipped` is `{}`. Also confirm `paper_shadow_signals` exists, the prerequisite noted for the
   integration branch.
4. **Render deploy** (this branch via the integration path). Then check:
   - `/health.store_rows_read.rows_read_source` is `turso_response_rows_read`;
   - the refresh interval is 1800 s off-hours;
   - in the Render dashboard, `SUPPORT_AGENT_INTERVAL_S` and `RENDER_HEALTH_REFRESH_S` are not pinned to the old
     values (render.yaml sets neither).
5. **Vercel deploy** of the dashboard (commit 1/3 also applies cleanly onto `main`). Check that a second request
   within 60 s returns `x-vercel-cache: HIT`.
6. Watch `/health.store_rows_read.rows_read_today` for a day and compare it with the estimates above.

## Open decisions

- **Retention** (item 8, not approved): pruning or archiving `paper_quote_audit` and `paper_runs` older than N days.
- **Plan**: wait for the reset, or upgrade now.
- **Alert level**: the over-budget event is `WARN`. If it should page/email like other alerts, switch it to `ERROR`.
- **Counter scope**: engine child processes are not counted. A query-count proxy in `db.mjs` is possible next.
- **Dashboard semantics**:
  - the Runs tab quote tile now says "symbols quoted on the latest quote day and the day before" (it was "ever quoted");
  - counts of runs and quotes show "5000+" past the cap.
- **Window details**:
  - the monitor keeps its existing 09:10-15:40 window (5 and 10 min margins) rather than a strict 09:15-15:30;
  - the /health market-hours window is weekday-based, not holiday-aware, so holidays refresh every 300 s.
- **Index shapes**: `paper_runs(namespace,kind,at,id)` replaces the proposed `(namespace,kind,id)`. It serves both the
  kind filter and its time order. `paper_quote_audit(namespace,accepted,observed_at,id)` was added for the
  accepted/rejected filter.
