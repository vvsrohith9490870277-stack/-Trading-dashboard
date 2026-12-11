"""Backfill exit codes: a run that finishes below required coverage exits
non-zero, so a resume loop retries instead of stopping on a false
"completed" (2026-12-09 20:48 IST: 0 of 541 ingested, exit 0).

Distinct codes (Grok review 2026-12-10 2.5), so the loop can tell the
cases apart instead of retrying forever:
  0 complete (or nothing requested), 2 incomplete (retry soon),
  3 aborted on consecutive fetch failures (back off), 4 stopped by
  the stop file (stop at once).
The exit code lives in the __main__ path only: main() still returns the
result dict (existing tests call it directly and assert on coverage),
and the printed JSON carries the same decision in 'exit_code' plus
'exit_reason'. These tests therefore run the script as a subprocess
with --probe --offline-dir, which never touches the network, the
gates, or any DB (local or Turso). Fixtures are tiny synthetic zips,
clearly labelled synthetic. The stop-file test is the one exception:
it runs without --offline-dir (the stop check is skipped in offline
mode), creates the real stop file, and removes it in a finally; it
skips if a stop file is already present (a real stop is in effect).
The adaptive_runner tests stub subprocess.run, so no script runs.
"""
import io, json, subprocess, sys, tempfile, types, unittest, zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
SCRIPT = HERE / 'bhavcopy_backfill.py'
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import bhavcopy_backfill as bb
import adaptive_runner as ar

HDR = ['TradDt', 'FinInstrmTp', 'TckrSymb', 'SctySrs', 'ISIN', 'OpnPric', 'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TtlTrfVal']


def udiff_zip(day, symbol='AAA'):
    s = io.StringIO(); s.write(','.join(HDR) + '\n')
    s.write(','.join([day, 'STK', symbol, 'EQ', 'IN1', '100', '101', '99', '100.5', '10', '20']) + '\n')
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z: z.writestr('BhavCopy.csv', s.getvalue())
    return b.getvalue()


def run_script(args, timeout=120):
    r = subprocess.run([sys.executable, str(SCRIPT)] + args,
                       capture_output=True, text=True, timeout=timeout)
    try:
        result = json.loads(r.stdout[r.stdout.index('{'):])
    except ValueError:
        result = None
    return r, result


