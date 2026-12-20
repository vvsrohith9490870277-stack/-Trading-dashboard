"""W55 seed CLI: --allow-partial / --max-consecutive-errors,
stdout stays JSON, progress on stderr.  Offline fake transport."""
import contextlib
import io
import json
import tempfile
import unittest
import zipfile
from pathlib import Path

from research.backtest_lab.bhavcopy_ingest import IngestError
from scripts.seed_local_18y_ohlcv import main

LEGACY = (
    'SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,'
    'TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n'
    'ACME,EQ,100,110,95,105,105,99,10000,1050000,'
    '02-JAN-2020,500,INE000A01001\n')


def zip_bytes(csv_text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        archive.writestr('bhav.csv', csv_text)
    return buf.getvalue()


def partial_fetch(url, timeout_seconds=None, config=None):
    if 'cm02JAN2020' in url:
        return zip_bytes(LEGACY)
    raise IngestError('HTTP 403 fetching %s' % url)


class SeedCliTests(unittest.TestCase):
    def run_cli(self, extra):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'seed.sqlite')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = main(['--local-db', db, '--start', '2020-01-02',
                             '--end', '2020-01-03'] + extra,
                            transport=partial_fetch,
                            sleep=lambda s: None)
            return code, out.getvalue(), err.getvalue()

    def test_strict_partial_exits_1_no_stdout_json(self):
        code, out, err = self.run_cli([])
        self.assertEqual(code, 1)
        self.assertEqual(out, '')
        self.assertIn('seed failed', err)

    def test_allow_partial_exits_0_stdout_json_stderr_progress(self):
        code, out, err = self.run_cli(['--allow-partial'])
        self.assertEqual(code, 0)
        summary = json.loads(out)  # stdout is pure JSON
        self.assertEqual(summary['days_ok'], 1)
        self.assertEqual(len(summary['errors']), 1)
        self.assertIn('adjusted', summary)
        self.assertIn('[seed]', err)  # progress only on stderr

    def test_max_consecutive_errors_flag_aborts(self):
        calls = []

        def always_403(url, timeout_seconds=None, config=None):
            calls.append(url)
            raise IngestError('HTTP 403 fetching %s' % url)

        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'seed.sqlite')
            out, err = io.StringIO(), io.StringIO()
            with contextlib.redirect_stdout(out), \
                    contextlib.redirect_stderr(err):
                code = main(['--local-db', db, '--start', '2020-01-06',
                             '--end', '2020-02-28',
                             '--max-consecutive-errors', '2'],
                            transport=always_403, sleep=lambda s: None)
        self.assertEqual(code, 1)
        self.assertEqual(len(calls), 2)
        self.assertIn('consecutive', err.getvalue())


if __name__ == '__main__':
    unittest.main()
