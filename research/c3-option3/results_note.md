# C3 Option 3 — S4 survivorship measurement (DRAFT, 2026-12-04)

**Status: membership rebuilt and validated; S4 script built and unit-tested;
the 2025-membership run itself is NOT DONE — it needs the bhavcopy price
download, which is waiting for VVS's approval (see Blocker below).**
No numbers in this note are final until that run happens.

## The question
How much of strategy S4's backtest result comes from using today's 692
stocks instead of the stocks that were actually in the index in 2025?
Re-run S4 only, for one year only (2025), on 2025's real NSE membership,
and compare with the current 692-stock backtest for the same year.

## Year used: 2025
2025 is the most recent full year, and its membership CAN be rebuilt for
free from NSE Indices press releases (see Sources). No fallback to 2024
was needed for the membership. The price data for the run is the blocker,
not the membership.

## The two numbers (definitions first)
- **Return** = gross return % per closed trade =
  (exit price / entry price − 1) × 100. Zero brokerage, taxes, spread,
  slippage. Not a portfolio return: no sizing, no compounding, no equity
  curve, no CAGR, no portfolio drawdown.
- **Closed trade** = an S4 entry filled at the next session open after a
  crossover signal, later exited at the next session open after a
  crossover-down signal. Open positions at 31 Dec 2025 are excluded.
- **Grouping** = by EXIT fill date year, exactly as
  `public/data/historical.json` does. A trade entered in 2024 and exited
  in 2025 counts in 2025; a trade entered in 2025 and exited in 2026
  does not.
- **Strategy S4** = Dual MA Crossover, long only
  (`automation/paper-trading/strategy_rules.json` rule 4): EMA20
  (alpha 2/21) vs EMA50 (alpha 2/51), first-close seed; SMA200 = mean of
  200 closes; entry on a cross-up event with close above SMA200; exit on
  a cross-down; signal on a completed close, fill at the next open.
- **Membership (2025 run)** = Nifty Total Market (Nifty 500 + Nifty
  Microcap 250) as it stood on the entry signal date, rebuilt from NSE
  press releases (see below). A stock counts only if it was a member on
  the day it signalled.
- **Membership (comparator)** = the current 692-stock universe
  (`universe.csv`), applied to the whole history with no date variation
  — the same present-day universe the original backtest used.

### Comparator: current 692-stock backtest, S4, exit year 2025
From `public/data/historical.json` (asOf 2026-11-06, generatedOn
2026-11-07), strategy 4 yearly row for 2025:

| closed trades | win rate | mean gross return | median gross return |
|---:|---:|---:|---:|
| 852 | 25.8216% | 1.3118% | −4.5979% |

### 2025-membership run: NOT AVAILABLE yet
The S4 script (`s4_backtest.py`, `--mode tm2025`) is written and tested
on synthetic bars, and the loader (`load_bhavcopy.py`) is proven on 4
real bhavcopy days. The run itself needs daily OHLC for ~750 symbols
from 2023-07-03 to 2025-12-31 (see Blocker). **Gap: not available.**

## Blocker — bhavcopy download needs VVS's approval
The price data comes from NSE bhavcopy files via the repo's own
`live/bhavcopy_backfill.py` in `--probe --no-ingest --scratch-dir` mode
(local only, never ingested to Turso, no DB writes). A 4-day probe ran
2026-12-04 (~16:35 UTC): 2023-07-03, 2024-01-02, 2025-01-02,
2025-06-02 all parsed. The full range 2023-07-03 to 2025-12-31 is
~620 session days, ~160 MB, ~2–4 hours. The full download was NOT run:
the approval for it timed out, and it must not be re-tried until VVS
asks again. Once approved: run the backfill probe, then
`load_bhavcopy.py`, then `s4_backtest.py --mode tm2025` and
`--mode current692`, then fill in the table above and the gap.

## Membership reconstruction (DONE and validated)
Walk-back from the NSE-published current constituent lists downloaded
2026-12-04 (Nifty 500: 501 rows; Nifty Microcap 250: 251 rows; 752 rows
total, of which one is a dummy — see below), undoing every dated change
in `membership_changes.json` in reverse order. 52 segments,
2024-09-30 to 2026-12-04. Script: `build_membership.py`; output:
`membership_segments.json`.

