# Sprint W52 baseline (WP-52.0) — "before" numbers

Recorded by Senior Muse on 2026-12-17 (IST), branch `docs/w52-baseline`,
base `origin/main` = `5967c75616d6d9966ce463b5b63f8471c6c93f14`
(verified with `git fetch origin && git rev-parse origin/main` on
2026-12-17). Doc only; no code, schedule, frozen-file or database change.

Every number below carries its source. Where a number is not reported by
an allowed source it is marked **not reported / pending**, never estimated
as if measured.

## Sources and read budget used

All live reads were read-only `SELECT`s through the copy-DB (DB2,
`trading-paper-v2-copy`) read helper, run 2026-12-17 ~14:44 IST. No other
database reads; no Turso writes of any kind.

| # | Query (verbatim) | Rows returned |
|---|---|---:|
| Q1 | `SELECT job, trade_date, status, started_at, finished_at, error_code FROM render_job_runs WHERE namespace='paper_v2' AND trade_date IN ('2026-12-15','2026-12-16','2026-12-17') ORDER BY trade_date, started_at LIMIT 2000` | 25 |
| Q2 | `SELECT job, trade_date, status, started_at, finished_at, error_code FROM render_job_runs WHERE namespace='paper_v2' AND trade_date='2026-12-14' ORDER BY started_at LIMIT 2000` | 11 |
| Q3 | `SELECT trade_date, strategy, mode, simulated FROM adaptive_candidate_daily WHERE namespace='adaptive_v1' AND trade_date IN ('2026-12-14','2026-12-15','2026-12-16','2026-12-17') ORDER BY trade_date, strategy LIMIT 500` | 0 |

Total rows returned: `render_job_runs` 36 of the ≤2,000 budget (index seek
on `(namespace, trade_date)`, index `render_job_runs_day_idx` in
`automation/paper-trading/render_schema.sql:58`);
`adaptive_candidate_daily` 0 of the ≤500 budget. Q2 was added because
2026-12-17 evening jobs had not run yet at query time, so 2026-12-14
(Mon), 2026-12-15 (Tue) and 2026-12-16 (Wed) are the last three complete
trading days; the partial 2026-12-17 (Thu) morning rows are shown too and
labelled partial.

## 1. Render jobs: duration and peak RSS, last 3 complete trading days

Duration is computed locally as `finished_at − started_at` from Q1/Q2
(timestamps stored as naive UTC ISO; source:
`automation/paper-trading/render_full_schedule.py` `_now_iso`).

**`peak_rss_mb` is not reported in `render_job_runs`.** The table has no
such column — its columns are `namespace, job, trade_date, status,
started_at, finished_at, error_code`
(`automation/paper-trading/render_schema.sql:44-53` and
`render_full_schedule.py` `_JOB_RUNS_DDL` on base `5967c75`). Peak RSS is
sampled by the supervisor watcher (`render_app.py`, `peak_rss_mb` in the
job result) but is not persisted in this table, and reading the table
that does carry job results was outside the allowed reads for WP-52.0.
So every `peak_rss_mb` cell below is honestly "not reported", not zero.
The only peak-RSS figures available without a new read are stale fixture
numbers (e.g. `docs/render-memory-baseline.md`, measured 2026-11-20 on a
local fixture, scan tree 1059 MiB) and the brief's statement that
`adaptive_eod` peaks ~401 MB vs a 407 MB cap (queue brief hard rule 14,
2026-12-17, relayed — not re-measured here). Neither is a live per-job
baseline; both are recorded here only so the gap is explicit.

