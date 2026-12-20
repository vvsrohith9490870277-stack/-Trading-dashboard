#!/usr/bin/env python3
"""Post-1-Jan replay scorecard CLI: Track A vs S15K-A/B/C + combined (SM-6).

Usage:
  python3 scripts/replay_swing15k_vs_track_a.py --fixture-smoke \
      --out-json /tmp/scorecard.json --out-md /tmp/scorecard.md
  python3 scripts/replay_swing15k_vs_track_a.py --db <export.sqlite> \
      --start 2027-01-01 --end 2027-03-31 --broker all --slippage-bps 15 \
      --out-json scorecard.json --out-md scorecard.md

``--db`` is opened READ-ONLY (SQLite ``mode=ro``) and never written.
Expected export tables (either or both; missing tables are reported, not
invented):
  * ``swing15k_shadow_trades`` -- SM-8 contract columns (strategy_id,
    entry_date, exit_date, entry_price, exit_price, qty, gross_pnl_inr,
    r_multiple).  Entry regime is joined from ``swing15k_shadow_runs``
    on entry_date = run_date when that table exists.
  * ``track_a_trades`` -- exported Track A closed trades with columns
    entry_date, exit_date, entry_price, exit_price, qty and optional
    gross_pnl_inr, r_multiple, regime.  Until Grok's 1-Jan export defines
    this table, Track A is reported as unavailable rather than guessed.

Trades must carry unslipped prices: the scorecard applies broker charges
and ``--slippage-bps`` itself (see research/swing_15k/scorecard.py).
``--fixture-smoke`` runs synthetic fixture bars through the SM-4 replay
and stamps every output FIXTURE SMOKE ONLY -- NOT REAL HISTORY PROOF.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from research.swing_15k.indicators import Bar  # noqa: E402
from research.swing_15k.replay import replay  # noqa: E402
from research.swing_15k.scorecard import (BROKER_PRESETS,  # noqa: E402
                                          normalise_broker, scorecard)

FIXTURE_STAMP = "FIXTURE SMOKE ONLY — NOT REAL HISTORY PROOF"
STRATEGIES = ("S15K-A", "S15K-B", "S15K-C")


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _rows(conn, sql, params):
    conn.row_factory = sqlite3.Row
    return [dict(r) for r in conn.execute(sql, params)]


def load_db_trades(db_path, start=None, end=None):
    """Return ({strategy: [trades]}, notes).  Read-only; no writes ever."""
    conn = sqlite3.connect(f"file:{db_path}?mode=ro", uri=True)
    try:
        groups, notes = {}, []
        date_filter, params = "", []
        if start:
            date_filter += " AND entry_date >= ?"
            params.append(start)
        if end:
            date_filter += " AND entry_date <= ?"
            params.append(end)
        if _table_exists(conn, "swing15k_shadow_trades"):
            regime_join = ""
            regime_expr = "NULL AS regime"
            if _table_exists(conn, "swing15k_shadow_runs"):
                regime_join = (" LEFT JOIN swing15k_shadow_runs r"
                               " ON r.run_date = t.entry_date")
                regime_expr = "r.regime AS regime"
            rows = _rows(conn, f"""
                SELECT t.strategy_id AS strategy, t.symbol, t.entry_date,
                       t.exit_date, t.entry_price AS entry,
                       t.exit_price AS exit, t.qty,
                       t.gross_pnl_inr AS gross_pnl, t.r_multiple,
                       {regime_expr}
                FROM swing15k_shadow_trades t{regime_join}
                WHERE 1=1{date_filter.replace('entry_date', 't.entry_date')}
                ORDER BY t.exit_date""", params)
            for row in rows:
                groups.setdefault(row.pop("strategy") or "UNKNOWN",
                                  []).append(row)
            for strategy in STRATEGIES:
                groups.setdefault(strategy, [])
        else:
            notes.append("swing15k_shadow_trades table absent: no S15K "
                         "trades loaded")
            for strategy in STRATEGIES:
                groups[strategy] = []
        if _table_exists(conn, "track_a_trades"):
            groups["TRACK_A"] = _rows(conn, f"""
                SELECT entry_date, exit_date, entry_price AS entry,
                       exit_price AS exit, qty,
                       gross_pnl_inr AS gross_pnl, r_multiple, regime
                FROM track_a_trades WHERE 1=1{date_filter}
                ORDER BY exit_date""", params)
        else:
            notes.append("track_a_trades table absent: Track A unavailable "
                         "until the 1-Jan export defines it")
        return groups, notes
    finally:
        conn.close()


def fixture_groups():
    """Synthetic rising bars + signals through the real SM-4 replay."""
    dates = [f"2027-01-{day:02d}" for day in range(1, 29)] + \
            [f"2027-02-{day:02d}" for day in range(1, 13)]
    bars_by_symbol, signals = {}, []
    guard = {"in_nifty500_pit": True, "series": "EQ",
             "adv_inr": 50_00_00_000, "atr_pct": 2.0,
             "earnings_week": False}
    plan = [("FIXA", "S15K-A", "Bank", 2), ("FIXB", "S15K-B", "IT", 12),
            ("FIXC", "S15K-C", "Pharma", 22), ("FIXD", "S15K-A", "Auto", 22)]
    for symbol, strategy, sector, signal_idx in plan:
        closes = [100.0 + 0.6 * i for i in range(len(dates))]
        bars_by_symbol[symbol] = [
            Bar(dates[i], c - 0.2, c + 0.5, c - 0.5, c, 1_000_000)
            for i, c in enumerate(closes)]
        reference = closes[signal_idx]
        signals.append({
            "date": dates[signal_idx], "symbol": symbol, "sector": sector,
            "strategy": strategy, "score": 85.0,
            "reference_price": reference, "max_entry": reference * 1.015,
            "raw_stop": reference * 0.95, "target": reference * 1.12,
            "atr": 2.0, "regime": "bull", "prev_close": reference,
            "close": reference, **guard})
    # Unslipped fills: scorecard applies charges + slippage itself.
    result = replay(bars_by_symbol, signals, broker="groww_angel",
                    slippage_bps=0)
    groups = {strategy: [] for strategy in STRATEGIES}
    for trade in result["trades"]:
        groups[trade["strategy"]].append({**trade, "regime": "BULL"})
    # Synthetic Track A fixture trades (mechanics only, stamped as such).
    groups["TRACK_A"] = [
        {"symbol": "FIXTA", "entry_date": "2027-01-04",
         "exit_date": "2027-01-18", "entry": 200.0, "exit": 210.0,
         "qty": 20, "regime": "BULL", "r_multiple": 0.8},
        {"symbol": "FIXTB", "entry_date": "2027-01-20",
         "exit_date": "2027-02-03", "entry": 150.0, "exit": 144.0,
         "qty": 25, "regime": "PULLBACK", "r_multiple": -0.6},
    ]
    return groups, [FIXTURE_STAMP,
                    f"fixture replay skipped: {result['skipped']}"]


def render_markdown(report):
    lines = ["# Swing 15k vs Track A — Go-Live Scorecard", ""]
    if report.get("stamp"):
        lines += [f"**{report['stamp']}**", ""]
    lines += [f"- Slippage: {report['slippage_bps']} bps",
              f"- Starting capital: ₹{report['starting_capital_inr']:,.0f}",
              f"- Window: {report.get('start') or 'all'} to "
              f"{report.get('end') or 'all'}", ""]
    for note in report.get("notes", []):
        lines.append(f"- Note: {note}")
    if report.get("notes"):
        lines.append("")
    lines += ["| Strategy | Broker | Trades | Net ₹ | Net % | CAGR % | "
              "Sharpe | Sortino | Calmar | Max DD ₹ | Win % | PF | "
              "Expectancy ₹ | Expectancy R | Avg hold d | Turnover ₹ | "
              "Charge drag % gross profit | Bootstrap p95 DD ₹ | Verdict |",
              "|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|---|"
              "---|---|---|"]
    for strategy, by_broker in report["scorecard"].items():
        for broker, entry in by_broker.items():
            m, verdict = entry["metrics"], entry["go_live"]
            def fmt(value, suffix=""):
                return "—" if value is None else f"{value}{suffix}"
            lines.append(
                f"| {strategy} | {broker} | {m['closed_trades']} | "
                f"{m['net_pnl_inr']} | {m['net_pnl_pct']} | "
                f"{fmt(m['cagr_pct'])} | {fmt(m['sharpe_annualised'])} | "
                f"{fmt(m['sortino_annualised'])} | {fmt(m['calmar'])} | "
                f"{m['max_drawdown_inr']} | {m['win_rate_pct']} | "
                f"{fmt(m['profit_factor'])} | {m['expectancy_inr']} | "
                f"{fmt(m['expectancy_r'])} | {m['avg_holding_days']} | "
                f"{m['total_turnover_inr']} | "
                f"{fmt(m['charge_drag_pct_of_gross_profit'])} | "
                f"{entry['bootstrap_drawdown']['p95_max_drawdown_inr']} | "
                f"{verdict['verdict']}"
                + (f" ({', '.join(verdict['reasons'])})"
                   if verdict["reasons"] else "") + " |")
    lines += ["", "## Regime slices (net ₹ / trades)", ""]
    for strategy, by_broker in report["scorecard"].items():
        for broker, entry in by_broker.items():
            slices = ", ".join(
                f"{regime}: ₹{m['net_pnl_inr']} / {m['closed_trades']}"
                for regime, m in entry["regimes"].items()) or "no trades"
            lines.append(f"- {strategy} ({broker}): {slices}")
    lines += ["", "Go-live gates: (1) net > 0 after charges + slippage; "
              "(2) max DD < ₹1,500; (3) charge drag < 25% of gross "
              "profit; (4) zero BEAR/CHOPPY entries; (5) ≥15 closed "
              "trades (else INSUFFICIENT_SAMPLE).",
              "Sharpe/Sortino use the supplied daily equity series when "
              "present; otherwise a derived per-trade step curve "
              "(equity_source in JSON) -- not daily, do not compare.", ""]
    return "\n".join(lines)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", help="read-only SQLite export path")
    parser.add_argument("--fixture-smoke", action="store_true")
    parser.add_argument("--start")
    parser.add_argument("--end")
    parser.add_argument("--broker", default="all",
                        choices=["groww", "angel", "fyers", "upstox", "all"])
    parser.add_argument("--slippage-bps", type=float, default=15.0)
    parser.add_argument("--starting-capital", type=float, default=15_000.0)
    parser.add_argument("--out-json")
    parser.add_argument("--out-md")
    args = parser.parse_args(argv)
    if bool(args.db) == bool(args.fixture_smoke):
        parser.error("pass exactly one of --db or --fixture-smoke")
    if args.fixture_smoke:
        groups, notes = fixture_groups()
        stamp = FIXTURE_STAMP
    else:
        if not Path(args.db).exists():
            parser.error(f"--db file not found: {args.db}")
        groups, notes = load_db_trades(args.db, args.start, args.end)
        stamp = None
    brokers = BROKER_PRESETS if args.broker == "all" \
        else (normalise_broker(args.broker),)
    report = {
        "stamp": stamp, "notes": notes, "start": args.start,
        "end": args.end, "slippage_bps": args.slippage_bps,
        "starting_capital_inr": args.starting_capital,
        "scorecard": scorecard(groups, brokers=brokers,
                               starting_capital=args.starting_capital,
                               slippage_bps=args.slippage_bps),
    }
    if args.out_json:
        Path(args.out_json).write_text(
            json.dumps(report, indent=2, sort_keys=True) + "\n")
    markdown = render_markdown(report)
    if args.out_md:
        Path(args.out_md).write_text(markdown)
    print(markdown)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