Validation (all pass, and the builder fails loudly otherwise):
- Every segment has 745–760 members.
- At every undo, each "in" symbol was present and each "out" symbol
  absent; each rename's new symbol was present and old one absent.
- Every segment boundary differs from its neighbour by exactly the
  change(s) on that date.
- Mar 2025 segment (2025-03-28 to 2025-04-07): 754 members.
  Sep 2025 segment (2025-09-30 to 2025-10-14): 755 members.
- The Mar→Sep 2025 transition is exactly the Aug 2025 review (34 out /
  34 in) plus the preponed PEL/KITEX swap (Sep 23) and the off-cycle
  entries SUNDRMFAST (Apr 11) and ADVENTHTL (Jul 18). QUESS left Apr 11
  and re-entered in the review, so it is in both segments.

Two renames were found ONLY because the walk-back validation failed
without them (this is the validation working as designed):
- SUNDARMHLD → TSFINV, effective 2025-10-16 (Sundaram Finance Holdings
  renamed TSF Investments; NSE changed the symbol w.e.f. 16 Oct 2025).
- AKZOINDIA → JSWDULUX, effective 2026-04-15 (Akzo Nobel India renamed
  JSW Dulux; ticker changed 15 Apr 2026).

Other renames in the chain: LAXMIMACH → LMW (2024-09-25),
TATAMOTORS → TMPV (2025-10-14, Tata Motors demerger), INFIBEAM →
CCAVENUE (2026-02-03), HEG → HEGAM (2026-09-07, HEG graphite demerger).

Mar 2025 review corrections (from the 2025-03-17 release): the review as
announced was OUT 58 / IN 58, but the EFFECTIVE change is OUT 57 /
IN 57 — Thirumalai Chemicals' exclusion was revoked (it stays in) and
Raymond Lifestyle's inclusion was revoked (it had already entered
2025-03-21 as the ICICI Securities replacement).

The Dec 2026 anchor carries one dummy row, DUMMYINXGN (Dummy Inox Green
Ltd., demerged from Inox Green Energy Services, included July 2026 at
zero price, still unlisted 2026-12-04). The builder strips dummy
symbols: 751 tradeable members in the anchor.

### Finding: the original 751 "screens" are a stale snapshot
`historical.json` strategy 4 `screens` (751 symbols, asOf 2026-11-06)
does NOT match the Nov 2026 Total Market. Reconciled against the
rebuilt 2026-10-30 segment (751 members): 204 symbols differ each way.
The screens still carry old names (INFIBEAM, TATAMOTORS, TATAMTRDVR,
ZOMATO, HEG), BE-series variants of symbols in the index
(ALOKINDS-BE, SUZLON-BE, …), stocks that left in the Mar/Sep 2026
reviews (AGI, ALLCARGO, 3MINDIA, …), and miss 2026 entrants
(GROWW, LENSKART, MEESHO, …). That is the survivorship problem itself:
the backtest universe is a snapshot that matches no single date's index
membership.

## Sources (every URL, exactly as used)
Membership anchor (downloaded 2026-12-04):
- https://nsearchives.nseindia.com/content/indices/ind_nifty500list.csv
- https://www.niftyindices.com/IndexConstituent/ind_niftymicrocap250_list.csv

Semi-annual reviews (Total Market section):
- Feb 2025 (effective 2025-03-28):
  https://nsearchives.nseindia.com/web/sites/default/files/2025-02/ind_prs21022025.pdf
- Aug 2025 (effective 2025-09-30):
  https://www.niftyindices.com/Press_Release/ind_prs22082025.pdf
- Feb 2026 (effective 2026-03-30):
  https://www.niftyindices.com/Press_Release/ind_prs23022026.pdf
- Aug 2026 (effective 2026-09-30):
  https://www.niftyindices.com/Press_Release/ind_prs10082026.pdf