| trade_date | job | status | started (UTC, as stored) | finished (UTC) | duration_s | peak_rss_mb | error_code |
|---|---|---|---|---|---:|---|---|
| 2026-12-14 | record_outages | ok | 2026-12-14T02:30:39 | 2026-12-14T02:30:57 | 18 | not reported in render_job_runs |  |
| 2026-12-14 | preflight | ok | 2026-12-14T02:45:45 | 2026-12-14T02:46:06 | 21 | not reported in render_job_runs |  |
| 2026-12-14 | scan | ok | 2026-12-14T03:15:02 | 2026-12-14T03:26:40 | 698 | not reported in render_job_runs |  |
| 2026-12-14 | eod | ok | 2026-12-14T10:40:18 | 2026-12-14T10:46:49 | 391 | not reported in render_job_runs |  |
| 2026-12-14 | support | ok | 2026-12-14T11:15:53 | 2026-12-14T11:16:56 | 63 | not reported in render_job_runs |  |
| 2026-12-14 | sync_history | ok | 2026-12-14T12:00:39 | 2026-12-14T12:19:53 | 1154 | not reported in render_job_runs |  |
| 2026-12-14 | adaptive_eod | ok | 2026-12-14T12:20:46 | 2026-12-14T12:24:36 | 230 | not reported in render_job_runs |  |
| 2026-12-14 | revalue | ok | 2026-12-14T12:30:54 | 2026-12-14T12:31:08 | 14 | not reported in render_job_runs |  |
| 2026-12-14 | audit_export | ok | 2026-12-14T12:50:14 | 2026-12-14T12:51:39 | 85 | not reported in render_job_runs |  |
| 2026-12-14 | retention | ok | 2026-12-14T13:10:33 | 2026-12-14T13:10:41 | 8 | not reported in render_job_runs |  |
| 2026-12-14 | db_sync | error | 2026-12-14T13:34:56 | 2026-12-14T13:36:08 | 72 | not reported in render_job_runs | child_exit_-9 |
| 2026-12-15 | record_outages | ok | 2026-12-15T02:30:53 | 2026-12-15T02:31:10 | 17 | not reported in render_job_runs |  |
| 2026-12-15 | preflight | ok | 2026-12-15T02:46:00 | 2026-12-15T02:46:21 | 21 | not reported in render_job_runs |  |
| 2026-12-15 | scan | ok | 2026-12-15T03:15:24 | 2026-12-15T03:26:33 | 669 | not reported in render_job_runs |  |
| 2026-12-15 | eod | ok | 2026-12-15T10:40:12 | 2026-12-15T10:46:18 | 366 | not reported in render_job_runs |  |
| 2026-12-15 | support | ok | 2026-12-15T11:15:46 | 2026-12-15T11:17:17 | 91 | not reported in render_job_runs |  |
| 2026-12-15 | sync_history | ok | 2026-12-15T12:00:31 | 2026-12-15T12:19:46 | 1155 | not reported in render_job_runs |  |
| 2026-12-15 | adaptive_eod | ok | 2026-12-15T12:20:38 | 2026-12-15T12:24:44 | 246 | not reported in render_job_runs |  |
| 2026-12-15 | revalue | ok | 2026-12-15T12:30:47 | 2026-12-15T12:30:59 | 12 | not reported in render_job_runs |  |
| 2026-12-15 | audit_export | ok | 2026-12-15T12:50:05 | 2026-12-15T12:51:34 | 89 | not reported in render_job_runs |  |
| 2026-12-15 | retention | ok | 2026-12-15T13:10:26 | 2026-12-15T13:10:37 | 11 | not reported in render_job_runs |  |
| 2026-12-15 | db_sync | ok | 2026-12-15T13:30:47 | 2026-12-15T13:37:02 | 375 | not reported in render_job_runs |  |
| 2026-12-16 | record_outages | ok | 2026-12-16T02:30:22 | 2026-12-16T02:30:39 | 17 | not reported in render_job_runs |  |
| 2026-12-16 | preflight | ok | 2026-12-16T02:45:31 | 2026-12-16T02:45:55 | 24 | not reported in render_job_runs |  |
| 2026-12-16 | scan | ok | 2026-12-16T03:15:53 | 2026-12-16T03:28:05 | 732 | not reported in render_job_runs |  |
| 2026-12-16 | eod | ok | 2026-12-16T10:40:12 | 2026-12-16T10:46:59 | 407 | not reported in render_job_runs |  |
| 2026-12-16 | support | ok | 2026-12-16T11:15:46 | 2026-12-16T11:20:06 | 260 | not reported in render_job_runs |  |
| 2026-12-16 | sync_history | ok | 2026-12-16T12:00:34 | 2026-12-16T12:20:43 | 1209 | not reported in render_job_runs |  |
| 2026-12-16 | adaptive_eod | ok | 2026-12-16T12:21:41 | 2026-12-16T12:26:09 | 268 | not reported in render_job_runs |  |
| 2026-12-16 | revalue | ok | 2026-12-16T12:30:49 | 2026-12-16T12:31:02 | 13 | not reported in render_job_runs |  |
| 2026-12-16 | audit_export | ok | 2026-12-16T12:50:05 | 2026-12-16T12:51:37 | 92 | not reported in render_job_runs |  |
| 2026-12-16 | retention | ok | 2026-12-16T13:10:26 | 2026-12-16T13:10:35 | 9 | not reported in render_job_runs |  |
| 2026-12-16 | db_sync | ok | 2026-12-16T13:30:48 | 2026-12-16T13:39:08 | 500 | not reported in render_job_runs |  |
| 2026-12-17 | record_outages | ok | 2026-12-17T02:30:44 | 2026-12-17T02:31:01 | 17 | not reported in render_job_runs |  |
| 2026-12-17 | preflight | ok | 2026-12-17T02:45:52 | 2026-12-17T02:47:31 | 99 | not reported in render_job_runs |  |
| 2026-12-17 | scan | ok | 2026-12-17T03:15:14 | 2026-12-17T03:27:13 | 719 | not reported in render_job_runs |  |

