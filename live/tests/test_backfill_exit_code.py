"""Backfill exit code: a run that finishes below required coverage exits
non-zero, so a resume loop retries instead of stopping on a false
"completed" (2026-12-09 20:48 IST: 0 of 541 ingested, exit 0).

The exit code lives in the __main__ path only: main() still returns the
result dict (existing tests call it directly and assert on coverage),
and the printed JSON carries the same decision in 'exit_code'. These
tests therefore run the script as a subprocess with --probe
--offline-dir, which never touches the network, the gates, or any DB
(local or Turso). Fixtures are tiny synthetic zips, clearly labelled
synthetic.
"""
import io, json, subprocess, sys, tempfile, unittest, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
SCRIPT = HERE / 'bhavcopy_backfill.py'
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import bhavcopy_backfill as bb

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


if __name__ == '__main__':
    unittest.main()
