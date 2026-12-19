# W52 Gate G1 — Decision Sheet for VVS (1 page, ~2 minutes)

Purpose: one place for VVS to approve, change, or hold every Gate G1 item
before anything live is switched on. Nothing here is enabled by this sheet;
each row needs VVS's own yes (Grok reviews, VVS decides). Fill the last
column per row: **Approve / Change / Hold**.

| # | Decision | What it means in plain words | If held / not approved | VVS |
|---|---|---|---|---|
| 1 | Provisional regime thresholds | The market-regime cut-offs (risk-on / neutral / risk-off) are provisional, not proven. Approving means: use them for shadow labelling only, review after real sessions accumulate. | Regime stays display-only; no candidate gating uses it. | |
| 2 | Fitness matrix | The table scoring each adaptive candidate (101–109) per regime. Approving means the matrix may rank shadow candidates; it does not promote any candidate into the paper book. | Candidates stay unranked in shadow; promotion still needs Grok review + VVS approval after 1 month. | |
| 3 | J3 snapshot reuse rule | Whether a same-day snapshot may be reused instead of recomputed (saves Turso reads; risk: stale inputs if reused across a data change). Approving means reuse only within the stated same-session window. | Every run recomputes; higher read burn, no staleness risk. | |
| 4 | New table `market_regime_daily` | Additive DDL: one row per session with the regime label. Shadow/read-only use; no frozen file changes. | Regime history is recomputed on read (more reads) or unavailable. | |
| 5 | New table `dashboard_daily_summary` | Additive DDL: precomputed daily dashboard summary so page loads stop re-scanning. | Dashboard keeps current read pattern (read-burn risk stays). | |
| 6 | New table `adaptive_top_picks` | Additive DDL: stored adaptive top picks per bar date, read by `view=adaptive-toppicks` with `cash_gate`. | Top-picks view returns `cash_gate: unknown` / unavailable envelope. | |
| 7 | `ADAPTIVE_GATE_G1_LIVE` flag | The single switch that turns Gate G1 behaviour live. Default must stay **off** until rows 1–6 are approved and the WP-C checklist passes 3 evenings. VVS sets it himself in Render; never in chat. | Everything stays shadow/dry-run. This is the safe default. | |
| 8 | Rollback kill-switches | Confirm each switch works before go-live: flag off (row 7), `adaptive_archive` back to `dry_run: true`, adaptive job disabled in schedule, and redeploy of previous main. Any one switch must stop the new behaviour without touching the frozen book. | No go-live until a tested rollback path exists. | |

## Sign-off rules

- Approve row by row; a blanket "yes" does not cover the flag (row 7).
- Rows 4–6 (DDL) run only outside market hours, only after VVS's yes,
  and are additive only — no frozen table or policy file is altered.
- After sign-off, verify with `scripts/verify_w52_deploy.py --base-url
  <url> --check-local` (all PASS) and the WP-C checklist
  (`docs/w52-wpc-live-checklist.md`) for 3 consecutive evenings.
- Frozen paper capital is untouched by every row: ₹35 lakh total,
  ₹5 lakh per strategy, ₹50,000 per trade.
