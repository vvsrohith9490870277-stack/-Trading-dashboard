#!/usr/bin/env python3
"""SM-1 (W53): resolve explicitly named stale support_findings rows.

Safe, auditable, append-only cleanup without hand-written SQL:

* Dry-run by default: prints the matching latest-seq OPEN rows for
  the named --correlation-id values and writes nothing (the local
  SQLite file is opened mode=ro).
* Writes only with an explicit --apply, and only through
  support_agent.transition_finding(..., 'RESOLVED', ...) — a new
  append-only row per finding, support tables only, never UPDATE
  or DELETE. Already-RESOLVED (or otherwise non-OPEN) rows are
  skipped, so re-running --apply is a no-op.
* Hard guards: the frozen archive (paper_v1 /
  tradinghistory-rohithvvs) is refused as namespace or database
  name, and remote specs (libsql://, https://, ...) are refused —
  this tool opens a local SQLite file only and handles no
  credentials. Wiring it to a live database is a separate,
  explicitly approved decision; do not run --apply against live
  DB2 from here.

Usage:
    python3 scripts/resolve_stale_findings.py --db support.db \
        --namespace paper_v2 \
        --correlation-id archive_coverage:2026-12-15 \
        --correlation-id archive_coverage:2026-12-16 \
        --reason superseded_pre_w51 [--apply]

Exit codes: 0 = done (dry-run or applied), 2 = refused/unreadable.
"""
from __future__ import annotations

import argparse
import json
import sqlite3
import sys
from pathlib import Path
from urllib.parse import quote

sys.path.insert(
    0, str(Path(__file__).resolve().parent.parent
           / 'automation' / 'paper-trading'))

import support_agent as sa  # noqa: E402

FORBIDDEN_NAME_PARTS = ('paper_v1', 'tradinghistory-rohithvvs')
REMOTE_PREFIXES = ('libsql://', 'https://', 'http://', 'wss://', 'ws://')
ACTOR = 'resolve_stale_findings_cli'


class RefusedError(ValueError):
    """Raised when a namespace/database spec is refused by a guard."""


def _guard_namespace(namespace):
    lowered = str(namespace).lower()
    for part in FORBIDDEN_NAME_PARTS:
        if part in lowered:
            raise RefusedError(
                f'refused namespace naming the frozen archive '
                f'({part}): {namespace!r}')
    if not str(namespace).strip():
        raise RefusedError('refused empty namespace')


def _guard_db_spec(spec):
    lowered = str(spec).lower()
    if lowered.startswith(REMOTE_PREFIXES):
        raise RefusedError(
            f'refused remote database spec (local SQLite file only; '
            f'no credentials handled here): {spec!r}')
    raw = spec[5:] if lowered.startswith('file:') else str(spec)
    raw = raw.split('?', 1)[0]
    for part in FORBIDDEN_NAME_PARTS:
        if part in raw.lower():
            raise RefusedError(
                f'refused database naming the frozen archive '
                f'({part}): {spec!r}')
    path = Path(raw).expanduser()
    if not path.is_file():
        raise RefusedError(f'refused missing database file: {spec!r}')
    return path


class SqliteDB:
    """query/batch adapter over sqlite3, the shape support_agent uses."""

    def __init__(self, path, read_only=False):
        if read_only:
            uri = 'file:' + quote(str(Path(path).resolve())) + '?mode=ro'
            self._conn = sqlite3.connect(uri, uri=True)
        else:
            self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row

    def query(self, sql, args=()):
        return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def batch(self, statements):
        with self._conn:
            for sql, args in statements:
                self._conn.execute(sql, args)

    def close(self):
        self._conn.close()


