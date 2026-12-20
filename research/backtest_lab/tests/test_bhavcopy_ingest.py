"""W55 seeder resilience: 403 circuit breaker, error throttling,
partial-progress rebuild, stderr progress.  Offline fake transports."""
import io
import unittest
import zipfile
from dataclasses import replace

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, MissingDayError, ingest_range)
from research.backtest_lab.bhavcopy_parsers import bhavcopy_url
from research.backtest_lab.config import DEFAULT_CONFIG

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


class ResilienceTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')
        self.sleeps = []
        self.calls = []

    def tearDown(self):
        self.conn.close()

    def config(self, **kw):
        base = {'http_throttle_seconds': 0.5}
        base.update(kw)
        return replace(DEFAULT_CONFIG, **base)

    def always_403(self, url, timeout_seconds=None, config=None):
        self.calls.append(url)
        raise IngestError('HTTP 403 fetching %s' % url)

    def test_legacy_host_is_nsearchives_seed_start_2008(self):
        # Probed 2026-12-20: archives 403 pre-2016, nsearchives 200.
        self.assertIn('nsearchives.nseindia.com',
                      bhavcopy_url('2015-01-01'))
        self.assertEqual(DEFAULT_CONFIG.seed_start, '2008-01-01')
        self.assertEqual(DEFAULT_CONFIG.max_consecutive_errors, 10)

    def test_consecutive_403_aborts_and_throttles_errors(self):
        with self.assertRaises(IngestError) as ctx:
            ingest_range(self.conn, '2020-01-06', '2020-03-31',
                         transport=self.always_403,
                         config=self.config(max_consecutive_errors=3),
                         sleep=self.sleeps.append,
                         progress_stream=io.StringIO())
        # Aborted after 3 weekdays, not the whole ~60-weekday range.
        self.assertEqual(len(self.calls), 3)
        self.assertEqual(self.sleeps, [0.5, 0.5, 0.5])
        msg = str(ctx.exception)
        self.assertIn('3 consecutive', msg)
        self.assertIn('2020-01-06', msg)
        self.assertIn('2020-01-08', msg)
        self.assertIn('403', msg)
        self.assertEqual(len(ctx.exception.summary['errors']), 3)

    def test_404_and_success_reset_counter(self):
        outcomes = iter(['403', '403', 'missing', '403', '403', 'ok',
                         '403', '403'])
        payload = zip_bytes(LEGACY)

        def fetch(url, timeout_seconds=None, config=None):
            self.calls.append(url)
            outcome = next(outcomes)
            if outcome == '403':
                raise IngestError('HTTP 403 fetching %s' % url)
            if outcome == 'missing':
                raise MissingDayError(url)
            return payload

        # 2020-01-02 ok day is the 6th weekday below only if dated
        # right; use range starting 2019-12-26 so ok lands 2020-01-02.
        summary = ingest_range(
            self.conn, '2019-12-26', '2020-01-06', transport=fetch,
            config=self.config(max_consecutive_errors=3),
            sleep=self.sleeps.append, allow_partial=True,
            progress_stream=io.StringIO())
        self.assertEqual(summary['days_ok'], 1)
        self.assertEqual(len(summary['missing']), 1)
        self.assertEqual(len(summary['errors']), 6)

    def test_partial_rebuilds_adjusted_strict_raises(self):
        def fetch(url, timeout_seconds=None, config=None):
            if 'cm02JAN2020' in url:
                return zip_bytes(LEGACY)
            raise IngestError('HTTP 403 fetching %s' % url)

        with self.assertRaises(IngestError) as ctx:
            ingest_range(self.conn, '2020-01-02', '2020-01-03',
                         transport=fetch, config=self.config(),
                         sleep=self.sleeps.append,
                         progress_stream=io.StringIO())
        summary = ctx.exception.summary
        self.assertEqual(summary['days_ok'], 1)
        self.assertIn('adjusted', summary)
        count = self.conn.execute(
            'SELECT COUNT(*) FROM adjusted_bars').fetchone()[0]
        self.assertEqual(count, 1)

    def test_allow_partial_returns_summary_with_adjusted(self):
        def fetch(url, timeout_seconds=None, config=None):
            if 'cm02JAN2020' in url:
                return zip_bytes(LEGACY)
            raise IngestError('HTTP 403 fetching %s' % url)

        summary = ingest_range(self.conn, '2020-01-02', '2020-01-03',
                               transport=fetch, config=self.config(),
                               sleep=self.sleeps.append,
                               allow_partial=True,
                               progress_stream=io.StringIO())
        self.assertEqual(summary['days_ok'], 1)
        self.assertEqual(len(summary['errors']), 1)
        self.assertIn('adjusted', summary)

    def test_allow_partial_zero_days_still_fails_closed(self):
        with self.assertRaises(IngestError):
            ingest_range(self.conn, '2020-01-06', '2020-01-07',
                         transport=self.always_403,
                         config=self.config(max_consecutive_errors=10),
                         sleep=self.sleeps.append, allow_partial=True,
                         progress_stream=io.StringIO())

    def test_progress_to_stream_only(self):
        stream = io.StringIO()

        def fetch(url, timeout_seconds=None, config=None):
            if 'cm02JAN2020' in url:
                return zip_bytes(LEGACY)
            raise MissingDayError(url)

        ingest_range(self.conn, '2020-01-02', '2020-01-03',
                     transport=fetch,
                     config=self.config(progress_every_weekdays=1),
                     sleep=self.sleeps.append, progress_stream=stream)
        lines = stream.getvalue().strip().splitlines()
        self.assertTrue(lines)
        self.assertIn('days_ok=1', lines[0])
        self.assertIn('rows=1', lines[0])


if __name__ == '__main__':
    unittest.main()
