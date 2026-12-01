# fix/render-sync-main — merge notes (30 Nov 2026)

Branch: `fix/render-sync-main`, cut from `origin/feat/render-deploy` @ addf4e8,
with `origin/main` @ c1966d9 merged in (normal `--no-ff` merge, no rebase, no force).
Merge base: 33e6b77 (PR #8, 19 Nov). NOT merged into feat/render-deploy. NOT deployed.

## Conflicts (6) and how each was resolved

| File | Kind | Resolution |
|---|---|---|
| `automation/paper-trading/adaptive_candidates.py` | add/add | **Render side kept.** Render's c075754 ported main's file byte-identical (verified: `c075754:file == origin/main:file`), then c5ac9b7 added the 512 MB / 1800 s Render optimisations. Render's version = main + optimisations, so nothing from main is lost (checked: `diff(c075754..HEAD) == diff(main..HEAD)`). C106–C109 are present. |
| `automation/paper-trading/adaptive_engine.py` | content | Same as above: Render = main (B1, B3, C109 hooks) + c5ac9b7 optimisations. Render side kept. |
| `live/candidate_shadow.py` | add/add | Same as above (includes main's C106 sector-map wiring and e48e9a8 Turso mirror). Render side kept. |
| `live/tests/test_candidate_shadow.py` | add/add | Same as above. Render side kept. |
| `automation/paper-trading/audit.py` | content | The allow-list lines `FIELDS` and `REASONS` were each extended on both sides. **Union of both.** Render-only tokens (`error_detail fyers_code http_status ltp_count requests`, `market_data_request_failed token_missing token_unavailable_no_login`) plus main-only tokens (`entry_at held_sessions threshold_sessions`, `stale_held_exit`). `CHECKS` was identical. |
| `automation/paper-trading/engine.py` | content (3 hunks) | (1) Render's chunked-scan helpers (`_chunk_frame`, `_scan_chunk_symbols`, `_flush_stm`, `_stm_append`, `_valid_history_mask`, `_merge_input_audit`, tuple-based `read_history`) kept, **plus** main's `STALE_HELD_SESSIONS=252` constant (F18). (2) `_scan`: Render's two-pass chunked scan (memory < 300 MiB) kept as the skeleton, and main's `_scan` changes re-applied inside pass B, statement by statement, using `_stm_append` so batch bounds still hold: C1 shadow `shadow_pending` + shadow-stop queueing (S1–S6, `paper_shadow_signals` only); F07 `corp_actions_by_symbol` + `ca.back_adjust_frame` used for indicators and the S7 high-water; 70093e7 pending-BUY input-proof refresh + upsert; F18 stale-held exit (252 sessions) + `stale_held_position` event; I19 missed S7 trail touch now queues a SELL; `shadow_signals_queued` in the report. (3) Report/flush tail: Render's `_flush_stm(db, al.statements(...))` and `rm.state_path(...)` CSV path kept, plus main's `shadow_signals_queued` field. |

All other main changes merged automatically. Checked for duplicates: no duplicate `def`s in engine.py, audit.py, automation.py or db.mjs, and no duplicate imports.

## Duplicate logic and I23 check

* I23: main's box fix (574c80d, sessiond retry until EOD) and Render's port (544650b) are the **same patch** (identical stat/diff). The merge leaves `sessiond.py` and `config.json` unchanged versus render-deploy. sessiond is disabled on Render (`PAPER_SESSIOND_DISABLE=1`). The Render scheduler's own I23 work (`fix/render-i23-eod-retry`, owned by Muse) is **not** included here.
* Adaptive shadow step: runs once, inside `live/adaptive_runner.py eod` (Render's 17:45 `adaptive_eod` job). Box `automation.eod` does not run it, so nothing is doubled.
* `fix/render-adaptive-runner-path` (b51dd98, Muse) is **not** included. This branch still has `ROOT.parent/'live'` at `engine.py:1285`, so the adaptive_eod runner-path bug is still present here. Merge b51dd98 too (see below).

## Frozen files

`capital_policy.json`, `charge_policy.json`, `charge_rates.json`, `strategy_rules.json`, `freeze_lock.json`, `session_input_policy.json` and `config.json` (including the calendar lines) are **byte-identical** to both feat/render-deploy and main. `strategy_rules_stops_v1.json` (C1, new versioned file from main) is added.

## Behaviour changes on the live Render runner (if this is deployed)

1. **C1 stays shadow-only.** S1–S6 stop touches write `paper_shadow_signals` and the shadow book (`paper_shadow_positions/_costs`) only. Live `paper_signals`, fills and positions are never touched (`protective_stops.py` refuses to load unless `shadow: true` and S7 is excluded).
2. **I19 (live change):** a missed S7 trail touch now queues a live SELL for the next session (reason `missed_trail_touch`). Before, it only raised an alert.
3. **F18 (live change):** a position held ≥252 completed sessions with no exit signal gets a live SELL (reason `stale_held_exit:`) plus a WARNING event.
4. **F07 (live change):** indicator inputs and the S7 high-water use corporate-action back-adjusted prices. Around a split or bonus, exits and entries can differ from before (no false exits). The prefilter still uses raw prices.
5. **F21:** the prefilter session check uses the policy benchmark symbol, not a hardcoded NIFTY500.
6. 70093e7: a re-scan of the same bar refreshes a still-pending BUY's input proof.
7. C106–C109 adaptive shadow candidates and the Turso shadow mirror (shadow only). F03 funnel reporting (read-only). Support-agent A1–A4 classification changes.

## Deploy prerequisites (not done here, no deploy)

* **Schema:** main adds the table `paper_shadow_signals` (+ index). Render never runs `engine.py init` at boot, and `_scan` now SELECTs from this table, so **the first scan fails if the table is missing in the live DB**. Before the first scan after deploy, create it once (the idempotent `CREATE TABLE IF NOT EXISTS` in `schema.sql`, e.g. via a one-off `engine.py init` outside market hours with the user's OK).
* Merge order: trial merges on top of this branch: `fix/render-adaptive-runner-path` (b51dd98) merges **cleanly**. `fix/render-i23-eod-retry` (3a186f4) conflicts in `audit.py` only (the same allow-list lines; resolve by union). Both are Muse's branches and are untouched here.
* Deploy outside market hours, with the user's OK.

## Test changes made after the merge (commit 7b6e027, tests only)

The first clean suite run had 4 failures, all render tests that pinned pre-merge output:

* `test_render_scan_memory` (golden + partial-batch rerun): the merged scan's output was diffed structurally against `tests/fixtures/render_scan_golden.json`. The **only** difference is main's additive report key `shadow_signals_queued` (0 in the fixture), in the report and in its stored copy in `paper_scan_batches`. Signals, watermarks, positions, audit events (1508 = 1508) are identical, so the chunked scan still matches the render behaviour. The golden was re-recorded (`RENDER_RECORD_GOLDEN=1`).
* `test_render_support_agent` (scan_missed, monitor_staleness): main's A2 severity table (`support_severity.py`, 6beea98) rates both CRITICAL (SEV1); the render tests expected SEV2. Detection is unchanged; the expected severity now follows main's table.

## Tests (clean checkout, `env -i`, no Turso env, TZ=Asia/Kolkata)

* python paper-trading: 1085 tests; the first run failed only the 4 tests above, which pass after 7b6e027 (`test_render_scan_memory` 8 OK, `test_render_support_agent` 25 OK).
* live/tests: 143 OK. vitest: 26 files, 249 passed, 1 skipped.
* test_render_ctl alone: 40 OK.
* Docker build context: simulated with `git archive` (no docker on the box). Every `COPY` source exists, and engine/protective_stops/corporate_actions/candidate_shadow import in the `/app` layout with `universe.csv` resolved.
