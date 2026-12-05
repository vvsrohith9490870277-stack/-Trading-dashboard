#!/usr/bin/env python3
"""Build Nifty Total Market membership segments for C3 Option 3.

Walks back from the NSE-published current constituent lists downloaded
2026-12-04 (Nifty 500 + Nifty Microcap 250 = Nifty Total Market, 752 symbols),
undoing every dated change in research/c3-option3/membership_changes.json in
reverse date order.

A change effective on date D means: for dates >= D the 'in' symbols are
members and the 'out' symbols are not; for dates < D it is the other way
round. Undoing a change therefore means: current = (current - in) | out.

Output: research/c3-option3/membership_segments.json
  { "segments": [ {"from": "2024-09-30", "to": "2025-03-10",
                   "members": [...sorted...]}, ... ],
    "anchor": {...}, "renames": [...], "validation": {...} }

Validation (fails loudly if any check breaks):
  * anchor: 501 Nifty 500 + 251 Microcap 250, no overlap, 752 total.
  * every segment has 745-760 members (Nifty Total Market is ~750).
  * at each undo, every 'in' symbol is present (it entered on that date) and
    every 'out' symbol is absent (it left on that date); at each rename undo
    the new symbol is present and the old one absent. A violation means a
    transcription error, a missed change, or a rename not handled.
  * the Mar 2025 and Sep 2025 segment transitions match the review lists
    exactly (57/57 and 34/34 after the documented revocations).

Usage:  python3 research/c3-option3/build_membership.py
Run from the repo root. Stdlib only, no network, no DB.
"""

import csv
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent.parent  # repo root
CHANGES_PATH = HERE / "membership_changes.json"
SEGMENTS_PATH = HERE / "membership_segments.json"
HISTORICAL_JSON = ROOT / "public" / "data" / "historical.json"

MIN_SIZE, MAX_SIZE = 745, 760


def load_anchor(changes):
    """Current constituent lists, as downloaded 2026-12-04.

    Dummy symbols (DUMMY*) are stripped: they are not tradeable stocks
    (they sit at zero price until the demerged entity lists) and can never
    produce an S4 trade. On 2026-12-04 the lists carry one dummy,
    DUMMYINXGN (Dummy Inox Green Ltd., demerged from Inox Green Energy
    Services; NSE Indices release ind_prs28072026_1, July 2026)."""
    symbols = set()
    per_file = {}
    dummies = []
    for src in changes["anchor"]["sources"]:
        path = HERE / src["file"]
        with open(path, newline="", encoding="utf-8") as fh:
            rows = list(csv.DictReader(fh))
        got = {r["Symbol"].strip() for r in rows}
        per_file[src["file"]] = len(got)
        if len(got) != src["rows"]:
            raise SystemExit(
                f"{src['file']}: expected {src['rows']} symbols, got {len(got)}")
        if symbols & got:
            raise SystemExit(f"{src['file']}: overlaps the other list")
        symbols |= got
    dummies = sorted(s for s in symbols if s.startswith("DUMMY"))
    symbols -= set(dummies)
    total = changes["anchor"]["total_market_symbols"]
    if len(symbols) + len(dummies) != total:
        raise SystemExit(
            f"anchor: expected {total} rows, got "
            f"{len(symbols) + len(dummies)}")
    return symbols, per_file, dummies


def build_segments(changes, anchor):
    """Walk back from the anchor, returning segments newest-first.

    Events are grouped by effective date and applied in reverse date order.
    A membership change undoes as: current = (current - in) | out.
    A rename undoes as: current = (current - new) | old.
    """
    events = {}  # date -> {"changes": [...], "renames": [...]}
    for ch in changes["changes"]:
        events.setdefault(ch["effective"], {"changes": [], "renames": []})
        events[ch["effective"]]["changes"].append(ch)
    for rn in changes["renames"]:
        events.setdefault(rn["effective"], {"changes": [], "renames": []})
        events[rn["effective"]]["renames"].append(rn)

    current = set(anchor)
    segments = []  # (from, to, members) newest first
    checks = []
    upper = "2026-12-04"  # anchor date; the anchor covers [2026-12-04, ...)
    for date in sorted(events, reverse=True):
        # `current` is the set valid on [date, upper): record it BEFORE
        # undoing the events of `date` (they are valid only from `date`).
        segments.append({"from": date, "to": upper,
                         "members": sorted(current)})
        ev = events[date]
        for ch in ev["changes"]:
            ins = set(ch["in"])
            outs = set(ch["out"])
            missing_in = sorted(ins - current)
            present_out = sorted(outs & current)
            if missing_in:
                raise SystemExit(
                    f"{date}: 'in' symbol(s) not in the set at undo time: "
                    f"{missing_in} (transcription error, missed change or "
                    f"rename not handled; source {ch['source']})")
            if present_out:
                raise SystemExit(
                    f"{date}: 'out' symbol(s) still in the set at undo time: "
                    f"{present_out} (transcription error, missed change or "
                    f"rename not handled; source {ch['source']})")
            current = (current - ins) | outs
        for rn in ev["renames"]:
            if rn["new"] not in current:
                raise SystemExit(
                    f"{date}: renamed-to symbol {rn['new']} not in the set "
                    f"at undo time (missed change or rename not handled; "
                    f"source {rn['source']})")
            if rn["old"] in current:
                raise SystemExit(
                    f"{date}: renamed-from symbol {rn['old']} already in "
                    f"the set at undo time (missed change or rename not "
                    f"handled; source {rn['source']})")
            current = (current - {rn["new"]}) | {rn["old"]}
        checks.append({"effective": date, "size_after_undo": len(current),
                       "changes": len(ev["changes"]),
                       "renames": len(ev["renames"])})
        upper = date
    # Earliest segment: from the first event back to the Sep 2024 review.
    segments.append({"from": "2024-09-30", "to": upper,
                     "members": sorted(current)})
    segments.reverse()
    return segments, checks


