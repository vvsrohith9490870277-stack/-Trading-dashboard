"""WP-52.1 bounded read-only ledger extract -> local SQLite.

Built and tested on fixtures only. Running this against DB2
(trading-paper-v2-copy) waits for VVS's yes (see
docs/postmortem/W52-loss-postmortem.md, "pending extract"); the CLI
refuses to run without the explicit --i-have-vvs-yes flag so an
accidental invocation cannot burn DB2 read quota.

Safety shape (modelled on live/ro_client.py + live/turso_ro.mjs):
- SELECT-only client: any write/DDL/multi-statement raises
  PermissionError locally, before anything reaches the network, and
  batch()/write() always raise (like TursoRO.batch).
- Every query is bounded: namespace + date window + explicit LIMIT.
  If a table returns the LIMIT, the extract aborts instead of
  silently truncating, and prints rows read per table either way.
- Writes go only to the local SQLite file given by --out.
"""
import argparse
import re
import sqlite3
import sys
from datetime import date, timedelta
from pathlib import Path

HERE = Path(__file__).resolve().parent
REPO = HERE.parents[1]

# Hard cap per table; the brief's option-A estimate is <= 200k rows
# total for the whole extract after the 1 Jan 2027 quota reset.
DEFAULT_MAX_ROWS_PER_TABLE = 100_000

_FORBIDDEN = re.compile(
    r"\b(INSERT|UPDATE|DELETE|REPLACE|UPSERT|CREATE|DROP|ALTER|ATTACH|"
    r"DETACH|PRAGMA|VACUUM|REINDEX|ANALYZE|BEGIN|COMMIT|ROLLBACK|"
    r"SAVEPOINT|RELEASE)\b", re.I)


def assert_select_only(sql):
    """Mirror live/turso_ro.mjs assertReadOnly, raising PermissionError."""
    s = str(sql or "").strip()
    if not re.match(r"(SELECT|WITH)\b", s, re.I):
        raise PermissionError("postmortem_extract_not_select")
    stripped = re.sub(r"'[^']*'", "''", s)
    if ";" in stripped:
        raise PermissionError("postmortem_extract_multi_statement")
    if _FORBIDDEN.search(stripped):
        raise PermissionError("postmortem_extract_forbidden_keyword")
    return s


class SelectOnlyClient:
    """Wraps a read-only client (live/ro_client.py TursoRO in real use).

    query() validates SELECT-only before delegating; batch() and
    write() always raise, exactly like TursoRO.batch.
    """

    def __init__(self, underlying):
        self._underlying = underlying

    def query(self, sql, args=()):
        return self._underlying.query(assert_select_only(sql), args)

    def batch(self, statements):
        raise PermissionError("postmortem_extract_read_only_client")

    def write(self, sql, args=()):
        raise PermissionError("postmortem_extract_read_only_client")


# Explicit column lists (from automation/paper-trading/schema.sql) so
# the local SQLite schema exists even when a table returns 0 rows.
TABLE_COLUMNS = {
    "paper_closed_trades": ["namespace", "book", "strategy", "trade_id",
                            "net_pnl_paise", "closed_at"],
    "paper_fills": ["id", "namespace", "signal_id", "strategy", "symbol",
                    "side", "qty", "price", "quote_at", "filled_at",
                    "reason", "realized_pnl", "cashflow", "execution_path"],
    "paper_signals": ["namespace", "id", "strategy", "symbol", "bar_date",
                      "side", "status", "reason", "created_at",
                      "eligible_date"],
    "paper_fill_costs": ["namespace", "fill_id", "day", "strategy",
                         "symbol", "isin", "side", "turnover_paise",
                         "policy_version", "components_json",
                         "total_paise", "entry_at", "gross_cashflow_paise",
                         "net_cashflow_paise"],
    "paper_shadow_signals": ["namespace", "id", "strategy", "symbol",
                             "bar_date", "side", "status", "reason",
                             "stop_level", "entry_price", "entry_at",
                             "created_at", "eligible_date"],
    "paper_shadow_costs": ["namespace", "signal_id", "strategy", "symbol",
                           "side", "qty", "price", "total_paise",
                           "net_cashflow_paise", "filled_at"],
    "paper_outages": ["namespace", "session_day", "kind", "detected_at",
                      "detail_json"],
    "paper_untradeable_flags": ["namespace", "symbol", "status",
                                "missing_sessions", "first_missing_session",
                                "last_missing_session",
                                "last_evaluated_session", "last_real_price",
                                "flagged_at", "cleared_at"],
    "bhavcopy_series_archive": ["trade_date", "symbol", "series", "open",
                                "high", "low", "close", "volume",
                                "turnover", "isin", "source", "data_hash",
                                "recorded_at"],
    "daily_ohlcv": ["trade_date", "symbol", "open", "high", "low",
                    "close", "volume", "turnover", "source", "loaded_at"],
    # Contract C2 (Junior Muse WP-52.6a); may not exist yet on DB2.
    "market_regime_daily": ["trade_date", "regime_raw", "regime",
                            "inputs_json", "policy_version", "computed_at"],
}

