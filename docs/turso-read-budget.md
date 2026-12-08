# Turso read budget (fix/turso-read-budget, 30 Nov 2026)

Turso bills **rows scanned**: a `LIMIT 1` without a usable index still reads the whole table. The Free plan allows
500 M rows read and 10 M rows written per month. The new DB went live on 23 Nov and used ~500 M reads in ~8 days
(~60 M/day). Since then it refuses all reads ("SQL read operations are forbidden").

This branch implements the approved changes 1-7 and 9 from the 30 Nov analysis, and item 8 (retention, approved
30 Nov 20:51 IST). Trading, stops, strategy rules and the frozen files are unchanged.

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

| 8 | Retention (`retention.py`, `engine.py retention`) | Keeps the last 60 IST days of `paper_quote_audit` and `paper_runs` in namespace `paper_v2`. Older rows are written to a gzipped JSONL archive, re-read and checked, and only then deleted by primary key. See "Retention" below. |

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
- `daily_ohlcv(symbol, trade_date)` (fix/turso-read-quota-daily-ohlcv, 8 Dec 2026 — see below)

## 8 Dec 2026: daily_ohlcv index (read quota at 92%)

On 8 Dec 2026 the paper_v2 database was at 460,282,409 rows read = 92% of the
500 M free monthly quota, with the quota resetting on 1 Jan 2027. At 100%
Turso blocks the whole account until the reset. The dominant reader was the
engine's history reads: `daily_ohlcv` had grown to 421,120 rows (Dec 2024–
Dec 2026, 905 symbols) with PK `(trade_date, symbol)`, and the batched
history query (`engine.read_history`: `WHERE symbol IN (...) AND
trade_date<=? ORDER BY symbol,trade_date`) could not seek on symbol.

EXPLAIN QUERY PLAN on a production-shaped local copy (420,825 rows), without
planner stats (production Turso has none — nothing runs ANALYZE there):

| Query | Before | After |
|---|---|---|
| Batched history (25 syms) | `SEARCH ... USING INDEX sqlite_autoindex_daily_ohlcv_1 (trade_date<?)` + temp B-tree sort; visits every row up to the target date (~421 k per batch) | `SEARCH ... USING INDEX daily_ohlcv_symbol_trade_date_idx (symbol=? AND trade_date<?)`, no sort; visits only the 25 symbols' rows (~11.6 k per batch) |
| Sync coverage `GROUP BY symbol, MAX(trade_date)` | full `SCAN` + temp B-tree | `SCAN ... USING COVERING INDEX daily_ohlcv_symbol_trade_date_idx`, no sort |
| Turnover / exit-plan symbol-first reads | PK range scan + sort | seek on the new index |

Per morning scan (2 passes × 692 symbols / 10 per batch = 140 batches):
before ≈ 140 × 421 k ≈ **59 M rows**, after ≈ 140 × 11.6 k ≈ **1.6 M rows** —
about **57 M rows saved per scan**. These are estimates from the plan, not
measured production numbers (engine children are not counted in
`/health.store_rows_read`). Building the index reads the table once (~0.4 M
rows) and writes ~0.4 M index entries.

Placement exception: this index is deliberately NOT listed in `schema.sql`
or `render_schema.sql`. `daily_ohlcv` is created outside both files (the
sync/cutover path), so a listing would break fresh-DB boot/init (`CREATE
INDEX` on a missing table raises, and both files run as one batch — verified
by a failing test on 8 Dec 2026). Its only creation path is
`read_budget_indexes.ensure_read_indexes()` via `render_state.migrate()`,
retried on every supervisor boot and tolerant of a missing table. The
pinning test in `test_turso_read_budget.py` records the exception.

The same branch also stops the top-picks tracking view
(`toppicks-performance`, worst case ~7,780 rows/call) from refetching on
every 5-minute dashboard auto-refresh: the panel now fetches it once per
panel mount and keeps it in panel state, so the picks refresh blanking the
cards does not refetch it. The picks themselves still refresh every cycle.

## Retention (item 8)

**Deleted:** rows of `paper_quote_audit` (by `observed_at`) and `paper_runs` (by `at`) in namespace `paper_v2` whose IST
day is more than 60 days before today (the cutoff day itself is kept).

