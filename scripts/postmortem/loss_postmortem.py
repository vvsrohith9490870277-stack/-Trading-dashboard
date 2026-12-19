"""WP-52.1 loss post-mortem: pure local analysis, 4 buckets.

Classifies every closed trade into exactly one primary bucket plus
secondary flags:
  1. app_execution_bug      - fill vs Bhavcopy open beyond modelled
                              slippage + 25bps; execution_path
                              FALLBACK_OPEN / LTP_LEGACY; fill after
                              eligible_date; late exit vs first
                              qualifying close; duplicate/orphan
                              fill; outage/stale-mark session.
  2. charges_slippage_drag  - gross > 0 but net <= 0; re-costed at
                              the Rs15,000 manual ticket.
  3. regime_mismatch        - via contract C1 guarded import of
                              market_regime (Junior Muse WP-52.6a);
                              "pending WP-52.6a" when absent, never
                              guessed.
  4. strategy_edge          - everything else, incl. the missing
                              hard stop on Track A 01-06 (book
                              'capped' vs book 'shadow' 2xATR/10%
                              stop recorded since 2026-11-26).

No strategy rule changes, no silent fixes: confirmed-bug fix
proposals are written into the report only, for Grok/VVS.
Samples under 30 trades are labelled "insufficient sample".

Input is either the fixture JSON or a local SQLite ledger produced
by extract_ledger.py. This module never opens a network/DB2
connection.
"""
import argparse
import json
import math
import sqlite3
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]
CHARGE_RATES_PATH = REPO / "automation" / "paper-trading" / "charge_rates.json"

BUCKETS = ("app_execution_bug", "charges_slippage_drag",
           "regime_mismatch", "strategy_edge")
BUCKET_LABELS = {
    "app_execution_bug": "1. App / execution bug",
    "charges_slippage_drag": "2. Charges and slippage drag",
    "regime_mismatch": "3. Market-regime mismatch",
    "strategy_edge": "4. Strategy edge",
}
# Flags that confirm a bug (vs candidate signals like a fallback path
# or an outage session, which need log evidence before a fix).
CONFIRMED_BUG_FLAGS = frozenset({
    "fill_vs_bhavcopy_open_beyond_modelled_plus_25bps",
    "fill_after_eligible_date",
    "late_exit_vs_first_qualifying_close",
    "duplicate_fill",
    "orphan_fill",
})
SMALL_SAMPLE = 30
MANUAL_TICKET_PAISE = 1_500_000  # Rs15,000
MANUAL_SLIPPAGE_BPS = 8
SHADOW_SINCE = "2026-11-26"


# --- charges (mirrors adaptive_engine.fill_charges_paise) ----------
def _charge_rates():
    return json.loads(CHARGE_RATES_PATH.read_text())


