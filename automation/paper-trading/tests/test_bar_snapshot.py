"""WP-52.3 scan fetch-once snapshot tests.

Local SQLite fixture only: no Turso, no network. The counting fake DB
wraps a real SQLite daily_ohlcv table and counts every bar-read
statement, so "one bar-read pass per scan" is measured, not assumed.
"""
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import bar_snapshot as bs
import engine as e

TARGET = '2026-11-19'
DATES = ['2026-11-%02d' % d for d in range(2, 20)]


class CountingDB:
    """db.query seam over a local SQLite daily_ohlcv (engine.DB shape)."""

    def __init__(self, symbols=60):
        self.con = sqlite3.connect(':memory:')
        self.con.execute(
            'CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL,'
            ' symbol TEXT NOT NULL, open REAL, high REAL, low REAL,'
            ' close REAL, volume INTEGER, turnover REAL, source TEXT,'
            ' loaded_at TEXT, PRIMARY KEY(trade_date, symbol))')
        self.con.execute(
            'CREATE INDEX daily_ohlcv_symbol_trade_date_idx'
            ' ON daily_ohlcv(symbol, trade_date)')
        self.symbols = ['SYM%03d-EQ' % i for i in range(symbols)]
        rows = []
        for i, sym in enumerate(self.symbols):
            for j, day in enumerate(DATES):
                if i == 3 and j == 5:
                    continue  # a genuine gap
                # Integer-valued prices on one symbol: JSON/SQLite type
                # round-trip must not change the frame.
                px = 100 if i == 1 else 100.0 + i + j / 10.0
                vol = None if (i == 2 and j == 0) else 1000 + j
                rows.append((day, sym, px, px + 1, px - 1, px, vol,
                             100000.0, 'TEST', '2026-11-20T00:00:00'))
        self.con.executemany(
            'INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?,?,?,?)', rows)
        self.con.commit()
        self.bar_statements = 0
        self.statements = []

    def query(self, sql, args=(), tuples=False):
        self.statements.append(sql)
        if 'FROM daily_ohlcv' in sql:
            self.bar_statements += 1
        cur = self.con.execute(sql, list(args))
        if tuples:
            return {'columns': [d[0] for d in cur.description],
                    'rows': [list(r) for r in cur.fetchall()]}
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


def frame_bytes(frame):
    return (frame.to_csv(index=False).encode(),
            tuple(str(d) for d in frame.dtypes),
            tuple(frame.columns))


