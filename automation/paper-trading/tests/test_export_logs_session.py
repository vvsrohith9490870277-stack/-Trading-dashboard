"""engine.py export-logs without --session (the Render 18:20 audit_export job).

render_app runs scheduled jobs as `engine.py <command>` with no arguments, so
the audit_export job ran `engine.py export-logs` bare and the engine rejected
it (export_arguments, exit 1) every day. export-logs now defaults to the
engine's own latest completed session (completed_day(now()), the same
calendar rule repair-history uses); an explicit --session is unchanged.

Local SQLite test DB in render mode only: no Turso, no network, no
credentials, no writes outside a temp state dir.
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


class ExportLogsSessionTests(unittest.TestCase):
    def setUp(self):
        # db.mjs only accepts a test DB under tests/test_*.sqlite
        self.db = ROOT / 'tests' / 'test_export_logs_session.sqlite'
        self._cleanup()
        c = sqlite3.connect(self.db)
        c.executescript((ROOT / 'schema.sql').read_text())
        c.close()
        self.tmp = tempfile.TemporaryDirectory()

    def tearDown(self):
        self._cleanup()
        self.tmp.cleanup()

    def _cleanup(self):
        for suffix in ('', '-wal', '-shm', '-journal'):
            Path(str(self.db) + suffix).unlink(missing_ok=True)

    def _env(self):
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('TURSO_', 'PAPER_', 'RENDER_'))}
        env.update({'PAPER_RUNTIME': 'render', 'RENDER_MODE': 'live',
                    'PAPER_TEST_DATABASE': str(self.db),
                    'PAPER_STATE_DIR': self.tmp.name,
                    'PAPER_SESSIOND_DISABLE': '1'})
        return env

    def _run(self, *args):
        # exactly what the scheduler runs (render_app._job_runner)
        return subprocess.run([sys.executable, 'engine.py', 'export-logs',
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

    def test_scheduled_job_without_session_exports_latest_completed(self):
        sched = json.loads((ROOT / 'render_schedule.json').read_text())
        job = {j['name']: j for j in sched['jobs']}['audit_export']
        self.assertEqual(job['command'], 'export-logs')   # no args possible
        before = self._expected()
        r = self._run()
        after = self._expected()
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertNotEqual(out.get('status'), 'failed', out)
        self.assertIn(out['session'], {before, after})
        self.assertTrue(Path(out['path']).exists())
        self.assertTrue(out['path'].startswith(self.tmp.name))
        self.assertTrue(Path(out['path']).name == 'audit-%s.jsonl'
                        % out['session'])

    def test_explicit_session_is_unchanged(self):
        r = self._run('--session', '2026-11-27')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        out = json.loads(r.stdout.strip().splitlines()[-1])
        self.assertEqual(out['session'], '2026-11-27')

    def test_bad_session_still_rejected(self):
        r = self._run('--session', 'not-a-day')
        self.assertNotEqual(r.returncode, 0)


if __name__ == '__main__':
    unittest.main()