def _div_half_up(n, d):
    return (int(n) + int(d) // 2) // int(d)


def fill_charges_paise(turnover_paise, side, overnight_dp=False, rates=None):
    """Per-fill charges from the frozen charge_rates.json, mirroring
    adaptive_engine.fill_charges_paise() / fees.mjs estimate().
    Copied (not imported) so this analysis stays pure-stdlib and
    never drags in the adaptive engine; rates are read from the
    frozen file, never typed here."""
    v = int(turnover_paise)
    if v <= 0 or side not in ("BUY", "SELL"):
        raise ValueError("fee_inputs")
    r = rates or _charge_rates()

    def part(k):
        return 0 if int(r[k]["num"]) == 0 else _div_half_up(
            v * int(r[k]["num"]), int(r[k]["den"]))

    f = {k: part(k) for k in ("brokerage", "exchange", "sebi", "ipft",
                              "clearing")}
    f["brokerage"] = min(f["brokerage"], int(r["brokerage"]["cap_paise"]))
    unit = int(r["stt"]["round_to_paise"])
    f["stt"] = (_div_half_up(v * int(r["stt"]["num"]),
                             int(r["stt"]["den"]) * unit) * unit
                if side in r["stt"]["sides"] else 0)
    f["stamp"] = (_div_half_up(v * int(r["stamp"]["num"]),
                               int(r["stamp"]["den"]))
                  if side in r["stamp"]["sides"] else 0)
    f["gst"] = _div_half_up(sum(f[k] for k in r["gst"]["base"])
                            * int(r["gst"]["num"]), int(r["gst"]["den"]))
    f["dp"] = int(r["dp"]["charge_paise"]) if overnight_dp else 0
    f["dp_gst"] = int(r["dp"]["gst_paise"]) if overnight_dp else 0
    f["total"] = sum(f.values())
    return f


def recost_at_15k(trade):
    """Re-cost a trade at the Rs15,000 manual ticket: whole shares,
    fill_charges_paise() on both legs (SELL pays overnight DP), plus
    8bps slippage per leg as a separate line. Flat Rs15k round trip
    is ~Rs95 charges / ~Rs119 with 8bps slippage."""
    entry = float(trade["entry_price"])
    exit_ = float(trade["exit_price"])
    shares = int(MANUAL_TICKET_PAISE // round(entry * 100)) if entry > 0 else 0
    if shares <= 0:
        return {"shares": 0, "fillable": False, "gross_paise": 0,
                "charges_paise": 0, "net_paise": 0, "slippage_paise": 0,
                "net_with_slippage_paise": 0}
    buy_turnover = shares * round(entry * 100)
    sell_turnover = shares * round(exit_ * 100)
    gross = sell_turnover - buy_turnover
    charges = (fill_charges_paise(buy_turnover, "BUY")["total"]
               + fill_charges_paise(sell_turnover, "SELL",
                                    overnight_dp=True)["total"])
    slippage = (round(buy_turnover * MANUAL_SLIPPAGE_BPS / 10_000)
                + round(sell_turnover * MANUAL_SLIPPAGE_BPS / 10_000))
    return {"shares": shares, "fillable": True, "gross_paise": gross,
            "charges_paise": charges, "net_paise": gross - charges,
            "slippage_paise": slippage,
            "net_with_slippage_paise": gross - charges - slippage}


# --- regime (contract C1, guarded import) ---------------------------
def load_regime_module():
    """Guarded import of market_regime (Junior Muse WP-52.6a).
    Returns None when it is not on the branch -> bucket 3 pending."""
    for base in (REPO / "automation" / "paper-trading", REPO / "live"):
        if (base / "market_regime.py").exists() and str(base) not in sys.path:
            sys.path.insert(0, str(base))
    try:
        import market_regime  # noqa: F401
        return market_regime
    except ImportError:
        return None


def _regime_fitness(trade, regime_module, fitness_matrix=None):
    """Fitness for this trade, or None when it cannot be known
    without guessing. A fitness already recorded on the trade is
    only trusted when the regime module is present (contract C1);
    otherwise bucket 3 stays pending."""
    if regime_module is None:
        return None
    regime = trade.get("regime")
    if not regime or regime == "unclassified":
        return None
    if fitness_matrix is not None:
        try:
            return regime_module.fitness_for(
                int(trade["strategy"]), regime, fitness_matrix)
        except Exception:
            return None
    return trade.get("fitness")


# --- classification --------------------------------------------------
def _adverse_bps(fill_price, bhav_open, side):
    if not fill_price or not bhav_open:
        return None
    if side == "BUY":
        return (fill_price - bhav_open) / bhav_open * 10_000
    return (bhav_open - fill_price) / bhav_open * 10_000


def bug_flags(trade):
    flags = []
    modelled = float(trade.get("modelled_slippage_bps", MANUAL_SLIPPAGE_BPS))
    for side, fill_key, open_key in (
            ("BUY", "entry_price", "entry_bhav_open"),
            ("SELL", "exit_price", "exit_bhav_open")):
        adverse = _adverse_bps(trade.get(fill_key), trade.get(open_key), side)
        if adverse is not None and adverse > modelled + 25:
            flags.append(
                "fill_vs_bhavcopy_open_beyond_modelled_plus_25bps")
            break
    for key in ("entry_execution_path", "exit_execution_path"):
        path = trade.get(key)
        if path == "FALLBACK_OPEN":
            flags.append("execution_path_fallback_open")
        elif path == "LTP_LEGACY":
            flags.append("execution_path_ltp_legacy")
    for fill_key, elig_key in (("entry_date", "entry_eligible_date"),
                               ("exit_date", "exit_eligible_date")):
        if trade.get(fill_key) and trade.get(elig_key) \
                and str(trade[fill_key])[:10] > str(trade[elig_key])[:10]:
            flags.append("fill_after_eligible_date")
            break
    first_q = trade.get("first_qualifying_exit_date")
    if first_q and trade.get("exit_date") \
            and str(trade["exit_date"])[:10] > str(first_q)[:10]:
        flags.append("late_exit_vs_first_qualifying_close")
    if trade.get("duplicate_fill"):
        flags.append("duplicate_fill")
    if trade.get("orphan_fill"):
        flags.append("orphan_fill")
    if trade.get("outage_sessions") or trade.get("stale_mark"):
        flags.append("outage_or_stale_mark_session")
    return flags


def classify_trade(trade, regime_module=None, fitness_matrix=None):
    """Exactly one primary bucket; every applicable signal is kept
    as a secondary flag. Precedence: bug > charges > regime > edge,
    so a trade is never double-counted in the headline buckets."""
    flags = bug_flags(trade)
    gross = int(trade.get("gross_paise", 0))
    net = int(trade.get("net_paise", 0))
    if gross > 0 and net <= 0:
        flags.append("gross_win_net_loss")
    fitness = _regime_fitness(trade, regime_module, fitness_matrix)
    if regime_module is None:
        flags.append("regime_pending_wp_52_6a")
    elif fitness == "not":
        flags.append("regime_fitness_not")
    elif fitness is None:
        flags.append("regime_unclassified")
    if net > 0:
        flags.append("profitable")

    if any(f in flags for f in (
            "fill_vs_bhavcopy_open_beyond_modelled_plus_25bps",
            "execution_path_fallback_open", "execution_path_ltp_legacy",
            "fill_after_eligible_date",
            "late_exit_vs_first_qualifying_close",
            "duplicate_fill", "orphan_fill",
            "outage_or_stale_mark_session")):
        bucket = "app_execution_bug"
    elif gross > 0 and net <= 0:
        bucket = "charges_slippage_drag"
    elif fitness == "not":
        bucket = "regime_mismatch"
    else:
        bucket = "strategy_edge"

    confirmed = [f for f in flags if f in CONFIRMED_BUG_FLAGS]
    return {
        "trade_id": trade.get("trade_id"),
        "strategy": trade.get("strategy"),
        "symbol": trade.get("symbol"),
        "entry_date": trade.get("entry_date"),
        "exit_date": trade.get("exit_date"),
        "gross_paise": gross,
        "charges_paise": int(trade.get("charges_paise", 0)),
        "net_paise": net,
        "primary_bucket": bucket,
        "secondary_flags": flags,
        "confirmed_bug_flags": confirmed,
        "regime": trade.get("regime"),
        "fitness": fitness,
        "recost_15k": recost_at_15k(trade)
        if trade.get("entry_price") and trade.get("exit_price") else None,
        "shadow_net_paise": trade.get("shadow_net_paise"),
    }


_FIX_PROPOSAL_TEXT = {
    "fill_vs_bhavcopy_open_beyond_modelled_plus_25bps":
        "Fill price is worse than the Bhavcopy open by more than "
        "modelled slippage + 25bps. Proposal (tests-first, for "
        "Grok/VVS): add a regression test replaying the fill "
        "against the official open, find why the modelled "
        "slippage bound was exceeded, fix in the fill path only.",
    "fill_after_eligible_date":
        "Fill landed after the signal eligible_date. Proposal "
        "(tests-first, for Grok/VVS): test that a pending signal "
        "fills on its eligible session or is explicitly carried "
        "with a recorded reason (e.g. circuit), never silently late.",
    "late_exit_vs_first_qualifying_close":
        "Exit filled after the first qualifying close. Proposal "
        "(tests-first, for Grok/VVS): test exit-signal generation "
        "on the first qualifying bar and the next-session fill.",
    "duplicate_fill":
        "Duplicate fill for one signal/position. Proposal "
        "(tests-first, for Grok/VVS): test the UNIQUE(namespace,"
        "signal_id) guard end-to-end and the retry path that "
        "produced the second fill.",
    "orphan_fill":
        "Fill with no matching signal/entry. Proposal "
        "(tests-first, for Grok/VVS): test that every fill joins "
        "to a signal and every SELL joins to an open entry; "
        "quarantine orphans in the report, never in the book.",
}


def analyse(trades, regime_module=None, fitness_matrix=None,
            source="fixture"):
    classified = [classify_trade(t, regime_module, fitness_matrix)
                  for t in trades]
    buckets = {}
    for bucket in BUCKETS:
        rows = [t for t in classified if t["primary_bucket"] == bucket]
        buckets[bucket] = {
            "label": BUCKET_LABELS[bucket],
            "count": len(rows),
            "gross_paise": sum(t["gross_paise"] for t in rows),
            "charges_paise": sum(t["charges_paise"] for t in rows),
            "net_paise": sum(t["net_paise"] for t in rows),
            "trade_ids": [t["trade_id"] for t in rows],
        }
    matched = [t for t in classified if t["shadow_net_paise"] is not None]
    capped_vs_shadow = {
        "matched_trades": len(matched),
        "capped_net_paise": sum(t["net_paise"] for t in matched),
        "shadow_net_paise": sum(int(t["shadow_net_paise"]) for t in matched),
        "note": (f"Book 'shadow' records the 2xATR/10% protective stop "
                 f"(Track A 01-06 have no hard stop in book 'capped') "
                 f"since {SHADOW_SINCE}; only trades with a matched "
                 "shadow close are compared, unmatched trades are "
                 "excluded, never assumed."),
    }
    capped_vs_shadow["delta_paise"] = (
        capped_vs_shadow["shadow_net_paise"]
        - capped_vs_shadow["capped_net_paise"])
    recosts = [t["recost_15k"] for t in classified if t["recost_15k"]]
    charges_drag = {
        "gross_win_net_loss_count": sum(
            1 for t in classified if "gross_win_net_loss"
            in t["secondary_flags"]),
        "recost_15k_fillable": sum(1 for r in recosts if r["fillable"]),
        "recost_15k_net_paise": sum(r["net_paise"] for r in recosts),
        "recost_15k_net_with_slippage_paise": sum(
            r["net_with_slippage_paise"] for r in recosts),
        "note": ("Rs15,000 manual ticket: whole shares, "
                 "fill_charges_paise() both legs (SELL overnight DP), "
                 "8bps slippage per leg shown separately. Flat "
                 "round trip approx Rs95 charges, approx Rs119 "
                 "with 8bps slippage."),
    }
    proposals = []
    seen = set()
    for t in classified:
        for flag in t["confirmed_bug_flags"]:
            if flag not in seen:
                seen.add(flag)
                proposals.append({
                    "flag": flag,
                    "example_trade_ids": [
                        x["trade_id"] for x in classified
                        if flag in x["confirmed_bug_flags"]],
                    "proposal": _FIX_PROPOSAL_TEXT[flag],
                    "status": "written proposal only - no fix applied "
                              "in WP-52.1; needs Grok review + VVS yes",
                })
    n = len(classified)
    return {
        "source": source,
        "real_report_status": ("pending extract" if source == "fixture"
                               else "from local extract"),
        "trade_count": n,
        "insufficient_sample": n < SMALL_SAMPLE,
        "sample_label": (f"insufficient sample ({n} < {SMALL_SAMPLE} "
                         "closed trades)" if n < SMALL_SAMPLE
                         else f"{n} closed trades"),
        "regime_status": ("pending WP-52.6a" if regime_module is None
                          else "market_regime available (contract C1)"),
        "buckets": buckets,
        "capped_vs_shadow": capped_vs_shadow,
        "charges_drag": charges_drag,
        "fix_proposals": proposals,
        "trades": classified,
    }


# --- local SQLite ledger -> trade dicts ------------------------------
def _table_exists(con, table):
    row = con.execute(
        "SELECT name FROM sqlite_master WHERE type='table' AND name=?",
        (table,)).fetchone()
    return row is not None


def _rows(con, sql, args=()):
    con.row_factory = sqlite3.Row
    return [dict(r) for r in con.execute(sql, args).fetchall()]


def load_trades_from_sqlite(path, namespace="paper_v2",
                            closed_from="2026-11-19"):
    """Reconstruct closed capped trades from a local extract.

    paper_closed_trades.trade_id is the SELL signal_id (db.mjs);
    the entry is the latest BUY fill for the same strategy/symbol
    before the sell (same join db.mjs uses for net P&L). Shadow
    closes (book='shadow') are matched by strategy + closed date
    only when exactly one candidate exists; otherwise left unmatched
    rather than guessed.
    """
    con = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
    try:
        closed = _rows(
            con, "SELECT * FROM paper_closed_trades WHERE namespace=? "
                 "AND book='capped' AND substr(closed_at,1,10)>=? "
                 "ORDER BY closed_at", (namespace, closed_from))
        shadow = _rows(
            con, "SELECT * FROM paper_closed_trades WHERE namespace=? "
                 "AND book='shadow' ORDER BY closed_at", (namespace,))
        fills = _rows(con, "SELECT * FROM paper_fills WHERE namespace=? "
                           "ORDER BY filled_at,id", (namespace,))
        signals = {}
        if _table_exists(con, "paper_signals"):
            signals = {r["id"]: r for r in _rows(
                con, "SELECT * FROM paper_signals WHERE namespace=?",
                (namespace,))}
        costs = {}
        if _table_exists(con, "paper_fill_costs"):
            costs = {r["fill_id"]: r for r in _rows(
                con, "SELECT * FROM paper_fill_costs WHERE namespace=?",
                (namespace,))}
        bhav = {}
        if _table_exists(con, "bhavcopy_series_archive"):
            for r in _rows(con, "SELECT trade_date,symbol,open FROM "
                                "bhavcopy_series_archive"):
                bhav[(r["trade_date"], r["symbol"])] = r["open"]
        outages = []
        if _table_exists(con, "paper_outages"):
            outages = [r["session_day"] for r in _rows(
                con, "SELECT session_day FROM paper_outages "
                     "WHERE namespace=?", (namespace,))]
        regime_by_date = {}
        if _table_exists(con, "market_regime_daily"):
            regime_by_date = {r["trade_date"]: r["regime"] for r in _rows(
                con, "SELECT trade_date,regime FROM market_regime_daily")}
    finally:
        con.close()

    fills_by_signal = {}
    for f in fills:
        fills_by_signal.setdefault(f["signal_id"], []).append(f)
    shadow_by_key = {}
    for s in shadow:
        key = (s["strategy"], str(s["closed_at"])[:10])
        shadow_by_key.setdefault(key, []).append(s)

    trades = []
    for row in closed:
        sell_fills = fills_by_signal.get(row["trade_id"], [])
        sell = sell_fills[0] if sell_fills else None
        trade = {
            "trade_id": row["trade_id"], "strategy": row["strategy"],
            "symbol": sell["symbol"] if sell else None,
            "net_paise": int(row["net_pnl_paise"]),
            "exit_date": str(row["closed_at"])[:10],
            "orphan_fill": sell is None,
            "duplicate_fill": len(sell_fills) > 1,
        }
        if sell is not None:
            buys = [f for f in fills
                    if f["side"] == "BUY"
                    and f["strategy"] == sell["strategy"]
                    and f["symbol"] == sell["symbol"]
                    and str(f["filled_at"]) <= str(sell["filled_at"])]
            buy = buys[-1] if buys else None
            if buy is None:
                trade["orphan_fill"] = True
            else:
                qty = int(sell["qty"])
                gross = round((float(sell["price"]) - float(buy["price"]))
                              * qty * 100)
                charges = sum(int(costs[f["id"]]["total_paise"])
                              for f in (buy, sell) if f["id"] in costs)
                trade.update({
                    "entry_date": str(buy["filled_at"])[:10],
                    "exit_date": str(sell["filled_at"])[:10],
                    "qty": qty,
                    "entry_price": float(buy["price"]),
                    "exit_price": float(sell["price"]),
                    "gross_paise": gross,
                    "charges_paise": charges,
                    "entry_execution_path": buy.get("execution_path"),
                    "exit_execution_path": sell.get("execution_path"),
                    "entry_eligible_date": (signals.get(buy["signal_id"])
                                            or {}).get("eligible_date"),
                    "exit_eligible_date": (signals.get(sell["signal_id"])
                                           or {}).get("eligible_date"),
                    "entry_bhav_open": bhav.get(
                        (str(buy["filled_at"])[:10], sell["symbol"])),
                    "exit_bhav_open": bhav.get(
                        (str(sell["filled_at"])[:10], sell["symbol"])),
                    "outage_sessions": [d for d in outages
                                        if trade["entry_date"] <= d
                                        <= str(sell["filled_at"])[:10]]
                    if trade.get("entry_date") else [],
                    "regime": regime_by_date.get(
                        str(buy["filled_at"])[:10]),
                })
                # outage window needs entry_date set above
                trade["outage_sessions"] = [
                    d for d in outages
                    if trade["entry_date"] <= d <= trade["exit_date"]]
        candidates = shadow_by_key.get(
            (row["strategy"], str(row["closed_at"])[:10]), [])
        if len(candidates) == 1:
            trade["shadow_net_paise"] = int(
                candidates[0]["net_pnl_paise"])
        trades.append(trade)
    return trades


# --- report rendering -------------------------------------------------
def _rs(paise):
    return f"Rs{paise / 100:,.2f}"


def render_markdown(report):
    lines = [
        "# WP-52.1 Loss post-mortem (4 buckets)",
        "",
        f"- Source: {report['source']}",
        f"- Real report: **{report['real_report_status']}**"
        + (" - running extract_ledger.py against DB2 waits for "
           "VVS's yes (options in the questions log); this file is "
           "the fixture report only."
           if report["source"] == "fixture" else ""),
        f"- Closed trades classified: {report['trade_count']} "
        f"({report['sample_label']})",
        f"- Regime bucket: {report['regime_status']}"
        + (" (Junior Muse) - never guessed."
           if report["regime_status"].startswith("pending") else ""),
        "",
        "## Buckets (exactly one primary bucket per closed trade)",
        "",
        "| Bucket | Trades | Gross | Charges | Net |",
        "|---|---|---|---|---|",
    ]
    for bucket in BUCKETS:
        b = report["buckets"][bucket]
        lines.append(f"| {b['label']} | {b['count']} | "
                     f"{_rs(b['gross_paise'])} | {_rs(b['charges_paise'])}"
                     f" | {_rs(b['net_paise'])} |")
    comp = report["capped_vs_shadow"]
    drag = report["charges_drag"]
    lines += [
        "",
        "## Capped vs shadow (missing hard stop, Track A 01-06)",
        "",
        f"- Matched trades: {comp['matched_trades']}; capped net "
        f"{_rs(comp['capped_net_paise'])}; shadow net "
        f"{_rs(comp['shadow_net_paise'])}; delta (shadow - capped) "
        f"{_rs(comp['delta_paise'])}.",
        f"- {comp['note']}",
        "",
        "## Charges / slippage drag and Rs15,000 re-cost",
        "",
        f"- Gross-win/net-loss trades: {drag['gross_win_net_loss_count']}.",
        f"- Rs15k re-cost over {drag['recost_15k_fillable']} fillable "
        f"trades: net {_rs(drag['recost_15k_net_paise'])}, with 8bps "
        f"slippage {_rs(drag['recost_15k_net_with_slippage_paise'])}.",
        f"- {drag['note']}",
        "",
        "## Confirmed-bug fix proposals (written only, no silent fixes)",
        "",
    ]
    if report["fix_proposals"]:
        for p in report["fix_proposals"]:
            lines.append(f"- **{p['flag']}** "
                         f"(trades: {', '.join(map(str, p['example_trade_ids']))}): "
                         f"{p['proposal']} Status: {p['status']}.")
    else:
        lines.append("- None confirmed in this sample.")
    lines += [
        "",
        "## Per-trade classification",
        "",
        "| Trade | Strategy | Symbol | Bucket | Net | Flags |",
        "|---|---|---|---|---|---|",
    ]
    for t in report["trades"]:
        lines.append(
            f"| {t['trade_id']} | {t['strategy']} | {t['symbol']} | "
            f"{t['primary_bucket']} | {_rs(t['net_paise'])} | "
            f"{', '.join(t['secondary_flags'])} |")
    lines.append("")
    return "\n".join(lines)


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    src = ap.add_mutually_exclusive_group(required=True)
    src.add_argument("--fixture", help="fixture trades JSON")
    src.add_argument("--sqlite", help="local extract SQLite path")
    ap.add_argument("--namespace", default="paper_v2")
    ap.add_argument("--closed-from", default="2026-11-19")
    ap.add_argument("--out-md")
    ap.add_argument("--out-json")
    a = ap.parse_args(argv)
    if a.fixture:
        trades = json.loads(Path(a.fixture).read_text())["trades"]
        source = "fixture"
    else:
        trades = load_trades_from_sqlite(a.sqlite, a.namespace,
                                         a.closed_from)
        source = f"local extract {a.sqlite}"
    report = analyse(trades, regime_module=load_regime_module(),
                     source=source)
    md = render_markdown(report)
    if a.out_md:
        Path(a.out_md).write_text(md)
    else:
        print(md)
    if a.out_json:
        Path(a.out_json).write_text(json.dumps(report, indent=2) + "\n")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