**Kept, whatever their age:**
- every quote of a symbol with an open position (`paper_positions.qty>0`), so a holding's price history stays whole;
- the latest accepted quote of each symbol (the dashboard's "last price" lookup);
- the latest run of each kind (the dashboard's run-health tiles);
- every other table: positions, fills, decisions, signals, shadow signals, pnl/cash, charges, job runs, events,
  scan batches, outages, EOD reports. The frozen accounting reads none of the two tables (the engine only inserts
  into them). `paper_v1`, trial and test namespaces are refused before any statement is sent; the old DB is never
  opened (the job uses the runtime's own DB).

Readers checked: the dashboard history view (newest 60 accepted quotes of a symbol), last-quote lookup, runs/quotes
tabs and run health; `record_outages` (10-session lookback, well inside 60 days); `sessiond` (today only); the
support agent and support monitor (do not read these tables); the trial compare (trial namespace). Only the
dashboard's Runs/Quotes tabs lose pages older than 60 days, which is the intent.

**Archive:** `<state>/out/retention/<table>-paper_v2-before-<cutoff>-<IST stamp>-<id>.jsonl.gz` (mode 0600), next
to the daily `audit-<day>.jsonl` exports, or `PAPER_RETENTION_ARCHIVE_DIR` when set. One JSON object per deleted row,
all columns. The file is written to a temp name, fsynced, renamed, then re-read; the delete only runs when the ids
in the file equal the ids to delete.

**On Render the state dir is `/tmp/paper-state` (no disk on the free plan), so an archive there is lost on the next
restart or deploy.** The job therefore refuses to delete on Render while the archive dir is under `/tmp`, unless
`PAPER_RETENTION_ARCHIVE_DIR` points at durable storage or `PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE=1` accepts the
loss. Dry runs are always allowed.

**Bounds and schedule:** reads page through `(namespace, ts, id)` indexes, 500 rows per statement, at most 200
statements per table per run (100k rows); deletes go 500 ids per statement by primary key. The Render schedule runs
`retention` at 18:40 IST on trading days (after `audit_export` 18:20); it acts at most once every 6 days (weekly)
and refuses to delete 09:00-16:00 IST on trading days. A run that hits the bound reports `more_remaining` and the
next run continues. A second run with nothing old writes no archive and deletes nothing. If a run stops between
archive and delete, the next run archives those rows again (a duplicate archive line, never a lost row).

**Commands** (in `automation/paper-trading`, with the runtime's DB env):
- `python engine.py retention --dry-run`: counts only (`older_than_cutoff`, `would_delete`, `protected`).
- `python engine.py retention [--ignore-weekly]`: archive then delete.

Read cost: the new DB went live on 23 Nov 2026, so nothing is older than 60 days until about 22 Jan 2027; until
then each weekly run reads ~a few hundred rows (protection lookups) and deletes nothing. After that each weekly run
reads and deletes ~1 week of old rows (deletes count as rows written). It keeps `paper_quote_audit` near 60 days
(~2-3x smaller over time) and stops the tables growing without bound.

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
7. **Retention.** Run `python engine.py retention --dry-run` and check the counts. Then either set
   `PAPER_RETENTION_ARCHIVE_DIR` to durable storage, or run the first `python engine.py retention` once from a machine
   with a durable disk and the RW env (archives land in its `out/retention/`; copy them somewhere safe), or accept
   ephemeral archives on Render with `PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE=1`. Without one of these the Render job
   only refuses (`archive_dir_not_durable`) and deletes nothing.

## Open decisions

- **Retention archive storage**: Render has no durable disk; pick one of the three options in deploy step 7.
- **Plan**: wait for the reset, or upgrade now.
- Decided 30 Nov 20:51 IST: retention approved (item 8); the over-budget alert stays `WARN`; the Runs tab keeps the
  two-day symbol count.
- **Counter scope**: engine child processes are not counted. A query-count proxy in `db.mjs` is possible next.
- **Dashboard semantics**: counts of runs and quotes show "5000+" past the cap.
- **Window details**:
  - the monitor keeps its existing 09:10-15:40 window (5 and 10 min margins) rather than a strict 09:15-15:30;
  - the /health market-hours window is weekday-based, not holiday-aware, so holidays refresh every 300 s.
- **Index shapes**: `paper_runs(namespace,kind,at,id)` replaces the proposed `(namespace,kind,id)`. It serves both the
  kind filter and its time order. `paper_quote_audit(namespace,accepted,observed_at,id)` was added for the
  accepted/rejected filter.
- **Render `audit_export` job** (fixed 30 Nov, approved 23:13 IST): Render ran `engine.py export-logs` without
  `--session`, which the engine rejected (`export_arguments`), so the 18:20 job failed every day. `export-logs` now
  defaults to the engine's latest completed session (`completed_day(now())`); an explicit `--session` is unchanged.
- **Render `revalue` job** (fixed 1 Dec, approved 06:45 IST): the 18:00 job ran `engine.py revalue-eod` without
  `--session` and failed the same way (`revalue_needs_session`). `revalue-eod` now also defaults to
  `completed_day(now())` (today at 18:00 on a trading day, the 16:00 cutoff having passed); an explicit `--session` is
  unchanged. Safe because `revalue_eod` itself refuses an unverified or uncompleted session, any fill, scale or cash
  credit after the day, and a day that already has a complete snapshot, and it needs the official NSE close for
  every open symbol; a replaced incomplete snapshot is preserved first.
