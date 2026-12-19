# W52 replay-all: 24 strategies (WP-52.8)

Fixture window only (synthetic universe); full-history run pending the local archive export (Q5). No real-history conclusion is claimed.
Sessions 480, signals 2024-01-29 to 2024-11-01, regime counts {'bull': 43, 'unclassified': 60, 'pullback': 93, 'choppy': 4}.
Result SHA256: e25180aa2ce8cac8903e19f31589a363c459dca05c834ccd305239c866c6e90c
A-pack child peak RSS: 93.164 MB.

| ID | Strategy | Status | Closed off/on | Net Rs15k off | Net Rs15k on | Net Rs50k on | Verdict |
|---:|---|---|---:|---:|---:|---:|---|
| 1 | 01 Donchian / Turtle baseline | frozen | 10/20 | 5732.89 | 30778.08 | 108051.72 | insufficient_data |
| 2 | 02 Supertrend(10,3) | frozen | 19/18 | 23719.17 | 23636.96 | 82789.23 | insufficient_data |
| 3 | 03 RSI Pullback in Uptrend | frozen | 86/146 | -28085.21 | -37016.92 | -104374.60 | fail |
| 4 | 04 Dual MA Crossover | frozen | 16/17 | 16580.65 | 21475.96 | 74674.04 | insufficient_data |
| 5 | 05 Bollinger Band Reversion (20,2) | frozen | 42/83 | -18400.12 | -29184.33 | -87015.55 | fail |
| 6 | 06 MACD Trend (12,26,9) | frozen | 29/19 | 30373.19 | 20871.91 | 73615.83 | insufficient_data |
| 7 | 07 52-Week High Momentum | frozen | 111/122 | 7343.01 | 17231.53 | 77518.15 | survive |
| 101 | Minervini Trend Template + breakout | shadow | 20/26 | 24513.19 | 36300.37 | 129794.15 | insufficient_data |
| 102 | Connors RSI(2) in uptrend | shadow | 64/122 | -27389.44 | -38053.30 | -111483.97 | fail |
| 103 | Bollinger squeeze breakout (Method I) | shadow | 24/20 | 31566.84 | 26372.04 | 92543.45 | insufficient_data |
| 104 | Wilder ADX/DMI trend | shadow | 27/21 | 33910.69 | 23436.09 | 82485.32 | insufficient_data |
| 105 | 12-1 cross-sectional momentum (adapted) | shadow | 8/10 | 22545.17 | 21947.99 | 77876.99 | insufficient_data |
| 106 | Sector-adjusted 12-1 momentum (top 30) | shadow | 11/15 | -2760.80 | 1796.73 | 8199.24 | insufficient_data |
| 107 | Dual MA crossover (S4) + 2x ATR(14) protective stop | shadow | 16/17 | 16637.05 | 21475.96 | 74674.04 | insufficient_data |
| 108 | Dual MA crossover (S4) + 20-session time stop (not profitable) | shadow | 17/17 | 16542.26 | 21475.96 | 74674.04 | insufficient_data |
| 109 | Dual MA crossover (S4) + ATR-based position sizing | shadow | 16/17 | 16580.65 | 21475.96 | 74674.04 | insufficient_data |
| 201 | A1 Volume-confirmed 55-session breakout | replay_only | 9/13 | 7147.57 | 7729.73 | 27943.12 | insufficient_data |
| 202 | A2 Pullback cross above SMA20 in uptrend | replay_only | 8/8 | -207.05 | -207.05 | 495.82 | insufficient_data |
| 203 | A3 Williams %R oversold bounce in range | replay_only | 43/41 | -1691.06 | -1395.31 | 1355.84 | fail |
| 204 | A4 63-session strength breakout | replay_only | 8/8 | 10667.82 | 11867.82 | 41701.82 | insufficient_data |
| 205 | A5 NR7 contraction breakout | replay_only | 29/22 | 22733.27 | 14364.96 | 52396.47 | insufficient_data |
| 206 | A6 Defensive low-volatility trend | replay_only | 24/18 | 26506.57 | 29474.11 | 102567.51 | insufficient_data |
| 207 | A7 Gap-and-go momentum | replay_only | 18/8 | 7571.07 | 20.75 | 1119.70 | insufficient_data |
| 208 | A8 Balanced multi-factor score | replay_only | 15/19 | 5039.41 | 29027.32 | 105062.66 | insufficient_data |

Regime fit-vs-measured and per-trade detail are in the JSON. A1-A8 are replay-only and excluded from the live-shadow default.

## Gaps

- archive absent (Q5): fixture window only, full-history run pending a bounded local archive export; no real-history conclusion
- fixture universe is synthetic (36 symbols, 480 sessions) and proves the harness, not any strategy
- entry/exit at next session open, charges only, no slippage model
- corporate actions, circuit/surveillance/series rules not modelled
- A1-A8 parameters, overlay levers, regime thresholds, fitness matrix and survival rules are provisional until VVS approves Gate G1
- sector cap uses the Rs50,000 parity notional and the Rs5L sleeve capital base from the overlay policy

Survival verdicts are propose-only. A1-A8, overlay, regime and fitness values are provisional until VVS approves Gate G1.
