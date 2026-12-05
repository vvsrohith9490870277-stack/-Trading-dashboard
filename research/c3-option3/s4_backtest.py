#!/usr/bin/env python3
"""Re-run strategy S4 (Dual MA Crossover, long only) for C3 Option 3.

Implements automation/paper-trading/strategy_rules.json rule "4" exactly:
  * EMA20 alpha=2/21, EMA50 alpha=2/51, first-close seed, adjust=False.
  * SMA200 = arithmetic mean of 200 closes including the current close;
    first entry eligible at index 199 (0-based) of the symbol's series.
  * Entry: current EMA20 > EMA50 AND prior EMA20 <= prior EMA50 AND
    current close > SMA200. A daily crossover EVENT, not merely a bullish
    EMA state.
  * Exit: current EMA20 < EMA50 AND prior EMA20 >= prior EMA50. No
    price / SMA exit condition.
  * Execution: signal on a completed daily close, fill at the next
    available session open; one long per symbol; entry only if flat,
    exit only if held.
  * Terminal: no forced liquidation; open positions are marked separately;
    a signal on the final bar stays pending and unfilled.
  * Costs: gross returns, zero brokerage / taxes / spread / slippage.
    Trade return % = (exit_price / entry_price - 1) * 100.
  * No sizing, no capital limits, no portfolio drawdown.

Two modes:
  * --mode tm2025: entry only if the company was a Nifty Total Market
    member on the entry SIGNAL date (date-varying membership from
    membership_segments.json). Membership is checked on the symbol in
    effect on that date.
  * --mode current692: entry only if the symbol is in the current 692
    universe (automation/paper-trading/universe.csv), applied to the whole
    history with no date variation -- the same present-day universe the
    original backtest used.

Trades are grouped by EXIT fill date year, exactly as
public/data/historical.json does ("Year/month statistics group closed
trades by exit date"). The headline numbers are for exit year 2025.

Demergers: bhavcopy closes are UNADJUSTED official closes, so a trade
held across a demerger shows the demerged value leaving the price as a
loss. Trades spanning a documented demerger date (the dummy-inclusion
events in membership_changes.json) are EXCLUDED from the headline
numbers and reported separately with their own count and mean return, so
the headline is comparable with an adjusted price series. The original
backtest's corporate-action handling is unverified
("mixed-source corporate-action adjustments"), so both the headline and
the excluded set are reported.

Price data: per-symbol CSVs from load_bhavcopy.py
(data/prices/<CANONICAL>.csv, columns date,open,high,low,close).
Symbols are canonical (Dec 2026) symbols; a position held across a
rename keeps trading under the new symbol because the series is merged.

Usage:
  python3 research/c3-option3/s4_backtest.py --mode tm2025 \
      --prices-dir research/c3-option3/data/prices \
      --out-dir research/c3-option3/out-tm2025
Run from the repo root. Stdlib only, no network, no DB.
"""

import argparse
import csv
import json
import statistics
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
SEGMENTS_PATH = HERE / "membership_segments.json"
CHANGES_PATH = HERE / "membership_changes.json"
UNIVERSE_CSV = ROOT / "automation" / "paper-trading" / "universe.csv"

YEAR = 2025  # the one year measured
EMA20_ALPHA = 2 / 21
EMA50_ALPHA = 2 / 51
WARMUP_BARS = 200  # first entry eligible at index 199

