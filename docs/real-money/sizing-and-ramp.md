# Sizing and staged ramp (rules 4 and 9)

Start with **one stock** and Rs10,000–15,000 in total. Buy delivery shares only.

## Rule 4: size the trade from the stop

Choose a planned risk between Rs150 and Rs200 before entering, and write it down with the entry and stop. The stop must be below the entry.

```text
quantity = floor(risk / (entry - stop))
```

Round down to a whole share. Then reduce the quantity if needed so the purchase plus charges fits within available cash. If the quantity is zero, or the stop is missing or not below the entry, skip the trade. Never move the stop closer to the entry to buy more shares. Charges and slippage add to the loss and are counted in the results.

### Worked examples

**All prices below are example prices, not market data.**

| Example | Entry | Stop | Risk per share | Risk budget | Quantity | Purchase value | Loss if sold at stop | Loss if a gap doubles it |
|---|---|---|---|---|---|---|---|---|
| A, Rs150 | Rs500 | Rs475 | Rs25 | Rs150 | floor(150 / 25) = **6** | 6 × Rs500 = Rs3,000 | 6 × Rs25 = **Rs150** | Exit at Rs450: 6 × Rs50 = **Rs300** |
| A, Rs200 | Rs500 | Rs475 | Rs25 | Rs200 | floor(200 / 25) = **8** | 8 × Rs500 = Rs4,000 | 8 × Rs25 = **Rs200** | Exit at Rs450: 8 × Rs50 = **Rs400** |
| B, Rs150 | Rs800 | Rs760 | Rs40 | Rs150 | floor(150 / 40) = floor(3.75) = **3** | 3 × Rs800 = Rs2,400 | 3 × Rs40 = **Rs120** | Exit at Rs720: 3 × Rs80 = **Rs240** |
| B, Rs200 | Rs800 | Rs760 | Rs40 | Rs200 | floor(200 / 40) = **5** | 5 × Rs800 = Rs4,000 | 5 × Rs40 = **Rs200** | Exit at Rs720: 5 × Rs80 = **Rs400** |

Rounding down means the actual planned loss can be a little under Rs150, as in example B. That is fine; do not round up.

### If the price gaps down or hits a circuit

A stop does not guarantee its price. In example A, the stock can open at Rs450, Rs50 below the entry instead of Rs25. Six shares then lose Rs300 and eight shares lose Rs400. Before entering, make sure that doubled loss is affordable. Doubling is only a planning assumption: if the stock stays locked at the lower circuit, it may be impossible to sell and the loss can be larger.

### Stage-1 pause at Rs750

Pause new stage-1 entries as soon as the cumulative real loss reaches Rs750. Count all stage-1 trades together, after charges. As a precaution, also check open positions at their current prices: if realized losses plus an open loss reach Rs750, take no new entry.

**Example only (hypothetical losses):**

| Closed trade | Result | Cumulative result |
|---|---|---|
| 1 | -Rs150 | -Rs150 |
| 2 | -Rs200 | -Rs350 |
| 3 | -Rs400 (gap) | **-Rs750: pause** |

At Rs750 or worse:

- Place no new buy orders and cancel any unfilled buy orders.
- Keep the protective stop on any open position and exit it by the existing plan.
- Review the fill log and find the cause with evidence.
- Resume only after VVS approves a dated restart decision. Do not reset the loss count to keep trading.

Profit does not raise the allowed risk on the next trade. When the remaining room before Rs750 is small, prefer the lower risk or hold cash, because a gap can take the total past Rs750.

## Rule 9: staged ramp

### Stage 1: one stock

The only purpose of stage 1 is to test execution: entering at the planned price, placing the stop at once, following exits and logging every fill. Hold one stock at a time. A profitable trade does not by itself earn a move to stage 2.

### Stage 2: add a second stock

Add stock 2 only when **all** of these are true:

1. **10–15 completed real trades.** A completed trade has been bought and fully sold. Shadow trades, paper trades, skipped entries and open positions do not count. Review after 10; if anything is unclear, continue in stage 1 with one stock and review again by 15. If the conditions still fail at 15, remain in stage 1.
2. **No missed stops.** Every filled position had a stop placed immediately, and every triggered stop resulted in an exit.
3. **No overrides.** No chasing, no widening or removing stops, and no entry against the gates or filters.
4. **Fill gap is acceptable.** Review the paper-vs-real fill log. Write down what difference is acceptable before reviewing the results; the finalized plan sets no fixed number for it. The gap is not acceptable if real fills and charges are large enough to remove the strategy's expected profit after costs.
5. **No active pause.** Stage 1 must not be paused under the Rs750 rule.
6. **The new trade passes every normal check:** regime, no-trade gate, exit-risk filter, costs and available cash.

Record the decision and the evidence in a dated note. If you later add more stocks, add them gradually under the same conditions and the same total open risk cap.

The second stock does not automatically add capital. Use only available cash within the capital VVS has assigned; do not borrow. If the two positions cannot both fit, reduce the second quantity or skip it.

### Total open risk cap: Rs300–400

Open risk is the sum, across all positions and pending buy orders, of quantity × (entry price − stop price). Before stage 2, VVS chooses and records one cap between Rs300 and Rs400. Do not raise the cap for unrealized gains to justify a new trade. Never exceed Rs400.

**All prices below are example prices.**

| Case | Stock 1 | Stock 2 | Total planned open risk | If both lose double | Decision |
|---|---|---|---|---|---|
| Cap Rs300 | 6 at Rs500, stop Rs475 = Rs150 | 6 at Rs300, stop Rs275 = Rs150 | Rs300 | Rs600 | Allowed at either cap |
| Cap Rs400 | 8 at Rs500, stop Rs475 = Rs200 | 8 at Rs300, stop Rs275 = Rs200 | Rs400 | Rs800 | Allowed at a Rs400 cap; not at a Rs300 cap |
| Cap Rs300 | 8 at Rs500, stop Rs475 = Rs200 | 5 at Rs300, stop Rs275 = Rs125 | Rs325 | Rs650 | Not allowed; reduce stock 2 or skip it |

For the last case, only Rs100 of planned risk remains under a Rs300 cap. At Rs25 risk per share, that is at most 4 shares. If no suitable trade fits, skip it. Two positions together must also fit within the available cash: for example, the first case costs Rs3,000 + Rs1,800 = Rs4,800 plus charges.

## If rules are broken

If a stop is missed or a rule is overridden, take no new entries until VVS has reviewed what happened. Record the incident. Do not advance to stage 2 on a record containing that error. If already in stage 2, add no new position until the review is complete.

## VVS decisions (2 Jan 2027, 17:30 IST)
- Total open risk cap when holding 2 stocks: **Rs300** (the low end of the Rs300-400 range).
- Acceptable average paper-vs-real fill gap before adding stock 2: **up to 0.5% per trade** (measured in the rule 11 fill log).
