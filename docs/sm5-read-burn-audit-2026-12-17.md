# SM-5 read-burn audit — DB2 (Turso live paper DB), 2026-12-17

Read-only code audit. No DB access, no secrets, no code changes. Worktree
`feat/wp5-notes-adaptive-ui-w51`, base `e637e55` (files as found in the
worktree; it already had unrelated uncommitted WP5 changes, untouched here).

**Every rows/day figure below is an estimate**, built from: (a) the SQL text,
(b) `EXPLAIN QUERY PLAN` on a synthetic local SQLite copy of the schema
(no planner stats, matching production per `docs/turso-read-budget.md:49-50`),
(c) table sizes stated in code comments / the 30 Nov and 8 Dec read-budget
notes, and (d) the brief's givens (~19–22M rows read/day unexplained;
bhavcopy archive ~173k rows; qualifier/prefilter states ~751–5,257 rows/day
accumulating). Turso bills rows **scanned**, not rows returned
(`docs/turso-read-budget.md:3`).

## Assumed table sizes (estimates, 17 Dec)

| Table | Est. rows | Basis |
|---|---|---|
| `daily_ohlcv` | ~427k | 421,120 on 8 Dec (`docs/turso-read-budget.md:44`), +~700/day (`daily_db_sync.py:141-142`) |
| `bhavcopy_series_archive` | ~173k | brief |
| `paper_quote_audit` | ~250–350k | 41,798 in 3 days ≈14k/day (`daily_db_sync.py:139,165-169`), ~18 sessions since 23 Nov, incl. ~42k seeded rows (`daily_db_sync.py:532-533`) |
| `paper_events` | ~200–300k | 41,272 in 3 days ≈14k/day (`daily_db_sync.py:139,203-207`) |
| `paper_qualifier_states` | ~50–100k | 5,257/scan-day (751×7), no pruning anywhere (retention covers only quote_audit/runs, `retention.py:1-5,43`) |
| `paper_prefilter_states` | ~11k | 751/scan-day |
| `paper_watermarks` | ~9.7k | code comment, `server/data.mjs:126-127` |
| `paper_decisions` | ~20–50k | support full-read scale, `docs/turso-read-budget.md:137` |
| `paper_price_bands` | ~11–15k | 751/day; ~15k on 30 Nov (`docs/turso-read-budget.md:129`) |
| everything else | <~30k total | fills/signals/costs/runs/findings/adaptive (adaptive candidate tables still ~0) |
| **Whole DB** | **~1.1–1.6M rows** | sum of above |

Namespace tables (all except `daily_ohlcv`, `bhavcopy_series_archive`,
`index_ohlcv`, `paper_price_bands`, `paper_corporate_actions`, policy
tables) total an estimated ~700k rows.

## Headline reconciliation (estimates)

Bounded, already-understood paths add up to only **~9M rows/day**:

| Consumer | Est. rows/day | See |
|---|---|---|
| Adaptive `protected_counts`, twice per EOD | ~4.0M | H2 |
| `db_sync` 19:00, re-read per target (×2) | ~1.8M | H3 |
| `sync_history` 17:30 (2× full `daily_ohlcv` GROUP BY + repair) | ~1.2M | H4 |
| Morning `scan` history reads (2 passes) | ~0.65M | §Schedule |
| Dashboard overview + history-batch + scan/analytics (one visible tab) | ~0.5–1.0M | §Dashboard |
| Support agent/monitor, health, scheduler, outages, audit export, EOD/revalue, monitor polls | ~0.4M | §Schedule |
| Market snapshot refresh (warm) | ~0.01M (cold: ~0.44M) | H5 |
| **Subtotal** | **~8.6–9.5M** | |

That leaves **~10–13M/day unexplained** by any bounded path. Exactly one
code path found has a per-call cost in the millions and no cache in front of
it: the positions view's exit-plan qualifier query (H1). One to three calls
a day at synthetic scale closes the gap. Two other dashboard views
(events/alerts, runs) can each add millions **if** a tab sits open on them
auto-refreshing (H6). External readers not in this repo (Senior/Junior/Grok
daily checks, recommendation-data cron, pingers) and the old Render service
are unquantified unknowns (§Unknowns).

## Ranked hotspots

### H1 — Positions view exit-plan: correlated MAX over all qualifier states (est. 4–19M rows/call)

`server/exit-plan.mjs:138` (called from `server/data.mjs:250` positions view
and `server/data.mjs:268` signals view with pending SELLs):

