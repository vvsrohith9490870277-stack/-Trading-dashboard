# SM-7 — Missing symbols HINDWAREAP and RAYMOND (2026-12-17)

Read-only research note. No universe/config/DB change is made or recommended
silently here. Both symbols last have price bars on **2026-12-10** and Fyers
returns `invalid_symbol` for the repo's `-EQ` form after that. The two causes
are different, and they need different handling:

| Symbol | What actually happened | Correct handling |
|---|---|---|
| `HINDWAREAP-EQ` | Trading suspended from 2026-12-11 under a composite scheme; the listed company is dissolved; both successors are unlisted with no verified ticker/ISIN yet | **Explicit exclusion record**, effective 2026-12-11, reason + review trigger. Do **not** map to a successor. |
| `RAYMOND-EQ` | Still listed and trading, same ISIN, but moved EQ → BE (trade-for-trade) from 2026-12-11 under Long-Term ASM Stage IV, so the Fyers ticker is now `NSE:RAYMOND-BE` | **Explicit series-mapping record** `RAYMOND-EQ → RAYMOND-BE`, effective 2026-12-11, with a review/expiry condition. Do **not** exclude it as dead, and do not silently edit the frozen universe. |

The prior hypothesis for RAYMOND (Fyers symbol-master change after the
Raymond Lifestyle / Raymond Realty demergers) is **not** supported: those
demergers produced separate tickers years earlier and RAYMOND itself traded
in EQ until 2026-12-10. The December 2026 cause is a surveillance series
change, verified in the Fyers symbol master itself (below).

---

## 1. HINDWAREAP — Hindware Home Innovation Ltd (ISIN INE05AN01011)

### Facts, with dates

- **2026-10-14** — NCLT Kolkata Bench sanctioned the Composite Scheme of
  Arrangement between Hindware Home Innovation Ltd (demerged / remaining
  transferor company), **HHIL Limited** (resulting company) and
  **Hindware Limited** (transferee company); the company intimated this to
  the exchanges on 2026-10-16. Consumer-products business demerges into
  HHIL Ltd; the remaining business amalgamates into Hindware Ltd; the
  listed company is then dissolved without winding up. Appointed date
  2025-04-01.
  Source: company filing on NSE archives,
  https://nsearchives.nseindia.com/corporate/SHIL_16102026170015_SE_NCLTOrder_HHIL.pdf
- **2026-11-30** — Board outcome filing fixed **2026-12-11** as both the
  record date for demerger and the record date for amalgamation.
  Entitlement: **1 HHIL Ltd share (₹2) + 1 Hindware Ltd share (₹2) for
  every 1 Hindware Home Innovation share (₹2)** held on the record date.
  The new shares are to be listed on BSE/NSE subject to SEBI/exchange
  approvals.
  Source: https://bazaarwatch.com/announcement/344819/hindware-home-innovation-limited-outcome-of-board-meeting
  (reproducing the 2026-11-30 exchange filing); summary at
  https://choiceindia.com/news/hindware-home-innovation-record-date
- **2026-12-01** — Scheme became effective (all three companies filed the
  certified NCLT order with RoC Kolkata in Form INC-28). On effectiveness,
  Hindware Home Innovation Ltd **stands dissolved without being wound up**.
  Source: company filing dated 2026-12-01, reproduced at
  https://bazaarwatch.com/announcement/352376/hindware-home-innovation-ltd-as-per-the-attachment
- **2026-12-08** — NSE circular: trading in HINDWAREAP (EQ series)
  **suspended with effect from 2026-12-11** (closing hours of
  2026-12-10), reason "Scheme of Arrangement", under Regulation 3.1.2 of
  the NSE (Capital Market) Trading Regulations, Part A. Last trading day
  **2026-12-10**.
  Sources: https://exchangecirculars.com/circulars/nse/2026/nse-2026-12-08-1c34c6645c5200bb-suspension-of-trading-in-equity-shares-hindware-home-innovation-limited/
  and https://www.oquilia.com/news/nse-suspends-trading-hindware-home-innovation-shares-scheme-of-arrangement
- **2026-12-10** — Last traded close ₹196.54 on NSE (open 192.00, high
  199.00, low 185.50, volume 830,949), ISIN INE05AN01011. This matches
  the repo's last bar date.
  Source: https://www.cholasecurities.com/stock-market/hindware-home-innovation-ltd/71718
