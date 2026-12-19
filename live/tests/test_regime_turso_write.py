"""SM-2: Gate-G1 market_regime_daily Turso publish, local fixtures only.

No live Turso, no network: the store is an in-memory SQLite fake with
the live/turso_write.py batch() interface. Covers brief tests (a)-(d):
gate open upserts idempotently, gate closed writes nothing, column
contract vs server/regime-read.mjs, store error never crashes the
adaptive_eod regime hook.
"""
import json
import os
import re
import sqlite3
import subprocess
import sys
import unittest
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

import adaptive_runner as ar  # noqa: E402
import regime_daily as rd  # noqa: E402

ROW = {'status': 'ok', 'trade_date': '2026-12-18', 'regime_raw': 'bull',
       'regime': 'bull', 'inputs': {'index_close': 25000.0, 'sma200': 24000.0},
       'policy_version': 'regime_v1',
       'computed_at': '2026-12-18T12:15:00+00:00'}


class FakeStore:
    """turso_write.batch() interface over in-memory SQLite."""

    def __init__(self):
        self.statements = []
        self.conn = sqlite3.connect(':memory:')

    def batch(self, statements):
        self.statements.extend(statements)
        for sql, args in statements:
            self.conn.execute(sql, args)
        self.conn.commit()

    def rows(self):
        cur = self.conn.execute(
            'SELECT trade_date,regime_raw,regime,inputs_json,'
            'policy_version,computed_at FROM market_regime_daily '
            'ORDER BY trade_date')
        return cur.fetchall()


