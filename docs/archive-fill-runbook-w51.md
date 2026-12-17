# Archive fill runbook (WP-B, Sprint W51, SM-9)

Status: tooling only. The real fill runs Sat 19 Dec 2026 18:00 IST
**only if VVS approves D7**. Nothing in this runbook authorises a fill,
a merge, a deploy, or a DB write by itself.

## What exists

- `live/bhavcopy_backfill.py` — historical fill. Exit codes: 0 complete
  (coverage over real sessions, `no_session` holidays excluded, at
  least one date ingested) or nothing requested; 2 incomplete (retry
  soon); 3 aborted on consecutive fetch failures (back off 30–60 min,
  cap attempts per night); 4 stopped by stop file (stop at once).
  A run that ingests 0 dates never exits 0. Turso probe/credential
  failure raises before any write (traceback, exit 1).
- `live/archive_topup.py` — daily top-up (dry-run default, `--live`
  writes, market hours 09:15–15:30 IST refused, ≤5 dates/run default)
  and `--estimate` budget arithmetic. Not scheduled yet: the
  `render_schedule.json` entry needs `render_app.py` dispatch wiring.
- `live/adaptive_daily.covered_archive_dates` — skip-scan covered-set
  for the simulation coverage gate (~1 row read per date, not a
  full-archive DISTINCT scan).

## Before the fill (quota gate)

1. Fresh Turso dashboard screenshot for DB2 (live): rows read, rows
   written, storage %. Do not start if projected fill writes
   (estimate below) would take DB2 writes past ~85% of the monthly
   free quota, or storage past ~85%.
2. Run the estimate and record it:
   `python3 live/archive_topup.py --estimate --from 2024-07-08 --to <last session> --filled-dates <filled> --with-bands`
3. Confirm the 19:00 `db_sync` is live (not dry-run) and copying:
   rows written > 0 in the job record, not just status ok.
4. Decide the tranche shape with Grok/VVS (see "db_sync cap" below)
   before the first write.

## Budget estimate (16 Dec 2026, measured assumptions)

Range 2024-07-08..2026-12-18 = 638 calendar session-days, 79 already
filled (172,986 rows, 2,190 rows/date measured), ~35 of the remainder
are unknown-calendar holidays, so ~524 real missing sessions.

| Item | Low | High |
|---|---|---|
| Archive rows to write (DB2) | ~1.15M | ~1.57M |
| Price-band rows if `--with-bands` path runs | ~1.15M | ~1.57M |
| DB2 writes total | ~2.3M | ~3.1M |
| DB2 writes as % of 10M/month free | ~23% | ~31% |
| db_sync copy writes to DB1 and to DB3 (each) | ~1.15M | ~1.57M |
| Reads (skip-scan + upsert probes, assumed) | ~1.15M | ~1.57M |
| Archive storage added | ~290 MB | ~710 MB |
| NSE requests minimum (UDiFF + sec_list) | ~1,050 | ~1,050 |
| NSE time at 20 req/min cap | ~55 min | ~55 min |

DB2 writes were 36.9% used on 11 Dec; a fill at the high end lands
near ~68% before normal daily writes. Band rows/date is unmeasured —
measure it on the first tranche and re-estimate before continuing.

## db_sync cap (the binding constraint)

`daily_db_sync` copies `bhavcopy_series_archive` by `recorded_at`
window (3 days) with a 160,000-row per-table cap per run. A one-night
fill records ~1.15–1.57M rows at once: at most ~160k/run × the runs
inside the 3-day window reach DB1/DB3, and the rest fall out of the
window and never copy. January's DB switch would then lose most of
the archive. Options for Grok/VVS to decide (D7):

- **Tranche the fill** so recorded rows per day stay under ~150k
  (≈50–65 dates/day): ~8–11 trading days of evening tranches, each
  followed by the 19:00 sync. Slowest, safest, no code change.
- **Raise the archive cap** for the fill window (code change + memory
  proof at volume; the sync already OOM'd once at 378 MB).
- **Fill DB2 only** and accept DB1/DB3 lag, with a separate catch-up
  copy before any January switch (extra tooling, extra writes).

## Fill window and stop conditions

- Window: Sat 19 Dec 18:00 IST to Sun 07:00 IST (policy backfill
  window 18:00–07:00). Never 09:15–15:30 IST.
- Command shape (per tranche):
  `python3 live/bhavcopy_backfill.py --from <tranche start> --to <tranche end> --retry-missing --db turso`
- Stop at once if: exit 3 twice in a row (NSE 403 storm — back off
  30–60 min, max 3 attempts/night); exit 4 (stop file — a human
  stopped it); Turso probe failure; DB2 write quota crosses the
  pre-agreed ceiling; any write lands outside
  `bhavcopy_series_archive` / `nse_price_band_archive`.
- The resume loop is not in this repo: whoever runs the fill logs
  every exit code and caps attempts per night.

## Verification (effect, not status)

After each tranche and at the end, bounded queries only:

- `SELECT COUNT(*), COUNT(DISTINCT trade_date), MAX(trade_date) FROM bhavcopy_series_archive`
  — expect rows/dates rising by the tranche size, max date recent.
  (COUNT DISTINCT is a full scan; run it once per tranche at most,
  or use the skip-scan filled set.)
- Coverage: filled real sessions / expected sessions ≥ 0.99, and the
  session day itself present (the adaptive gate requires it).
- Next adaptive run: `simulation_status` leaves
  `BLOCKED_PIT_SERIES_ARCHIVE_P1`; shadow candidate tables start
  writing. Job-ok alone proves nothing.
- `archive_coverage` support finding resolves and stays resolved.
- db_sync job record: archive rows copied to DB1/DB3 match the
  tranche size (not capped silently).

## Rollback

Archive rows are additive upserts keyed by (trade_date, symbol) with
`source` and `recorded_at` stamps. Rollback = delete rows with
`recorded_at` in the fill window and the fill's source labels, on
DB2 first, then let db_sync propagate is NOT possible (sync copies
inserts/updates, not deletes) — DB1/DB3 would need the same bounded
delete by hand with VVS approval. Prefer tranche verification over
rollback; never delete pre-fill rows (the 79 dates / 172,986 rows
baseline).

## Daily top-up after the fill

Proposed schedule (needs render_app dispatch + Grok/VVS approval):
`archive_topup` at 17:35 IST after `sync_history` (17:30), before
`adaptive_eod` (17:45), dry-run flag off only via env gate, one retry
at 18:05 if exit 2 (Bhavcopy not yet published). Open question:
whether NSE publishes the CM Bhavcopy early enough for a 17:35 fetch
to unblock the same evening's adaptive run, or `adaptive_eod` must
move later (WP-A schedule decision).