def find_open_findings(db, namespace, correlation_ids):
    """Latest-seq OPEN rows for the named correlation_ids, oldest first."""
    ids = list(dict.fromkeys(correlation_ids))
    if not ids:
        return []
    placeholders = ','.join('?' * len(ids))
    rows = db.query(
        'SELECT finding_id,detector,correlation_id,status,status_seq,'
        'session_day,severity,details_json FROM support_findings f'
        ' WHERE namespace=?'
        f' AND correlation_id IN ({placeholders})'
        ' AND status_seq=(SELECT MAX(status_seq) FROM support_findings'
        ' WHERE namespace=f.namespace AND finding_id=f.finding_id)'
        ' ORDER BY session_day, correlation_id, finding_id',
        (namespace, *ids))
    open_rows = []
    for row in rows:
        try:
            details = json.loads(row.get('details_json') or '{}')
        except Exception:
            details = {}
        chain = details.get('_chain', {})
        if chain.get('status', row.get('status')) != 'OPEN':
            continue
        row = dict(row)
        row['severity'] = chain.get('severity', row.get('severity'))
        open_rows.append(row)
    return open_rows


def resolve_stale_findings(db, namespace, correlation_ids, reason,
                           apply=False, recorded_at=None):
    """Dry-run (default) or resolve the named OPEN findings.

    Returns {'apply', 'matched', 'resolved', 'skipped'} where
    'matched'/'resolved' are finding row dicts and 'skipped' lists
    requested correlation_ids with no OPEN row (already resolved,
    acknowledged, or unknown). Writes happen only when apply=True
    and only via support_agent.transition_finding (append-only).
    """
    _guard_namespace(namespace)
    if not str(reason).strip():
        raise RefusedError('refused empty --reason')
    ids = list(dict.fromkeys(correlation_ids))
    matched = find_open_findings(db, namespace, ids)
    matched_ids = {r['correlation_id'] for r in matched}
    skipped = [cid for cid in ids if cid not in matched_ids]
    resolved = []
    if apply:
        for row in matched:
            result = sa.transition_finding(
                db, namespace, row['finding_id'], 'RESOLVED',
                note=str(reason), recorded_at=recorded_at, actor=ACTOR,
                extra_details={'resolved_by': ACTOR,
                               'resolve_reason': str(reason)})
            resolved.append({**row, 'new_status_seq': result['status_seq']})
    return {'apply': bool(apply), 'matched': matched,
            'resolved': resolved, 'skipped': skipped}


def main(argv=None):
    parser = argparse.ArgumentParser(
        description='Resolve named stale support_findings rows '
                    '(dry-run unless --apply).')
    parser.add_argument('--db', required=True,
                        help='local SQLite database file')
    parser.add_argument('--namespace', required=True)
    parser.add_argument('--correlation-id', action='append',
                        required=True, dest='correlation_ids',
                        help='correlation_id to resolve (repeatable)')
    parser.add_argument('--reason', required=True,
                        help="audit reason, e.g. superseded_pre_w51")
    parser.add_argument('--apply', action='store_true',
                        help='actually write RESOLVED transitions '
                             '(default: dry-run, zero writes)')
    args = parser.parse_args(argv)
    try:
        _guard_namespace(args.namespace)
        path = _guard_db_spec(args.db)
        db = SqliteDB(path, read_only=not args.apply)
        try:
            report = resolve_stale_findings(
                db, args.namespace, args.correlation_ids, args.reason,
                apply=args.apply)
        finally:
            db.close()
    except (RefusedError, sqlite3.Error) as exc:
        print(f'refused: {exc}', file=sys.stderr)
        return 2
    mode = 'APPLY' if report['apply'] else 'DRY-RUN (no writes)'
    print(f"{mode}: namespace={args.namespace} reason={args.reason}")
    for row in report['matched']:
        print(f"  OPEN {row['correlation_id']} day={row['session_day']} "
              f"detector={row['detector']} severity={row['severity']} "
              f"finding_id={row['finding_id']} "
              f"status_seq={row['status_seq']}")
    for cid in report['skipped']:
        print(f'  SKIP {cid} (no OPEN row: already resolved or unknown)')
    print(f"matched={len(report['matched'])} "
          f"resolved={len(report['resolved'])} "
          f"skipped={len(report['skipped'])}")
    if not report['apply'] and report['matched']:
        print('Re-run with --apply to write these RESOLVED transitions.')
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
