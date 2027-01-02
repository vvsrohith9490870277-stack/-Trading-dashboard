# Signal Atlas real-money rulebook

Index of the 12 rules finalized by VVS on 2 Jan 2027. The plan covers long-only NSE equity swing trades, bought as delivery shares. No F&O, no intraday trading, no leverage. Start with one stock and Rs10,000–15,000. VVS places every real order by hand; the app remains a paper-trading system and places no broker orders.

Real money starts only after rule 1 passes. If any required check is missing or fails, take no new real entry.

## All 12 rules

| # | Rule | What it means | Type | Where it lives |
|---|---|---|---|---|
| 1 | Go/no-go | Use real money only if the pick rule's paper trades make money after costs, with the lower end of the 95% confidence interval above zero; beat both FD/cash and Nifty 50 over the same dates; and live paper results fall within the backtest's range for the current market type. Otherwise stay on paper. | Written rule (LOCKED) + code for the calculation | [go-no-go-preregistration.md](go-no-go-preregistration.md), do not edit. Code: `realmoney/go_no_go.py`, branch `feat/rm-go-no-go` |
| 2 | Regime check and cash | Judge the strategy on the current market type (sideways now), using only data known that evening. Hold cash if that market type is unfavourable. | Written rule | [regime-and-pick-rule.md](regime-and-pick-rule.md) |
| 3 | Costs and tradability | At Rs10,000–15,000, count brokerage, STT, DP charge, other statutory charges and slippage. Enter only if the expected gain before costs is clearly larger than the full round-trip cost and the shares are affordable. | Code (calculation) | `realmoney/go_no_go.py`, branch `feat/rm-go-no-go`: break-even cost table at Rs10,000, Rs12,500 and Rs15,000 |
| 4 | One-stock sizing | Plan Rs150–200 of risk per trade. Assume a gap or circuit can double the loss. Pause stage 1 when cumulative real loss reaches Rs750. | Written rule | [sizing-and-ramp.md](sizing-and-ramp.md); also replayed by `realmoney/shadow_tracker.py` |
| 5 | One pick rule | Only one pick rule counts: the paper system's top-ranked eligible pick that passes the no-trade gate and the exit-risk filter. Every other variant is exploratory. | Written rule | [regime-and-pick-rule.md](regime-and-pick-rule.md); tested on `research/ranking-edge-test-2jan` |
| 6 | Shadow tracker | Replay paper signals as if the exact staged real-money plan had been used, with the same rules fixed in advance. | Code | `realmoney/shadow_tracker.py`, branch `feat/rm-shadow-tracker` |
| 7 | No-trade-day gate | No real entry if bars are stale or incomplete, a SEV1 is open, the morning scan is late or failed, or regime or ASM/GSM data is missing. | Code | `realmoney/no_trade_gate.py`, branch `feat/rm-no-trade-gate` |
| 8 | Exit-risk filter | Do not enter stocks that are circuit-prone, trade-to-trade (T2T/BE), on ASM/GSM, or illiquid, or that have upcoming results or an ex-date. Report the Union Budget on 1 Feb 2027 separately. | Code | `realmoney/exit_risk_filter.py`, branch `feat/rm-exit-risk-filter` |
| 9 | Staged ramp | Stage 1 checks execution only. Add a second stock only after 10–15 completed real trades with no missed stops, no overrides and an acceptable gap between paper and real fills. Total open risk is capped at Rs300–400. | Written rule | [sizing-and-ramp.md](sizing-and-ramp.md); also replayed by `realmoney/shadow_tracker.py` |
| 10 | Order checklist and discipline | Missed entry means skip, never chase. Place the stop immediately. No overrides. Follow the broker-outage plan. | Written rule | [order-checklist.md](order-checklist.md) |
| 11 | Paper-vs-real fill log | Record every real buy and sell against the paper fill: date, symbol, side, quantity, prices, time, slippage and charges. | Code | `realmoney/fill_log.py`, branch `feat/rm-fill-log` |
| 12 | Tax | Show short-term capital gains tax as a range and confirm it with a chartered accountant (CA). | Written rule | [tax-range.md](tax-range.md) |

## Code status

The `feat/rm-*` code listed above is being built by Senior Muse and Junior Muse as a separate read-only layer. Those files are not part of this documentation branch. Until a code check is available and working, VVS must apply the same rule by hand; if it cannot be confirmed, do not enter. A blocking gate stops new entries only. Existing positions keep their stops and planned exits.

## Changing a rule

Do not edit the locked rule 1 file. For any rule change, write a new dated file that says what changed and why, get VVS's approval, and apply it only to later trades. Frozen strategy and capital files remain unchanged by these documents.

Parked for later: family shrinkage, monthly elimination, random control, portfolio fit and disagreement picks.