class SnapshotTests(unittest.TestCase):
    def setUp(self):
        self.db = CountingDB()
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name) / 'snaps'

    def tearDown(self):
        self.tmp.cleanup()

    def acquire(self, reuse_ok=False, symbols=None, target=TARGET,
                identity='test_ns|fixture', now_ts=1000000.0):
        return e._acquire_bar_snapshot(
            self.db, symbols or self.db.symbols, target,
            reuse_ok=reuse_ok, directory=self.dir, identity=identity,
            now_ts=now_ts)

    def test_frame_byte_identical_to_read_history(self):
        snap = self.acquire()
        self.assertIsNotNone(snap)
        for chunk in (self.db.symbols[:10], self.db.symbols[10:25],
                      ['SYM003-EQ'], ['NOPE-EQ']):
            want = e.read_history(self.db, chunk, TARGET)
            got = e._snapshot_frame(snap, chunk, TARGET)
            self.assertEqual(frame_bytes(got), frame_bytes(want), chunk)

    def test_one_bar_read_pass_per_scan(self):
        # 60 symbols: build = ceil(60/11)=6 statements + 1
        # target-date probe. Pass A/B chunk reads are local: zero
        # further bar statements however many chunks are read. (At
        # the real 692-symbol scale: 63+1=64 vs the 140-statement
        # pass A/B baseline, at least halved; see FetchOnceCounting.)
        snap = self.acquire()
        self.assertIsNotNone(snap)
        self.assertEqual(self.db.bar_statements, 7)
        for _pass in range(2):
            for i in range(0, 60, 10):
                e._snapshot_frame(snap, self.db.symbols[i:i + 10], TARGET)
        self.assertEqual(self.db.bar_statements, 7)

    def test_reuse_when_allowed_and_probe_unchanged(self):
        first = self.acquire(reuse_ok=True)
        self.assertFalse(first.reused)
        before = self.db.bar_statements
        second = self.acquire(reuse_ok=True, now_ts=1000000.0 + 1500)
        self.assertTrue(second.reused)
        # Reuse costs only the 1-statement probe, no history re-read.
        self.assertEqual(self.db.bar_statements - before, 1)
        self.assertEqual(
            frame_bytes(e._snapshot_frame(second, self.db.symbols[:10],
                                          TARGET)),
            frame_bytes(e.read_history(self.db, self.db.symbols[:10],
                                       TARGET)))

    def test_rebuild_when_reuse_not_allowed(self):
        self.acquire(reuse_ok=True)
        before = self.db.bar_statements
        snap = self.acquire(reuse_ok=False, now_ts=1000000.0 + 60)
        self.assertFalse(snap.reused)
        self.assertEqual(self.db.bar_statements - before, 7)

    def test_rebuild_when_target_bar_arrives(self):
        self.acquire(reuse_ok=True)
        self.db.con.execute(
            "INSERT INTO daily_ohlcv VALUES('2026-11-19','NEW-EQ',"
            "10,11,9,10,100,1000,'TEST','2026-11-20T01:00:00')")
        self.db.con.commit()
        snap = self.acquire(reuse_ok=True, now_ts=1000000.0 + 60)
        self.assertFalse(snap.reused)

    def test_rebuild_when_snapshot_too_old(self):
        self.acquire(reuse_ok=True)
        snap = self.acquire(reuse_ok=True,
                            now_ts=1000000.0 + bs.MAX_AGE_SECONDS + 1)
        self.assertFalse(snap.reused)

    def test_rebuild_when_symbols_change(self):
        self.acquire(reuse_ok=True)
        snap = self.acquire(reuse_ok=True,
                            symbols=self.db.symbols[:-1],
                            now_ts=1000000.0 + 60)
        self.assertFalse(snap.reused)

    def test_cleanup_keeps_at_most_two_snapshot_files(self):
        for n, target in enumerate(
                ['2026-11-16', '2026-11-17', '2026-11-18', TARGET]):
            snap = self.acquire(target=target,
                                now_ts=1000000.0 + n * 10)
            self.assertIsNotNone(snap)
        files = list(self.dir.glob('bar-snapshot-*.sqlite'))
        self.assertLessEqual(len(files), 2)

    def test_fail_closed_reader_error_returns_none(self):
        with patch.object(e, 'read_history',
                          side_effect=RuntimeError('boom')):
            self.assertIsNone(self.acquire())

    def test_fail_closed_unwritable_directory_returns_none(self):
        blocker = Path(self.tmp.name) / 'blocker'
        blocker.write_text('x')
        snap = e._acquire_bar_snapshot(
            self.db, self.db.symbols, TARGET, reuse_ok=False,
            directory=blocker / 'snaps', identity='test_ns|fixture',
            now_ts=1000000.0)
        self.assertIsNone(snap)

    def test_corrupt_snapshot_rebuilds(self):
        snap = self.acquire(reuse_ok=True)
        Path(snap.path).write_bytes(b'not sqlite')
        again = self.acquire(reuse_ok=True, now_ts=1000000.0 + 60)
        self.assertIsNotNone(again)
        self.assertFalse(again.reused)
        self.assertEqual(len(e._snapshot_frame(
            again, self.db.symbols[:1], TARGET)), len(DATES))

    def test_snapshot_read_error_falls_back_to_read_history(self):
        snap = self.acquire()
        holder = [snap]
        Path(snap.path).write_bytes(b'not sqlite')
        frame = e._history_frame(self.db, holder, self.db.symbols[:5],
                                 TARGET)
        self.assertEqual(
            frame_bytes(frame),
            frame_bytes(e.read_history(self.db, self.db.symbols[:5],
                                       TARGET)))
        self.assertIsNone(holder[0], 'broken snapshot must be disabled')

    def test_history_frame_without_snapshot_is_read_history(self):
        holder = [None]
        frame = e._history_frame(self.db, holder, self.db.symbols[:5],
                                 TARGET)
        self.assertEqual(
            frame_bytes(frame),
            frame_bytes(e.read_history(self.db, self.db.symbols[:5],
                                       TARGET)))


if __name__ == '__main__':
    unittest.main()
