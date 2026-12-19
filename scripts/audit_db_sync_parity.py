#!/usr/bin/env python3
"""N3: read-only DB2 -> DB1 nightly-sync parity auditor (W52).

Verifies that a target SQLite database matches a source database after the
19:00 IST db_sync, without full-table scans and with zero write risk:

* Local files only, opened strictly ``mode=ro`` with a SQLite authorizer
  that denies every write/DDL action. Remote specs (libsql://, https://,
  wss://) are refused outright: this tool makes zero network calls and
  never handles credentials. To audit Turso, point it at a local SQLite
  export/snapshot of each database.
* Any spec naming the frozen archive (``paper_v1`` /
  ``tradinghistory-rohithvvs``) is refused on either side.
* Per table it runs only bounded queries: ``MAX(<date column>)``, an
  optional ``MAX(<integer pk>)``, and a recent-window row count plus a
  deterministic digest over at most ``--max-rows`` rows ordered by PK.
  Differences older than ``--window-days`` (default 7, counted back from
  the source's latest date) are intentionally not read; widen the window
  for a deeper audit at a higher read cost.

Usage:
    python3 scripts/audit_db_sync_parity.py --source SRC.db --target TGT.db
        [--tables a,b] [--window-days 7] [--max-rows 5000] [--json]

Exit codes: 0 = in sync (all PASS), 1 = DRIFT/MISSING_TABLE, 2 = refused
or unreadable input.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
import sqlite3
import sys
from datetime import date, datetime, timedelta
from pathlib import Path
from urllib.parse import quote

FORBIDDEN_NAME_PARTS = ("paper_v1", "tradinghistory-rohithvvs")
REMOTE_PREFIXES = ("libsql://", "https://", "http://", "wss://", "ws://")
_DATE_COLUMN_PREFERENCE = (
    "trade_date", "bar_date", "date", "day", "created_at", "updated_at",
    "recorded_at", "filled_at", "observed_at", "event_at", "timestamp",
    "ts", "at",
)
_FORBIDDEN_SQL = re.compile(
    r"\b(INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|VACUUM|ATTACH|"
    r"DETACH|REINDEX|ANALYZE|TRUNCATE|GRANT|REVOKE)\b", re.IGNORECASE)
_IDENT = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class WriteGuardError(ValueError):
    """Raised when a spec or statement could write, or is refused."""


def guard_sql(sql: str) -> str:
    """Allow only a single read statement; raise WriteGuardError otherwise."""
    text = sql.strip().rstrip(";").strip()
    if not text or ";" in text:
        raise WriteGuardError(f"refused multi-statement SQL: {sql!r}")
    head = text.split(None, 1)[0].upper()
    if head == "PRAGMA":
        if not re.fullmatch(r'PRAGMA\s+(table_info|index_list)\("[A-Za-z0-9_]+"\)',
                            text, re.IGNORECASE):
            raise WriteGuardError(f"refused PRAGMA: {sql!r}")
        return text
    if head not in ("SELECT", "WITH"):
        raise WriteGuardError(f"refused non-SELECT SQL: {sql!r}")
    if _FORBIDDEN_SQL.search(text):
        raise WriteGuardError(f"refused write/DDL keyword in SQL: {sql!r}")
    return text


def _deny_writes(action, arg1, _arg2, _db, _trigger):
    if action == sqlite3.SQLITE_PRAGMA:
        return (sqlite3.SQLITE_OK
                if str(arg1).lower() in ("table_info", "index_list")
                else sqlite3.SQLITE_DENY)
    allowed = {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ,
               sqlite3.SQLITE_FUNCTION, sqlite3.SQLITE_TRANSACTION}
    return sqlite3.SQLITE_OK if action in allowed else sqlite3.SQLITE_DENY


def _resolve_local_path(spec: str, role: str) -> Path:
    lowered = spec.lower()
    if lowered.startswith(REMOTE_PREFIXES):
        raise WriteGuardError(
            f"refused remote {role} spec (zero-network tool; use a local "
            f"SQLite export): {spec!r}")
    raw = spec[5:] if lowered.startswith("file:") else spec
    raw = raw.split("?", 1)[0]
    if any(part in raw.lower() for part in FORBIDDEN_NAME_PARTS):
        raise WriteGuardError(
            f"refused {role} naming the frozen archive "
            f"(paper_v1/tradinghistory-rohithvvs): {spec!r}")
    path = Path(raw).expanduser()
    if not path.is_file():
        raise WriteGuardError(f"refused missing {role} file: {spec!r}")
    return path


def open_readonly(spec: str, role: str = "database") -> sqlite3.Connection:
    """Open a local SQLite file strictly read-only (mode=ro + authorizer)."""
    path = _resolve_local_path(spec, role)
    uri = "file:" + quote(str(path.resolve())) + "?mode=ro"
    conn = sqlite3.connect(uri, uri=True)
    conn.set_authorizer(_deny_writes)
    return conn


def _query(conn, sql, params=()):
    return conn.execute(guard_sql(sql), params).fetchall()


def _tables(conn):
    rows = _query(conn, "SELECT name FROM sqlite_master WHERE type='table' "
                        "AND name NOT LIKE 'sqlite_%' ORDER BY name")
    return [r[0] for r in rows]


def _columns(conn, table):
    if not _IDENT.match(table):
        raise WriteGuardError(f"refused unsafe table name: {table!r}")
    rows = _query(conn, f'PRAGMA table_info("{table}")')
    return [(r[1], r[5]) for r in rows]  # (name, pk position)


def _date_column(names):
    for wanted in _DATE_COLUMN_PREFERENCE:
        if wanted in names:
            return wanted
    for name in names:
        if "date" in name or name.endswith("_at"):
            return name
    return None


def _parse_day(value):
    if value is None:
        return None
    text = str(value)[:10]
    try:
        return date.fromisoformat(text)
    except ValueError:
        try:
            return datetime.fromisoformat(str(value)).date()
        except ValueError:
            return None


def _table_snapshot(conn, table, columns, cutoff, max_rows):
    names = [c[0] for c in columns]
    pk = [c[0] for c in sorted((c for c in columns if c[1]), key=lambda c: c[1])]
    date_col = _date_column(names)
    latest = None
    if date_col:
        latest = _query(conn, f'SELECT MAX("{date_col}") FROM "{table}"')[0][0]
    max_pk = None
    if len(pk) == 1:
        max_pk = _query(conn, f'SELECT MAX("{pk[0]}") FROM "{table}"')[0][0]
    order = ", ".join(f'"{c}"' for c in (pk or names[:1]))
    where, params = "", ()
    if date_col and cutoff is not None:
        where, params = f' WHERE "{date_col}" >= ?', (cutoff,)
    window_count = _query(
        conn, f'SELECT COUNT(*) FROM "{table}"{where}', params)[0][0]
    cols = ", ".join(f'"{c}"' for c in names)
    rows = _query(
        conn,
        f'SELECT {cols} FROM "{table}"{where} ORDER BY {order} LIMIT ?',
        (*params, int(max_rows)))
    digest = hashlib.sha256()
    for row in rows:
        digest.update(repr(tuple(row)).encode())
        digest.update(b"\n")
    return {
        "latest": None if latest is None else str(latest),
        "max_pk": max_pk,
        "window_count": int(window_count),
        "digest": digest.hexdigest()[:16],
        "digest_rows": len(rows),
        "truncated": int(window_count) > len(rows),
    }


def audit(source: str, target: str, tables=None, window_days: int = 7,
          max_rows: int = 5000) -> dict:
    """Compare source vs target; return the report dict (never writes)."""
    src = open_readonly(source, "source")
    tgt = open_readonly(target, "target")
    try:
        src_tables, tgt_tables = _tables(src), _tables(tgt)
        wanted = list(tables) if tables else sorted(set(src_tables) | set(tgt_tables))
        results = []
        for table in wanted:
            if not _IDENT.match(table):
                raise WriteGuardError(f"refused unsafe table name: {table!r}")
            if table not in src_tables or table not in tgt_tables:
                results.append({
                    "table": table, "status": "MISSING_TABLE",
                    "missing_in": "source" if table not in src_tables else "target",
                    "reasons": ["missing_table"]})
                continue
            src_cols, tgt_cols = _columns(src, table), _columns(tgt, table)
            names = [c[0] for c in src_cols]
            date_col = _date_column(names)
            cutoff = None
            if date_col:
                latest_src = _query(
                    src, f'SELECT MAX("{date_col}") FROM "{table}"')[0][0]
                day = _parse_day(latest_src)
                if day is not None:
                    cutoff = (day - timedelta(days=int(window_days))).isoformat()
            s = _table_snapshot(src, table, src_cols, cutoff, max_rows)
            t = _table_snapshot(tgt, table, tgt_cols, cutoff, max_rows)
            reasons = []
            if [c[0] for c in src_cols] != [c[0] for c in tgt_cols]:
                reasons.append("schema")
            if s["latest"] != t["latest"]:
                reasons.append("latest")
            if s["window_count"] != t["window_count"]:
                reasons.append("window_count")
            if s["digest"] != t["digest"] or s["truncated"] != t["truncated"]:
                reasons.append("digest")
            if s["max_pk"] != t["max_pk"]:
                reasons.append("max_pk")
            results.append({
                "table": table,
                "status": "PASS" if not reasons else "DRIFT",
                "reasons": reasons,
                "source": s, "target": t,
                "delta": {
                    "window_count": t["window_count"] - s["window_count"],
                    "latest_match": s["latest"] == t["latest"],
                },
            })
        ok = all(r["status"] == "PASS" for r in results)
        return {"ok": ok, "window_days": int(window_days),
                "max_rows": int(max_rows), "tables": results,
                "summary": {
                    "pass": sum(r["status"] == "PASS" for r in results),
                    "drift": sum(r["status"] == "DRIFT" for r in results),
                    "missing_table": sum(
                        r["status"] == "MISSING_TABLE" for r in results)}}
    finally:
        src.close()
        tgt.close()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--source", required=True)
    parser.add_argument("--target", required=True)
    parser.add_argument("--tables", help="comma-separated table names")
    parser.add_argument("--window-days", type=int, default=7)
    parser.add_argument("--max-rows", type=int, default=5000)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    tables = ([t.strip() for t in args.tables.split(",") if t.strip()]
              if args.tables else None)
    try:
        report = audit(args.source, args.target, tables=tables,
                       window_days=args.window_days, max_rows=args.max_rows)
    except (WriteGuardError, sqlite3.Error) as exc:
        print(f"REFUSED/ERROR: {exc}")
        return 2
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for row in report["tables"]:
            extra = ""
            if row["status"] == "DRIFT":
                extra = (f" reasons={','.join(row['reasons'])} "
                         f"window_delta={row['delta']['window_count']:+d} "
                         f"src_latest={row['source']['latest']} "
                         f"tgt_latest={row['target']['latest']}")
            elif row["status"] == "MISSING_TABLE":
                extra = f" missing_in={row['missing_in']}"
            print(f"{row['status']:<13} {row['table']}{extra}")
        print("PASS" if report["ok"] else "DRIFT DETECTED",
              f"({report['summary']}, window={report['window_days']}d)")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