class RegimeTursoWriteTest(unittest.TestCase):
    def test_gate_open_upserts_idempotently(self):
        store = FakeStore()
        with mock.patch.dict(os.environ, {'ADAPTIVE_GATE_G1_LIVE': '1'}):
            out = ar.regime_turso_step(
                dict(ROW), publisher_fn=lambda s: rd.publish_regime(store, s))
            # Same trade_date again with a corrected regime: one row.
            out2 = ar.regime_turso_step(
                {**ROW, 'regime': 'pullback', 'regime_raw': 'choppy'},
                publisher_fn=lambda s: rd.publish_regime(store, s))
        self.assertEqual((out['status'], out2['status']), ('ok', 'ok'))
        rows = store.rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0][:3], ('2026-12-18', 'choppy', 'pullback'))
        self.assertEqual(json.loads(rows[0][3])['index_close'], 25000.0)
        self.assertEqual(rows[0][4:], ('regime_v1', ROW['computed_at']))
        # Guarded DDL precedes every upsert; no other table is touched.
        sqls = [sql for sql, _ in store.statements]
        self.assertTrue(all('market_regime_daily' in sql for sql in sqls))
        self.assertIn('CREATE TABLE IF NOT EXISTS market_regime_daily',
                      sqls[0])

    def test_gate_closed_writes_nothing(self):
        for env in ({}, {'ADAPTIVE_GATE_G1_LIVE': '0'},
                    {'ADAPTIVE_GATE_G1_LIVE': 'true'},
                    {'ADAPTIVE_GATE_G1_LIVE': ' 1'}):
            calls = []
            with mock.patch.dict(os.environ, env, clear=False):
                if not env:
                    os.environ.pop('ADAPTIVE_GATE_G1_LIVE', None)
                out = ar.regime_turso_step(
                    dict(ROW), publisher_fn=lambda s: calls.append(s))
            self.assertEqual(out, {'status': 'SKIPPED',
                                   'reason': 'gate_g1_closed'}, env)
            self.assertEqual(calls, [], env)
            self.assertFalse(rd.gate_g1_open(env), env)
        self.assertTrue(rd.gate_g1_open({'ADAPTIVE_GATE_G1_LIVE': '1'}))

    def test_regime_not_ok_never_publishes(self):
        calls = []
        with mock.patch.dict(os.environ, {'ADAPTIVE_GATE_G1_LIVE': '1'}):
            for summary in ({**ROW, 'status': 'skipped'},
                            {'status': 'failed'}, None, 'bull'):
                out = ar.regime_turso_step(
                    summary, publisher_fn=lambda s: calls.append(s))
                self.assertEqual(out['status'], 'SKIPPED')
                self.assertEqual(out['reason'], 'regime_not_ok')
        self.assertEqual(calls, [])

    def test_column_contract_matches_regime_read_mjs(self):
        src = (ROOT / 'server' / 'regime-read.mjs').read_text()
        m = re.search(r"REGIME_SQL = 'SELECT ([^ ]+) FROM "
                      r"market_regime_daily", src)
        self.assertIsNotNone(m, 'REGIME_SQL not found in regime-read.mjs')
        reader_cols = tuple(m.group(1).split(','))
        self.assertEqual(reader_cols, rd.REGIME_COLUMNS)
        # The reader SQL itself runs against the published table.
        store = FakeStore()
        rd.publish_regime(store, dict(ROW))
        reader_sql = re.search(r"REGIME_SQL = '([^']+)'", src).group(1)
        got = store.conn.execute(reader_sql, ('2026-12-19',)).fetchall()
        self.assertEqual(len(got), 1)
        self.assertEqual(got[0][0], '2026-12-18')
        self.assertEqual(json.loads(got[0][3])['sma200'], 24000.0)

    def test_store_error_does_not_crash_regime_hook(self):
        def boom(_summary):
            raise RuntimeError('TURSO_OPERATION_FAILED')

        summary = dict(ROW)
        fake = subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(summary) + '\n', stderr='')
        with mock.patch.dict(os.environ, {'ADAPTIVE_GATE_G1_LIVE': '1'}), \
                mock.patch.object(ar.subprocess, 'run', return_value=fake):
            out = ar.regime_step('2026-12-18', publisher_fn=boom)
        # Local regime result survives; only the Turso leg failed.
        self.assertEqual((out['status'], out['regime']), ('ok', 'bull'))
        self.assertEqual(out['turso']['status'], 'failed')
        self.assertEqual(out['turso']['step'], 'regime_turso')
        self.assertEqual(out['turso']['error_code'], 'RuntimeError')

    def test_regime_hook_gate_closed_reports_skipped(self):
        fake = subprocess.CompletedProcess(
            [], 0, stdout=json.dumps(dict(ROW)) + '\n', stderr='')
        calls = []
        with mock.patch.dict(os.environ, {}, clear=False), \
                mock.patch.object(ar.subprocess, 'run', return_value=fake):
            os.environ.pop('ADAPTIVE_GATE_G1_LIVE', None)
            out = ar.regime_step(
                '2026-12-18', publisher_fn=lambda s: calls.append(s))
        self.assertEqual(out['status'], 'ok')
        self.assertEqual(out['turso'], {'status': 'SKIPPED',
                                        'reason': 'gate_g1_closed'})
        self.assertEqual(calls, [])

    def test_publish_rejects_unreadable_rows(self):
        store = FakeStore()
        for bad in ({**ROW, 'regime': 'sideways'},
                    {**ROW, 'trade_date': '18-12-2026'},
                    {k: v for k, v in ROW.items() if k != 'inputs'}):
            with self.assertRaises(ValueError):
                rd.publish_regime(store, bad)
        self.assertEqual(store.statements, [])

    def test_local_write_stamp_reused_for_turso_row(self):
        conn = sqlite3.connect(':memory:')
        stamp = rd.write_regime_row(conn, dict(ROW))
        self.assertEqual(stamp, ROW['computed_at'])
        store = FakeStore()
        rd.publish_regime(store, dict(ROW))
        local = conn.execute('SELECT * FROM market_regime_daily').fetchall()
        self.assertEqual(local, store.rows())


if __name__ == '__main__':
    unittest.main()
