# W52 Track A replay (WP-52.2 / J2)

Status: **harness built and fixture-proven; full run pending a local
market archive.** No archive (`state/market.sqlite` or equivalent
`daily_ohlcv` + `index_ohlcv` SQLite) exists on this machine, and the
harness never bulk-reads Turso or calls Fyers, so no real-history
numbers are claimed here. `W52-track-a-replay.json` next to this file
is the machine-readable `archive_missing` / `full_run_pending` record
produced by the CLI itself. Survival rules are **provisional until
VVS approves Gate G1** (`research/survival_rules.json`); verdicts are
propose-only and never promote, demote, pause or trade anything.

## Run it (once an archive export exists)

```bash
python -m research.replay_track_a \
  --market-sqlite <path-to-market.sqlite> \
  [--start YYYY-MM-DD] [--end YYYY-MM-DD] [--warmup-sessions 280] \
  --out-json docs/replay/W52-track-a-replay.json \
  --out-md docs/replay/W52-track-a-replay.md
```

Archive contract: SQLite opened read-only (`mode=ro`) with
`daily_ohlcv(symbol, trade_date, open, high, low, close, volume)` and
`index_ohlcv` in the same shape for the prefilter benchmark symbol
(`NIFTY50-INDEX`). Extra tables are listed in the output counts and
ignored. Missing archive exits 2 with `archive_missing`.

## Method

- Signal session D uses bars on/before D only. Live code is imported,
  never copied or edited: `prefilter.evaluate`,
  `engine.indicator`, `top_picks.compute_inputs` / `apply_filters` /
  `rank_candidates` / `order_for_manual_buy`,
  `capital.integer_shares` / `price_paise` / freeze-lock check,
  `adaptive_engine.fill_charges_paise`, `protective_stops.*`
  (S1–S6 shadow stop, `strategy_rules_stops_v1.json`),
  `market_regime.classify_day` / `apply_hysteresis` (J1), and
  `session_inputs.filter_history` (closed dates). Live modules load
  lazily; no DB object is constructed. Tests patch `engine.DB.call`,
  the DB helper and `socket.create_connection` to raise and assert
  zero calls.
- Indicator frames are computed once per symbol on bars on/before the
  end date (causal rolling/shift/EWM); the prefilter gate is evaluated
  with the live function (which slices to D itself) only on entry
  days. The truncation test proves appending future sentinel bars
  cannot change picks on/before the cut, and that truncated-archive
  picks equal full-archive picks up to the cut.
- Pick: rank 1 per strategy per session after the ₹15,000 demotion of
  unfillable candidates (`too_costly` etc. are recorded as skipped),
  skipping symbols already held by that strategy; at most 9 open
  trades per strategy (live sleeve size).
- Entry at the D+1 session open; no bar that session means no trade
  (live signal expiry), never a fabricated price.
- Primary exit: live indicator exit, S7 10% close high-water trail,
  or 252-session stale-held, whichever signals first on a close;
  exit at the next session open (delayed and flagged if the symbol
  has no bar that session).
- S1–S6 protective stop is **evidence only**: trigger, counterfactual
  exit and net delta vs the primary exit are recorded per trade; it
  never exits the primary trade. Track A has no fixed target
  (`target_pct: null`); if one is ever configured, a bar touching
  both stop and target exits at the stop (`stop_before_target`,
  hand-tested), and a gap open beyond a level fills at the open.
- Costs: qty = floor(notional / entry); buy/sell charges from
  `fill_charges_paise` (sell pays overnight DP). Every trade is costed
  at ₹50,000 paper parity and re-costed at ₹15,000 manual. The
  harness fails closed if those notionals drift from
  `capital_policy.json` / `top_pick_policy.json`.
- Windows by signal date: whole, thirds of the signal sessions, last
  3 calendar months vs prior 6 calendar months. Regime split by the
  J1 regime at the signal date (inputs mirror `live/regime_daily.py`
  and are test-checked against it; thresholds provisional).
- Output is deterministic: canonical JSON (sorted keys, rounded
  floats, no timestamps) with `result_sha256` over the content;
  running twice gives the identical hash (tested).

## Fixture evidence (synthetic, not market evidence)

The test fixture (5 symbols, 340 sessions, uptrend then a sharp drop;
one symbol priced above ₹15,000 to exercise demotion) produces 64
picks, 8 closed trades (S1: 4, S7: 4), all verdicts
`insufficient_data` under the provisional 30-trade floor — exactly the
honest outcome for a fixture. One replay run: ~6.5 s, ~87 MB RSS on
this machine. Full-archive runtime will scale mainly with
gate evaluations (entry days only, ~13 ms each measured) plus one
indicator frame per symbol-strategy; it must be measured on the real
archive before any overnight scheduling.

## Gaps (also in every JSON output)

- Archive: full run pending a bounded local export (see questions
  log Q5); fixture-proven only until then.
- Slippage: no ADV participation / tiered slippage; raw opens,
  charges only.
- Corporate actions: not applied (no actions table in the archive
  contract yet); raw prices, prefilter fails closed on >50% jumps.
- Circuit / surveillance / ASM-GSM / BE-BZ / ISIN cap / sector cap /
  pauses: not modelled.
- S7 trail: daily-close approximation of the live intraday cross.
- Session inputs: closed dates removed; live unverified-session gate
  and Muhurat handling not replayed; archive sessions define D+1.
- Universe: archive symbols as-is; point-in-time membership and
  survivorship of the archive itself are not checked.
- Ranking population differs from live (all gate-PASS entries ranked,
  held symbols skipped at pick time; live ranks only new BUY signals).
- Capital: per-trade notionals only, no sleeve cash / compounding.
- Regime thresholds are J1 provisional until Gate G1.
