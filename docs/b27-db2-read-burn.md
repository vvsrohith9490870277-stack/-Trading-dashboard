# B27 — DB2 read burn fix (2 Jan 2027)

SEV1: DB2 read 25.47M rows in the measured period; December pace was
27–28M rows/day against the 500M/month free quota (Trading Bot EQP
verification on `a055aa7`). Target after this fix: **3.7–4.7M
rows/day**, to be confirmed from the Turso dashboard / supervisor
rows-read meter on the first full trading day after deploy. The
per-cause evidence below is from local SQLite EQP fixtures
(`automation/paper-trading/tests/test_b27_read_burn.py`,
`tests/read-budget.test.js`, `tests/dashboard-read-burn.test.js`);
live DB2 row counts are the brief's, not re-measured here.

## Causes and fixes

| # | Cause (before) | Fix | After (EQP) |
|---|---|---|---|
| 1 | `daily_ohlcv_symbol_trade_date_idx` probably never built: building scans ~430K rows, past the store's 10 s HTTP timeout, failure swallowed silently. Scan bar-snapshot build = 63 chunks × 11 symbols, each chunk scanning the table: ~27.1M rows per build. | DDL with 60 s timeout + one bounded retry (timeout/connection only, never fast SQL) inside a 120 s total ensure budget (`ENSURE_TOTAL_BUDGET_SECONDS`, monotonic; statement timeout clamped to budget remaining, rest skipped `budget_exhausted`) so migrate-before-HTTP cannot stall boot up to 15×2×60=1800 s; skipped index logged by name + error class; `/health` `indexes_ok` / `indexes_skipped` / `indexes_created_or_present`. | `SEARCH daily_ohlcv USING INDEX daily_ohlcv_symbol_trade_date_idx (symbol=? AND trade_date<?)`, no SCAN, no temp B-tree. Rows read = history rows returned (~universe × bars), once per scan build. |
| 2 | Qualifier index in `GATE_G3_DEFERRED_INDEXES`, never created: exit-plan reverse-walked ~150K qualifier rows (`ANY(bar_date)`) per dashboard positions call. | Index moved to `READ_BUDGET_INDEXES` (Gate G3 opened by VVS B27 approval) + `schema.sql`. | `SEARCH m USING COVERING INDEX paper_qualifier_states_ns_strategy_symbol_bar_idx (namespace=? AND strategy=? AND symbol=?)` per held pair. |
| 3 | `untradeable.py` `substr(observed_at,1,10)=?` defeated indexes: monitor-ran + accepted-count + per-symbol scans of `paper_quote_audit`, 1.2–1.5M rows/day. | IST half-open `observed_at` range bounds in stored format (`dayT00:00:00+05:30`); one batch GROUP BY query for the whole evaluation window. | `SEARCH paper_quote_audit USING INDEX paper_quote_audit_ns_observed_idx (namespace=? AND observed_at>? AND observed_at<?)`; scanned rows = that window's quote rows only (one session normally), returned rows ≤ days × symbols × 2. |
| 4 | Ledger events view scanned ~400K `paper_events` twice per call (count + page): default scope unbounded, `scope=today` filtered `date(source_at,…)` (index-defeating). | `session_day` bound: alerts default last 30 calendar days incl. today (`scope=recent`, UI default), `scope=all` unbounded on explicit demand only, `scope=today` = pre-B27 IST `date(source_at)` semantics via `session_day=?` seek + source_at filter (no source_at index); order by `(session_day, recorded_at, event_id) DESC`. Return shape unchanged. | `SEARCH paper_events USING INDEX paper_events_session (namespace=? AND session_day>? AND session_day<?)` (today: `session_day=?`), no SCAN. |
| 5 | `support_agent.consume_checkpoint` walked every event of the namespace (~400K) + sort each cycle; no `(namespace, recorded_at)` index, and the OR-form predicate only seeks `namespace=?`. | New `paper_events_ns_recorded_idx (namespace, recorded_at, event_id)` ensured at boot + `schema.sql`; predicate rewritten as tuple seek `(recorded_at,event_id)>(?,?)` (same semantics). | `SEARCH paper_events USING INDEX paper_events_ns_recorded_idx (namespace=? AND (recorded_at,event_id)>(?,?))`, no SCAN, no sort; rows = new events since checkpoint (≤ batch limit). |
| 6 (optional d) | `adaptive_runner.protected_counts` counted protected rows in every namespace table twice per adaptive EOD: events ~340K + quote audit ~255K + qualifier ~150K + decisions/prefilter/runs… >800K rows/call, >1.6M/day. | Mutable + money-ledger only: append-only audit/history/log tables excluded (`APPEND_ONLY_TABLES`), but `paper_closed_trades`/`paper_fill_costs`/`paper_cash_credits`/`paper_equity_closes`/`paper_dp_debits` restored (rework) — each PK starts with namespace, so the count is a cheap PK-prefix seek over fill-scale rows; unclassified new tables still counted (fail-closed). | Counts scan only small mutable tables (positions/signals/fills/watermarks/meta/top-picks/…). |

## One-time cost and deploy notes

- First boot after deploy builds up to three indexes that may not
  exist on DB2 yet: `daily_ohlcv` (~430K rows), `paper_events`
  recorded (~340K), qualifier states (~150K) — roughly 0.9M rows
  read + similar index writes, once. `CREATE INDEX IF NOT EXISTS`
  after that is a metadata check. Deploy outside market hours;
  verify `/health` shows `indexes_ok: true` and
  `indexes_skipped: {}` — if an index is skipped, the log line
  `read_index_skipped name=… error=…` and `/health.indexes_skipped`
  name it (that visibility is the B27 root-cause fix).
- No frozen files touched; `daily_db_sync.py` untouched; no
  paper_v1/DB1 writes. All DDL is additive `IF NOT EXISTS`.

## Estimate honesty

3.7–4.7M/day is the brief's target, not a number re-derived here:
the December daily total (27–28M) is smaller than cause 1 alone
would be if a full scan build ran every day, so the identified
causes cannot be summed against that total without live per-job
rows-read data. What is proven locally is that each identified
full-table scan is now an index seek bounded by the rows actually
needed. Confirm the daily total from Turso usage after the first
full trading day on the deployed build; if it lands above target,
the next suspects are the remaining unbounded counters, not these
five paths.