Longest job each complete day (Q1/Q2 durations above): `sync_history`
1154 s (2026-12-14), 1155 s (2026-12-15), 1209 s (2026-12-16); next
`scan` 698 s / 669 s / 732 s (719 s on partial 2026-12-17). `db_sync`
2026-12-14 ended `error` / `child_exit_-9` after 72 s; 2026-12-15 and
2026-12-16 ended `ok` after 375 s and 500 s (status only — rows written
are not in `render_job_runs`, so "ok" here does not prove rows copied).
All other listed jobs ended `ok` with no `error_code` (Q1/Q2,
2026-12-17). No `adaptive_archive` job row appears on any of these days
(Q1/Q2) — that job is not in the live schedule record for these dates.

## 2. Adaptive candidate daily rows per evening

Q3 (2026-12-17) returned **0 rows** for every evening checked:

| trade_date | `adaptive_candidate_daily` rows (namespace `adaptive_v1`) |
|---|---:|
| 2026-12-14 | 0 |
| 2026-12-15 | 0 |
| 2026-12-16 | 0 |
| 2026-12-17 (evening not yet run at query time) | 0 |

This matches the known blocked state, not a new finding: the
2026-12-16 PM daily check records `adaptive_eod` ok 17:51–17:56 IST with
result `BLOCKED_PIT_SERIES_ARCHIVE_P1` (archive not seeded), and the
2026-12-17 AM daily check records the same known shape for 2026-12-16
(sources: `~/workspace/daily-checks/2026-12-16-pm.md`,
`~/workspace/daily-checks/2026-12-17-am.md`, read 2026-12-17; these are
Senior Muse daily-check records, outside the repo). Note the job row
itself says `ok` (Q1) while the simulation is blocked — job status is
not the outcome.

## 3. Adaptive cold/warm snapshot count

**Not reported.** On base `5967c75`, `live/market_snapshot.py:refresh`
returns a report with `from`, `daily_ohlcv_rows_copied`,
`index_ohlcv_rows_copied`, `paper_price_bands_rows_copied`,
`paper_corporate_actions_rows_copied`, `local_max_trade_date` and
`local_daily_rows` — there is no cold/warm counter in the code, and no
cold/warm count was found in the 2026-12-16 PM / 2026-12-17 AM daily
checks (searched 2026-12-17). Adding that counter is WP-52.4 work
(queue brief S3), so the "before" value is: counter does not exist yet.

## 4. Archive coverage

No recent `adaptive_archive` / `archive-topup` report with a coverage %
exists in the records checked (daily checks 2026-12-16 PM and
2026-12-17 AM, searched 2026-12-17; no `adaptive_archive` job rows in
Q1/Q2). The most recent sourced coverage figures are from the WP-B
archive-fill runbook on this base (`docs/archive-fill-runbook-w51.md`,
budget estimate dated 2026-12-16): range 2024-07-08..2026-12-18 = 638
calendar session-days, **79 already filled (172,986 rows, 2,190
rows/date measured)**, ~35 of the remainder unknown-calendar holidays,
so ~524 real missing sessions. As a plain ratio of those sourced
numbers, 79/638 ≈ 12.4% of calendar session-days filled (79/(638−35) ≈
13.1% of estimated real sessions) — arithmetic on the runbook's
2026-12-16 numbers, not a fresh measurement. The runbook states the
real fill runs only if VVS approves (D7); nothing here authorises it.
The support agent's `archive_coverage` finding was still firing on
2026-12-16 (SEV1, 18:10:51 IST, per the 2026-12-16 PM daily check).

## 5. DB2 rows read / written per day — pending VVS screenshot

**Pending VVS screenshot — never estimated.** Senior Muse cannot read
Turso quota/usage percentages; only the Turso dashboard shows them.

