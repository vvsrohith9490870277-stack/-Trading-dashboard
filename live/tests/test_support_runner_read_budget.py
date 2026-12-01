"""Turso read budget: live/support_runner reads the day's paper_events of
every namespace through the indexes (same rows as `WHERE session_day=?`,
which scanned the whole table). Local SQLite only."""
import sqlite3, sys, unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

import support_runner as sr


class DB:
    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row
        self.c.executescript((ROOT / 'automation' / 'paper-trading' / 'schema.sql').read_text())
        self.sql = []

    def query(self, sql, args=()):
        self.sql.append((sql, args))
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


class DayEventsTests(unittest.TestCase):
    def test_same_rows_as_the_session_day_scan_and_no_full_scan(self):
        db = DB()
        rows = []
        for ns in ('paper_exit_test_v1', 'paper_v1', 'paper_v2'):
            for i, day in enumerate(('2026-11-19', '2026-11-20', '2026-11-20')):
                rows.append((ns, '%s-%d' % (ns, i), 'r', day, day + 'T10:00:00+05:30', day + 'T10:00:00+05:30',
                             'stop_hit', 'INFO', 'ok', '{}'))
        db.c.executemany('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,'
                         'event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)', rows)
        got = sr.day_events_all_namespaces(db, '2026-11-20')
        want = db.query('SELECT * FROM paper_events WHERE session_day=?', ('2026-11-20',))
        key = lambda r: (r['namespace'], r['event_id'])
        self.assertEqual(sorted(got, key=key), sorted(want, key=key))
        self.assertEqual(len(got), 6)
        for sql, args in db.sql[:-1]:
            plan = [r[3] for r in db.c.execute('EXPLAIN QUERY PLAN ' + sql, args)]
            self.assertFalse(any(p.startswith('SCAN paper_events') for p in plan), (sql, plan))


if __name__ == '__main__':
    unittest.main()