```sql
SELECT q.strategy,q.symbol,q.bar_date,q.scanned_at,q.checklist_json
FROM paper_qualifier_states q
WHERE q.namespace=? AND q.symbol IN (…held symbols…)
  AND q.bar_date=(SELECT MAX(m.bar_date) FROM paper_qualifier_states m
                  WHERE m.namespace=q.namespace AND m.strategy=q.strategy
                    AND m.symbol=q.symbol)
```

There is no index leading with `(namespace, strategy, symbol)` or
`(namespace, symbol)` — PK is `(namespace, bar_date, strategy, symbol)`
(`schema.sql:20`), second index `(namespace, bar_date, qualified, symbol)`
(`schema.sql:24`). Synthetic `EXPLAIN QUERY PLAN`:
`SEARCH q USING INDEX … (namespace=?)` + `CORRELATED SCALAR SUBQUERY` /
`SEARCH m USING COVERING INDEX … (namespace=?)`. So the outer query scans
**every qualifier row in the namespace** (est. 50–100k) and runs the
subquery for every row whose symbol is held: held symbols (~12 on the
journal page, `src/Beginner.jsx:259` limit=12; up to 25 via the ops probe)
× 7 strategies × D scan-days retained. Each subquery again searches only on
`namespace=?` and filters strategy/symbol while computing `MAX(bar_date)`.

Synthetic measurement (local SQLite, 15 scan-days × 5,257 = 78,855 qualifier
rows, 12 held symbols, progress-handler VM steps): **~19.2M VM steps,
0.52 s**, returning 84 rows. VM steps are not Turso rows_read, but rows
visited are the same order: outer ~79k + 1,260 subqueries (12×7×15) each
visiting an estimated 3k–15k index rows ⇒ **est. 4–19M rows scanned per
call**. Cost grows with the **square** of retained scan-days (matching rows
∝ D, subquery scan ∝ table ∝ D), so it gets worse every day.

Callers / calls per day (estimates):

- Journal tab positions fetch on mount and every 5-min auto-refresh while
  visible in market hours (`src/Beginner.jsx:259`, `src/App.jsx:35`,
  `src/refreshPolicy.js:6,15-17`): up to 75/day if left open all session —
  that alone would exceed the observed 19–22M total many times over, so
  either the tab is not left open, qualifier retention is far smaller than
  assumed, or Turso's rows_read counts this differently than rows visited.
  **This contradiction is the single most important thing to test** (see
  Friday screenshot / A-B test below).
- Portal summary tabs call `useAllPages({view:'positions'})` on every
  refresh key (`src/portal/LedgerBrowser.jsx:381,489`,
  `src/portal/StrategyComparison.jsx:42`, `src/portal/StockDetail.jsx:81`).
- Support ops pass probes `view=positions` every 15 min in market hours
  **if** `DASHBOARD_URL` is set (`support_agent.py:2143,2171,2548-2556`;
  never `refresh=1`, but positions is a live view: 20 s in-memory / 60 s CDN
  TTL, `api/dashboard.js:15-16,35`, so a 15-min probe is always a cold DB
  read). 25 probes/day × H1 cost would dwarf everything else; if the
  observed total is really ~20M, the probe is most likely off or H1's
  per-call cost is at the very low end.

Same function, smaller: `server/exit-plan.mjs:137` watermarks
`WHERE namespace=? AND symbol IN (…)` — PK `(namespace,strategy,symbol)`
(`schema.sql:4`) can only seek namespace ⇒ scans all ~9.7k watermarks per
positions call. `server/exit-plan.mjs:146` bars query is fine **if**
`daily_ohlcv_symbol_trade_date_idx` exists (seek per symbol, ~110 trading
days × held symbols ≈ 1.3–2.8k rows, `LIMIT 40000`); if that index is
missing it is a 427k-row scan per call. `entryCosts`/`entrySignals`
(`server/exit-plan.mjs:201,210`) scan the namespace partition of
fill_costs/fills — small today.