| Date | DB2 rows read | DB2 rows written | Storage | Source |
|---|---|---|---|---|
| 2026-12-14 | pending VVS screenshot | pending VVS screenshot | pending VVS screenshot | — |
| 2026-12-15 | pending VVS screenshot | pending VVS screenshot | pending VVS screenshot | — |
| 2026-12-16 | pending VVS screenshot | pending VVS screenshot | pending VVS screenshot | — |
| 2026-12-17 | pending VVS screenshot | pending VVS screenshot | pending VVS screenshot | — |

Last sourced dashboard figures on record (for scale only, not a
baseline for these days): 2026-12-11 VVS screenshot — reads 12.4%,
writes 36.9%, storage 12.5% (Senior Muse memory record of the
2026-12-11 screenshot). A fresh screenshot was already due 2026-12-18
under the weekly limits audit; the ask is logged in the W52 questions
log.

## 6. Entry-gate checklist (plan §1.3 items 1–5)

`SPRINT-W52-PLAN.md` was **not present** on this machine on 2026-12-17
(checked `~/workspace/user/files/` and the repo root), so the exact
§1.3 wording is unverifiable here. The five items below are inferred
from the queue brief's entry conditions and references (§1.3/§A.6
baseline, hard rules 4/12 quota, Gate G1 DDL, archive-fill D7,
`db_sync` live-copy condition in the WP-B runbook, 2027 calendar
deadline). Each is marked met / not met / unknown on that inferred
basis; Grok/VVS should confirm against the real §1.3 — logged as a
question in the W52 questions log.

| # | Inferred entry condition | Verdict | Evidence (source + date) |
|---|---|---|---|
| 1 | W51 merge base in place: `origin/main` at the agreed SHA, queue can branch from it | **met** | `git fetch origin && git rev-parse origin/main` = `5967c75616d6d9966ce463b5b63f8471c6c93f14` on 2026-12-17, matching the brief's base |
| 2 | DB2 quota headroom known (fresh dashboard screenshot) before read-heavy W52 work | **not met** | No screenshot newer than 2026-12-11 on record (reads 12.4% / writes 36.9% / storage 12.5% then); §5 table pending; brief hard rule 12 notes DB2 hit 92% of monthly read quota on 2026-12-08 |
| 3 | Archive seeded / adaptive simulation unblocked (`adaptive_candidate_daily` filling) | **not met** | Q3 = 0 rows 2026-12-14..17; `BLOCKED_PIT_SERIES_ARCHIVE_P1` on 2026-12-16 (daily checks 2026-12-16 PM / 2026-12-17 AM); 79/638 session-days filled (runbook, 2026-12-16) |
| 4 | Nightly `db_sync` live and copying (rows written > 0, not just status ok), so DB1/DB3 stay equal | **unknown** | Job rows: `error`/`child_exit_-9` 2026-12-14, `ok` 2026-12-15/16 (Q1/Q2) — but rows written are not in `render_job_runs`, and the 2026-12-17 AM daily check records `db_sync` 0 written as a carry-over; effect unverified from allowed sources |
| 5 | Year-end validity in place (2027 calendar + charge policy) so the system does not stop on 2027-01-01 | **unknown** | 2026-12-16 PM daily check: calendar valid through 2026-12-31, renewal hard deadline 2026-12-23 (WP-2); W51 WP-2 (`9e9297e`) was held out of `5967c75` and is tracked separately in `fix/year-end-2027-w52`; whether it closes every copy (incl. capital policy / server calendar follow-ups) was not verified in WP-52.0 and needs Grok/VVS confirmation |

## 7. After (sprint-end comparison)

_Empty — to be filled at sprint end with the same queries (Q1–Q3 shape),
the same tables, and the DB2 dashboard screenshots, so before/after is
like-for-like._

| Metric | Before (this doc) | After |
|---|---|---|
| `sync_history` duration, last 3 complete days | 1154 s / 1155 s / 1209 s (Q1/Q2, 2026-12-17) | |
| `scan` duration, last 3 complete days | 698 s / 669 s / 732 s (Q1/Q2, 2026-12-17) | |
| `adaptive_eod` duration, last 3 complete days | 230 s / 246 s / 268 s (Q1/Q2, 2026-12-17) | |
| Per-job `peak_rss_mb` | not reported in `render_job_runs` | |
| `adaptive_candidate_daily` rows/evening | 0 (Q3, 2026-12-17) | |
| Adaptive cold/warm snapshot count | counter does not exist yet | |
| Archive coverage | 79/638 session-days (runbook, 2026-12-16) | |
| DB2 rows read/written per day | pending VVS screenshot | |
