# Regime check and pick rule (rules 2 and 5)

## Rule 2: regime check and cash rule

- Each evening, record the market type for that session. The market is sideways as of 2 Jan 2027; check it again for each new session rather than assuming it stays sideways.
- Use **only data known that evening**. Do not use later prices, revised labels or next-day moves to decide that entry. A later correction to a regime label does not change the historical decision; the record should keep what was known at the time.
- The existing classifier records bull, pullback, choppy, bear or unclassified (`automation/paper-trading/market_regime.py`). Group results by market type and show how many trades each group contains. The ranking research also tags days as up, down or sideways, with high or low volatility.
- Judge the primary pick rule mainly on results from the **current** regime, after costs. A mixed backtest covering bull and bear markets cannot by itself justify trading in a sideways market.
- A sideways market is not automatically a reason to trade. Sideways trading is allowed only if the primary rule has shown positive results after costs in that regime.
- **Hold cash** when the current regime is unfavourable: the primary rule has lost money after costs in that regime, or there is too little evidence to tell. Also hold cash if the regime is missing, stale or unclassified.
- While holding cash, take no new entries. Leave existing positions on their original stops and exit rules; do not make an unplanned exit just because the regime changed, unless the strategy's own exit rule says so.
- Consider new entries again only after an evening reading shows a favourable regime and the next morning's checks pass.

## Rule 5: one pre-registered pick rule

**The primary pick rule is the paper system's top-ranked eligible pick that passes the no-trade gate (rule 7) and the exit-risk filter (rule 8).**

This rule is recorded on 2 Jan 2027, before 4 Jan 2027. Use the paper system's existing ranking as it stands; this document does not change that ranking.

### How to apply it

1. Check the regime. If unfavourable, hold cash.
2. Check the no-trade gate for the day. If it blocks trading or is unavailable, take **no** real entry that day.
3. Take the paper system's ranked list for that session, in its original order.
4. Remove any stock that fails the exit-risk filter, is already held, or is otherwise ineligible under the paper system's existing rules.
5. Select the highest-ranked remaining stock. If stocks share the same rank, keep the order in which the paper system listed them.
6. Check costs and sizing. If the selected stock fails the cost hurdle, cannot be sized, or does not fit available cash, it is ineligible; move to the next eligible stock **before** placing an order. Record the reason.
7. Use that stock's existing entry, stop and exit rules. If no stock qualifies, hold cash.

In stage 1, do this only when no position or pending buy order exists. In stage 2, fill any free slot with the next highest-ranked eligible stock not already held, within the total open risk cap.

If the selected entry is missed or does not fill, **skip it and never chase**. Do not switch to another stock after the planned entry time.

### One primary test

- Only this primary rule counts toward the go/no-go decision in [go-no-go-preregistration.md](go-no-go-preregistration.md).
- All other variants are **exploratory only**: second- or third-ranked picks, least-stretched picks, risk-based picks, extra trap vetoes, next-day confirmation and any other ranking. Label them exploratory and report them separately.
- Do not replace the primary rule with an exploratory variant because that variant looks better. If the primary rule fails, stay on paper.
- To change the primary rule, VVS must approve a new dated file explaining the change. The change applies only to future trades, which must be evaluated separately.
- Record each evening's regime, the selected stock, and the stocks rejected with reasons, including days spent in cash.
