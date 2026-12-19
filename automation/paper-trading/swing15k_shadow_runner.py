#!/usr/bin/env python3
"""SM-8 (W53): isolated live forward shadow-paper runner, Rs15k swing sleeve.

Starts VVS's 3-month forward paper clock without touching Track A:
reads EOD bars (``daily_ohlcv``) and ``market_regime_daily`` read-only,
writes ONLY to ``swing15k_shadow_*`` tables (see
``swing15k_shadow_schema.sql``, the shared contract with Junior's JM-7
dashboard tab).  Never writes ``paper_v2``/``paper_v1`` tables, never
places orders.

Rules honored (SM-4 pre-registered config): Rs200 risk/trade, Rs3k-Rs5k
ticket band (risk cap wins below Rs3k), Rs15k sleeve, max 3 slots, max
Rs500 total open risk, max 1 per sector, Rs1,500 drawdown pause,
BEAR = cash / CHOPPY = no entry, score >= 70, +1.5% gap-skip ceiling,
-0.5% GTT limit recorded for VVS's manual order reference.

Daily flow (EOD, one run per trading day, idempotent per run_date):
  1. Fill PENDING_ENTRY positions from a prior day at today's open if it
     is at/below the gap-skip ceiling, else cancel (gap skip).
  2. Mark OPEN positions; stop exit when the bar low reaches the
     (trailing) stop, fill ``min(stop, open)``; time exit at 20 sessions
     held at the close.  Trail moves to breakeven once close >= entry +
     1.5R.  Closed trades record Groww/Angel delivery charges.
  3. Score today's injected candidates through SM-4 allocation/sizing;
     accepted candidates become PENDING_ENTRY for the next session.
     Candidate generation (universe/sector/RS/earnings inputs) is an
     upstream signal job: pass ``--candidates-json`` (list of
     {symbol, strategy_id, score, entry_ref, stop_price, sector}).
     With no candidate source the runner still marks/exits and records
     zero candidates -- it never invents signals.
  4. Record the run row (cash, open risk, realised/unrealised P&L,
     drawdown vs prior peak equity, DD-pause flag).

Re-running the same ``run_date`` is a no-op returning the stored run.
Feature flag: ``SWING15K_SHADOW_ENABLED`` defaults to ``0``; ``--live``
requires ``=1``.  ``--dry-run`` (the default) computes on an in-memory
copy and writes nothing.  Local SQLite file only -- no Turso/network.
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[2]))

from research.swing_15k.charges import round_trip_charges  # noqa: E402
from research.swing_15k.config import CONFIG, SleeveConfig  # noqa: E402
from research.swing_15k.ranking import allocate  # noqa: E402
from research.swing_15k.sizing import size_position  # noqa: E402

SCHEMA_PATH = Path(__file__).resolve().parent / "swing15k_shadow_schema.sql"
TIME_EXIT_SESSIONS = 20
BREAKEVEN_R = 1.5
FORBIDDEN_DB_MARKERS = ("paper-v1", "paper_v1", "tradinghistory")


def ensure_schema(conn):
    conn.executescript(SCHEMA_PATH.read_text())


def _table_exists(conn, name):
    return conn.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?",
        (name,)).fetchone() is not None


def _bar(conn, symbol, date):
    if not _table_exists(conn, "daily_ohlcv"):
        return None
    row = conn.execute(
        "SELECT open, high, low, close FROM daily_ohlcv"
        " WHERE symbol=? AND trade_date=?", (symbol, date)).fetchone()
    if row is None:
        return None
    return {"open": row[0], "high": row[1], "low": row[2], "close": row[3]}


def _regime(conn, as_of):
    if not _table_exists(conn, "market_regime_daily"):
        return "unclassified"
    row = conn.execute(
        "SELECT regime FROM market_regime_daily WHERE trade_date<=?"
        " ORDER BY trade_date DESC LIMIT 1", (as_of,)).fetchone()
    return (row[0] if row and row[0] else "unclassified").strip().lower()


def _sessions_held(conn, symbol, entry_date, as_of):
    if _table_exists(conn, "daily_ohlcv"):
        row = conn.execute(
            "SELECT COUNT(*) FROM daily_ohlcv WHERE symbol=?"
            " AND trade_date>? AND trade_date<=?",
            (symbol, entry_date, as_of)).fetchone()
        if row and row[0]:
            return int(row[0]) + 1  # entry session counts as day 1
    from datetime import date
    return max(1, (date.fromisoformat(as_of)
                   - date.fromisoformat(entry_date)).days)


def _now():
    return datetime.now(timezone.utc).isoformat()


def _close_position(conn, pos, exit_price, as_of, reason):
    charges = round_trip_charges("groww_angel", pos["qty"],
                                 pos["entry_price"], exit_price).total
    gross = pos["qty"] * (exit_price - pos["entry_price"])
    net = gross - charges
    conn.execute(
        "INSERT OR IGNORE INTO swing15k_shadow_trades VALUES"
        "(?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (f"{pos['position_id']}:{as_of}", pos["symbol"],
         pos["strategy_id"], pos["entry_date"], as_of, pos["entry_price"],
         round(exit_price, 4), pos["qty"], round(gross, 2), charges,
         round(net, 2),
         round(net / pos["risk_inr"], 4) if pos["risk_inr"] else 0.0,
         reason))
    conn.execute(
        "UPDATE swing15k_shadow_positions SET status='CLOSED',"
        " last_close=?, unrealized_pnl_inr=0, updated_at=?"
        " WHERE position_id=?", (exit_price, _now(), pos["position_id"]))


def run_shadow_day(conn, as_of, candidates=None,
                   config: SleeveConfig = CONFIG):
    """Run one EOD shadow day on an open SQLite connection.

    Idempotent: if a run row already exists for ``as_of`` nothing is
    changed and the stored summary is returned with ``idempotent_noop``.
    """
    ensure_schema(conn)
    conn.row_factory = sqlite3.Row
    existing = conn.execute(
        "SELECT * FROM swing15k_shadow_runs WHERE run_date=?",
        (as_of,)).fetchone()
    if existing is not None:
        return {**dict(existing), "idempotent_noop": True}
    candidates = list(candidates or [])
    regime = _regime(conn, as_of)
    notes = []

    positions = [dict(r) for r in conn.execute(
        "SELECT * FROM swing15k_shadow_positions"
        " WHERE status IN ('OPEN','PENDING_ENTRY')")]

    # 1) Fill/cancel pending entries at today's open.
    for pos in positions:
        if pos["status"] != "PENDING_ENTRY" or pos["entry_date"] >= as_of:
            continue
        bar = _bar(conn, pos["symbol"], as_of)
        if bar is None:
            notes.append(f"{pos['symbol']}:no_bar_pending_kept")
            continue
        ceiling = pos["entry_price"] * (1.0 + config.gap_skip_pct / 100.0)
        if bar["open"] > ceiling:
            conn.execute(
                "UPDATE swing15k_shadow_positions SET status='CANCELLED',"
                " updated_at=? WHERE position_id=?",
                (_now(), pos["position_id"]))
            pos["status"] = "CANCELLED"
            notes.append(f"{pos['symbol']}:gap_skip_cancelled")
        else:
            # Re-anchor stop distance to the actual fill.
            stop = bar["open"] - (pos["entry_price"] - pos["stop_price"])
            conn.execute(
                "UPDATE swing15k_shadow_positions SET status='OPEN',"
                " entry_date=?, entry_price=?, stop_price=?, trail_stop=?,"
                " updated_at=? WHERE position_id=?",
                (as_of, bar["open"], stop, stop, _now(), pos["position_id"]))
            pos.update(status="OPEN", entry_date=as_of,
                       entry_price=bar["open"], stop_price=stop,
                       trail_stop=stop)

    # 2) Mark / exit open positions.
    for pos in positions:
        if pos["status"] != "OPEN":
            continue
        bar = _bar(conn, pos["symbol"], as_of)
        if bar is None:
            notes.append(f"{pos['symbol']}:no_bar_mark_kept")
            continue
        days = _sessions_held(conn, pos["symbol"], pos["entry_date"], as_of)
        stop = pos["trail_stop"] or pos["stop_price"]
        if bar["low"] <= stop:
            _close_position(conn, pos, min(stop, bar["open"]), as_of,
                            "stop_gap_through" if bar["open"] < stop
                            else "stop")
            pos["status"] = "CLOSED"
            continue
        if days >= TIME_EXIT_SESSIONS:
            _close_position(conn, pos, bar["close"], as_of,
                            "time_stop_day20")
            pos["status"] = "CLOSED"
            continue
        per_share_risk = pos["entry_price"] - pos["stop_price"]
        trail = stop
        if per_share_risk > 0 and \
                bar["close"] >= pos["entry_price"] + BREAKEVEN_R * per_share_risk:
            trail = max(trail, pos["entry_price"])
        unrealized = pos["qty"] * (bar["close"] - pos["entry_price"])
        conn.execute(
            "UPDATE swing15k_shadow_positions SET days_held=?, last_close=?,"
            " trail_stop=?, unrealized_pnl_inr=?, updated_at=?"
            " WHERE position_id=?",
            (days, bar["close"], trail, round(unrealized, 2), _now(),
             pos["position_id"]))
        pos.update(days_held=days, last_close=bar["close"],
                   trail_stop=trail, unrealized_pnl_inr=round(unrealized, 2))

    # 3) Equity / drawdown before new entries.
    realized = conn.execute(
        "SELECT COALESCE(SUM(net_pnl_groww_inr),0)"
        " FROM swing15k_shadow_trades").fetchone()[0]
    active = [p for p in positions if p["status"] in ("OPEN", "PENDING_ENTRY")]
    unrealized = sum(p.get("unrealized_pnl_inr") or 0.0
                     for p in active if p["status"] == "OPEN")
    equity = config.sleeve_capital_inr + realized + unrealized
    prior = conn.execute(
        "SELECT sleeve_capital_inr + realized_pnl_inr + unrealized_pnl_inr"
        " FROM swing15k_shadow_runs").fetchall()
    peak = max([config.sleeve_capital_inr, equity]
               + [r[0] for r in prior if r[0] is not None])
    drawdown = round(peak - equity, 2)
    paused = drawdown >= config.drawdown_pause_inr
    deployed = sum(p["qty"] * p["entry_price"] for p in active)
    cash = round(config.sleeve_capital_inr + realized - deployed, 2)

    # 4) Today's candidates -> pending entries for next session.
    sized = []
    for cand in candidates:
        sizing = size_position(float(cand["entry_ref"]),
                               float(cand["stop_price"]), config)
        sized.append((cand, sizing))
    alloc_input = [{**cand, "risk_inr": sizing.risk_inr if sizing.ok else 0.0}
                   for cand, sizing in sized]
    accepted, rejected = allocate(
        alloc_input, regime,
        open_positions=[{"symbol": p["symbol"], "sector": p["sector"],
                         "risk_inr": p["risk_inr"]} for p in active],
        sleeve_drawdown_inr=drawdown, config=config)
    accepted_keys = {(c["symbol"], c["strategy_id"]) for c in accepted}
    reject_reasons = {(c["symbol"], c["strategy_id"]): reason
                      for c, reason in rejected}
    for cand, sizing in sized:
        key = (cand["symbol"], cand["strategy_id"])
        entry_ref = float(cand["entry_ref"])
        status, skip_reason = "SKIPPED", reject_reasons.get(key)
        if key in accepted_keys:
            if not sizing.ok:
                skip_reason = sizing.reasons[-1]
            elif sizing.ticket_inr > cash:
                skip_reason = "insufficient_cash"
            else:
                status, skip_reason = "ACCEPTED_PENDING", None
                cash = round(cash - sizing.ticket_inr, 2)
                conn.execute(
                    "INSERT OR IGNORE INTO swing15k_shadow_positions VALUES"
                    "(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (f"{as_of}:{cand['symbol']}:{cand['strategy_id']}",
                     cand["symbol"], cand["strategy_id"], cand.get("sector"),
                     as_of, entry_ref, sizing.stop, sizing.stop, sizing.qty,
                     round(sizing.risk_inr, 2), 0, entry_ref, 0.0,
                     "PENDING_ENTRY", _now()))
        conn.execute(
            "INSERT OR REPLACE INTO swing15k_shadow_candidates VALUES"
            "(?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
            (as_of, cand["symbol"], cand["strategy_id"],
             float(cand.get("score") or 0), entry_ref,
             float(cand["stop_price"]),
             round(entry_ref * (1.0 + config.gap_skip_pct / 100.0), 4),
             round(entry_ref * 0.995, 4),
             sizing.qty if sizing.ok else 0,
             round(sizing.ticket_inr, 2) if sizing.ok else 0.0,
             round(sizing.risk_inr, 2) if sizing.ok else 0.0,
             cand.get("sector"), status, skip_reason))
    if not candidates:
        notes.append("no_candidate_source:marks_and_exits_only")

    active_after = [dict(r) for r in conn.execute(
        "SELECT * FROM swing15k_shadow_positions"
        " WHERE status IN ('OPEN','PENDING_ENTRY')")]
    summary = {
        "run_date": as_of, "regime": regime,
        "sleeve_capital_inr": config.sleeve_capital_inr,
        "cash_inr": cash,
        "open_risk_inr": round(sum(p["risk_inr"] for p in active_after), 2),
        "realized_pnl_inr": round(realized, 2),
        "unrealized_pnl_inr": round(unrealized, 2),
        "drawdown_inr": drawdown,
        "paused_for_dd": 1 if paused else 0,
        "candidate_count": len(candidates),
        "notes": ";".join(notes),
        "updated_at": _now(),
    }
    conn.execute(
        "INSERT INTO swing15k_shadow_runs VALUES"
        "(?,?,?,?,?,?,?,?,?,?,?,?)",
        tuple(summary[k] for k in (
            "run_date", "regime", "sleeve_capital_inr", "cash_inr",
            "open_risk_inr", "realized_pnl_inr", "unrealized_pnl_inr",
            "drawdown_inr", "paused_for_dd", "candidate_count", "notes",
            "updated_at")))
    conn.commit()
    return {**summary, "idempotent_noop": False}


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--db", required=True, help="local SQLite path")
    parser.add_argument("--as-of", required=True, help="YYYY-MM-DD")
    parser.add_argument("--candidates-json",
                        help="JSON list of candidate dicts (upstream job)")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--dry-run", action="store_true",
                      help="compute on a copy, write nothing (default)")
    mode.add_argument("--live", action="store_true",
                      help="write shadow tables; requires "
                           "SWING15K_SHADOW_ENABLED=1")
    args = parser.parse_args(argv)
    if any(marker in args.db.lower() for marker in FORBIDDEN_DB_MARKERS):
        print(json.dumps({"status": "refused",
                          "reason": "forbidden_db_marker"}))
        return 2
    if not Path(args.db).exists():
        print(json.dumps({"status": "refused", "reason": "db_not_found"}))
        return 2
    if args.live and os.environ.get("SWING15K_SHADOW_ENABLED") != "1":
        print(json.dumps({"status": "refused",
                          "reason": "SWING15K_SHADOW_ENABLED_not_1"}))
        return 2
    candidates = []
    if args.candidates_json:
        candidates = json.loads(Path(args.candidates_json).read_text())
    conn = sqlite3.connect(args.db)
    try:
        if args.live:
            summary = run_shadow_day(conn, args.as_of, candidates)
            print(json.dumps({"status": "ok", "mode": "live", **summary},
                             sort_keys=True))
        else:
            copy = sqlite3.connect(":memory:")
            conn.backup(copy)
            summary = run_shadow_day(copy, args.as_of, candidates)
            copy.close()
            print(json.dumps({"status": "ok", "mode": "dry_run", **summary},
                             sort_keys=True))
    finally:
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