- **Fyers symbol master dated 2026-12-16** (`NSE_CM.csv`, rows carry
  `2026-12-16`): **no `HINDWAREAP`, no `HINDWARE*`, and no
  `INE05AN01011` row at all.** That is exactly why Fyers returns
  `invalid_symbol` — the instrument no longer exists in the master, it is
  not a series suffix change.
  Source: https://public.fyers.in/sym_details/NSE_CM.csv
  (Fyers documents this file as the daily-updated NSE capital-market
  symbol master and says to copy the ticker exactly from it:
  https://fyers.in/api-docs/v3/api/market-information/symbol-master/symbol-master-file/
  and https://support.fyers.in/portal/en/kb/articles/where-can-i-find-the-most-up-to-date-symbols-for-different-exchanges)

### Unverifiable / not yet known (flagged, not guessed)

- No official allotment date, demat-credit confirmation, successor
  ticker, successor ISIN, or first trading date for HHIL Ltd or
  Hindware Ltd was found in sources through 2026-12-16/17. Secondary
  write-ups as of 2026-12-09/11 say allotment/listing were still pending
  and speculate 4–8 weeks / mid-Jan–Feb 2027; that timing is
  **speculation, not an exchange notice**
  (https://www.credivant.in/hindware-home-innovation-hhil-demerger-share-ratio-listing-date,
  https://krore.in/news/hindware-home-innovation-record-date-as-trading-is-suspended).
- Therefore there is currently **nothing tradable to map HINDWAREAP to**,
  and when the successors list there will be **two** securities for one
  old share, so a single-ticker price-history continuation would be
  wrong in principle, not just premature.

### Recommendation — HINDWAREAP

**Explicit exclusion record, not a successor mapping:**

```text
symbol:         HINDWAREAP-EQ
isin:           INE05AN01011
status:         excluded_suspended_scheme
effective_date: 2026-12-11
reason:         NSE suspension 2026-12-11 (circular 2026-12-08) under
                composite scheme; company dissolved 2026-12-01;
                successors HHIL Ltd + Hindware Ltd unlisted, no
                verified ticker/ISIN as of 2026-12-17
review_trigger: BSE/NSE listing notice for HHIL Ltd and/or Hindware Ltd
                (then decide, as a new decision, whether either/both
                enter the universe as new symbols with their own
                history — never as a renamed continuation of HINDWAREAP)
```

Keep the frozen `universe.csv` row and all historical bars untouched:
deleting the row would rewrite the point-in-time record and worsen the
survivorship bias `universe_meta.py` already warns about. The exclusion
record is what stops the daily sync wasting Fyers requests on a dead
symbol and stops `invalid_symbol` noise being read as a feed fault.
Note the existing `prefilter_exclusions.json` schema is only
`{symbol, reason}` — it has **no effective-date or review-trigger field**,
so either extend that schema deliberately (with a test) or add a separate
dated exclusion record; do not shoehorn the date into a free-text reason
string without VVS/Grok agreeing the format.

---

## 2. RAYMOND — Raymond Ltd (ISIN INE301A01014)

### Facts, with dates

- Raymond Ltd **still trades on NSE as RAYMOND, ISIN INE301A01014**,
  after the missing-bar date: 2026-12-11 close ₹1,268.10,
  2026-12-14 ₹1,204.70 (−5.00%), 2026-12-15 ₹1,144.50 (−5.00%),
  **2026-12-16 ₹1,087.30 (−5.00%, volume 523,524)**. The repeated exact
  −5% closes are the fingerprint of a 5% price band.
  Sources: https://StockAnalysis.com/quote/nse/RAYMOND/history/ and
  https://www.alphave.in/chart/raymond (NSE symbol RAYMOND, ISIN
  INE301A01014, 2026-12-16 close) and
  https://www.icicidirect.com/stocks/raymond-ltd-share-price
- **Fyers symbol master dated 2026-12-16** lists the instrument as:

  ```text
  10100000006005,RAYMOND - DEP SETT,0,1,0.1,INE301A01014,0915-1530|1815-1915:,2026-12-16,,NSE:RAYMOND-BE,10,10,6005,RAYMOND,6005,-1.0,XX,10100000006005,None,1,1.0
  ```

  i.e. ticker **`NSE:RAYMOND-BE`**, name "RAYMOND - DEP SETT"
  (delivery/deposit settlement), **same ISIN INE301A01014**. There is no
  `NSE:RAYMOND-EQ` row. Fyers symbology is `{exchange}:{symbol}-{series}`,
  so asking for `RAYMOND-EQ` after the series change is precisely an
  `invalid_symbol`.
  Source: https://public.fyers.in/sym_details/NSE_CM.csv
- **Why BE:** Long-Term Additional Surveillance Measure (ASM) Stage IV.
  NSE circular NSE/SURV/77834 dated **2026-12-08** states that securities
  shifted to Stage IV move from rolling settlement (EQ) to trade-for-trade
  (BE) **with effect from 2026-12-11**, with 100% margin from the same
  date. MSEI's parallel ASM circular dated 2026-12-08, effective
  2026-12-11, names **Raymond Limited** as moving from Stage I to
  Stage IV. A surveillance list dated 2026-12-16 records
  "RAYMOND — series BE, Long-ASM stage 4, flag last changed
  11 Dec 2026", and another records Stage IV with a 5% band and gross
  (delivery) settlement on 2026-12-16.
  Sources: https://www.compliedai.com/updates/nse/applicability-of-additional-surveillance-measure-asm-yyqk9p
  (NSE/SURV/77834 text), https://exchangecirculars.com/circulars/msei/2026/msei-2026-12-08-9556f12144e26a38-20230-applicability-of-additional-surveillance-measure-asm/,
  https://research.savaria.in/markets/in/avoid,
  https://phoenixscreener.com/blog/asm-gsm-list-how-to-use-guide
- This date fits the repo symptom exactly: EQ bars through
  **2026-12-10** (that day's range, low ₹1,222.00 vs prior close
  ₹1,351.90, is wider than a 5% band, so it was still EQ), then
  `invalid_symbol` from 2026-12-11.
- **Not the demergers.** Raymond Lifestyle Ltd (`RAYMONDLSL`, listed
  2024-09-05 after the lifestyle demerger effective 2024-06-30) and
  Raymond Realty Ltd (`RAYMONDREL`, demerged effective 2025-04-01,
  allotted 2025-05-14, trading from 2025-07-01) are separate listed
  entities; both appear in the 2026-12-16 Fyers master as
  `NSE:RAYMONDLSL-EQ` and `NSE:RAYMONDREL-EQ`. Neither is a successor to
  RAYMOND, and neither explains a December 2026 break.
  Sources: https://corpcfo.com/insights/case-study-raymond-demerger-lifestyle-business,
  https://www.icicidirect.com/stocks/raymond-realty-ltd-share-price,
  https://public.fyers.in/sym_details/NSE_CM.csv
- **Not the Everblue amalgamation either.** Everblue Apparel Ltd
  (wholly owned subsidiary) amalgamated into Raymond Ltd effective
  **2026-12-01** (NCLT Mumbai order 2026-11-20, INC-28 filed
  2026-12-01); authorised capital rose ₹100 cr → ₹120 cr (announced
  2026-12-10). No new shares were to be allotted for the subsidiary's
  holding and the symbol/ISIN did not change; RAYMOND traded in EQ for
  another week after it.
  Sources: https://nsearchives.nseindia.com/corporate/RAYMOND_01122026160855_RLSEintimationeffdatesigned.pdf,
  https://nsearchives.nseindia.com/corporate/RAYMOND_20112026184234_SEintimationEBALsigned.pdf

### Unverifiable / discrepancies (flagged, not smoothed over)

- The NSE ASM circular **annexure** naming RAYMOND was not directly
  retrieved; the NSE circular text above is via a secondary reproduction,
  corroborated by the MSEI circular naming Raymond, the Fyers master
  `-BE` row, and two surveillance lists. That is strong convergent
  evidence, but the primary annexure should be attached before any code
  change is merged.
- One surveillance list says "Stage IV since 9 Dec 2026"
  (https://stockexact.com/surveillance) while the series/flag change is
  recorded as 11 Dec 2026 and the NSE/MSEI circulars make the BE shift
  effective 2026-12-11. The 2026-12-10 price range (wider than 5%)
  supports **BE effective 2026-12-11** as the operative date for bars;
  the 9 Dec date may be a stage-qualification date. Treat 2026-12-11 as
  effective, and note the discrepancy rather than picking silently.
- A special resolution to change Raymond Ltd's **name** was passed
  2026-11-30, effective on regulatory approval/filing; the new name and
  any future symbol change were **not verified** in the sources found.
  It does not explain the current break (symbol/ISIN unchanged in the
  2026-12-16 master), but it is a watch item: a future name/symbol change
  would need its own mapping record.
- When/if RAYMOND exits ASM Stage IV and returns to EQ is unknown; BE is
  a surveillance state, not a permanent identity. Any mapping must be
  reviewable/reversible, and the sync should ideally re-check the Fyers
  master rather than hard-coding `-BE` forever.

### Recommendation — RAYMOND

**Explicit series-mapping record, not an exclusion and not a silent
universe edit:**

```text
db_symbol:       RAYMOND-EQ          (unchanged — history/positions key)
provider_symbol: NSE:RAYMOND-BE      (was NSE:RAYMOND-EQ)
isin:            INE301A01014        (unchanged — same security)
effective_date:  2026-12-11
reason:          Long-Term ASM Stage IV; EQ -> BE trade-for-trade,
                 5% band, 100% margin, delivery settlement
                 (NSE/SURV/77834 dated 2026-12-08)
review_trigger:  ASM exit / return to EQ in Fyers symbol master, or a
                 verified name/symbol change; mapping then reverts or
                 is replaced by a new dated record
```

Why a mapping layer rather than editing `universe.csv` line 534
(`Series`/`db_symbol`) and `server/instruments.json`:

1. `universe.csv` is frozen and hash-pinned — `universe_meta.py:verify()`
   fails on any byte change unless `universe_meta.json` (rows, sha256,
   as_of) is updated in the same deliberate change. All 692 universe rows
   are currently `EQ`; there is no `-BE` precedent in the file.
2. BE is temporary. Editing the frozen universe on every ASM entry/exit
   churns provenance and risks splitting the `daily_ohlcv` history key
   (`RAYMOND-EQ`) from new bars fetched as `RAYMOND-BE`.
3. A dated mapping keeps one continuous price series for the same ISIN
   while making the provider-symbol change auditable and reversible.

Separate policy question inside the mapping (for VVS, not assumed here):
BE means delivery-only settlement, 5% band and 100% margin. Mapping for
**price bars and position marks** is clearly right. Whether strategies
may also **open new paper entries** in a BE/ASM-Stage-IV stock, or
whether entries should be blocked while it is in BE (exits/marks still
allowed), is a trading-policy decision — see D12 below. The existing C6
untradeable flag (`automation/paper-trading/untradeable.py`) is about a
stock that stops quoting; RAYMOND quotes every day, so C6 does not cover
this and should not be stretched to cover it.

Generalising (proposal only): this will recur for any universe symbol
that enters ASM/ESM/GSM trade-for-trade. The durable fix is a small
dated provider-symbol mapping table (db_symbol, provider_symbol, ISIN,
effective_date, reason, review_trigger) consulted by the Fyers fetch
path, plus a check that flags `invalid_symbol` symbols against the
current Fyers master and reports "series changed to X" vs "absent from
master" as two different findings. That is a build task needing its own
brief/test; it is not done by this note.

---

## 3. Where the symbols appear in this repo

Grep over the worktree excluding `.git`/`node_modules`; single-line JSON
files searched by occurrence count, not by printing the line. Neither
successor/variant ticker appears anywhere: `HHIL`, `RAYMONDLSL` and
`RAYMONDREL` have **zero** occurrences in the repo.

| File | HINDWAREAP | RAYMOND |
|---|---|---|
| `automation/paper-trading/universe.csv` | line 285: `Hindware Home Innovation Ltd.,Consumer Durables,HINDWAREAP,EQ,INE05AN01011,HINDWAREAP-EQ` (2 occurrences on the line) | line 534: `Raymond Ltd.,Textiles,RAYMOND,EQ,INE301A01014,RAYMOND-EQ` (2 occurrences on the line) |
| `server/instruments.json` (single line, line 1) | 1 occurrence: key `HINDWAREAP-EQ` → name/industry/ISIN INE05AN01011 | 1 occurrence: key `RAYMOND-EQ` → name/industry/ISIN INE301A01014 |
| `prefilter-verification.json` | **absent** | line 245: `"symbol": "RAYMOND-EQ"`, existing_earliest 2026-10-12, provider_earliest_in_requested_window 2025-10-30, classification `recoverable_older_history` (lines 244–249) |
| `automation/paper-trading/tests/fixtures/render_scan_golden.json` (single line, line 1, ~6.1 MB) | 25 occurrences, all `HINDWAREAP-EQ` in golden scan rows dated 2026-11-19/20 | 25 occurrences, all `RAYMOND-EQ` in the same golden rows |
| `public/data/historical.json` (single line, line 1, ~4.7 MB) | 23 occurrences, `HINDWAREAP-EQ`, snapshot date 2026-11-06 | 23 occurrences, `RAYMOND-EQ`, snapshot date 2026-11-06 |

No other file in the worktree mentions either symbol or either ISIN.
In particular:

- `automation/paper-trading/prefilter_exclusions.json` (59 entries,
  `{symbol, reason}` only) contains **neither** symbol — so neither is
  currently excluded by any explicit record; both are simply failing.
- `automation/paper-trading/engine.py:823` is the only `invalid_symbol`
  handling: a Fyers `market_data_error_*300*` during history sync is
  recorded as `{'symbol': sym, 'reason': 'invalid_symbol'}` and the
  symbol is skipped for that run. It does not distinguish "suspended/
  dissolved" from "series changed", which is why both symbols present
  identically in the logs.
- `automation/paper-trading/universe_meta.py` (docstring + `verify()`)
  hash-pins `universe.csv` (692 rows, as_of 2026-11-07 in
  `universe_meta.json`); any edit without updating the sidecar fails
  verification by design. This is the mechanism that makes a silent
  universe edit both detectable and wrong.
- Test fixtures (`render_scan_golden.json`, `public/data/historical.json`)
  are historical snapshots from November 2026; they should **not** be
  rewritten for either symbol — they record what the universe was then.

---

## 4. Decision D12 — for VVS

> **D12: Two symbols stopped getting price bars after 10 Dec 2026, for
> two different reasons. Please decide:**
>
> **HINDWAREAP** was suspended on 11 Dec 2026 because the company was
> dissolved under its scheme; its two successor companies (HHIL Ltd and
> Hindware Ltd) are not listed yet and have no ticker. There is nothing
> to map it to.
> **RAYMOND** still trades every day, but the exchange moved it to the
> BE (trade-for-trade, 5% band, delivery-only) series on 11 Dec 2026
> under ASM Stage IV, so Fyers now calls it `RAYMOND-BE` instead of
> `RAYMOND-EQ`. Same company, same ISIN.
>
> **Recommended (Option A):**
> 1. Record HINDWAREAP as explicitly excluded from 2026-12-11 with the
>    reason above; revisit only when HHIL Ltd / Hindware Ltd list, and
>    then decide separately whether they join the universe as new
>    stocks. Keep its old row and history untouched.
> 2. Record a dated mapping `RAYMOND-EQ → RAYMOND-BE` effective
>    2026-12-11 so price bars and marks resume under the same history,
>    and revert/review it when Raymond returns to EQ. Do not edit the
>    frozen universe file for a temporary surveillance series.
> 3. While RAYMOND is in BE: allow bars/marks/exits, but **block new
>    paper entries** until it returns to EQ (delivery-only, 5% band,
>    100% margin is not the market the strategies were built for).
>
> **Option B:** Same as A, but also allow new paper entries in RAYMOND
> while it is in BE.
>
> **Option C:** Exclude both symbols until further notice (simplest,
> but loses a live, liquid-enough stock — RAYMOND traded 523,524 shares
> on 16 Dec — and leaves its history permanently stale if it is ever
> held/signalled).
>
> Whichever option you pick, nothing in `universe.csv` changes silently:
> the exclusion/mapping is a dated record with a reason, built and
> tested as its own change, and pushed only on your approval after
> Grok's review.

### Open items regardless of option

- Attach the primary NSE ASM annexure naming RAYMOND before merging any
  mapping code (see discrepancy note in §2).
- Watch for: HHIL Ltd / Hindware Ltd listing notices (ticker, ISIN,
  first trading date); RAYMOND ASM exit / return to EQ; Raymond Ltd
  name-change approval and any resulting symbol change.
- Decide the record format: extend `prefilter_exclusions.json` with
  `effective_date`/`review_trigger`, or a separate dated
  symbol-exclusions/mappings file. The current `{symbol, reason}` schema
  cannot carry the dates this note recommends.