class BackfillExitCodeTests(unittest.TestCase):
    def test_zero_ingested_exits_nonzero(self):
        # The 2026-12-09 20:48 shape: 0 dates ingested, coverage 0.0,
        # required 0.99 — the process must exit 2, not 0.
        with tempfile.TemporaryDirectory() as t:
            r, result = run_script(['--dates', '2026-07-23,2026-07-24',
                                    '--probe', '--offline-dir', t])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertIsNotNone(result)
        self.assertEqual(result['coverage'], 0)
        self.assertEqual(result['required'], 0.99)
        self.assertEqual(result['exit_code'], 2)

    def test_partial_coverage_below_required_exits_nonzero(self):
        # 1 of 2 dates covered is 0.5, below 0.99 — still incomplete.
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / 'udiff-2026-07-23.csv.zip').write_bytes(udiff_zip('2026-07-23'))
            r, result = run_script(['--dates', '2026-07-23,2026-07-24',
                                    '--probe', '--offline-dir', t])
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(result['coverage'], 0.5)
        self.assertEqual(result['exit_code'], 2)

    def test_full_coverage_exits_zero(self):
        with tempfile.TemporaryDirectory() as t:
            for d in ('2026-07-23', '2026-07-24'):
                (Path(t) / f'udiff-{d}.csv.zip').write_bytes(udiff_zip(d))
            r, result = run_script(['--dates', '2026-07-23,2026-07-24',
                                    '--probe', '--offline-dir', t])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(result['coverage'], 1.0)
        self.assertEqual(result['exit_code'], 0)

    def test_nothing_missing_exits_zero(self):
        # --retry-missing with every date already covered asks for no
        # days: that is done, not incomplete — it must exit 0, or the
        # resume loop would retry forever.
        with tempfile.TemporaryDirectory() as t:
            for d in ('2026-07-23', '2026-07-24'):
                (Path(t) / f'udiff-{d}.csv.zip').write_bytes(udiff_zip(d))
            r, result = run_script(['--dates', '2026-07-23,2026-07-24',
                                    '--probe', '--offline-dir', t, '--retry-missing'])
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(result['days_requested'], 0)
        self.assertEqual(result['exit_code'], 0)

    def test_main_still_returns_result_dict_without_raising(self):
        # The exit code is a property of the script run, not of main():
        # direct callers keep getting the dict (the existing resilience
        # test relies on this).
        with tempfile.TemporaryDirectory() as t:
            out = bb.main(['--dates', '2026-07-23,2026-07-24', '--probe', '--offline-dir', t])
        self.assertIsInstance(out, dict)
        self.assertEqual(out['coverage'], 0)
        self.assertEqual(out['exit_code'], 2)

    def test_aborted_consecutive_failures_exits_three(self):
        # Every request failing (the NSE 403 shape) aborts after
        # max_consecutive_failures (3): the run must exit 3, not 2, so
        # the loop backs off instead of retrying at once. Offline, an
        # empty dir makes every date 'missing_offline', which counts
        # as a failure.
        with tempfile.TemporaryDirectory() as t:
            r, result = run_script(['--dates', '2026-07-23,2026-07-24,2026-07-27,2026-07-28',
                                    '--probe', '--offline-dir', t])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertIsNotNone(result)
        self.assertEqual(result['coverage'], 0)
        self.assertEqual(result['exit_code'], 3)
        self.assertEqual(result['exit_reason'], 'aborted_consecutive_failures')
        self.assertTrue(any(x.get('status') == 'aborted_consecutive_failures'
                            for x in result['detail']))

    def test_abort_after_partial_ingest_exits_three(self):
        # Abort still means 3 even when some dates were ingested first
        # (1 of 4 = 0.25, below 0.99): the abort, not the coverage,
        # decides the code.
        with tempfile.TemporaryDirectory() as t:
            (Path(t) / 'udiff-2026-07-23.csv.zip').write_bytes(udiff_zip('2026-07-23'))
            r, result = run_script(['--dates', '2026-07-23,2026-07-24,2026-07-27,2026-07-28',
                                    '--probe', '--offline-dir', t])
        self.assertEqual(r.returncode, 3, r.stdout + r.stderr)
        self.assertEqual(result['coverage'], 0.25)
        self.assertEqual(result['exit_code'], 3)
        self.assertEqual(result['exit_reason'], 'aborted_consecutive_failures')

    def test_stop_file_exits_four(self):
        # A stop file stops the run at once: exit 4, not 2, so the
        # loop stops instead of spinning (the file is still there on
        # the next start). Runs without --offline-dir, because the
        # stop check is skipped in offline mode.
        stop = Path(bb.__file__).resolve().parent.parent / bb.BF['stop_file']
        if stop.exists():
            self.skipTest('stop file already present — a real stop is in effect')
        stop.parent.mkdir(parents=True, exist_ok=True)
        stop.write_text('test stop\n')
        try:
            with tempfile.TemporaryDirectory() as t:
                r, result = run_script(['--dates', '2026-07-23,2026-07-24',
                                        '--probe', '--no-ingest', '--scratch-dir', t],
                                       timeout=180)
        finally:
            stop.unlink(missing_ok=True)
        self.assertEqual(r.returncode, 4, r.stdout + r.stderr)
        self.assertIsNotNone(result)
        self.assertEqual(result['coverage'], 0)
        self.assertEqual(result['exit_code'], 4)
        self.assertEqual(result['exit_reason'], 'stopped_by_stop_file')
        self.assertTrue(any(x.get('status') == 'stopped_by_stop_file'
                            for x in result['detail']))

    def test_main_returns_exit_reason(self):
        # In-process: the reason travels in the dict, not just in the
        # process exit code.
        with tempfile.TemporaryDirectory() as t:
            out = bb.main(['--dates', '2026-07-23,2026-07-24,2026-07-27,2026-07-28',
                           '--probe', '--offline-dir', t])
        self.assertEqual(out['exit_code'], 3)
        self.assertEqual(out['exit_reason'], 'aborted_consecutive_failures')

    def test_stop_file_with_nothing_requested_exits_zero(self):
        # Priority: nothing requested beats the stop file. A stale stop
        # file must not block a no-op --retry-missing run (days == 0
        # means done). In-process with the stop path pointed at a temp
        # file, so no repo state is touched and no network runs (the
        # session warmup is skipped when no days remain).
        with tempfile.TemporaryDirectory() as t:
            stop = Path(t) / 'BACKFILL_STOP'
            stop.write_text('test stop\n')
            for d in ('2026-07-23', '2026-07-24'):
                (Path(t) / f'udiff-{d}.csv.zip').write_bytes(udiff_zip(d))
            with mock.patch.dict(bb.BF, {'stop_file': str(stop)}):
                out = bb.main(['--dates', '2026-07-23,2026-07-24', '--probe',
                               '--no-ingest', '--scratch-dir', t, '--retry-missing'])
        self.assertEqual(out['days_requested'], 0)
        self.assertEqual(out['exit_code'], 0)
        self.assertEqual(out['exit_reason'], 'nothing_requested')