Off-cycle changes: every NSE Indices press release in
https://niftyindices.com/media for 2024-09-01 to 2026-12-04 was
downloaded and checked for a Nifty Total Market section or mention
(172 files). Each change in `membership_changes.json` carries its own
`source` URL (all under
https://www.niftyindices.com/Press_Release/ind_prsDDMMYYYY*.pdf).

Renames:
- INFIBEAM → CCAVENUE:
  https://nsearchives.nseindia.com/content/circulars/CML72519.pdf
- SUNDARMHLD → TSFINV:
  https://www.msei.in/SX-Content/Circulars/2025/October/Circular-17969.pdf
- AKZOINDIA → JSWDULUX: https://www.empor.top/india/JSWDULUX.NS
  (secondary source; date to confirm from bhavcopy)
- LMW rename date: https://hdfcsky.com/stocks/lmw-ltd (secondary;
  date to confirm from bhavcopy)

Comparator: `public/data/historical.json` in this repo (asOf
2026-11-06, generatedOn 2026-11-07), strategy 4 yearly row 2025.

## Files changed (research branch only)
- `research/c3-option3/membership_changes.json` — dated Total Market
  changes + renames, each with its source URL.
- `research/c3-option3/data/nifty500_2026-12-04.csv`,
  `research/c3-option3/data/niftymicrocap250_2026-12-04.csv` — the
  anchor lists as downloaded.
- `research/c3-option3/build_membership.py` — walk-back builder +
  validation.
- `research/c3-option3/membership_segments.json` — generated output
  (52 segments) + validation + 751-screens reconciliation.
- `research/c3-option3/load_bhavcopy.py` — bhavcopy zips →
  per-symbol OHLC CSVs (canonical symbols, EQ first).
- `research/c3-option3/s4_backtest.py` — S4 engine, `--mode tm2025` /
  `--mode current692`, exit-year 2025 headline + demerger-excluded set.
- `research/c3-option3/results_note.md` — this note.
- `automation/paper-trading/tests/test_c3_option3.py` — 18 tests
  (membership, S4 engine, bhavcopy parsers). All pass.

No production code, frozen file, or paper-DB change. No live figures
changed. S4 only, 2025 only.

## Honest limits (read before quoting any number from the run)
- **Warmup boundary.** The price series starts 2023-07-03, so the first
  S4 entries are ~2024-04 (200 closes of warmup). Trades entered before
  ~2024-04 that exit in 2025 are NOT in this run; the original backtest
  includes them. The script reports the hold-period distribution of the
  2025 exits so the size of that tail can be judged, and counts 2025
  exits entered before 2024-09-30.
- **Membership before 2024-09-30 is a proxy.** The walk-back stops at
  the Sep 2024 review; entries before 2024-09-30 use the 2024-09-30 list.
  The script counts how many 2025 exits those entries are.
- **Unadjusted closes.** Bhavcopy closes are official unadjusted closes.
  Splits, bonuses and demergers show as price jumps. Trades spanning a
  documented demerger date are excluded from the headline and reported
  separately (their count and mean return), so the headline is comparable
  with an adjusted series. Undocumented splits would still show up as
  extreme returns; the script reports the hold distribution and the
  trades file lets anyone check.
- **Price-source effect.** The original backtest used Turso/Fyers data;
  this run uses bhavcopy. The `--mode current692` run on bhavcopy is the
  control: compare it with the historical.json 2025 row (852 / 1.3118% /
  25.8216%) to see how much of any gap is price source vs membership.
  The membership gap is (tm2025 bhavcopy) minus (current692 bhavcopy),
  not (tm2025 bhavcopy) minus (historical.json).
- **Off-cycle completeness.** Changes are only as complete as the NSE
  Indices media page for 2024-09-01 to 2026-12-04. A change announced
  only in a circular and never as a press release would be missed; the
  segment-size validation (~750 at every step) would catch a large miss
  but not a 1-symbol miss.
- **DVRs.** Tata Motors DVR (TATAMTRDVR, suspended 2024-08-30, scheme
  effective 2024-09-01) and United Spirits DVR (MCDOWELL-N) are not in
  the anchor and have no Total Market change in the window; they cannot
  contribute an S4 trade (no trading after Aug 2024).
- **Renames to confirm from bhavcopy:** LMW (2024-09-25), JSWDULUX
  (2026-04-15), HEGAM (2026-09-07) dates are from secondary sources.
