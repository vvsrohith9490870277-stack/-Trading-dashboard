# Point-in-time universe: options (audit C3)

## The problem in one line

`universe.csv` is today's 692 stocks. Every historical backtest over it
excludes stocks that were delisted, suspended or dropped, so past returns
are flattered by an unmeasured amount (survivorship bias). Nothing in
this note changes live trading, strategy rules, or the paper book. Any
re-run of S1–S7 on a rebuilt universe needs VVS approval first.

## Option 1 — Rebuild membership by year from NSE index history (recommended, after Option 3)

Build one membership list per year (e.g. which stocks were in the
Nifty 500 each year), then join each year's list to the OHLC history we
already hold. Data source: NSE / Nifty Indices public archives (free);
exact file availability for yearly constituent lists must be confirmed
before starting — do not assume a download exists. Effort: the largest
of the three (research plus code to version membership by date and to
re-run the backtests per year). Cost: ₹0 for data. This is the only
option that fully answers the audit finding.

## Option 2 — Add back known delisted / suspended names from NSE archives

Take the NSE delisted-securities and suspension lists (public NSE
circulars and archives, free) and add back the names that were in the
universe's 751-identity audit set but are missing today. Effort: smaller
than Option 1, but it recovers only the names the archives name
clearly; it does not rebuild a dated membership list. Cost: ₹0 for
data. Best as a partial step, not the full fix.

## Option 3 — Measure the bias on a small sample first (do this first)

Before building anything, re-run one strategy (S4, the most-traded) on
a small reconstructed sample — e.g. one year's membership from Option 1
sources — and compare its returns with the current 692-stock backtest.
Effort: the smallest (one sample study, no production code). Data
source: the same free NSE archives plus OHLC already held. Cost: ₹0.
If the gap is small, the full rebuild (Option 1) can wait; if it is
large, Option 1 is justified with evidence instead of a guess.

## Recommendation

Do Option 3 first: measure before building. Then do Option 1 if the
sample shows a material gap. Option 2 is a fallback only if Option 1's
yearly lists prove unavailable.

## What this note does not do

It changes no file, no strategy rule, no live trading and no paper
position. The safe code-only part (provenance sidecar in
`universe_meta.json` plus the survivorship warning on every screen
showing historical figures) is already done in the C3 branch; this note
is only the decision aid for the real fix.