class AdaptiveRunnerBackfillStatusTests(unittest.TestCase):
    """adaptive_runner.backfill() maps the script's exit codes to
    statuses and keeps the printed JSON result for 2/3/4 instead of
    dropping it as REFUSED_OR_FAILED. subprocess.run is stubbed, so
    no script runs."""

    def _run_backfill(self, rc, stdout, stderr=''):
        fake = types.SimpleNamespace(returncode=rc, stdout=stdout, stderr=stderr)
        with mock.patch.object(ar.subprocess, 'run', return_value=fake):
            return ar.backfill('2026-07-23', '2026-07-24')

    def _payload(self, exit_code, coverage):
        return json.dumps({'days_requested': 2, 'ingested_days': 1, 'coverage': coverage,
                           'required': 0.99, 'exit_code': exit_code, 'detail': []})

    def test_rc_zero_is_ok_with_result(self):
        out = self._run_backfill(0, self._payload(0, 1.0))
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(out['exit_code'], 0)
        self.assertEqual(out['result']['coverage'], 1.0)

    def test_rc_two_is_incomplete_with_result(self):
        out = self._run_backfill(2, self._payload(2, 0.5))
        self.assertEqual(out['status'], 'INCOMPLETE')
        self.assertEqual(out['exit_code'], 2)
        self.assertEqual(out['result']['coverage'], 0.5)

    def test_rc_three_is_aborted_with_result(self):
        out = self._run_backfill(3, self._payload(3, 0.0))
        self.assertEqual(out['status'], 'ABORTED')
        self.assertEqual(out['exit_code'], 3)
        self.assertEqual(out['result']['coverage'], 0.0)

    def test_rc_four_is_stopped_with_result(self):
        out = self._run_backfill(4, self._payload(4, 0.0))
        self.assertEqual(out['status'], 'STOPPED')
        self.assertEqual(out['exit_code'], 4)
        self.assertIn('result', out)

    def test_other_nonzero_is_refused_without_result(self):
        out = self._run_backfill(1, 'not json at all', 'boom\nline2')
        self.assertEqual(out['status'], 'REFUSED_OR_FAILED')
        self.assertNotIn('result', out)
        self.assertEqual(out['stderr_tail'], ['boom', 'line2'])

    def test_known_code_with_unparseable_stdout_keeps_status(self):
        out = self._run_backfill(2, 'not json at all', 'boom')
        self.assertEqual(out['status'], 'INCOMPLETE')
        self.assertNotIn('result', out)
        self.assertEqual(out['stderr_tail'], ['boom'])


if __name__ == '__main__':
    unittest.main()
