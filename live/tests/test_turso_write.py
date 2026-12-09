"""Tests for live/turso_write.py (Turso WRITE client via node db.mjs).

Uses db.mjs test_database (a local libSQL file under
automation/paper-trading/tests/test_*.sqlite) — never the live Turso DB.
Skips when @libsql/client cannot be resolved (same rule as the rest of the
live suite: run npm ci in the repo root or automation/paper-trading).
"""
import json
import subprocess
import sys
import unittest
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(HERE))

from turso_write import TursoWrite

DAILY_DDL = ('CREATE TABLE IF NOT EXISTS adaptive_candidate_daily'
             '(namespace TEXT NOT NULL, strategy INTEGER NOT NULL, trade_date TEXT NOT NULL,'
             ' equity_paise INTEGER NOT NULL, mode TEXT NOT NULL, simulated INTEGER NOT NULL,'
             ' recorded_at TEXT NOT NULL, PRIMARY KEY(namespace, strategy, trade_date))')
TRADES_DDL = ('CREATE TABLE IF NOT EXISTS adaptive_candidate_trades'
              '(namespace TEXT NOT NULL, strategy INTEGER NOT NULL, symbol TEXT NOT NULL,'
              ' entry_date TEXT NOT NULL, exit_date TEXT, qty INTEGER NOT NULL,'
              ' entry_price REAL NOT NULL, exit_price REAL, net_pnl_paise INTEGER,'
              ' mode TEXT NOT NULL, simulated INTEGER NOT NULL, recorded_at TEXT NOT NULL,'
              ' PRIMARY KEY(namespace, strategy, symbol, entry_date))')


def libsql_available():
    """True only if @libsql/client resolves from automation/paper-trading."""
    r = subprocess.run(['node', '-e', "require('@libsql/client'); console.log('OK')"],
                       capture_output=True, text=True, cwd=str(LIB))
    return r.stdout.strip() == 'OK'


