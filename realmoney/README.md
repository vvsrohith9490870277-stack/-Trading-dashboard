# realmoney/ — read-only real-money layer

Implements the VVS-approved 12-point real-money rules
(`docs/real-money/` on `research/prereg-go-no-go-2jan`) as offline,
read-only Python tools. Nothing here places broker orders, writes
to any database (paper_v1 / DB1 / trading-paper-v2), scrapes NSE
live, or changes the paper engine, strategy, prefilter, entries or
exits. Missing data is flagged `UNVERIFIED`/`UNKNOWN`, never
silently passed.

| Module | Rule | What it does |
|---|---|---|
| `no_trade_gate.py` | 7 | GO / NO_TRADE for a session, data known by 09:00 IST only |
| `exit_risk_filter.py` | 8 | Reject ASM/GSM, T2T/BE, circuit-prone, illiquid, results/ex-date soon; Budget day warning |
| `fill_log.py` | 11 | Manual real-fill CSV (`data/fill_log.csv`, gitignored) + slippage / paper-vs-real summary, 0.5% gap limit |
| `go_no_go.py` | 1+3 | Pre-registered GO/NO_GO (bootstrap CI, FD + Nifty, backtest range) + cost-hurdle table |
| `shadow_tracker.py` | 6+4+9 | Replay paper ledger under staged plan: Rs150-200 risk, Rs750 pause, Rs300 open-risk cap, stock 2 after 10-15 clean trades + ≤0.5% fill gap |
| `evening_report.py` | — | One JSON report combining all of the above (N6 Render job) |

Each module exposes a pure function taking a connection (sqlite3 or
`live/ro_client.TursoRO`) or fixture rows plus a date, returning a
dict with a `dashboard_summary`, and a CLI printing JSON. Thresholds
live in `config.json`. Charge rates are read only from
`automation/paper-trading/charge_rates.json`.

Tests (offline, fixtures only):

```bash
TZ=Asia/Kolkata python3 -m unittest discover -s realmoney/tests -p "test_*.py"
TZ=UTC python3 -m unittest discover -s realmoney/tests -p "test_*.py"
```
