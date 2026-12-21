"""W55 round 3: manifest-before-HTTP skip, fast recent-window
_universe(), April 2023 swapped index dates.  Offline fakes only."""
import importlib.util
import io
import sys
import unittest
import zipfile
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, ingest_day, ingest_index_day)
from research.backtest_lab.bhavcopy_parsers import Bar
from research.backtest_lab.config import DEFAULT_CONFIG

_spec = importlib.util.spec_from_file_location(
    'run_backtest_lab', ROOT / 'scripts' / 'run_backtest_lab.py')
lab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lab)

LEGACY = (
    'SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,'
    'TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n'
    'ACME,EQ,100,110,95,105,105,99,10000,1050000,'
    '02-JAN-2020,500,INE000A01001\n')
INDEX_HEAD = ('Index Name,Index Date,Open Index Value,'
              'High Index Value,Low Index Value,Closing Index Value,'
              'Points Change,Change(%),Volume,Turnover (Rs. Cr.),'
              'P/E,P/B,Div Yield\n')


def zip_bytes(csv_text):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        archive.writestr('bhav.csv', csv_text)
    return buf.getvalue()


def index_csv(day, close):
    return (INDEX_HEAD
            + 'Nifty 50,%s,25900,26100,25800,%s,10,0.04,0,0,22,3,1\n'
            % (day, close)).encode()


class CountingTransport:
    def __init__(self, payload):
        self.payload = payload
        self.calls = []

    def __call__(self, url, timeout_seconds=None, config=None):
        self.calls.append(url)
        return self.payload


class ManifestBeforeHttpTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def test_equity_manifested_day_zero_transport_calls(self):
        transport = CountingTransport(zip_bytes(LEGACY))
        first = ingest_day(self.conn, '2020-01-02',
                           transport=transport, sleep=lambda s: None)
        self.assertFalse(first['skipped_manifest'])
        self.assertEqual(len(transport.calls), 1)
        sleeps = []
        second = ingest_day(self.conn, '2020-01-02',
                            transport=transport, sleep=sleeps.append)
        self.assertTrue(second['skipped_manifest'])
        self.assertEqual(second['rows'], 0)
        # The whole point: no second HTTP call, no throttle sleep.
        self.assertEqual(len(transport.calls), 1)
        self.assertEqual(sleeps, [])
        forced = ingest_day(self.conn, '2020-01-02',
                            transport=transport, sleep=lambda s: None,
                            force_refetch=True)
        self.assertTrue(forced['skipped_manifest'])  # SHA unchanged
        self.assertEqual(len(transport.calls), 2)

    def test_index_manifested_day_zero_transport_calls(self):
        transport = CountingTransport(index_csv('02-01-2020', '26000'))
        first = ingest_index_day(self.conn, '2020-01-02',
                                 transport=transport,
                                 sleep=lambda s: None)
        self.assertFalse(first['skipped_manifest'])
        second = ingest_index_day(self.conn, '2020-01-02',
                                  transport=transport,
                                  sleep=lambda s: None)
        self.assertTrue(second['skipped_manifest'])
        self.assertEqual(len(transport.calls), 1)
        forced = ingest_index_day(self.conn, '2020-01-02',
                                  transport=transport,
                                  sleep=lambda s: None,
                                  force_refetch=True)
        self.assertTrue(forced['skipped_manifest'])
        self.assertEqual(len(transport.calls), 2)


class April2023IndexDateTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def test_swapped_day_month_normalizes(self):
        # Real NSE April 2023: content '04-06-2023' (MM-DD-YYYY)
        # inside ind_close_all_06042023.csv.
        transport = CountingTransport(index_csv('04-06-2023', '17557'))
        result = ingest_index_day(self.conn, '2023-04-06',
                                  transport=transport,
                                  sleep=lambda s: None)
        self.assertEqual(result['trade_date'], '2023-04-06')
        self.assertTrue(result['date_normalized'])
        row = self.conn.execute(
            'SELECT trade_date, close FROM index_bars').fetchone()
        self.assertEqual((row['trade_date'], row['close']),
                         ('2023-04-06', 17557.0))

    def test_genuine_wrong_date_still_raises(self):
        transport = CountingTransport(index_csv('05-06-2023', '17557'))
        with self.assertRaises(IngestError):
            ingest_index_day(self.conn, '2023-04-06',
                             transport=transport, sleep=lambda s: None)
        n = self.conn.execute(
            'SELECT COUNT(*) AS n FROM index_bars').fetchone()['n']
        self.assertEqual(n, 0)


def weekdays_ending(end, count):
    days = []
    day = end
    while len(days) < count:
        if day.weekday() < 5:
            days.append(day)
        day -= timedelta(days=1)
    return sorted(days)


class FastUniverseTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def _bars(self, isin, symbol, series, days, turnover):
        return [Bar(d.isoformat(), symbol, series, isin, 100.0, 101.0,
                    99.0, 100.0, 100.0, 100000, turnover)
                for d in days]

    def test_recent_window_eq_only_old_liquidity_ignored(self):
        recent = weekdays_ending(date(2025, 11, 20), 80)
        old = weekdays_ending(date(2020, 6, 30), 80)
        bars = []
        # Recently liquid EQ names.
        bars += self._bars('INE000A01001', 'ACME', 'EQ', recent, 5e7)
        bars += self._bars('INE000A01002', 'BETA', 'EQ', recent, 9e7)
        # Huge turnover but only in 2020: outside the 365d window.
        bars += self._bars('INE000A01003', 'OLDCO', 'EQ', old, 9e10)
        # Recent govt-debt series: never tradeable.
        bars += self._bars('IN002020001', 'GS2030', 'GS', recent, 9e10)
        warehouse.upsert_bars(self.conn, bars)
        universe = lab._universe(self.conn, None, DEFAULT_CONFIG)
        self.assertEqual(universe,
                         ['INE000A01002', 'INE000A01001'])

    def test_small_db_shorter_than_window(self):
        days = weekdays_ending(date(2025, 11, 20), 70)  # ~98 cal days
        warehouse.upsert_bars(
            self.conn,
            self._bars('INE000A01001', 'ACME', 'EQ', days, 5e7))
        self.assertEqual(
            lab._universe(self.conn, None, DEFAULT_CONFIG),
            ['INE000A01001'])

    def test_universe_query_uses_index(self):
        days = weekdays_ending(date(2025, 11, 20), 70)
        warehouse.upsert_bars(
            self.conn,
            self._bars('INE000A01001', 'ACME', 'EQ', days, 5e7))
        plan = ' '.join(
            str(tuple(r)) for r in self.conn.execute(
                'EXPLAIN QUERY PLAN ' + lab._universe_query(
                    DEFAULT_CONFIG),
                tuple(DEFAULT_CONFIG.tradeable_series)
                + ('2024-11-21', '2025-11-20',
                   DEFAULT_CONFIG.min_lab_bars,
                   DEFAULT_CONFIG.max_lab_symbols)))
        self.assertIn('INDEX', plan)
        self.assertNotIn('adjusted_bars', plan)


if __name__ == '__main__':
    unittest.main()
