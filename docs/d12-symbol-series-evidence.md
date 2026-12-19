# D12 — HINDWAREAP & RAYMOND Option A: evidence and wiring (N1, W52)

Standalone branch `fix/d12-symbol-series-w52` off `origin/main`
`5967c75`. New files only; `engine.py` and frozen files untouched.
Nothing here is live until Grok wires the hook below at merge time
and VVS approves merge/deploy.

## Decision encoded

D12 Option A, chosen by VVS on 2026-12-17 (exclude HINDWAREAP, map
RAYMOND to BE, block new RAYMOND entries while in BE; build as its
own change, no silent universe edit), following the SM-7
recommendation of 2026-12-17:

- `HINDWAREAP`: excluded effective **2026-12-11** — suspended/
  delisted, successors unlisted, no mapping to a live symbol, so a
  dated exclusion (not a rename) is the honest handling.
- `RAYMOND`: quote symbol maps `NSE:RAYMOND-EQ -> NSE:RAYMOND-BE`
  effective **2026-12-11** (BE = trade-to-trade series). New
  entries blocked while in BE; existing position exits and
  valuation still allowed — RAYMOND is never "excluded" and its
  quote symbol still resolves, to the BE form.

Encoded in `automation/paper-trading/symbol_series_overrides.json`;
pure helpers (zero DB/network imports) in
`automation/paper-trading/symbol_series.py`:
`is_excluded(symbol, as_of_date)`,
`resolve_quote_symbol(symbol, as_of_date)`,
`is_new_entry_blocked(symbol, as_of_date)`. Malformed symbol/date
fails closed for exclusion/entry-blocking and never invents a
quote-symbol mapping.

## Evidence

- Fyers symbol master `NSE_CM.csv`, checked 16 Dec 2026 (per the
  W52 overnight brief / SM-7): `HINDWAREAP` absent as a tradable
  EQ symbol; `RAYMOND` present only in the BE series
  (`NSE:RAYMOND-BE`), not `NSE:RAYMOND-EQ`.
- Primary NSE circular / ASM annexure: **not reachable offline
  during this build, so it is not cited as verified here.** Grok
  to attach the circular reference at merge review if available;
  the effective date 2026-12-11 is taken from SM-7/D12 as recorded,
  not independently re-derived from the circular in this branch.

## Exact hook for Grok to wire into `engine.py` after J3 merges

Three lines at the entry/quote call sites (adapt variable names
only):

```python
from symbol_series import is_new_entry_blocked, resolve_quote_symbol
blocked, reason = is_new_entry_blocked(symbol, trade_date)
quote_symbol = resolve_quote_symbol(symbol, trade_date)
```

Skip/log the entry when `blocked` (log `reason`); always fetch
quotes with `quote_symbol` so RAYMOND valuation/exits keep working
via `NSE:RAYMOND-BE`. `is_excluded` is available for universe
filtering at the same call site if Grok prefers filtering
HINDWAREAP out before signal generation.

## Tests

`automation/paper-trading/tests/test_symbol_series.py`: before vs
on/after 2026-12-11; HINDWAREAP excluded; RAYMOND quote maps to
`-BE`, new entry blocked, exit/valuation permitted; normal `-EQ`
symbols (incl. hyphenated `BAJAJ-AUTO`) untouched; malformed
date/symbol fails closed.
