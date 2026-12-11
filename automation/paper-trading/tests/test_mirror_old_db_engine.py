"""Tests for the nightly mirror Render job (engine.py mirror-old-db command).

The 19:00 mirror_old_db schedule job runs `engine.py mirror-old-db`, which
runs live/mirror_old_db.py as a subprocess (the mirror's own window, guard
and timeout apply). These tests cover the command wiring and the subprocess
invocation; the mirror itself is tested in live/tests/.
"""
import json
import subprocess
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import engine

IST = ZoneInfo('Asia/Kolkata')


class FakeCompleted:
    def __init__(self, returncode=0, stdout='', stderr=''):
        self.returncode = returncode
        self.stdout = stdout
        self.stderr = stderr


class MirrorOldDbCommandTests(unittest.TestCase):
    def test_parser_accepts_mirror_old_db(self):
        p = subprocess.run([sys.executable, str(HERE.parent / 'engine.py'),
                            'mirror-old-db', '--help'],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 0, p.stderr[-500:])
        p = subprocess.run([sys.executable, str(HERE.parent / 'engine.py'),
                            'no-such-command', '--help'],
                           capture_output=True, text=True, timeout=120)
        self.assertEqual(p.returncode, 2)

    def test_command_classification(self):
        # No engine lock (supervision, like 'support') but refused when
        # another runner is active (mutating: it writes the old DB).
        self.assertIn('mirror-old-db', engine.SUPERVISION_COMMANDS)
        self.assertIn('mirror-old-db', engine.MUTATING_COMMANDS)
        self.assertFalse(engine.uses_engine_lock('mirror-old-db'))

    def test_cli_runs_mirror_with_session(self):
        report = {'phase': 'mirror', 'session_day': '2026-12-11',
                  'status': 'ok', 'rows_written': 7}
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.return_value = FakeCompleted(
                0, json.dumps(report, indent=1), '')
            out, code = engine.mirror_old_db_cli('2026-12-11')
        self.assertEqual(code, 0)
        self.assertEqual(out, report)
        argv = run.call_args.args[0]
        self.assertEqual(argv[0], sys.executable)
        self.assertEqual(argv[1],
                         str(engine.ROOT.parent.parent / 'live' /
                             'mirror_old_db.py'))
        self.assertTrue(Path(argv[1]).is_file())
        self.assertEqual(argv[2:], ['--session-day', '2026-12-11'])

    def test_cli_dry_run_passes_through(self):
        report = {'phase': 'mirror', 'session_day': '2026-12-11',
                  'status': 'ok', 'dry_run': True}
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.return_value = FakeCompleted(
                0, json.dumps(report), '')
            out, code = engine.mirror_old_db_cli('2026-12-11', dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(run.call_args.args[0][2:],
                         ['--session-day', '2026-12-11', '--dry-run'])

    def test_cli_missing_script_is_failure(self):
        with tempfile.TemporaryDirectory() as tmp:
            fake_root = Path(tmp) / 'automation' / 'paper-trading'
            fake_root.mkdir(parents=True)
            with mock.patch.object(engine, 'ROOT', fake_root), \
                    mock.patch.object(engine.subprocess, 'run') as run:
                out, code = engine.mirror_old_db_cli('2026-12-11')
        run.assert_not_called()
        self.assertEqual(code, 1)
        self.assertEqual(out['status'], 'failed')
        self.assertEqual(out['error'], 'mirror_script_not_found')
        self.assertEqual(out['script'],
                         str(fake_root.parent.parent / 'live' /
                             'mirror_old_db.py'))

    def test_cli_spawn_oserror_is_failure(self):
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.side_effect = FileNotFoundError(
                2, 'No such file', 'mirror_old_db.py')
            out, code = engine.mirror_old_db_cli('2026-12-11')
        self.assertEqual(code, 1)
        self.assertEqual(out['status'], 'failed')
        self.assertEqual(out['error'], 'mirror_spawn_failed')
        self.assertIn('mirror_old_db.py', out['script'])

    def test_cli_timeout_is_failure(self):
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.side_effect = subprocess.TimeoutExpired(cmd='mirror', timeout=1140)
            out, code = engine.mirror_old_db_cli('2026-12-11')
        self.assertEqual(code, 1)
        self.assertEqual(out['status'], 'failed')
        self.assertEqual(out['error'], 'mirror_timeout')

    def test_cli_defaults_session_to_now_ist(self):
        fixed = datetime(2026, 12, 11, 10, 0, tzinfo=IST)
        with mock.patch.object(engine.subprocess, 'run') as run, \
                mock.patch.object(engine, 'now', return_value=fixed):
            run.return_value = FakeCompleted(
                0, json.dumps({'phase': 'mirror', 'status': 'ok'}), '')
            engine.mirror_old_db_cli()
        argv = run.call_args.args[0]
        self.assertEqual(argv[2:], ['--session-day', '2026-12-11'])

    def test_cli_incomplete_report_exits_1(self):
        # A cap-hit / deadline stop is 'incomplete' from the mirror (exit
        # 2); the engine reports it as a failure so the supervisor records
        # the night as not done.
        report = {'phase': 'mirror', 'session_day': '2026-12-11',
                  'status': 'incomplete', 'reason': 'cap_hit'}
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.return_value = FakeCompleted(2, json.dumps(report), '')
            out, code = engine.mirror_old_db_cli('2026-12-11')
        self.assertEqual(code, 1)
        self.assertEqual(out['status'], 'incomplete')

    def test_cli_disabled_and_refused_exit_0(self):
        # Disabled (no target credentials) and refused (outside the
        # 18:45-23:59 window) are not failures.
        for status in ('disabled', 'refused'):
            report = {'phase': 'mirror', 'session_day': '2026-12-11',
                      'status': status}
            with mock.patch.object(engine.subprocess, 'run') as run:
                run.return_value = FakeCompleted(0, json.dumps(report), '')
                out, code = engine.mirror_old_db_cli('2026-12-11')
            self.assertEqual(code, 0, status)
            self.assertEqual(out['status'], status)

    def test_cli_stdout_not_json_is_failure(self):
        with mock.patch.object(engine.subprocess, 'run') as run:
            run.return_value = FakeCompleted(
                1, 'mirror crashed before printing', 'traceback here\n')
            out, code = engine.mirror_old_db_cli('2026-12-11')
        self.assertEqual(code, 1)
        self.assertEqual(out['status'], 'failed')
        self.assertEqual(out['error'], 'mirror_stdout_not_json')


if __name__ == '__main__':
    unittest.main()