def validate(segments, checks):
    """Size and transition checks on the finished segments."""
    changes = json.loads(CHANGES_PATH.read_text())
    problems = []
    for seg in segments:
        n = len(seg["members"])
        if not (MIN_SIZE <= n <= MAX_SIZE):
            problems.append(
                f"segment {seg['from']}..{seg['to']}: {n} members "
                f"(outside {MIN_SIZE}-{MAX_SIZE})")
    # Consecutive segments must differ by exactly the event(s) at the
    # boundary (one date can carry two changes, e.g. 2026-07-22, or a
    # change and a rename, e.g. 2025-10-14).
    for prev, nxt in zip(segments, segments[1:]):
        if prev["to"] != nxt["from"]:
            problems.append(
                f"gap/overlap between {prev['from']}..{prev['to']} and "
                f"{nxt['from']}..{nxt['to']}")
        left = set(prev["members"]) - set(nxt["members"])
        entered = set(nxt["members"]) - set(prev["members"])
        day_changes = [c for c in changes["changes"]
                       if c["effective"] == nxt["from"]]
        day_renames = [r for r in changes["renames"]
                       if r["effective"] == nxt["from"]]
        # Forward across the boundary: change 'out' symbols leave and
        # 'in' symbols enter; for a rename the OLD symbol leaves and the
        # NEW symbol enters.
        expect_out = set().union(
            *(set(c["out"]) for c in day_changes),
            *(set([r["old"]]) for r in day_renames)) if (day_changes or day_renames) else set()
        expect_in = set().union(
            *(set(c["in"]) for c in day_changes),
            *(set([r["new"]]) for r in day_renames)) if (day_changes or day_renames) else set()
        if left != expect_out or entered != expect_in:
            problems.append(
                f"boundary {nxt['from']}: left {sorted(left)} (expected "
                f"{sorted(expect_out)}), entered {sorted(entered)} "
                f"(expected {sorted(expect_in)})")
    return problems


def compare_with_751(segments):
    """Reconcile the 2026-11-06 segment with the 751 screens in
    public/data/historical.json. The 751 screens are known to be stale
    (they still carry INFIBEAM / TATAMOTORS and lack PFIZER), so this is a
    diagnostic, not a hard check: it reports the diff so a human can see
    whether it is only the known stale names."""
    if not HISTORICAL_JSON.exists():
        return {"note": "public/data/historical.json not found; skipped"}
    data = json.loads(HISTORICAL_JSON.read_text())
    s4 = next(s for s in data["strategies"] if s["id"] == 4)
    screens = set()
    for row in s4.get("screens", []):
        screens.add(row["symbol"].replace("-EQ", ""))
    seg = next(s for s in segments if s["from"] <= "2026-11-06" < s["to"])
    mine = set(seg["members"])
    return {
        "segment": f"{seg['from']}..{seg['to']}",
        "segment_size": len(mine),
        "screens_size": len(screens),
        "in_segment_not_in_screens": sorted(mine - screens),
        "in_screens_not_in_segment": sorted(screens - mine),
    }


def main():
    changes = json.loads(CHANGES_PATH.read_text())
    anchor, per_file, dummies = load_anchor(changes)
    segments, checks = build_segments(changes, anchor)
    problems = validate(segments, checks)

    out = {
        "title": "Nifty Total Market membership segments, "
                 "2024-09-30 to 2026-12-04 (C3 Option 3)",
        "anchor": changes["anchor"],
        "anchor_dummies_stripped": dummies,
        "renames": changes["renames"],
        "method": changes["method"],
        "limits": changes["limits"],
        "segments": segments,
        "validation": {
            "anchor_files": per_file,
            "anchor_tradeable_symbols": len(anchor),
            "segment_sizes": {f"{s['from']}..{s['to']}": len(s["members"])
                              for s in segments},
            "problems": problems,
            "screens_751_reconciliation": compare_with_751(segments),
        },
    }
    SEGMENTS_PATH.write_text(json.dumps(out, indent=2) + "\n")

    print(f"anchor: {len(anchor)} tradeable symbols "
          f"({per_file}); dummies stripped: {dummies}")
    for s in segments:
        print(f"  {s['from']}..{s['to']}: {len(s['members'])} members")
    print(f"segments written: {SEGMENTS_PATH}")
    if problems:
        print("VALIDATION PROBLEMS:")
        for p in problems:
            print("  -", p)
        return 1
    print("validation: OK (sizes 745-760, boundaries match the changes)")
    rec = out["validation"]["screens_751_reconciliation"]
    if "in_segment_not_in_screens" in rec:
        print(f"751 screens reconciliation ({rec['segment']}): "
              f"segment {rec['segment_size']}, screens {rec['screens_size']}, "
              f"segment-only {len(rec['in_segment_not_in_screens'])}, "
              f"screens-only {len(rec['in_screens_not_in_segment'])}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
