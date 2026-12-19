"""WP-52.7a: adaptive dashboard_daily_summary writer (local SQLite only).

The writer is not called from adaptive_eod until WP-52.9a (S6) and its
DDL is Gate-G1 code only; here it runs against an in-memory fixture.
"""
import json
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
import adaptive_summary as summary  # noqa: E402


class FakeDb:
    def __init__(self):
        self.conn = sqlite3.connect(':memory:')
        self.conn.row_factory = sqlite3.Row
        self.conn.executescript(
            'CREATE TABLE adaptive_candidate_trades(namespace TEXT,strategy INTEGER,'
            'symbol TEXT,entry_date TEXT,exit_date TEXT,qty INTEGER,entry_price REAL,'
            'exit_price REAL,net_pnl_paise INTEGER,mode TEXT,simulated INTEGER,'
            'recorded_at TEXT,PRIMARY KEY(namespace,strategy,symbol,entry_date));'
            'CREATE TABLE adaptive_candidate_daily(namespace TEXT,strategy INTEGER,'
            'trade_date TEXT,equity_paise INTEGER,mode TEXT,simulated INTEGER,'
            'recorded_at TEXT,PRIMARY KEY(namespace,strategy,trade_date));')
        rows = [
            ('adaptive_v1', 101, 'ABB-EQ', '2026-12-01', '2026-12-08', 10, 100, 120, 20000, 'shadow'),
            ('adaptive_v1', 205, 'TCS-EQ', '2026-12-10', None, 10, 3000, None, None, 'shadow'),
            ('adaptive_v1', 101, 'ABB-EQ', '2025-01-06', '2025-01-13', 10, 100, 150, 50000, 'replay'),
        ]
        self.conn.executemany(
            'INSERT INTO adaptive_candidate_trades VALUES(?,?,?,?,?,?,?,?,?,?,1,?)',
            [r + ('2026-12-17T12:00:00Z',) for r in rows])
        self.conn.execute(
            'INSERT INTO adaptive_candidate_daily VALUES(?,?,?,?,?,1,?)',
            ('adaptive_v1', 101, '2026-12-17', 52000000, 'shadow', '2026-12-17T12:00:00Z'))

    def query(self, sql, args=()):
        return [dict(r) for r in self.conn.execute(sql, args)]

    def batch(self, statements):
        for sql, args in statements:
            self.conn.execute(sql, args)
        self.conn.commit()


class AdaptiveSummaryTest(unittest.TestCase):
    def test_write_summary_live_shadow_shape_and_evidence_split(self):
        db = FakeDb()
        out = summary.write_summary(db, '2026-12-17', computed_at='2026-12-17T12:30:00Z')
        self.assertEqual(out, {'status': 'ok', 'book': 'adaptive',
                               'evidence': 'live_shadow',
                               'trade_date': '2026-12-17',
                               'views': ['overview', 'analytics']})
        rows = db.query('SELECT book,view,trade_date,payload_json,computed_at '
                        'FROM dashboard_daily_summary ORDER BY view')
        self.assertEqual([r['view'] for r in rows], ['analytics', 'overview'])
        overview = json.loads(rows[1]['payload_json'])
        self.assertEqual(overview['book'], 'adaptive')
        self.assertEqual(overview['evidence'], 'live_shadow')
        # Replay trade (50000) is never summed into live_shadow.
        self.assertEqual(overview['totals']['closedTrades'], 1)
        self.assertEqual(overview['totals']['realized'], 200)
        self.assertEqual(len(overview['performance']), 17)
        analytics = json.loads(rows[0]['payload_json'])
        self.assertEqual(analytics['totals']['gross_paise'], 20000)
        self.assertEqual(analytics['eods'][0]['equity_paise'], 52000000)
        # Idempotent: a re-run replaces, never duplicates.
        summary.write_summary(db, '2026-12-17', computed_at='2026-12-17T13:00:00Z')
        self.assertEqual(len(db.query('SELECT * FROM dashboard_daily_summary')), 2)

    def test_bad_evidence_rejected_and_ddl_is_if_not_exists(self):
        with self.assertRaises(ValueError):
            summary.write_summary(FakeDb(), '2026-12-17', evidence='mixed')
        self.assertIn('CREATE TABLE IF NOT EXISTS dashboard_daily_summary',
                      summary.DDL)
        for sql in (summary.TRADES_AGG_SQL, summary.DAILY_SQL):
            self.assertIn('LIMIT', sql)
            self.assertIn('namespace=?', sql)


if __name__ == '__main__':
    unittest.main()
