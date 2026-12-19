"""WP-52.3 scan fetch-once bar snapshot (local SQLite, read-only use).

The 08:45 scan used to read the whole bar history twice from Turso:
pass A (prefilter gates) and pass B (strategy loop), one node db.mjs
child per 10-symbol chunk per pass. This module reads the history
once per scan into a local SQLite file; both passes then read chunks
from that file, so no Turso statement (and no node child) is spent
per chunk in either pass. The 09:10 scan-finalise reuses the same
file when the caller proves nothing wrote bars in between (see
engine._acquire_bar_snapshot for the reuse rule).

Contract:
- The caller supplies `reader(symbols, target) -> iterable of
  (symbol, trade_date, open, high, low, close, volume) rows` (the
  engine's read_history frame, adapted) and `probe() -> hashable`
  (a cheap target-date fingerprint). This module never talks to
  Turso itself and never writes anywhere except the snapshot file.
- Any snapshot error returns None from acquire(); the caller then
  falls back to the existing per-chunk read_history path unchanged
  (fail closed to the old behaviour, never to invented data).
- At most MAX_FILES snapshot files are kept in the directory.
- Rows are stored exactly as read; chunk reads return them ordered
  by (symbol, trade_date), the same order read_history returns, so
  the caller's DataFrame is byte-identical to the direct read.
"""
import hashlib
import os
import sqlite3
import time
from pathlib import Path

# Symbols per reader call while building. Measured on the 692-symbol
# fixture (WP-52.3 G-RAM): 25 symbols pushed the node db.mjs child's
# JSON peak to 168 MB and the scan tree to 270 MB, above the 228 MB
# baseline; 11 keeps the tree at/below baseline while the build is
# still 63 statements + 1 probe against the 140-statement pass A/B
# baseline (at least halved).
BUILD_CHUNK = 11
# A snapshot may be reused (scan-finalise) for at most this long.
# 08:45 scan -> 09:10 finalise is 25 minutes; 2 hours also covers a
# manual morning rerun. Provisional value (WP-52.3, Gate G1 pending).
MAX_AGE_SECONDS = 2 * 60 * 60
MAX_FILES = 2

_SCHEMA = (
    'CREATE TABLE bars(symbol TEXT NOT NULL, trade_date TEXT NOT NULL,'
    ' open REAL, high REAL, low REAL, close REAL, volume INTEGER,'
    ' PRIMARY KEY(symbol, trade_date)) WITHOUT ROWID')
_META_SCHEMA = 'CREATE TABLE meta(key TEXT PRIMARY KEY, value TEXT)'


def _key(identity, symbols, target):
    h = hashlib.sha256()
    h.update(str(identity).encode())
    h.update(b'\0')
    h.update('\0'.join(symbols).encode())
    h.update(b'\0')
    h.update(str(target).encode())
    return h.hexdigest()[:24]


class Snapshot:
    """A built (or reused) snapshot file. Reads open a fresh
    read-only connection per chunk: no handle is held across the
    scan, and consumers can never write to the snapshot."""

    def __init__(self, path, reused, rows):
        self.path = str(path)
        self.reused = reused
        self.rows = rows

    def read(self, symbols, target):
        con = sqlite3.connect('file:%s?mode=ro' % self.path, uri=True)
        try:
            cur = con.execute(
                'SELECT symbol,trade_date,open,high,low,close,volume'
                ' FROM bars WHERE symbol IN ('
                + ','.join('?' * len(symbols))
                + ') AND trade_date<=? ORDER BY symbol,trade_date',
                list(symbols) + [str(target)])
            return cur.fetchall()
        finally:
            con.close()


def _meta(path):
    con = sqlite3.connect('file:%s?mode=ro' % path, uri=True)
    try:
        return dict(con.execute('SELECT key,value FROM meta').fetchall())
    finally:
        con.close()


def _cleanup(directory, keep_path):
    """Keep at most MAX_FILES snapshot files (newest first); the
    file in use is always kept. Best-effort: a failed delete only
    leaves a stale file for the next cleanup."""
    try:
        files = sorted(Path(directory).glob('bar-snapshot-*.sqlite'),
                       key=lambda p: p.stat().st_mtime, reverse=True)
    except OSError:
        return
    keep = {str(keep_path)}
    for p in files:
        if len(keep) >= MAX_FILES:
            break
        keep.add(str(p))
    for p in files:
        if str(p) in keep:
            continue
        for suffix in ('', '-wal', '-shm', '-journal'):
            try:
                Path(str(p) + suffix).unlink(missing_ok=True)
            except OSError:
                pass


def _build(reader, probe_value, symbols, target, path, key, now_ts):
    """Stream the history once (BUILD_CHUNK symbols per reader call,
    each chunk freed before the next) into a temp file, then rename
    atomically over `path`. Returns the row count."""
    tmp = Path(str(path) + '.tmp-%d' % os.getpid())
    for suffix in ('', '-wal', '-shm', '-journal'):
        Path(str(tmp) + suffix).unlink(missing_ok=True)
    con = sqlite3.connect(str(tmp))
    rows = 0
    try:
        con.execute('PRAGMA journal_mode=OFF')
        con.execute('PRAGMA synchronous=OFF')
        con.execute(_SCHEMA)
        con.execute(_META_SCHEMA)
        for i in range(0, len(symbols), BUILD_CHUNK):
            chunk = symbols[i:i + BUILD_CHUNK]
            cur = con.executemany(
                'INSERT OR IGNORE INTO bars VALUES(?,?,?,?,?,?,?)',
                reader(chunk, target))
            rows += cur.rowcount if cur.rowcount > 0 else 0
        con.executemany(
            'INSERT INTO meta VALUES(?,?)',
            [('key', key), ('target', str(target)),
             ('probe', repr(probe_value)), ('rows', str(rows)),
             ('built_at', repr(float(now_ts)))])
        con.commit()
    finally:
        con.close()
    os.replace(tmp, path)
    return rows


def acquire(reader, probe, symbols, target, directory, identity,
            reuse_ok, now_ts=None):
    """Return a Snapshot, or None on any error (caller falls back).

    Reuse rule: an existing file is reused only when `reuse_ok` (the
    caller proved this run wrote no bars), the key (identity +
    symbols + target) matches, it is younger than MAX_AGE_SECONDS,
    and the probe fingerprint is unchanged. Anything else rebuilds.
    The probe is taken before a build, so bars changing mid-build
    make the next reuse check fail and rebuild instead of serving
    a mixed snapshot twice.
    """
    try:
        if now_ts is None:
            now_ts = time.time()
        directory = Path(directory)
        directory.mkdir(parents=True, exist_ok=True)
        key = _key(identity, symbols, target)
        path = directory / ('bar-snapshot-%s-%s.sqlite'
                            % (target, key[:16]))
        probe_value = probe()
        if reuse_ok and path.exists():
            try:
                meta = _meta(path)
                if (meta.get('key') == key
                        and meta.get('probe') == repr(probe_value)
                        and 0 <= now_ts - float(meta['built_at'])
                        <= MAX_AGE_SECONDS):
                    _cleanup(directory, path)
                    return Snapshot(path, True, int(meta['rows']))
            except Exception:
                pass  # corrupt/foreign file: rebuild below
        rows = _build(reader, probe_value, symbols, target, path, key,
                      now_ts)
        _cleanup(directory, path)
        return Snapshot(path, False, rows)
    except Exception:
        return None
