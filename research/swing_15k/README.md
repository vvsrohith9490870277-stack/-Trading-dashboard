# Swing ₹15k shadow sleeve (SM-4, W53) — pre-registration

Isolated shadow/replay package. **Zero impact on frozen Track A**: nothing
here is imported by the live engine, places orders, or writes any database.
Ready to run on the post-1-Jan real-history archive export; until then the
tests are **fixture smoke tests of mechanics, never real-history proof**.

## VVS locked answers (19 Dec 2026)
- Risk ₹200/trade, sleeve drawdown pause ₹1,500, capital ₹15,000,
  ticket ₹3,000–₹5,000 (risk cap wins over the ₹3,000 floor: at a 7% stop
  the ticket is ~₹2,857), max 3 open positions, max total open risk ₹500,
  stop-distance band 3.5–7.0%, `qty = floor(200 / (entry − stop))` capped
  at ₹5,000 ticket, min 2 shares.
- Broker: Groww/Angel or Fyers (Upstox preset only for comparison).
- Universe: Nifty 500 point-in-time, less-risk. **PIT list absent ⇒
  fail-closed skip** (`pit_universe_absent_or_not_constituent`). EQ only;
  ASM/GSM/BE/BZ excluded; ADV ≥ ₹20 Cr; ATR 1–3.5%.
- Avoid earnings: explicit `earnings_week` field; until a results-calendar
  feed is wired it is `"unknown"` and **unknown ⇒ skip**. Only explicit
  `False` passes.
- Single entry only: no pyramiding, no averaging down, no re-entry within
  5 sessions after a stop.
- Regime: bear (Nifty < SMA200, slope ≤ 0, breadth ≤ 40%) = cash;
  **choppy = no entry**; pullback max 2; bull max 3; unclassified fails
  closed. Bull/pullback/choppy split in `regime.py` is a pre-registered
  assumption for Grok review (brief fixed only bear + slot caps).
- Skip entry if open gaps >1.5% above pivot/signal reference.

## Strategies (1–4 week holds, EOD computable)
- **S15K-A Leader Base Breakout** — `close > SMA50 > SMA200` rising,
  RS63 ≥ 80th pct, within 15% of 252d high, single pivot = 55-session
  closing high, 40-session base range ≤ 18%, volume ≥ 1.3× (split-adjusted),
  upper-third close, ≤ pivot + 1 ATR; entry next open ≤ pivot × 1.015;
  stop `max(pivot − 0.5·ATR, close − 2·ATR)` in band; trail after +1.5R
  (`highest_close − 2.5·ATR`), `close < SMA20` after day 10, exit day 15 if
  not +1R, time stop day 20.
- **S15K-B Uptrend Pullback Reclaim** — bull/pullback only; trend + RS ≥ 70,
  5–15% pullback to SMA20/50, RSI trough < 45, higher low, reclaim
  `> SMA10` + prior high + RSI > 50; stop `pullback_low − 0.25·ATR`;
  target prior 63d high ≥ 1.8R; exits target / RSI > 70 /
  `close < SMA10` after day 5 / day 15 if < +1R / day 20.
- **S15K-C Sector-Relative Vol-Adjusted Momentum** — rank
  `(63d return − sector median) / ATR%`, sector needs ≥ 8 names else skip,
  trend/RS/ATR%/≤8%-above-SMA20 filters, top-3 sector rank signals;
  day-10/20 review with 10-percentile-point hysteresis (`c_review_keep`);
  stop `entry − 2·ATR` (band cap 7%); trail `−3·ATR` after +2R.

## Ranking / allocation
Score = 35% setup + 25% RS63 + 20% liquidity/volume + 20% risk efficiency;
≥ 70 else cash; max 1/sector; max 3 slots; regime cap; open-risk cap ₹500;
drawdown pause ₹1,500.

## Charges
Groww/Angel `min(₹20, 0.1%)` min ₹5 + ₹23.60 DP; Fyers `min(₹20, 0.3%)` +
₹14.75 DP; Upstox ₹20 flat + ₹23.60 DP; STT 0.1% both sides; stamp 0.015%
buy; exchange 0.00297% + SEBI 0.0001% both sides; GST 18% on
brokerage+exchange+SEBI; DP treated GST-inclusive. Slippage configurable
5/8/15/25 bps, applied to replay fill prices (not double-counted in
charges). Verify tariffs before any real use.

## Replay / metrics
Integer shares, gap-through stop fill `min(stop, open) − slippage`, net P&L
per broker, charge drag % (charges ÷ buy turnover), win rate, expectancy
(₹ and R), profit factor, max drawdown (₹/%), period Calmar, Sortino,
MAE/MFE, holding period. EOD-rule exits fill at that close in fixtures
(live shadow would exit next open). Buy charges settle in the round-trip
charge at exit, so intra-trade cash is overstated by the buy-side charges;
final cash and net P&L are exact.
