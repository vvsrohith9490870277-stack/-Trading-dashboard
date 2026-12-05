#!/usr/bin/env python3
"""Load NSE bhavcopy zips into per-symbol OHLC CSVs for C3 Option 3.

Reads the zips downloaded by live/bhavcopy_backfill.py in --probe mode
(scratch dir, never ingested to Turso) and writes one CSV per canonical
symbol: research/c3-option3/data/prices/<CANONICAL>.csv with columns
date,open,high,low,close.

- UDiFF files (udiff-YYYY-MM-DD.csv.zip, from 2024-07-08): columns
  TradDt, TckrSymb, SctySrs, OpnPric, HghPric, LwPric, ClsPric.
- Legacy CM files (cmDDMMMYYYYbhav.csv.zip, before 2024-07-08): columns
  SYMBOL, SERIES, OPEN, HIGH, LOW, CLOSE, TIMESTAMP.
- Only FinInstrmTp=STK (UDiFF) rows; series priority EQ, then BE, then BZ
  (a symbol that moves series keeps one row per date, EQ first).
- Only symbols in the wanted set (membership segments + current 692
  universe) are written; everything else is skipped.
- Renames are merged under the canonical (Dec 2026) symbol: rows filed
  under the old symbol before the rename date and under the new symbol
  after it land in the same file. Rename dates come from
  membership_changes.json.
- Zero-OHLC rows (open/high/low/close all 0) are dropped and counted:
  a zero open cannot fill a trade and a zero close corrupts the EMAs.
  (The original backtest kept such bars except in S7; this run drops them
  and reports how many, per symbol.)
- Output is sorted by date, one row per date; duplicate dates (same symbol
  in two series) are resolved by the series priority above.

Usage:
  python3 research/c3-option3/load_bhavcopy.py \
      --scratch-dir /tmp/option3-bhavcopy --out-dir research/c3-option3/data/prices
Run from the repo root. Stdlib only, no network, no DB.
"""

import argparse
import csv
import json
import sys
import zipfile
from collections import defaultdict
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent
CHANGES_PATH = HERE / "membership_changes.json"
SEGMENTS_PATH = HERE / "membership_segments.json"
UNIVERSE_CSV = ROOT / "automation" / "paper-trading" / "universe.csv"

SERIES_PRIORITY = {"EQ": 0, "BE": 1, "BZ": 2}


def wanted_symbols():
    """Every symbol the S4 runs can need: all membership segments plus the
    current 692 universe, canonicalised to Dec 2026 symbols."""
    changes = json.loads(CHANGES_PATH.read_text())
    renames = changes["renames"]
    symbols = set()
    if SEGMENTS_PATH.exists():
        segs = json.loads(SEGMENTS_PATH.read_text())
        for seg in segs["segments"]:
            symbols |= set(seg["members"])
    else:
        # Segments not built yet: fall back to the change lists.
        for ch in changes["changes"]:
            symbols |= set(ch["in"]) | set(ch["out"])
    with open(UNIVERSE_CSV, newline="", encoding="utf-8") as fh:
        for row in csv.DictReader(fh):
            symbols.add(row["Symbol"].strip())
    # Canonicalise: old symbol -> new symbol (renames apply forward).
    canon = {}
    for rn in renames:
        canon[rn["old"]] = rn["new"]
    out = set()
    for s in symbols:
        while s in canon:
            s = canon[s]
        out.add(s)
    return out, renames


def rename_map(renames):
    """old symbol -> (effective date, new symbol)."""
    return {rn["old"]: (rn["effective"], rn["new"]) for rn in renames}


def canonical(symbol, renames):
    """Map a filed symbol to the canonical (Dec 2026) symbol by following
    the rename chain. The rename date does not matter here: a row filed
    under the old symbol belongs to the same company whatever its date,
    and rows filed under the new symbol are already canonical."""
    cur = symbol
    for _ in range(5):
        nxt = renames.get(cur)
        if nxt is None:
            return cur
        cur = nxt[1]
    return cur