**Fix (rank 1):** seek instead of scan. Either (a) new index
`paper_qualifier_states(namespace,strategy,symbol,bar_date)` and rewrite as
one `ORDER BY bar_date DESC LIMIT 1` seek per held (strategy,symbol) pair
(≤175 seeks, ~175 rows), plus per-pair PK seeks for watermarks
(`namespace,strategy,symbol` is already the PK); or (b) no-index variant
seeking the latest `bar_date` first — synthetic equivalent ran in ~47k VM
steps vs 19.2M — but only if "latest bar overall" semantics match
"latest bar per pair" for held symbols (needs Grok's check). Index build
reads the qualifier table once (est. ~79k rows read + ~79k written).
**Est. saving: ~4–19M rows per positions call avoided; up to ~10M/day at
observed totals, conditional on call count. This is the only fix that can
explain the unexplained remainder.**

### H2 — Adaptive protected counts: count the whole DB, twice per EOD (est. ~4.0M/day)

`live/adaptive_runner.py:57-65`: for **every** table in `sqlite_master`
(~81 tables) it issues `SELECT COUNT(*) FROM "<table>"`, and for every
table whose DDL mentions `namespace`, three more counts
(`WHERE namespace=?` for paper_v1/paper_v2/paper_demo_v1,
`live/adaptive_live_config.json` protected_namespaces). Called before and
after the daily step (`live/adaptive_runner.py:241,262`), once per
`adaptive_eod` run that gets past `wait_for_eod` (17:45 schedule; catch-up
runs multiply it per missed day, `live/adaptive_runner.py:297`).

Math (estimate): whole-table counts scan the whole DB ~1.3M rows;
namespace counts partition-scan the namespace tables ~0.7M rows (index seek
per namespace, but the three partitions sum to most of those tables).
Per call ≈ 2.0M rows scanned to return ~200 numbers; ×2 calls ≈ **4.0M/day**
(range 3.4–5M on size assumptions). The whole-table `*` counts are pure
waste for the stated purpose (detecting protected-namespace changes,
`live/adaptive_runner.py:264-267` already separates `|*` changes as
informational).

**Fix (rank 2):** drop the whole-table counts (saves est. ~2.6M/day), or
count only namespace tables with one `GROUP BY namespace` scan each, or
count only tables the adaptive step could conceivably write. Even keeping
before/after namespace counts: ~1.4M/day. **Est. saving ~2.6M/day,
zero trading risk.**

### H3 — db_sync: full-table scans per table, re-read once per target (est. ~1.8M/day)

`automation/paper-trading/daily_db_sync.py:513-566` builds, for almost every
table, `SELECT rowid AS _sync_rowid, * FROM <table> WHERE <window_col> >= ?
[AND rowid > ?] ORDER BY rowid LIMIT 2000`, paged by rowid cursor
(`:677-681`). The window predicate has **no namespace** and, for the big
tables, no usable index: `paper_quote_audit.observed_at` (indexes lead with
namespace, `schema.sql:96-98`), `paper_events.session_day` (indexes lead
with namespace), `paper_qualifier_states.bar_date` /
`paper_prefilter_states.bar_date` / `paper_watermarks.bar_date` (PKs lead
with namespace), `bhavcopy_series_archive.recorded_at` (no index;
`schema.sql:77-78`), `paper_decisions.recorded_at` (index leads with
namespace). Synthetic plan for each: `SCAN <table>` on the first page;
later pages seek `rowid > ?` and keep filtering, so across pages the run
visits essentially **the whole table once per target** to return only the
3-day window. Only `daily_ohlcv` and `paper_price_bands` page by the window
column and seek (`:543-552,231-278`).

Math (estimate, per target): quote_audit ~300k + events ~250k + qualifier
~79k + bhavcopy ~173k + prefilter ~11k + watermarks ~10k + decisions ~35k
+ small tables ~20k ≈ **0.88M rows scanned**, returning the measured
3-day window (~185k rows on 9–11 Dec incl. backfill burst, `:75-77`;
steady-state less). `run_sync` then calls `sync_target` **once per
configured target** (`:839-840`), re-reading the identical window from DB2
for DB1 and again for DB3 ⇒ **est. ~1.8M/day** with both targets
(~0.9M with one). Dry-run reads exactly the same (`:38-40,668-669`), so
this cost is paid even while `DAILY_DB_SYNC_LIVE` is not `1`.

**Fix (rank 3):** (a) read the window once, write it to both targets
(saves est. ~0.9M/day, no schema change); (b) page big tables by
`(window_col, rowid)` with an index on the window column
(`observed_at`, `session_day`, `bar_date`×3, `recorded_at`×2) so the
window seeks (saves most of the remaining ~0.8M/day; one-time index builds
read+write est. ~0.9M rows total). Combined sync read falls to roughly the
window size, ~0.1–0.2M/day. **Est. saving ~1.6M/day.**

### H4 — sync_history: two full daily_ohlcv GROUP BY scans + repair window (est. ~1.2M/day)

17:30 job (`render_schedule.json:1`, sync_history). `engine.py:804`
`SELECT symbol, MAX(trade_date) FROM daily_ohlcv GROUP BY symbol` scans the
covering symbol index end to end: ~427k rows to return ~905 maxima.
`history_repair.py:14` repeats the same shape with `MIN(trade_date)`:
another ~427k. Repair then reads presence for 692 symbols × last 253
benchmark dates (`history_repair.py:15-17`, est. ~175k rows returned) and
scans the same 253-day window for invalid bars (`:18`, PK range, est.
~175k scanned). Total **est. ~1.2M rows/day**, before any Fyers work.
A morning scan fallback with `do_sync` repeats sync+repair
(`engine.py:1047-1050`).

**Fix (rank 4):** skip-scan per symbol (one `MAX(trade_date) … WHERE
symbol=?` seek per universe symbol via `daily_ohlcv_symbol_trade_date_idx`,
the pattern already used for run kinds in `server/ledger-read.mjs:486`), or
maintain a coverage row updated by the sync itself; merge presence+invalid
into one pass. **Est. saving ~0.85M/day.**

### H5 — Market snapshot: warm ~10k, cold ~440k per adaptive EOD

`live/market_snapshot.py:24-39`, called from `live/adaptive_runner.py:239`.
Warm (local `state/market.sqlite` present): start = local max − 7 overlap
days (`adaptive_live_config.json` snapshot_overlap_calendar_days=7);
`daily_ohlcv` PK range est. ~5k rows, `paper_price_bands` trade_date seek
est. ~3.7k, `index_ohlcv`/`paper_corporate_actions` `SELECT * WHERE col>=?`
small (corporate_actions PK `(symbol,ex_date)` cannot seek ex_date, but the
table is small). **Est. ~10k/run.**
Cold (local state absent — Render free disk is ephemeral, so every
restart/redeploy): start = today − 700 days, copies essentially all of
`daily_ohlcv` in 31-day slices (`:29-36`) plus all price_bands/corporate
actions since then: **est. ~440k rows in that evening's adaptive run.**
Frequency = restart frequency, unknown from code. Also note
`wait_for_eod` polls `paper_eod` every 120 s (`live/adaptive_runner.py:143-154`)
and the fills read uses `substr(filled_at,1,10)=?` (`:229-231`, namespace
scan of small fills) — both negligible.

**Fix:** persist the snapshot watermark / seed from a bounded window
(adaptive needs the archive, so a shorter cold window changes semantics —
Grok decision), or accept and count restarts. **Est. saving ~0.43M per
cold evening avoided.**

### H6 — Dashboard views that scan a whole namespace partition per call

All live views: 20 s in-memory TTL, 60 s CDN (`api/dashboard.js:15-16,35`);
client auto-refresh 5 min while visible in market hours
(`src/refreshPolicy.js:6,15-17`, `src/App.jsx:35`, `src/portal/Portal.jsx:32`),
so a tab left open on one of these views re-reads from DB roughly every
5 min (≤75/day), and `refresh=1` manual clicks bypass in-memory cache
entirely (`api/dashboard.js:29,34`; rate limit 90 req/min/IP, `:22`).

- **Events/alerts** `server/ledger-read.mjs:176-178`: count + page both
  `WHERE namespace=? AND (event_type IN (…) OR … OR severity IN (…))`.
  Plan: `SEARCH … USING INDEX paper_events_type_idx (namespace=?)` — scans
  the whole namespace partition of `paper_events` (est. ~250k) **twice**
  (count, then rows; `ORDER BY source_at` needs a sort, LIMIT applies
  after). **Est. ~500k rows/call**; scope=today adds a `date()` clause
  (`server/ledger-read.mjs` todayClause via `:125`) that still cannot seek
  session_day. Tab: `src/portal/LedgerBrowser.jsx:663`.
- **Runs** `server/data.mjs:243,253` + `server/ledger-read.mjs:484-495`
  `runHealth`: capped count 5,000 (`server/data.mjs:121-124,243`) + per-kind
  capped counts (≤5,000 × ~7 kinds = 35k) + quote summary subquery
  `… accepted=1 AND observed_at>=? … LIMIT 50000` (`:495`) scanning up to
  50k accepted quotes (est. ~14–28k for two days at 14k quotes/day).
  **Est. ~25–90k rows/call.** Tab: `src/portal/LedgerBrowser.jsx:669`.
- **Data audit** `server/ledger-read.mjs:171`: uncapped `COUNT(*)` +
  page over `paper_data_audit` namespace partition; size unknown (excluded
  bars accumulate; coverage count in overview suggests five figures).
  **Est. 2× table size per call.** Tab: `src/portal/LedgerBrowser.jsx:672`.
- **Costs** `server/ledger-read.mjs:151-156`: count and page both evaluate
  the window-function inner query over **all** `paper_fill_costs` in the
  namespace (running sum `ROWS BETWEEN UNBOUNDED PRECEDING`). Small today
  (fills-scale), grows with every fill, paid twice per page.
- **Trades** `server/ledger-read.mjs:133-134,88`: uncapped count of SELL
  fills (small) + `stopHits` scanning the `risk_hit` partition of
  `paper_events` filtered by symbol, `LIMIT 2000` after sort — est. up to
  all risk_hit events per trades page.
- **History / history-batch** `server/data.mjs:173,182`: inner
  `LIMIT 2000` newest accepted quotes **per symbol** to return 60 points.
  Code comment puts one refresh at ~24,000 rows (`src/Beginner.jsx:25-28`);
  client caches 30 min (`src/Beginner.jsx:35-42`), API/CDN 5 min
  (`api/dashboard.js:15`). Visible journal tab all session: ~13 client-cache
  expiries × 24k ≈ **est. 0.31M/day**; every manual Refresh bypasses both
  caches (`src/Beginner.jsx:261` manual flag) at ~24k a click. This is the
  post-PR-#52 shape; the pre-fix ~2.7M/day journal tab is consistent with
  per-card cache-bypassing calls every 5 min.
- **Overview** `server/data.mjs:292-314`: ~12 statements, mostly LIMITed
  seeks; uncapped aggregates over fills (small), `date(filled_at,…)` /
  `date(created_at,…)` clauses (`:293,304`) scan the fills/signals namespace
  partitions (small), closed-stats correlated subqueries per SELL (`:305`,
  small), capped ledger GROUP BYs (`server/capped-ledger.mjs:20,24,27`,
  small). Coverage counts `COUNT(*)` over watermarks+data_audit
  (`server/data.mjs:141`) are cached 30 min **per Vercel instance**
  (`:134-147`) — every cold instance recounts est. ~10k+ rows. Warm
  overview est. ~1–3k rows/call; ≤75 polls/day visible tab ≈ 0.08–0.23M/day
  plus cold-instance recounts.
- **Positions/signals/fills pages** `server/data.mjs:228-245`: uncapped
  `COUNT(*)` per page for fills/positions/signals (small tables), rows
  LIMITed; signals page adds per-symbol last-quote seeks (`:264`, good) and,
  with pending SELLs, the H1 exit-plan path (`:268`). Scope=today uses
  `date(col,…)=?` plus a string range (`:234`) — range seeks, date() filters.
- **Top-picks filtered book** (`book=top_picks`): clauses in
  `server/ledger-read.mjs:36-50` embed `IN (SELECT signal_id FROM
  paper_top_picks …)` and correlated latest-BUY subqueries into overview /
  fills / positions / signals queries (`server/data.mjs:235-237,286-305`).
  Tables are small; the signals clause is the most complex but bounded by
  signals size. `results-2week` filtered reads up to 5,000 top-pick ids
  (`server/ledger-read.mjs:402`).

**Fix (rank 5):** cap events/dataaudit counts like runs/quotes
(`ROW_COUNT_CAP` pattern, `server/data.mjs:121-124`), add
`paper_events(namespace,severity,source_at)` / session_day seek for the
alerts view, shrink runHealth quote summary (distinct-symbol skip-scan or
1-day window), history inner LIMIT 2000 → ~300 with SQL-side dedupe.
**Est. saving conditional on tab use: ~0.2M/day baseline, up to several
M/day if alerts/runs tabs sit open.**

## Per-file notes

### server/data.mjs
Covered above: coverage counts `:141` (30-min per-instance cache `:134-147`),
history `:173`, insights `:199` (index seek on
`support_findings(namespace,recorded_at)`, LIMIT ≤200 — fine), generic
pages `:239-245` (counts capped only for runs/quotes `:243`), overview
`:293-306`. No `LIKE`, no `json_extract` in WHERE in this file.

### api/dashboard.js
Cache policy is the main read saver: scan/analytics/qualifiers/prefilter/
toppicks-performance/results-2week/eod-breakdown 10 min, toppicks/history
5 min, live views 20 s in-memory + 60 s CDN (`:15-16,35`). Weaknesses:
in-memory cache is per Vercel instance (cold instances and parallel
instances each re-read; cache key includes page/limit/strategy/q, so
paging/searching multiplies cold reads); `refresh=1` bypasses in-memory
cache for every view except insights (`:29,34`) and the client sends it on
every manual Refresh click for **every** mounted view, not just the visible
one (refreshKey propagates through `src/App.jsx:31`, `src/portal/Portal.jsx:45`,
`useDashboard`/`useAllPages` in `src/portal/data.js:43-108`); errors are
`no-store` and uncached (`:33-35`), so a failing view re-reads on every poll.

### server/ledger-read.mjs
Covered in H6. Bounded and fine: toppicks `:191-203` (≤116 rows by design),
toppicks-performance `:265-288` (≤7,780 worst case, est. 1–3k typical,
10-min cache, fetched once per panel mount `src/Beginner.jsx:172-179`,
ops-probed ≤2×/day `support_agent.py:2166-2176`), results-2week
`:404-430` (≤1,501 rows, 10-min cache). `MAX(trade_date)` on daily_ohlcv
`:404` is a PK seek, 1 row.

### server/automation-read.mjs
- Scan view `:92-96`: counts + overlap each scan the day's qualifier
  partition (PK seek namespace+bar_date, 5,257 rows) with a correlated
  `EXISTS` prefilter seek and `json_extract(checklist_json,
  '$.input_policy.version')` per row; prefilter summary `:96` scans 751
  rows with `json_extract(metrics_json,…)` aggregate. **Est. ~11k
  rows/call**, 10-min cache (`api/dashboard.js:15`). Fine unless
  cache-bypassed repeatedly.
- Qualifiers `:99-102`: count + page, `EXISTS` + `json_extract` in WHERE,
  optional `symbol LIKE '%q%'` (`:100`, leading wildcard — but bounded to
  one strategy-day partition, ≤751–5,257 rows). Each (strategy,page,q)
  is a separate cache key.
- Prefilter `:87-88`: count + page over 751 rows, `instr(symbol,?)` search
  and `ORDER BY … json_extract(metrics_json,'$.relative63') DESC` sort of
  the day partition. Small.
- Analytics `:105-125`: grouped finance UNION over all fills+positions
  with cohort/cost joins (small), costs aggregate with 10×
  `json_extract(components_json,…)` over all fill_costs (`:111`, small),
  positions LIMIT 5000 (`:112`), capped ledger (`:113`), EOD LIMIT 366
  (`:120`), outages LIMIT 366 (`:121`), adaptive summary (`:125`).
  Adaptive summary `:58-69`: mostly LIMITed, but CI check `:62`
  `conditions_json LIKE '%ci_lookahead_passed%'` with `category='PROMOTION'`
  — no index can seek category (5th column of
  `adaptive_logs_query_idx`) or the LIKE, so it scans the namespace
  partition of `adaptive_decision_logs`; tracks/spawns/gates/calibration
  order by timestamp with namespace-only seeks (`:64-67`). All adaptive
  tables are near-empty today; this becomes a scan-per-analytics-call as
  shadow logging grows. Analytics total est. ~2–5k rows/call today,
  10-min cache.

### live/adaptive_runner.py
H2 + H5. Preflight `:137` two MAX seeks, fine. `status()` `:420-431`
reads local adaptive DB, not Turso.

### live/market_snapshot.py
H5. Note `SELECT *` for the three side tables (`:39`) — rows, not columns,
are billed, so this is a bandwidth issue only.

### automation/paper-trading/daily_db_sync.py
H3. Also: source-table discovery `sqlite_master … NOT LIKE 'sqlite_%'`
(`:611-613`) is trivial. Caps (`:147-348`) bound rows **returned**, not
rows scanned — a cap hit stops the scan early, but normal windows are
below caps, so scans run to table end.

### src/ polling & caching callers
- Auto-refresh: 5 min, visible + market hours only
  (`src/refreshPolicy.js:6,15-17`); App and Portal each run their own timer
  (`src/App.jsx:35`, `src/portal/Portal.jsx:32`) — two open tabs (classic +
  portal) double the live-view polls, partly absorbed by the 60 s CDN.
- `useDashboard` (`src/portal/data.js:43-67`): one fetch per mount/refresh
  key/query change; manual token adds `refresh=1` once per click
  (`src/refreshToken.js:22-33`).
- `useAllPages` (`src/portal/data.js:72-108`): pages at limit=100 up to
  `MAX_PAGES=50` (`:71,78`) — i.e. up to 50 API calls per view per refresh,
  each paying that view's server-side count+enrichment cost again. Today
  trades/fills/positions totals are <100, so 1 page each; this becomes a
  multiplier as fills grow. Manual refresh puts `refresh=1` on **every**
  page (`:73,79`).
- Summary components mount trades+fills+positions `useAllPages` plus three
  signals counts simultaneously (`src/portal/LedgerBrowser.jsx:379-384`),
  and a second component repeats trades/fills/positions (`:487-489`) —
  positions (H1) can therefore be read 2–3× per refresh key on one screen,
  subject to the 20 s/60 s caches.
- History-batch client cache 30 min (`src/Beginner.jsx:35-48`) and
  toppicks-performance once-per-mount (`src/Beginner.jsx:172-179`) are the
  model the other views don't follow.

### Render schedule jobs (render_schedule.json:1, brief)
Times IST, trading days. Estimates per run:

| Job | Time | Est. DB2 rows read | Note |
|---|---|---|---|
| preflight | 08:15 | ~0 | MAX seeks |
| scan | 08:45 | ~0.65M | `read_history` 2 passes × 692 syms × ~465 bars (`engine.py:894-906,1077,1153`), no lower date bound; watermarks read twice (`engine.py:1044,1115`, ~10k each); corporate actions `ex_date<=target` all rows (`engine.py:1148`); retries/catch-up repeat the whole read |
| monitor (worker, poll 30 s) | 09:15–15:30 | ~0.08–0.23M | ~750 polls × positions/pending seeks (`engine.py:1419,1449,1504`) + per-position circuit-lock COUNT (`engine.py:1510`); writes quote_audit/events ~14k/day each |
| record_outages | ×23 | ~0.01M | index ranges, past sessions checked once (`docs/turso-read-budget.md:17,136`) |
| eod | 16:10 | ~0.05M | fills/costs/cohorts full-namespace reads (small), funnel turnover history for qualified symbols no lower bound (`automation.py:188`, est. 23–46k), decisions GROUP BY cause (`automation.py:236`) |
| support (job) | 16:45 | small | plus agent thread below |
| sync_history | 17:30 | ~1.2M | H4 |
| adaptive_eod | 17:45 | ~4.0M + snapshot | H2 + H5 |
| revalue | 18:00 | small | official-close path, fills-scale |
| audit_export | 18:20 | ~14k | day's events via `paper_events_session` index, paged 250 (`audit.py:8,183`) |
| retention | 18:40 | ~0 now | weekly, nothing >60 days old yet (`retention.py:39,74-84`; `docs/turso-read-budget.md:120-123`) |
| db_sync | 19:00 | ~1.8M | H3 (dry-run same) |
| support agent thread | every 1800 s | ~0.07–0.10M/day | `support_agent_render.py:65`; DetectorReadCache incremental (`support_agent.py:925-1016`): first cycle of day / after restart reads day's events (~14k, session index seek `:967`), full decision chain (`:987`), day decisions `recorded_at>=yesterday` no upper bound (`:1001`), bands 751 (`:1379`); ops pass every 900 s 07:45–18:00 (`support_agent.py:2143-2145`) incl. dashboard probe (H1) |
| support monitor thread | every 300 s | ~0.03M/day | `support_monitor.py:36`; `docs/turso-read-budget.md:139` |
| health refresh | 300 s market / 1800 s off | ~0.045M/day | `render_health.py:130-140,162-168`; `/health` itself reads no DB |
| scheduler tick | 60 s, job state cached 600 s | ~0.008M/day | `render_app.py:803-822` |

## Unknowns (not in the audited code)

- **Old Render service `-Trading-dashboard`**: if it runs this code against
  DB2, the runner lease (`render_lease.py:3-5`, gated in
  `render_app.py:894,1091-1098`) should stop duplicate scheduled jobs, but
  the support monitor/agent threads start unconditionally
  (`render_app.py:1688-1710`) and would duplicate ~0.1–0.2M/day plus a
  second ops-pass dashboard probe (H1 exposure). If it points at DB1, it
  burns DB1 instead — Friday's screenshot must show both.
- **External readers**: Senior/Junior/Grok daily checks, recommendation
  data collection, pingers, manual dashboard use by VVS (manual Refresh =
  cache bypass on every mounted view). None are measurable from this repo.
- **Vercel instance count / cold starts**: multiplies every per-instance
  cache (api/dashboard.js cache, coverage counts).
- Whether `daily_ohlcv_symbol_trade_date_idx` actually exists on DB2
  (created only via `read_budget_indexes.ensure_read_indexes()` at
  supervisor boot, `read_budget_indexes.py:69-76`); if missing, scan
  history and exit-plan bars revert to full-table scans per batch/call
  (~59M/scan shape, `docs/turso-read-budget.md:58-60`) — the observed
  ~20M/day says it almost certainly exists.

## Ranked fixes for next week (estimates)

1. **Exit-plan qualifier/watermarks seeks** (H1). Saving est. 4–19M rows
   per positions call; plausibly ~10M/day at observed totals. Needs a
   semantics check (latest per pair vs latest overall) + one index build
   (~79k read + ~79k written, estimate).
2. **Drop whole-table protected counts** (H2). Saving est. ~2.6M/day.
   No trading risk; keep namespace counts if the guard is wanted.
3. **db_sync read-once + window-column indexes** (H3). Saving est.
   ~1.6M/day; one-time index builds est. ~0.9M read+write.
4. **sync_history coverage skip-scans** (H4). Saving est. ~0.85M/day.
5. **Dashboard caps** (H6): capped events/dataaudit counts, alerts index,
   runHealth quote window, history LIMIT. Saving est. ~0.2M/day baseline,
   more if tabs sit open.
6. (Trading-risk, Grok review) `read_history` lower date bound
   (`engine.py:906`): cap at the maximum indicator lookback (~300 sessions
   ⇒ est. ~0.42M/scan vs ~0.65M, saving ~0.23M/scan). Do not ship without
   proving every indicator's warmup fits.

Fixes 2–4 alone remove an estimated ~5M/day of certain waste; fix 1 is the
only one that can close the unexplained remainder.

## What Friday's Turso screenshot must show

A Turso usage screenshot shows totals, not per-query attribution, so it can
confirm/refute only in combination with the notes below. It must show, for
**each** of DB2 (live copy), DB1 (old), DB3 (copy2) — and the archive DB if
listed — with the period/reset date visible:

1. **Rows read: absolute number and % of quota**, plus rows written and
   storage. Absolute numbers, not only % (1% = 5M rows on the 500M free
   quota, `docs/turso-read-budget.md:3-4`).
2. **Daily breakdown chart** for the last 7–14 days if the dashboard offers
   it, with dates readable. Trading-day vs weekend shape separates
   schedule/dashboard burn (weekday-only) from always-on readers.
3. Same three numbers for DB1/DB3: sync targets should show **writes**
   (window rows/day, est. 60–185k/day) and **near-zero reads**. DB1 reads
   materially above zero ⇒ something (old Render service? dashboard env?)
   is reading DB1. DB3 reads above zero ⇒ same question for DB3.
4. Storage per DB: sanity-checks the assumed ~1.1–1.6M total rows; if
   storage implies a far larger DB, every full-scan estimate here scales up.

Hypothesis signatures:

| Hypothesis | Screenshot / accompanying note that confirms | Refutes |
|---|---|---|
| H1 positions exit-plan dominates | Daily reads drop by millions on a trading day the journal/portal positions views are never opened and ops probe is off (A/B day), vs a normal day; or a step-drop the day fix 1 deploys | A/B day with no dashboard use still reads ~19–22M |
| H2 protected counts ~4M/day | Weekday reads include a ~4M evening block: compare a day adaptive_eod is skipped (EOD not reconciled / holiday) vs a normal day; step-drop when fix 2 deploys | No difference on adaptive-skipped days |
| H3 db_sync ~1.8M/day | DB1+DB3 writes ≈ 2× window rows while DB2 reads stay high even on dry-run days (writes to targets ~0 but DB2 reads unchanged) | DB2 reads fall on dry-run days (would mean sync wasn't reading) |
| H4 sync_history ~1.2M/day | Step-drop when fix 4 deploys; no direct screenshot signature | — |
| H5 cold snapshot ~0.44M | Read spikes on Render restart/redeploy days (note restart times beside the daily chart) | Spikes uncorrelated with restarts |
| Old service double-read | DB1 (or DB2) reads continue on weekends/holidays at supervisor-thread scale; Render screenshot showing `-Trading-dashboard` running + its DB env var **name/target only** (never the token) | Old service stopped, or pointing at a DB whose reads are ~0 |
| External/manual readers | Weekend reads well above ~0.1–0.2M/day (`docs/turso-read-budget.md:144`) with no jobs running | Weekends near zero |

Also capture, same day: `/health.store_rows_read` (today's total +
`rows_read_source`) — it counts only the supervisor process
(health/scheduler/monitor/agent; engine children, dashboard, adaptive and
db_sync are **not** counted, `docs/turso-read-budget.md:21`). If health
says ~0.2M while Turso says ~20M, the burn is confirmed to be in
children/dashboard/external readers, which is where H1–H4 all live.
And note for the screenshot day: dashboard open times, manual Refresh
clicks, whether `DASHBOARD_URL` is set on Render (name only), adaptive_eod
ran or skipped, db_sync targets configured (1 or 2) and live/dry-run,
scan retries, Render restarts. Without those notes the screenshot cannot
separate H1 from H2/H3.