class TursoWriteTests(unittest.TestCase):
    def setUp(self):
        if not libsql_available():
            self.skipTest('@libsql/client not resolvable (run npm ci in automation/paper-trading)')
        self.path = LIB / 'tests' / ('test_shadow_turso_' + uuid.uuid4().hex + '.sqlite')
        self.addCleanup(lambda: self.path.unlink(missing_ok=True))

    def test_batch_and_query_roundtrip(self):
        w = TursoWrite(test_database=self.path)
        w.batch([(DAILY_DDL, ()), (TRADES_DDL, ())])
        w.batch([('INSERT OR REPLACE INTO adaptive_candidate_daily'
                  '(namespace,strategy,trade_date,equity_paise,mode,simulated,recorded_at) VALUES(?,?,?,?,?,?,?)',
                  ('adaptive_v1', 102, '2026-11-24', 50000000, 'shadow', 1, '2026-11-24T11:00:00+00:00'))])
        rows = w.query('SELECT namespace,strategy,trade_date,equity_paise,mode,simulated '
                       'FROM adaptive_candidate_daily')
        self.assertEqual(rows, [{'namespace': 'adaptive_v1', 'strategy': 102, 'trade_date': '2026-11-24',
                                 'equity_paise': 50000000, 'mode': 'shadow', 'simulated': 1}])

    def test_empty_batch_is_noop(self):
        calls = []

        def fake_run(*a, **k):
            calls.append(a)
            return subprocess.CompletedProcess(a, 0, stdout='{}', stderr='')

        w = TursoWrite(run=fake_run)
        w.batch([])
        self.assertEqual(calls, [])

    def test_failed_write_raises_safe_code(self):
        # A test_database outside the allowed tests/test_*.sqlite prefix is
        # refused by db.mjs (invalid_test_path); the client surfaces a safe
        # code, never a stack trace or a credential.
        w = TursoWrite(test_database=Path('/tmp/not-allowed.sqlite'))
        with self.assertRaises(RuntimeError) as ctx:
            w.batch([('SELECT 1', ())])
        code = str(ctx.exception)
        self.assertTrue(code.replace('_', '').isalnum())
        self.assertLess(len(code), 90)


    def test_batch_retries_transient_failure_then_rows_land(self):
        """The shadow-mirror case: two brief TURSO_OPERATION_FAILED
        failures, then the batch lands on the third attempt."""
        setup = TursoWrite(test_database=self.path)
        setup.batch([(DAILY_DDL, ()), (TRADES_DDL, ())])
        calls, sleeps = [], []
        real_run = subprocess.run

        def flaky_run(*a, **k):
            calls.append(a)
            if len(calls) <= 2:
                return subprocess.CompletedProcess(
                    a, 1, stdout='',
                    stderr=json.dumps({'code': 'TURSO_OPERATION_FAILED'}))
            return real_run(*a, **k)

        w = TursoWrite(test_database=self.path, run=flaky_run,
                       retry_backoff_seconds=0.5, sleep=sleeps.append)
        w.batch([('INSERT OR REPLACE INTO adaptive_candidate_daily'
                  '(namespace,strategy,trade_date,equity_paise,mode,simulated,recorded_at) VALUES(?,?,?,?,?,?,?)',
                  ('adaptive_v1', 102, '2026-11-24', 50000000, 'shadow', 1, '2026-11-24T11:00:00+00:00'))])
        rows = setup.query('SELECT strategy,equity_paise FROM adaptive_candidate_daily')
        self.assertEqual(rows, [{'strategy': 102, 'equity_paise': 50000000}])
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_batch_retries_timeout_then_rows_land(self):
        """A write that times out twice (the HELPER_TIMEOUT class) is
        retried, and the row still lands: the mirror is INSERT OR REPLACE,
        so a re-sent batch cannot duplicate a row."""
        setup = TursoWrite(test_database=self.path)
        setup.batch([(DAILY_DDL, ()), (TRADES_DDL, ())])
        calls, sleeps = [], []
        real_run = subprocess.run

        def slow_run(*a, **k):
            calls.append(a)
            if len(calls) <= 2:
                raise subprocess.TimeoutExpired(a[0], timeout=120)
            return real_run(*a, **k)

        w = TursoWrite(test_database=self.path, run=slow_run,
                       retry_backoff_seconds=0.5, sleep=sleeps.append)
        w.batch([('INSERT OR REPLACE INTO adaptive_candidate_daily'
                  '(namespace,strategy,trade_date,equity_paise,mode,simulated,recorded_at) VALUES(?,?,?,?,?,?,?)',
                  ('adaptive_v1', 103, '2026-11-24', 50000000, 'shadow', 1, '2026-11-24T11:00:00+00:00'))])
        rows = setup.query('SELECT strategy FROM adaptive_candidate_daily')
        self.assertEqual(rows, [{'strategy': 103}])
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])

    def test_batch_does_not_retry_permanent_failure(self):
        """A permanent refusal raises at once, with exactly one call."""
        calls, sleeps = [], []

        def refusing_run(*a, **k):
            calls.append(a)
            return subprocess.CompletedProcess(
                a, 1, stdout='',
                stderr=json.dumps({'code': 'invalid_test_path'}))

        w = TursoWrite(run=refusing_run, sleep=sleeps.append)
        with self.assertRaises(RuntimeError) as ctx:
            w.batch([('SELECT 1', ())])
        self.assertEqual(str(ctx.exception), 'invalid_test_path')
        self.assertEqual(len(calls), 1)
        self.assertEqual(sleeps, [])

    def test_batch_gives_up_after_max_retries(self):
        """A transient failure that never clears raises after 1 +
        max_retries attempts, no more."""
        calls, sleeps = [], []

        def failing_run(*a, **k):
            calls.append(a)
            return subprocess.CompletedProcess(
                a, 1, stdout='',
                stderr=json.dumps({'code': 'TURSO_OPERATION_FAILED'}))

        w = TursoWrite(run=failing_run,
                       retry_backoff_seconds=0.5, sleep=sleeps.append)
        with self.assertRaises(RuntimeError) as ctx:
            w.batch([('SELECT 1', ())])
        self.assertEqual(str(ctx.exception), 'TURSO_OPERATION_FAILED')
        self.assertEqual(len(calls), 3)
        self.assertEqual(sleeps, [0.5, 1.0])


if __name__ == '__main__':
    unittest.main()