# (parent canonical symbol, demerger effective date). A trade whose entry
# fill is before the date and whose exit fill is on/after it spans the
# demerger. Dates are the dummy-inclusion dates from
# membership_changes.json; the parent is the company that demerged.
DEMERGERS = [
    ("INFIBEAM", "2024-09-11"),   # Odigma Consultancy demerged
    ("STAR", "2024-12-06"),       # Onesource Specialty Pharma demerged
    ("ITC", "2025-01-06"),        # ITC Hotels demerged
    ("SIEMENS", "2025-04-07"),    # Siemens Energy India demerged
    ("STLTECH", "2025-04-24"),    # STL Networks demerged
    ("RAYMOND", "2025-05-14"),    # Raymond Realty demerged
    ("ABFRL", "2025-05-22"),      # Aditya Birla Lifestyle Brands demerged
    ("DBREALTY", "2025-07-18"),   # Advent Hotels International demerged
    ("TMPV", "2025-10-14"),       # TML Commercial Vehicles demerged
    ("SKFINDIA", "2025-10-15"),   # SKF India (Industrial) demerged
    ("ALLCARGO", "2025-11-12"),   # Allcargo Global demerged
    ("HINDUNILVR", "2025-12-05"), # Kwality Wall's demerged
    ("VEDL", "2026-04-30"),       # Vedanta demerged businesses
    ("TRIVENI", "2026-07-22"),    # Triveni Power Transmission demerged
    ("INOXGREEN", "2026-07-28"),  # Inox Green demerged entity (dummy)
    ("HEGAM", "2026-09-07"),      # HEG graphite business demerged
]


def load_series(prices_dir):
    """{canonical symbol: [(date, open, high, low, close), ...]} sorted."""
    series = {}
    for path in sorted(Path(prices_dir).glob("*.csv")):
        symbol = path.stem
        rows = []
        with open(path, newline="", encoding="utf-8") as fh:
            for row in csv.DictReader(fh):
                rows.append((row["date"], float(row["open"]),
                             float(row["high"]), float(row["low"]),
                             float(row["close"])))
        rows.sort()
        series[symbol] = rows
    return series


def symbol_as_of(canonical, date, renames):
    """Symbol in effect on `date` for the company whose canonical
    (Dec 2026) symbol is `canonical`. A rename effective on E means the
    old symbol applies before E and the new symbol from E."""
    cur = canonical
    for rn in renames:
        if rn["new"] == cur and date < rn["effective"]:
            cur = rn["old"]
    return cur


def member_on(canonical, date, segments, renames):
    """True if the company was a Total Market member on `date`."""
    seg = next((s for s in segments
                if s["from"] <= date < s["to"]), None)
    if seg is None:
        return None  # before the earliest segment (2024-09-30)
    return symbol_as_of(canonical, date, renames) in set(seg["members"])


def spans_demerger(symbol, entry_date, exit_date):
    for parent, d in DEMERGERS:
        if symbol == parent and entry_date < d <= exit_date:
            return d
    return None


def run_symbol(symbol, bars, is_member, year=YEAR):
    """Run S4 on one symbol's series.

    bars: [(date, open, high, low, close), ...] sorted by date.
    is_member(date): True if an entry signal on `date` is eligible.
    Returns (closed_trades, open_position, diagnostics) where a closed
    trade is a dict with signal/entry/exit dates and prices, return %,
    bars held, demerger date or None.
    """
    closes = [b[4] for b in bars]
    ema20 = []
    ema50 = []
    e20 = e50 = None
    for c in closes:
        if e20 is None:
            e20 = e50 = c  # first-close seed; EMAs start equal
        else:
            e20 = EMA20_ALPHA * c + (1 - EMA20_ALPHA) * e20
            e50 = EMA50_ALPHA * c + (1 - EMA50_ALPHA) * e50
        ema20.append(e20)
        ema50.append(e50)

    sma200 = []
    window = []
    for c in closes:
        window.append(c)
        if len(window) > WARMUP_BARS:
            window.pop(0)
        sma200.append(sum(window) / len(window) if len(window) == WARMUP_BARS
                      else None)

    trades = []
    open_pos = None
    diag = {"skipped_entry_no_fill": 0, "skipped_exit_no_fill": 0,
            "signals_before_warmup": 0}
    n = len(bars)
    for i in range(n):
        if sma200[i] is None:
            continue
        date = bars[i][0]
        cross_up = (ema20[i] > ema50[i] and ema20[i - 1] <= ema50[i - 1]
                    and closes[i] > sma200[i])
        cross_down = (ema20[i] < ema50[i]
                      and ema20[i - 1] >= ema50[i - 1])
        if cross_up and open_pos is None:
            if not is_member(date):
                continue
            # Fill at the next available session open.
            if i + 1 >= n:
                diag["skipped_entry_no_fill"] += 1  # final-bar signal
                continue
            fill_date, fill_open = bars[i + 1][0], bars[i + 1][1]
            if fill_open <= 0:
                diag["skipped_entry_no_fill"] += 1
                continue
            open_pos = {"symbol": symbol, "signal_date": date,
                        "entry_date": fill_date, "entry_price": fill_open,
                        "entry_index": i + 1}
        elif cross_down and open_pos is not None:
            if i + 1 >= n:
                diag["skipped_exit_no_fill"] += 1  # final-bar signal
                continue
            fill_date, fill_open = bars[i + 1][0], bars[i + 1][1]
            if fill_open <= 0:
                diag["skipped_exit_no_fill"] += 1
                continue
            ret = (fill_open / open_pos["entry_price"] - 1) * 100
            trades.append({
                "symbol": symbol,
                "signal_date": open_pos["signal_date"],
                "entry_date": open_pos["entry_date"],
                "entry_price": open_pos["entry_price"],
                "exit_signal_date": date,
                "exit_date": fill_date,
                "exit_price": fill_open,
                "return_pct": ret,
                "bars_held": (i + 1) - open_pos["entry_index"],
                "demerger_date": spans_demerger(
                    symbol, open_pos["entry_date"], fill_date),
            })
            open_pos = None
    if open_pos is not None:
        open_pos["last_date"] = bars[-1][0]
        open_pos["last_close"] = bars[-1][4]
    return trades, open_pos, diag


