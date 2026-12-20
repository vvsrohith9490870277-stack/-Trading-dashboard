# W54 Backtest Lab runbook (Senior Muse)

Local SQLite warehouse only for historical bars (0 Turso bar reads).
Publishing writes compact summary rows only (`backtest_runs`,
`backtest_windows`, `backtest_equity_monthly`); trades stay local.
Dry-run is the default everywhere; nothing publishes without
`--publish` (lab) / `--publish-lab` (morning).

## Initial seeding (local warehouse)

Seed/delta the local Bhavcopy warehouse first (see
`research/backtest_lab/bhavcopy_ingest.py` CLI), then verify a
dry run:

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
