"""WP-52.4 (S3): db_sync reads each source window page ONCE and writes
it to every target. With 2 targets the source must see exactly the
same queries (count, SQL and rows) as with 1 target -- never 2x.

Local temp SQLite only. No Turso, no network, no node.
"""
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import daily_db_sync as dds
from test_daily_db_sync import BatchOnlyTarget, SqliteFake, _build_db

IST = ZoneInfo('Asia/Kolkata')
NOW = datetime(2026, 12, 11, 19, 0, tzinfo=IST)
ENV2 = {'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
        'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-db1',
        'TURSO_SYNC_TARGET2_URL': 'libsql://db3.example',
        'TURSO_SYNC_TARGET2_AUTH_TOKEN': 'tok-db3'}


class RecordingSource(SqliteFake):
    def __init__(self, conn):
        super().__init__(conn)
        self.queries = []

    def query(self, sql, args=()):
        rows = super().query(sql, args)
        self.queries.append((sql, tuple(args), len(rows)))
        return rows


class FailingTarget:
    def batch(self, statements):
        raise RuntimeError('target_down')


class ReadOnceSyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src_conn = _build_db(Path(self.tmp.name) / 'src.sqlite')
        self.tgt1_conn = _build_db(Path(self.tmp.name) / 'tgt1.sqlite')
        self.tgt2_conn = _build_db(Path(self.tmp.name) / 'tgt2.sqlite')
        self._seed()

    def tearDown(self):
        for conn in (self.src_conn, self.tgt1_conn, self.tgt2_conn):
            conn.close()
        self.tmp.cleanup()

    def _seed(self):
        # > PAGE_ROWS would page; keep small here, paging itself is
        # pinned by test_daily_db_sync_memory. Several tables so the
        # read-once claim covers discovery + every window table.
        self.src_conn.executemany(
            'INSERT INTO paper_events(namespace,event_id,run_id,'
            'session_day,source_at,recorded_at,event_type,severity,'
            'outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            [('paper_v2', 'ev-%d' % i, 'run-1', '2026-12-11',
              '2026-12-11T09:15:00', '2026-12-11T09:15:00',
              'QUOTE', 'INFO', 'OK', '{}') for i in range(25)])
        self.src_conn.executemany(
            'INSERT INTO paper_pnl(namespace,day,as_of,report_json)'
            ' VALUES(?,?,?,?)',
            [('paper_v2', d, d + 'T18:00:00', '{}')
             for d in ('2026-12-09', '2026-12-11')])
        self.src_conn.execute(
            'INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?)',
            ('paper_v2', 'k1', 'v1'))
        self.src_conn.commit()

    def _run(self, targets, dry_run=False):
        source = RecordingSource(self.src_conn)
        rep, code = dds.run_sync(now=NOW, dry_run=dry_run, source=source,
                                 targets=targets, env=ENV2)
        return rep, code, source

    def _count(self, conn, table):
        return conn.execute(
            'SELECT COUNT(*) FROM %s' % table).fetchone()[0]

    def test_two_targets_read_source_exactly_once(self):
        rep1, code1, src1 = self._run(
            [('db1', BatchOnlyTarget(self.tgt1_conn))])
        self.assertEqual(code1, 0, rep1)
        # Fresh second target DB state is irrelevant to reads; run the
        # 2-target sync and compare the source query stream exactly.
        rep2, code2, src2 = self._run(
            [('db1', BatchOnlyTarget(self.tgt1_conn)),
             ('db3', BatchOnlyTarget(self.tgt2_conn))])
        self.assertEqual(code2, 0, rep2)
        self.assertEqual(src2.queries, src1.queries,
                         '2 targets must not re-read the source window')
        rows_read = sum(n for _sql, _args, n in src2.queries)
        self.assertEqual(rows_read,
                         sum(n for _sql, _args, n in src1.queries))
        # Both targets received the window.
        for conn in (self.tgt1_conn, self.tgt2_conn):
            self.assertEqual(self._count(conn, 'paper_events'), 25)
            self.assertEqual(self._count(conn, 'paper_pnl'), 2)
            self.assertEqual(self._count(conn, 'paper_meta'), 1)
        # Per-target reports still report the same read/write counts.
        for name in ('db1', 'db3'):
            self.assertEqual(
                rep2['targets'][name]['tables']['paper_events']['read'],
                25)
            self.assertEqual(
                rep2['targets'][name]['tables']['paper_events']
                ['written'], 25)

    def test_dry_run_two_targets_reads_once_writes_nothing(self):
        rep, code, src = self._run(
            [('db1', BatchOnlyTarget(self.tgt1_conn)),
             ('db3', BatchOnlyTarget(self.tgt2_conn))], dry_run=True)
        self.assertEqual(rep['status'], 'dry_run')
        self.assertEqual(self._count(self.tgt1_conn, 'paper_events'), 0)
        self.assertEqual(self._count(self.tgt2_conn, 'paper_events'), 0)
        _rep1, _code1, src1 = self._run(
            [('db1', BatchOnlyTarget(self.tgt1_conn))], dry_run=True)
        self.assertEqual(src.queries, src1.queries)

    def test_one_target_failing_does_not_block_or_reread(self):
        rep, code, src = self._run(
            [('db1', FailingTarget()),
             ('db3', BatchOnlyTarget(self.tgt2_conn))])
        self.assertEqual(code, 3, rep)  # partial, not silent ok
        self.assertEqual(rep['targets']['db1']['status'], 'partial')
        self.assertTrue(rep['targets']['db1']['failed'])
        self.assertEqual(rep['targets']['db3']['status'], 'ok')
        self.assertEqual(self._count(self.tgt2_conn, 'paper_events'), 25)
        _rep1, _code1, src1 = self._run(
            [('db3', BatchOnlyTarget(self.tgt2_conn))])
        self.assertEqual(src.queries, src1.queries)


if __name__ == '__main__':
    unittest.main()