def summarise(trades, year=YEAR):
    """Headline stats for closed trades whose EXIT fill date is in `year`,
    excluding demerger-spanning trades (reported separately)."""
    in_year = [t for t in trades if t["exit_date"].startswith(str(year))]
    excluded = [t for t in in_year if t["demerger_date"]]
    kept = [t for t in in_year if not t["demerger_date"]]
    rets = [t["return_pct"] for t in kept]
    out = {
        "closed_trades": len(kept),
        "win_rate_pct": (100.0 * sum(1 for r in rets if r > 0) / len(rets)
                         if rets else None),
        "mean_gross_return_pct": statistics.fmean(rets) if rets else None,
        "median_gross_return_pct": statistics.median(rets) if rets else None,
        "wins": sum(1 for r in rets if r > 0),
        "losses": sum(1 for r in rets if r <= 0),
        "excluded_demerger_spanning": {
            "closed_trades": len(excluded),
            "mean_gross_return_pct":
                statistics.fmean([t["return_pct"] for t in excluded])
                if excluded else None,
            "symbols": sorted({t["symbol"] for t in excluded}),
        },
    }
    return out


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--mode", choices=["tm2025", "current692"],
                    required=True)
    ap.add_argument("--prices-dir", required=True)
    ap.add_argument("--out-dir", required=True)
    args = ap.parse_args()

    changes = json.loads(CHANGES_PATH.read_text())
    renames = changes["renames"]
    segments = []
    if SEGMENTS_PATH.exists():
        segments = json.loads(SEGMENTS_PATH.read_text())["segments"]
    universe = set()
    with open(UNIVERSE_CSV, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            universe.add(row["Symbol"].strip())

    series = load_series(args.prices_dir)
    if not series:
        print(f"no price files in {args.prices_dir}", file=sys.stderr)
        return 1
    print(f"symbols with price data: {len(series)}")

    all_trades = []
    open_positions = []
    diag = {"symbols_run": 0, "symbols_no_member_check": 0,
            "skipped_entry_no_fill": 0, "skipped_exit_no_fill": 0,
            "entries_before_2024_09_30": 0}
    for symbol in sorted(series):
        bars = series[symbol]
        if args.mode == "tm2025":
            def is_member(date, _s=symbol):
                m = member_on(_s, date, segments, renames)
                if m is None:
                    # Before the earliest segment (2024-09-30): use the
                    # earliest segment as a proxy, and count it.
                    diag["symbols_no_member_check"] += 1
                    seg = segments[0]
                    return symbol_as_of(_s, date, renames) in set(
                        seg["members"])
                return m
        else:
            def is_member(date, _s=symbol):
                return _s in universe
        trades, open_pos, d = run_symbol(symbol, bars, is_member)
        diag["symbols_run"] += 1
        diag["skipped_entry_no_fill"] += d["skipped_entry_no_fill"]
        diag["skipped_exit_no_fill"] += d["skipped_exit_no_fill"]
        for t in trades:
            if t["exit_date"].startswith(str(YEAR)) \
                    and t["entry_date"] < "2024-09-30":
                diag["entries_before_2024_09_30"] += 1
        all_trades.extend(trades)
        if open_pos is not None and open_pos["entry_date"] <= f"{YEAR}-12-31":
            open_positions.append(open_pos)

    stats = summarise(all_trades)
    # Hold-period distribution of the 2025 exits (kept trades).
    kept_2025 = [t for t in all_trades
                 if t["exit_date"].startswith(str(YEAR))
                 and not t["demerger_date"]]
    holds = sorted(t["bars_held"] for t in kept_2025)
    stats["hold_bars_2025"] = {
        "median": statistics.median(holds) if holds else None,
        "p90": holds[int(0.9 * (len(holds) - 1))] if holds else None,
        "over_180_bars": sum(1 for h in holds if h > 180),
    }
    stats["open_positions_at_2025_12_31"] = len(open_positions)
    stats["total_closed_trades_all_years"] = len(all_trades)
    stats["diagnostics"] = diag

    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)
    summary = {
        "definitions": {
            "strategy": "S4 Dual MA Crossover, long only "
                        "(strategy_rules.json rule 4)",
            "mode": args.mode,
            "mode_definition": (
                "tm2025: entry only if the company was a Nifty Total "
                "Market member on the entry signal date (date-varying "
                "membership, membership_segments.json)"
                if args.mode == "tm2025" else
                "current692: entry only if the symbol is in the current "
                "692 universe (universe.csv), applied to the whole "
                "history with no date variation"),
            "year": YEAR,
            "grouping": "closed trades grouped by EXIT fill date year, "
                        "as in historical.json",
            "return": "gross return % = (exit_price / entry_price - 1) "
                      "* 100; zero brokerage / taxes / spread / slippage",
            "execution": "signal on a completed daily close, fill at the "
                         "next session open; one long per symbol",
            "price_data": "NSE bhavcopy official closes (unadjusted), "
                          "loaded by load_bhavcopy.py; EQ series first",
            "warmup": "first entry eligible at index 199 (200 closes); "
                      "series starts 2023-07-03, so the earliest entries "
                      "are ~2024-04; trades entered before ~2024-04 are "
                      "not in this run",
            "demerger_rule": "trades spanning a documented demerger date "
                             "are excluded from the headline and reported "
                             "separately (see excluded_demerger_spanning)",
        },
        "year_2025": stats,
    }
    (out_dir / "summary.json").write_text(
        json.dumps(summary, indent=2) + "\n")
    with open(out_dir / "trades.csv", "w", newline="",
              encoding="utf-8") as fh:
        w = csv.writer(fh)
        w.writerow(["symbol", "signal_date", "entry_date", "entry_price",
                    "exit_signal_date", "exit_date", "exit_price",
                    "return_pct", "bars_held", "demerger_date"])
        for t in sorted(all_trades,
                        key=lambda x: (x["exit_date"], x["symbol"])):
            w.writerow([t["symbol"], t["signal_date"], t["entry_date"],
                        t["entry_price"], t["exit_signal_date"],
                        t["exit_date"], t["exit_price"],
                        f"{t['return_pct']:.4f}", t["bars_held"],
                        t["demerger_date"] or ""])
    print(json.dumps(stats, indent=2))
    print(f"wrote {out_dir / 'summary.json'} and {out_dir / 'trades.csv'}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
