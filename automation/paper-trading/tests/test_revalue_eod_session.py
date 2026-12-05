"""engine.py revalue-eod without --session (the Render 18:00 revalue job).

render_app runs scheduled jobs as `engine.py <command>` with no arguments, so
the revalue job ran `engine.py revalue-eod` bare and the engine rejected it
(revalue_needs_session, exit 1) every day. revalue-eod now defaults to the
engine's latest completed session (completed_day(now()); at 18:00 IST on a
trading day that is today, the 16:00 completed_bar_cutoff having passed). An
explicit --session is unchanged. revalue_eod's own guards (verified and
completed session, no ledger change after the day, never over a complete
snapshot, official close required) apply to the defaulted day exactly as to
an explicit one.

Local SQLite test DB in render mode only: no Turso, no NSE download (the
seeded complete snapshot makes revalue_eod return before any fetch), no
credentials, state under a temp dir.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

SNAP = {'closing_valuation_complete': True, 'note': 'seeded test snapshot'}


class RevalueEodSessionTests(unittest.TestCase):
    def setUp(self):
        # db.mjs only accepts a test DB under tests/test_*.sqlite
        self.db = ROOT / 'tests' / 'test_revalue_eod_session.sqlite'
        self._cleanup()
        c = sqlite3.connect(self.db)
        c.executescript((ROOT / 'schema.sql').read_text())
        c.close()
        import render_state as rs
        store = rs.SqliteStore(self.db)
        rs.migrate(store)
        store.execute(
            'INSERT INTO paper_runtime_kv(scope, key, value, updated_at)'
            ' VALUES(?, ?, ?, ?) ON CONFLICT(scope, key) DO UPDATE SET'
            ' value=excluded.value',
            ('paper_v2', 'active_runner', 'render', '2026-11-19T00:00:00'))
        store.close()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._cleanup()
        self.tmp.cleanup()

    def _cleanup(self):
        for suffix in ('', '-wal', '-shm', '-journal'):
            Path(str(self.db) + suffix).unlink(missing_ok=True)

    def _env(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('TURSO_', 'PAPER_', 'RENDER_', 'FYERS_'))}
        env.update({'PAPER_RUNTIME': 'render', 'RENDER_MODE': 'live',
                    'PAPER_TEST_DATABASE': str(self.db),
                    'PAPER_STATE_DIR': self.tmp.name,
                    'PAPER_SESSIOND_DISABLE': '1'})
        return env

    def _run(self, *args):
        # exactly what the scheduler runs (render_app._job_runner)
        return subprocess.run([sys.executable, 'engine.py', 'revalue-eod',
                               *args], capture_output=True, text=True,
                              env=self._env(), timeout=300, cwd=str(ROOT))

    def _expected(self):
        # a fresh process: other tests in the suite patch the imported engine
        r = subprocess.run([sys.executable, '-c', 'import engine as e;'
                            'print(e.completed_day(e.now()).isoformat())'],
                           capture_output=True, text=True, env=self._env(),
                           timeout=120, cwd=str(ROOT))
        self.assertEqual(r.returncode, 0, r.stderr)
        return r.stdout.strip().splitlines()[-1]

    def _seed_snapshot(self, day):
        c = sqlite3.connect(self.db)
        c.execute('INSERT INTO paper_eod(namespace,day,as_of,report_json)'
                  ' VALUES(?,?,?,?)', ('paper_v2', day, day + 'T16:10:00+05:30',
                                       json.dumps(SNAP)))
        c.commit()
        c.close()

    def _eod_rows(self):
        c = sqlite3.connect(self.db)
        rows = c.execute('SELECT namespace,day,as_of,report_json FROM'
                         ' paper_eod ORDER BY day').fetchall()
        c.close()
        return rows

    def _out(self, r):
        return json.loads(r.stdout.strip().splitlines()[-1])

    def test_scheduled_job_without_session_uses_latest_completed(self):
        sched = json.loads((ROOT / 'render_schedule.json').read_text())
        job = {j['name']: j for j in sched['jobs']}['revalue']
        self.assertEqual(job['command'], 'revalue-eod')   # no args possible
        days = {self._expected()}
        for d in days:
            self._seed_snapshot(d)
        before = self._eod_rows()
        r = self._run()
        days.add(self._expected())
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = self._out(r)
        self.assertIn(out['day'], days)
        self.assertEqual(out['status'], 'complete_snapshot_exists', out)
        self.assertFalse(out['written'])
        self.assertEqual(self._eod_rows(), before)        # ledger untouched

    def test_explicit_session_is_unchanged(self):
        r = self._run('--session', '2026-11-28')          # a Saturday
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = self._out(r)
        self.assertEqual(out['day'], '2026-11-28')
        self.assertEqual(out['status'], 'not_a_verified_session')
        self.assertFalse(out['written'])
        self.assertEqual(self._eod_rows(), [])

    def test_bad_session_still_rejected(self):
        r = self._run('--session', 'not-a-day')
        self.assertNotEqual(r.returncode, 0)
        self.assertEqual(self._eod_rows(), [])

    def test_replace_complete_without_historical_is_rejected(self):
        day = self._expected()
        self._seed_snapshot(day)
        before = self._eod_rows()
        r = self._run('--session', day, '--replace-complete')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = self._out(r)
        self.assertEqual(out['status'], 'replace_complete_needs_historical', out)
        self.assertFalse(out['written'])
        self.assertEqual(self._eod_rows(), before)

    def test_scheduled_job_does_not_pass_replace_complete(self):
        # The 18:00 Render job is still bare `revalue-eod`; a complete snapshot is a no-op.
        sched = json.loads((ROOT / 'render_schedule.json').read_text())
        job = {j['name']: j for j in sched['jobs']}['revalue']
        self.assertEqual(job['command'], 'revalue-eod')
        self.assertNotIn('--replace-complete', job.get('args') or [])
        self.assertNotIn('--historical', job.get('args') or [])
        self.assertNotIn('--dry-run', job.get('args') or [])



if __name__ == '__main__':
    unittest.main()
