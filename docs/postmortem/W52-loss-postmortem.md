# WP-52.1 Loss post-mortem (4 buckets)

- Source: fixture
- Real report: **pending extract** - running extract_ledger.py against DB2 waits for VVS's yes (options in the questions log); this file is the fixture report only.
- Closed trades classified: 5 (insufficient sample (5 < 30 closed trades))
- Regime bucket: pending WP-52.6a (Junior Muse) - never guessed.

## Buckets (exactly one primary bucket per closed trade)

| Bucket | Trades | Gross | Charges | Net |
|---|---|---|---|---|
| 1. App / execution bug | 1 | Rs-3,000.00 | Rs900.00 | Rs-3,900.00 |
| 2. Charges and slippage drag | 1 | Rs300.00 | Rs450.00 | Rs-150.00 |
| 3. Market-regime mismatch | 0 | Rs0.00 | Rs0.00 | Rs0.00 |
| 4. Strategy edge | 3 | Rs-1,000.00 | Rs2,400.00 | Rs-3,400.00 |

## Capped vs shadow (missing hard stop, Track A 01-06)

- Matched trades: 4; capped net Rs-11,550.00; shadow net Rs-4,250.00; delta (shadow - capped) Rs7,300.00.
- Book 'shadow' records the 2xATR/10% protective stop (Track A 01-06 have no hard stop in book 'capped') since 2026-11-26; only trades with a matched shadow close are compared, unmatched trades are excluded, never assumed.

## Charges / slippage drag and Rs15,000 re-cost

- Gross-win/net-loss trades: 1.
- Rs15k re-cost over 5 fillable trades: net Rs-1,665.55, with 8bps slippage Rs-1,784.28.
- Rs15,000 manual ticket: whole shares, fill_charges_paise() both legs (SELL overnight DP), 8bps slippage per leg shown separately. Flat round trip approx Rs95 charges, approx Rs119 with 8bps slippage.

## Confirmed-bug fix proposals (written only, no silent fixes)

- **fill_vs_bhavcopy_open_beyond_modelled_plus_25bps** (trades: FIX-BUG-1): Fill price is worse than the Bhavcopy open by more than modelled slippage + 25bps. Proposal (tests-first, for Grok/VVS): add a regression test replaying the fill against the official open, find why the modelled slippage bound was exceeded, fix in the fill path only. Status: written proposal only - no fix applied in WP-52.1; needs Grok review + VVS yes.

## Per-trade classification

| Trade | Strategy | Symbol | Bucket | Net | Flags |
|---|---|---|---|---|---|
| FIX-BUG-1 | 1 | FIXBUG | app_execution_bug | Rs-3,900.00 | fill_vs_bhavcopy_open_beyond_modelled_plus_25bps, execution_path_fallback_open, regime_pending_wp_52_6a |
| FIX-CHG-1 | 3 | FIXCHG | charges_slippage_drag | Rs-150.00 | gross_win_net_loss, regime_pending_wp_52_6a |
| FIX-REG-1 | 2 | FIXREG | strategy_edge | Rs-4,800.00 | regime_pending_wp_52_6a |
| FIX-EDGE-1 | 5 | FIXEDGE | strategy_edge | Rs-2,700.00 | regime_pending_wp_52_6a |
| FIX-WIN-1 | 7 | FIXWIN | strategy_edge | Rs4,100.00 | regime_pending_wp_52_6a, profitable |
