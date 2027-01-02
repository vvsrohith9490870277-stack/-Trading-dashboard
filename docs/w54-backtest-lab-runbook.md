# W54 Backtest Lab runbook (Senior Muse)

Local SQLite warehouse only for historical bars (0 Turso bar reads).
Publishing writes compact summary rows only (`backtest_runs`,
`backtest_windows`, `backtest_equity_monthly`); trades stay local.
Dry-run is the default everywhere; nothing publishes without
`--publish` (lab) / `--publish-lab` (morning).

## B22: why the snapshot goes stale, and what a refresh writes

There is **no scheduler** for this refresh in the repo or on
Render: the only trigger is the manual Primary/Failover run below
on the host that holds the seeded local warehouse. If that run
does not happen, `backtest_overview` keeps serving the last
published run (check `run.data_snapshot_date` in the Honesty
Strip) and `signal_backtest` for a newer `trade_date` returns
`status:"stale"` with `latest_trade_date` (older snapshots exist;
stale rows are never served as today's) or
`status:"awaiting_first_run"` with `latest_trade_date:null`
(nothing ever published for or before that date).

Write targets, exactly:

- `run_backtest_lab.py` without `--publish` (or with `--dry-run`):
  writes nothing anywhere. `--publish-db` without `--publish` is
  refused (exit 2), never a silent dry run.
- `--publish --publish-db <path>`: local SQLite staging only.
- `--publish` without `--publish-db`: **writes DB2** (Turso from
  `TURSO_DATABASE_URL`) — compact `backtest_runs` /
  `backtest_windows` / `backtest_equity_monthly` rows only,
  idempotent by `run_id`; archive DB refused by URL denylist.
- `morning_signal_backtest.py` without `--dry-run`: **writes DB2**
  `signal_backtest_snapshots` (plus lab tables with
  `--publish-lab`). With `--dry-run` it computes and writes
  nothing (no schema DDL either); candidates are still read,
  bounded, from the store.
- A missing local warehouse file fails closed (exit 2, seed step
  named) before any store write; the refresh never creates an
  empty warehouse on the wrong host.

Offline proof before any DB2 publish (synthetic/staging only):

```bash
python3 scripts/run_backtest_lab.py --strategy all --all-brokers --dry-run
python3 scripts/run_backtest_lab.py --strategy all --all-brokers \
    --publish --publish-db /path/to/staging.sqlite
python3 scripts/morning_signal_backtest.py --runner-id junior-muse \
    --dry-run --publish-lab --broker groww
```

Verify a real refresh by effect, not exit code: the new
`data_snapshot_date` in `backtest_overview` and
`status:"ready"` + `latest_trade_date` = trade date in
`signal_backtest`.

## Initial seeding (local warehouse)

Seed/delta the local Bhavcopy warehouse first, then verify a
dry run. Default `--start` is `2008-01-01` (legacy Bhavcopy via
`nsearchives.nseindia.com`; the old `archives` host returns HTTP 403
pre-2016, probed 2026-12-20). Progress logs to stderr, summary JSON
to stdout. The seeder aborts after `--max-consecutive-errors`
(default 10) consecutive ingest errors and throttles error paths
too; `--allow-partial` exits 0 with errors listed when some days
ingested (still fails if zero days). Adjusted bars are rebuilt
even on partial progress. The seed also populates NIFTY50
`index_bars` from the daily `ind_close_all_DDMMYYYY.csv` file
(benchmark scaling + regime labels need it; `--skip-index` opts
out, `--index-only` seeds only the index). Pre-ISIN legacy days
(blank/absent ISIN, e.g. 2008) ingest under `LEGACY:<SYMBOL>`
keys; isolated malformed rows (DUMMY ISIN, bad OHLC) are skipped
and counted as `skipped_bad_rows` in the JSON summary instead of
rejecting the whole day (a mostly-malformed day still fails).
The lab universe is liquid EQ-series ISINs only -- Bhavcopy debt
rows (IN0... ISINs) never enter it, ranked by average turnover
over the most recent 365 calendar days (indexed single-table
query; full-history ranking is never run). Top-up seeds are
cheap: already-manifested days (equity and index) are skipped
before any HTTP call, so re-running `--start 2016-01-01` only
downloads missing days. `--force-refetch` re-downloads manifested
days and re-checks their SHA explicitly.

```bash
python3 scripts/seed_local_18y_ohlcv.py
# resume / offline / tolerant variants:
python3 scripts/seed_local_18y_ohlcv.py --start 2016-01-01
python3 scripts/seed_local_18y_ohlcv.py --source-dir /path/to/zips \
    --max-consecutive-errors 10 --allow-partial
```

```bash
python3 scripts/run_backtest_lab.py --strategy 1
```

## Publish all strategies / brokers

```bash
# One strategy, one broker (default groww)
python3 scripts/run_backtest_lab.py --strategy 1 --broker groww --publish

# All 7 strategies x all 6 brokers (groww, upstox, fyers, angel,
# zerodha, none), idempotent by summary_hash run_id
python3 scripts/run_backtest_lab.py --strategy all --all-brokers --publish
# equivalent: --all-strategies instead of --strategy all

# Local staging store instead of Turso
python3 scripts/run_backtest_lab.py --strategy all --all-brokers \
    --publish --publish-db /path/to/staging.sqlite
```

## Morning Primary / Failover

```bash
# Primary 08:52 IST — snapshots + Backtest Lab summaries 1..7
python3 scripts/morning_signal_backtest.py --runner-id junior-muse \
    --publish-lab --broker groww
# (all 6 brokers instead: --publish-lab --all-brokers)
# Snapshot-only fast run (no lab publish) is still the bare default:
#   python3 scripts/morning_signal_backtest.py --runner-id junior-muse

# Failover 09:02 IST — zero DB2 writes if Primary already published
# (--publish-lab skipped too; explicit --force-lab overrides)
python3 scripts/morning_signal_backtest.py --runner-id grok \
    --if-missing --publish-lab --broker groww

# 09:11 IST delta after scan_finalise
python3 scripts/morning_signal_backtest.py --runner-id junior-muse \
    --only-new-symbols
```

Never point any command at the archive DB (`paper_v1` /
`tradinghistory-rohithvvs`): the code refuses those URLs.