# Tables whose absence on the source is tolerated (recorded as skipped).
OPTIONAL_TABLES = frozenset({"market_regime_daily", "daily_ohlcv"})


def _cols(table):
    return ",".join(TABLE_COLUMNS[table])


def build_queries(namespace, closed_from, closed_to,
                  max_rows=DEFAULT_MAX_ROWS_PER_TABLE):
    """Bounded SELECT per table. Returns {table: sql}; args built by
    build_args() in the same table order. Entry fills can predate the
    closed-trade window, so fills/signals/costs start 90 days before
    closed_from (still namespace- and LIMIT-bounded)."""
    fills_from = (date.fromisoformat(closed_from)
                  - timedelta(days=90)).isoformat()
    lim = int(max_rows) + 1  # +1 so hitting the cap is detectable
    q = {}
    q["paper_closed_trades"] = (
        f"SELECT {_cols('paper_closed_trades')} FROM paper_closed_trades "
        "WHERE namespace=? AND substr(closed_at,1,10)>=? "
        f"AND substr(closed_at,1,10)<=? ORDER BY closed_at LIMIT {lim}")
    q["paper_fills"] = (
        f"SELECT {_cols('paper_fills')} FROM paper_fills "
        "WHERE namespace=? AND substr(filled_at,1,10)>=? "
        f"AND substr(filled_at,1,10)<=? ORDER BY filled_at,id LIMIT {lim}")
    q["paper_signals"] = (
        f"SELECT {_cols('paper_signals')} FROM paper_signals "
        "WHERE namespace=? AND bar_date>=? AND bar_date<=? "
        f"ORDER BY bar_date LIMIT {lim}")
    q["paper_fill_costs"] = (
        f"SELECT {_cols('paper_fill_costs')} FROM paper_fill_costs "
        "WHERE namespace=? AND day>=? AND day<=? "
        f"ORDER BY day,fill_id LIMIT {lim}")
    q["paper_shadow_signals"] = (
        f"SELECT {_cols('paper_shadow_signals')} FROM paper_shadow_signals "
        "WHERE namespace=? AND bar_date>=? AND bar_date<=? "
        f"ORDER BY bar_date LIMIT {lim}")
    q["paper_shadow_costs"] = (
        f"SELECT {_cols('paper_shadow_costs')} FROM paper_shadow_costs "
        "WHERE namespace=? AND substr(filled_at,1,10)>=? "
        f"AND substr(filled_at,1,10)<=? ORDER BY filled_at LIMIT {lim}")
    q["paper_outages"] = (
        f"SELECT {_cols('paper_outages')} FROM paper_outages "
        "WHERE namespace=? AND session_day>=? AND session_day<=? "
        f"ORDER BY session_day LIMIT {lim}")
    q["paper_untradeable_flags"] = (
        f"SELECT {_cols('paper_untradeable_flags')} "
        "FROM paper_untradeable_flags WHERE namespace=? "
        f"ORDER BY symbol LIMIT {lim}")
    # Archive/OHLCV have no namespace; bound by the same date window.
    # The analysis only joins symbols that appear in paper_fills, but
    # the extract keeps the window small (closed_from..closed_to).
    q["bhavcopy_series_archive"] = (
        f"SELECT {_cols('bhavcopy_series_archive')} "
        "FROM bhavcopy_series_archive WHERE trade_date>=? "
        f"AND trade_date<=? ORDER BY trade_date,symbol LIMIT {lim}")
    q["daily_ohlcv"] = (
        f"SELECT {_cols('daily_ohlcv')} FROM daily_ohlcv "
        "WHERE trade_date>=? AND trade_date<=? "
        f"ORDER BY trade_date,symbol LIMIT {lim}")
    q["market_regime_daily"] = (
        f"SELECT {_cols('market_regime_daily')} FROM market_regime_daily "
        "WHERE trade_date>=? AND trade_date<=? "
        f"ORDER BY trade_date LIMIT {lim}")
    args = {
        "paper_closed_trades": (namespace, closed_from, closed_to),
        "paper_fills": (namespace, fills_from, closed_to),
        "paper_signals": (namespace, fills_from, closed_to),
        "paper_fill_costs": (namespace, fills_from, closed_to),
        "paper_shadow_signals": (namespace, fills_from, closed_to),
        "paper_shadow_costs": (namespace, fills_from, closed_to),
        "paper_outages": (namespace, closed_from, closed_to),
        "paper_untradeable_flags": (namespace,),
        "bhavcopy_series_archive": (closed_from, closed_to),
        "daily_ohlcv": (closed_from, closed_to),
        "market_regime_daily": (closed_from, closed_to),
    }
    return _Queries(q, args)