def parse_udiff(path):
    """Yield (date, symbol, series, open, high, low, close)."""
    with zipfile.ZipFile(path) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", errors="replace").splitlines()
    reader = csv.DictReader(text)
    for row in reader:
        if row.get("FinInstrmTp") != "STK":
            continue
        series = (row.get("SctySrs") or "").strip()
        if series not in SERIES_PRIORITY:
            continue
        yield (row["TradDt"].strip(), row["TckrSymb"].strip(), series,
               row["OpnPric"], row["HghPric"], row["LwPric"],
               row["ClsPric"])


def parse_legacy_cm(path):
    """Yield (date, symbol, series, open, high, low, close)."""
    with zipfile.ZipFile(path) as z:
        name = z.namelist()[0]
        text = z.read(name).decode("utf-8", errors="replace").splitlines()
    reader = csv.DictReader(text)
    months = {"JAN": "01", "FEB": "02", "MAR": "03", "APR": "04",
              "MAY": "05", "JUN": "06", "JUL": "07", "AUG": "08",
              "SEP": "09", "OCT": "10", "NOV": "11", "DEC": "12"}
    for row in reader:
        series = (row.get("SERIES") or "").strip()
        if series not in SERIES_PRIORITY:
            continue
        ts = (row.get("TIMESTAMP") or "").strip()  # 03-JUL-2023
        try:
            dd, mon, yyyy = ts.split("-")
            date = f"{yyyy}-{months[mon.upper()]}-{dd}"
        except (ValueError, KeyError):
            continue
        yield (date, row["SYMBOL"].strip(), series,
               row["OPEN"], row["HIGH"], row["LOW"], row["CLOSE"])


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--scratch-dir", required=True,
                    help="dir holding the bhavcopy zips from --probe")
    ap.add_argument("--out-dir", required=True,
                    help="dir to write per-symbol CSVs into")
    args = ap.parse_args()
    scratch = Path(args.scratch_dir)
    out_dir = Path(args.out_dir)
    out_dir.mkdir(parents=True, exist_ok=True)

    wanted, renames_list = wanted_symbols()
    renames = rename_map(renames_list)
    print(f"wanted symbols: {len(wanted)}")

    # rows[canonical][date] = (priority, open, high, low, close)
    rows = defaultdict(dict)
    zero_dropped = defaultdict(int)
    zips = sorted(scratch.glob("*.zip"))
    if not zips:
        print(f"no zips in {scratch}; nothing to do", file=sys.stderr)
        return 1
    for zpath in zips:
        if zpath.name.startswith("udiff-"):
            parsed = parse_udiff(zpath)
        elif zpath.name.startswith("cm"):
            parsed = parse_legacy_cm(zpath)
        else:
            print(f"skip unknown file {zpath.name}", file=sys.stderr)
            continue
        for date, symbol, series, o, h, l, c in parsed:
            try:
                o, h, l, c = float(o), float(h), float(l), float(c)
            except (TypeError, ValueError):
                continue
            if o == 0 and h == 0 and l == 0 and c == 0:
                zero_dropped[symbol] += 1
                continue
            canon = canonical(symbol, renames)
            if canon not in wanted:
                continue
            prio = SERIES_PRIORITY[series]
            cur = rows[canon].get(date)
            if cur is None or prio < cur[0]:
                rows[canon][date] = (prio, o, h, l, c)

    written = 0
    for symbol in sorted(rows):
        path = out_dir / f"{symbol}.csv"
        with open(path, "w", newline="", encoding="utf-8") as fh:
            w = csv.writer(fh)
            w.writerow(["date", "open", "high", "low", "close"])
            for date in sorted(rows[symbol]):
                _, o, h, l, c = rows[symbol][date]
                w.writerow([date, f"{o:.2f}", f"{h:.2f}", f"{l:.2f}",
                            f"{c:.2f}"])
        written += 1
    missing = sorted(wanted - set(rows))
    print(f"zips read: {len(zips)}")
    print(f"symbols written: {written} (of {len(wanted)} wanted)")
    print(f"symbols with no price data: {len(missing)}")
    if missing:
        print("  " + ", ".join(missing[:50]))
    if zero_dropped:
        total = sum(zero_dropped.values())
        print(f"zero-OHLC rows dropped: {total} "
              f"across {len(zero_dropped)} symbols")
        worst = sorted(zero_dropped.items(), key=lambda kv: -kv[1])[:10]
        print("  worst: " + ", ".join(f"{s}:{n}" for s, n in worst))
    return 0


if __name__ == "__main__":
    sys.exit(main())
