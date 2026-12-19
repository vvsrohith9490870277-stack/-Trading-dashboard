# WP-C Live Verification Checklist — 3 Consecutive Evenings

Run after market close on each of 3 consecutive trading evenings after the
combined W51+W52 deploy. All five rows must pass on all 3 evenings before
Gate G1 is considered live-proven. Judge every row from the database
job-run record and rows actually written — never from `/health` alone,
and never from a job merely reporting "ok".

| # | Check (each evening) | Pass means | Where to look |
|---|---|---|---|
| 1 | `adaptive_eod` = SIMULATED | The 17:45 IST adaptive job finished in simulated/shadow mode, not blocked and not live. | `render_job_runs` record for `adaptive_eod` + its status field |
| 2 | Shadow = OK | Shadow run completed with no failure status; candidates 101–109 stayed shadow-only and never touched the paper book. | Adaptive shadow status in the job record / Adaptive page (empty = "not available yet" is a fail here) |
| 3 | `adaptive_candidate_daily` +9 rows/session | Exactly 9 new rows for today's session date (one per candidate 101–109); no duplicates, no missing candidate. | Row count for today's `trade_date`/`bar_date` vs yesterday's |
| 4 | `peak_rss_mb` ≤ 300 MB | Peak memory of the adaptive job stayed within the W52 target. If `peak_rss_mb` is not recorded yet, mark FAIL (unmeasured), not pass. | `render_job_runs.peak_rss_mb` for `adaptive_eod` |
| 5 | `db_sync` rows written > 0 | The 19:00 IST sync actually wrote rows to the target copy (a dry-run writes 0 and is a FAIL). | `db_sync` job record rows-written + `scripts/audit_db_sync_parity.py` PASS on local exports |

## Evening log

| Evening (date, IST) | 1 SIMULATED | 2 Shadow OK | 3 +9 rows | 4 RSS ≤300 | 5 Sync >0 | Notes |
|---|---|---|---|---|---|---|
| Evening 1: ____ | ☐ | ☐ | ☐ | ☐ | ☐ | |
| Evening 2: ____ | ☐ | ☐ | ☐ | ☐ | ☐ | |
| Evening 3: ____ | ☐ | ☐ | ☐ | ☐ | ☐ | |

## Rules

- A missed, late, or still-running job is judged from the DB job-run
  record plus in-process state, never `/health`.
- Any FAIL: stop the count, note the exact job/status/row counts, and
  restart the 3-evening count after the fix is deployed (outside market
  hours, VVS's yes). Do not enable `ADAPTIVE_GATE_G1_LIVE` on a partial
  pass.
- Also run `scripts/verify_w52_deploy.py --base-url <url> --check-local`
  each evening; attach its PASS/FAIL table to the evening note.
