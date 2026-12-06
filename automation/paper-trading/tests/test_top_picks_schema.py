"""Task 2 tests: top-pick policy file, schema.sql table, ensure().

Uses a temp SQLite file via the engine DB helper (node db.mjs), like
test_history_sync. The DB file is removed in tearDown so no test
sqlite file is left behind.
"""
import json
import os
import sys
import unittest
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
sys.path.insert(0, str(Path(__file__).resolve().parent))
import engine as e
import top_picks as tp

ROOT = Path(__file__).resolve().parents[1]
BAR = '2026-11-09'


def _row_dicts(db, sql, args=()):
    return db.query(sql, args)


class SchemaTests(unittest.TestCase):
    def setUp(self):
        self.db = e.DB(str(e.ROOT / 'tests' / 'test_tpschema_')
                       + uuid.uuid4().hex + '.sqlite')
        self.path = Path(self.db.test_database)
        self.addCleanup(self._remove_db)

    def _remove_db(self):
        try:
            self.db.close_helper()
        except Exception:
            pass
        self.path.unlink(missing_ok=True)
        for suffix in ('-wal', '-shm', '-journal'):
            Path(str(self.path) + suffix).unlink(missing_ok=True)

    def test_ensure_creates_table_on_empty_db_and_is_idempotent(self):
        # No engine.init: ensure() alone must create the table, as on
        # Render where the supervisor never runs init.
        tp.ensure(self.db)
        rows = _row_dicts(
            self.db,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='paper_top_picks'")
        self.assertEqual([r['name'] for r in rows], ['paper_top_picks'])
        idx = _row_dicts(
            self.db,
            "SELECT name FROM sqlite_master WHERE type='index' "
            "AND name='paper_top_picks_ns_bar_idx'")
        self.assertEqual([r['name'] for r in idx],
                         ['paper_top_picks_ns_bar_idx'])
        # Second call is a no-op (memoised) and the raw DDL is itself
        # idempotent when run twice.
        tp.ensure(self.db)
        self.db.batch([(tp.SCHEMA, ()), (tp.INDEX_SQL, ())])
        rows = _row_dicts(
            self.db,
            "SELECT name FROM sqlite_master WHERE type='table' "
            "AND name='paper_top_picks'")
        self.assertEqual(len(rows), 1)

    def test_schema_sql_has_table_if_not_exists(self):
        text = (ROOT / 'schema.sql').read_text()
        self.assertIn('CREATE TABLE IF NOT EXISTS paper_top_picks', text)
        self.assertIn('PRIMARY KEY(namespace,bar_date,strategy,rank)', text)
        self.assertIn("CHECK(state IN('PROVISIONAL','FINAL'))", text)
        self.assertIn("CHECK(label IN('TOP_PICK','BACKUP','NO_SIGNAL'))", text)
        self.assertIn('CREATE INDEX IF NOT EXISTS paper_top_picks_ns_bar_idx '
                      'ON paper_top_picks(namespace,bar_date)', text)
        # The module DDL is the same table as schema.sql.
        self.assertIn('paper_top_picks', tp.SCHEMA)
        self.assertIn('PRIMARY KEY(namespace,bar_date,strategy,rank)',
                      tp.SCHEMA)

    def test_policy_default_is_15000_and_not_frozen(self):
        policy = tp.load_policy()
        self.assertEqual(policy['real_money_limit_inr'], 15000.0)
        self.assertEqual(policy['version'], 'top_pick_v1')
        self.assertEqual(policy['weights'],
                         {'strength': 50, 'relative63': 30, 'volume': 20})
        self.assertEqual(policy['candidates_kept'], 3)
        self.assertEqual(policy['final_stamp_time_ist'], '09:10')
        lock = json.loads((ROOT / 'freeze_lock.json').read_text())
        self.assertNotIn('top_pick_policy.json', lock.get('files', {}))
        config_text = (ROOT / 'config.json').read_text()
        self.assertNotIn('top_pick', config_text)

    def test_primary_key_makes_writes_idempotent(self):
        tp.ensure(self.db)
        row = {'namespace': 'paper_v2', 'bar_date': BAR, 'strategy': 1,
               'rank': 1, 'state': 'PROVISIONAL', 'label': 'TOP_PICK',
               'symbol': 'AAA-EQ', 'signal_id': 'sig-AAA', 'score': 80.0,
               'unopposed': 0, 'components_json': '{}', 'candidates_n': 2,
               'signals_n': 2, 'missing_n': 0, 'excluded_json': '[]',
               'ref_close': 100.0, 'shares_at_limit': 150,
               'not_affordable': 0, 'limit_inr_used': 15000.0,
               'ranking_version': 'top_pick_v1',
               'created_at': '2026-11-09T08:45:00+05:30', 'finalized_at': None}
        cols = ', '.join(row.keys())
        placeholders = ', '.join('?' for _ in row)
        sql = ('INSERT INTO paper_top_picks(' + cols + ') VALUES('
               + placeholders + ') ON CONFLICT(namespace,bar_date,strategy,'
               'rank) DO UPDATE SET score=excluded.score')
        self.db.batch([(sql, tuple(row.values()))])
        row['score'] = 82.5
        self.db.batch([(sql, tuple(row.values()))])
        got = _row_dicts(
            self.db,
            'SELECT score FROM paper_top_picks WHERE namespace=? AND '
            "bar_date=? AND strategy=? AND rank=?",
            ('paper_v2', BAR, 1, 1))
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0]['score'], 82.5)

    def test_writes_use_paper_v2_namespace_only(self):
        tp.ensure(self.db)
        self.db.batch([(
            "INSERT INTO paper_top_picks(namespace,bar_date,strategy,rank,"
            "state,label,components_json,candidates_n,signals_n,"
            "ranking_version,created_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
            ('paper_v2', BAR, 1, 1, 'PROVISIONAL', 'NO_SIGNAL', '{}', 0, 0,
             'top_pick_v1', '2026-11-09T08:45:00+05:30'))])
        namespaces = _row_dicts(
            self.db, 'SELECT DISTINCT namespace FROM paper_top_picks')
        self.assertEqual([r['namespace'] for r in namespaces], ['paper_v2'])
        # The module never names another namespace.
        self.assertNotIn('paper_v1', tp.SCHEMA)
        self.assertNotIn('tradinghistory-rohithvvs', tp.SCHEMA)


if __name__ == '__main__':
    unittest.main()