class _Queries(dict):
    """dict of sql with a parallel .args dict (keeps the simple
    {table: sql} shape for tests/inspection)."""

    def __init__(self, sql, args):
        super().__init__(sql)
        self.args = args


def extract(client, out_path, namespace="paper_v2",
            closed_from="2026-11-19", closed_to="2026-12-17",
            max_rows=DEFAULT_MAX_ROWS_PER_TABLE, log=print):
    """Run the bounded extract into a fresh local SQLite file.

    Prints (via log) rows read per table and the total. Aborts with
    RuntimeError if any table hits the cap, rather than truncating.
    Optional tables missing on the source are recorded as skipped.
    Returns {table: rows_read}.
    """
    queries = build_queries(namespace, closed_from, closed_to, max_rows)
    counts = {}
    collected = {}
    for table, sql in queries.items():
        try:
            rows = client.query(sql, queries.args[table])
        except Exception:
            if table in OPTIONAL_TABLES:
                counts[table] = 0
                collected[table] = []
                log(f"rows read {table}: 0 (skipped: not present on source)")
                continue
            raise
        rows = list(rows or [])
        counts[table] = len(rows)
        log(f"rows read {table}: {len(rows)}")
        if len(rows) > max_rows:
            raise RuntimeError(
                f"postmortem_extract_cap_exceeded:{table}:{len(rows)}"
                f">{max_rows} (narrow the window or raise --max-rows "
                "with VVS's yes)")
        collected[table] = rows
    log(f"rows read total: {sum(counts.values())}")

    out_path = Path(out_path)
    if out_path.exists():
        out_path.unlink()
    con = sqlite3.connect(out_path)
    try:
        for table, cols in TABLE_COLUMNS.items():
            con.execute(f"CREATE TABLE {table} ({','.join(cols)})")
            rows = collected.get(table, [])
            if rows:
                marks = ",".join("?" for _ in cols)
                con.executemany(
                    f"INSERT INTO {table} ({','.join(cols)}) VALUES ({marks})",
                    [tuple(row.get(c) for c in cols) for row in rows])
        con.commit()
    finally:
        con.close()
    return counts


def _real_client():
    """TursoRO from live/ro_client.py, wrapped SELECT-only. Imported
    lazily so fixture tests never touch it."""
    sys.path.insert(0, str(REPO / "live"))
    from ro_client import TursoRO  # noqa: E402
    return SelectOnlyClient(TursoRO())


def main(argv=None):
    ap = argparse.ArgumentParser(description=__doc__)
    ap.add_argument("--out", required=True, help="local SQLite output path")
    ap.add_argument("--namespace", default="paper_v2")
    ap.add_argument("--from", dest="closed_from", default="2026-11-19")
    ap.add_argument("--to", dest="closed_to", default="2026-12-17")
    ap.add_argument("--max-rows", type=int,
                    default=DEFAULT_MAX_ROWS_PER_TABLE)
    ap.add_argument("--i-have-vvs-yes", action="store_true",
                    help="required: VVS approved running this against DB2")
    a = ap.parse_args(argv)
    if not a.i_have_vvs_yes:
        print("Refusing: running the extract against DB2 needs VVS's "
              "yes (WP-52.1 stop-and-ask). Re-run with "
              "--i-have-vvs-yes only after VVS approves.", file=sys.stderr)
        return 2
    extract(_real_client(), a.out, namespace=a.namespace,
            closed_from=a.closed_from, closed_to=a.closed_to,
            max_rows=a.max_rows)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
