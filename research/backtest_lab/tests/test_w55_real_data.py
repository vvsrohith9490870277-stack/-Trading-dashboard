"""W55 real-data bugs: pre-ISIN/DUMMY/bad-OHLC rows, NIFTY50 index
seeding, trades=0 universe root cause.  Offline fake transports."""
import importlib.util
import math
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import rebuild_adjusted
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, MissingDayError, ingest_index_range)
from research.backtest_lab.bhavcopy_parsers import (
    Bar, ParseError, parse_bhavcopy, parse_index_bhavcopy)
from research.backtest_lab.publisher import SqliteStore

_spec = importlib.util.spec_from_file_location(
    'run_backtest_lab', ROOT / 'scripts' / 'run_backtest_lab.py')
lab = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(lab)

LEGACY_HEAD = ('SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,'
               'TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n')
# 2008-style: ISIN column present but blank on every row.
PRE_ISIN = (LEGACY_HEAD
            + 'RELIANCE,EQ,2800,2900,2750,2850,2850,2700,100000,'
              '285000000,02-JAN-2008,9000,\n'
            + 'INFY,EQ,1800,1850,1750,1820,1820,1700,50000,'
              '91000000,02-JAN-2008,4000,\n')
NO_ISIN_COL = ('SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,'
               'TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES\n'
               'RELIANCE,EQ,2800,2900,2750,2850,2850,2700,100000,'
               '285000000,02-JAN-2008,9000\n')
# Modern day: 1 DUMMY ISIN + 1 bad-OHLC among valid rows.
MODERN_BAD = (LEGACY_HEAD
              + 'ACME,EQ,100,110,95,105,105,99,10000,1050000,'
                '16-FEB-2021,500,INE000A01001\n'
              + 'DUMMYROW,EQ,10,11,9,10,10,10,100,1000,'
                '16-FEB-2021,5,DUMMY\n'
              + 'BADOHLC,EQ,100,90,95,105,105,99,10000,1050000,'
                '16-FEB-2021,500,INE000A01002\n'
              + 'BETA,EQ,200,210,195,205,205,199,20000,4100000,'
                '16-FEB-2021,600,INE000A01003\n'
              + 'GAMMA,EQ,300,310,295,305,305,299,30000,9150000,'
                '16-FEB-2021,700,INE000A01004\n')
UDIFF_BAD = (
    'TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,'
    'SctySrs,XpryDt,OpnPric,HghPric,LwPric,ClsPric,LastPric,'
    'PrvsClsgPric,TtlTradgVol,TtlTrfVal\n'
    '2025-11-20,2025-11-20,CM,NSE,STK,1,INE000A01001,ACME,EQ,,'
    '108,112,106,110,110,105,12000,1320000\n'
    '2025-11-20,2025-11-20,CM,NSE,STK,2,INE000A01002,BAD,EQ,,'
    '100,90,95,105,105,99,10000,1050000\n'
    '2025-11-20,2025-11-20,CM,NSE,STK,3,INE000A01003,BETA,EQ,,'
    '208,212,206,210,210,205,12000,2520000\n'
    '2025-11-20,2025-11-20,CM,NSE,STK,4,INE000A01004,GAMMA,EQ,,'
    '308,312,306,310,310,305,12000,3720000\n')
INDEX_HEAD = ('Index Name,Index Date,Open Index Value,'
              'High Index Value,Low Index Value,Closing Index Value,'
              'Points Change,Change(%),Volume,Turnover (Rs. Cr.),'
              'P/E,P/B,Div Yield\n')


def index_csv(day, close):
    return (INDEX_HEAD
            + 'Nifty Bank,%s,1,1,1,51000,0,0,0,0,0,0,0\n' % day
            + 'Nifty 50,%s,25900,26100,25800,%s,10,0.04,0,0,22,3,1\n'
            % (day, close)).encode()


class ParserRealDataTests(unittest.TestCase):
    def test_pre_isin_blank_column_fallback_key(self):
        result = parse_bhavcopy(PRE_ISIN)
        self.assertEqual(len(result.bars), 2)
        self.assertEqual(result.skipped_bad_rows, 0)
        self.assertEqual([b.isin for b in result.bars],
                         ['LEGACY:RELIANCE', 'LEGACY:INFY'])

    def test_pre_isin_no_column_fallback_key(self):
        result = parse_bhavcopy(NO_ISIN_COL)
        self.assertEqual(result.bars[0].isin, 'LEGACY:RELIANCE')

    def test_dummy_and_bad_ohlc_skip_only_bad_rows(self):
        result = parse_bhavcopy(MODERN_BAD)
        self.assertEqual([b.symbol for b in result.bars],
                         ['ACME', 'BETA', 'GAMMA'])
        self.assertEqual(result.skipped_bad_rows, 2)
        self.assertIn('DUMMY', result.skipped_bad_examples[0])

    def test_udiff_bad_ohlc_skip_only_bad_row(self):
        result = parse_bhavcopy(UDIFF_BAD)
        self.assertEqual(len(result.bars), 3)
        self.assertEqual(result.skipped_bad_rows, 1)
        self.assertIn('high below', result.skipped_bad_examples[0])

    def test_zero_valid_rows_still_raises(self):
        only_bad = LEGACY_HEAD + (
            'DUMMYROW,EQ,10,11,9,10,10,10,100,1000,'
            '16-FEB-2021,5,DUMMY\n')
        with self.assertRaises(ParseError):
            parse_bhavcopy(only_bad)

    def test_mostly_bad_day_raises_mapping_break(self):
        rows = ''.join(
            'BAD%d,EQ,100,90,95,105,105,99,100,10500,'
            '16-FEB-2021,5,INE000A0100%d\n' % (i, i) for i in range(3))
        good = ('ACME,EQ,100,110,95,105,105,99,10000,1050000,'
                '16-FEB-2021,500,INE000A01009\n')
        with self.assertRaises(ParseError):
            parse_bhavcopy(LEGACY_HEAD + rows + good)


class IndexSeedTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def test_parse_index_picks_nifty50_row(self):
        day, close = parse_index_bhavcopy(
            index_csv('20-Nov-2025', '26000.5'))
        self.assertEqual((day, close), ('2025-11-20', 26000.5))
        with self.assertRaises(ParseError):
            parse_index_bhavcopy(index_csv('20-Nov-2025', '1'),
                                 display_name='Nifty 500')

    def test_parse_index_real_dd_mm_yyyy_date(self):
        # Real NSE ind_close_all files use DD-MM-YYYY (e.g.
        # 'Nifty 50,20-11-2025,...'), not DD-Mon-YYYY.
        real = (INDEX_HEAD
                + 'Nifty Bank,20-11-2025,1,1,1,51000,0,0,0,0,0,0,0\n'
                + 'Nifty 50,20-11-2025,26132.1,26246.65,26063.2,'
                  '26192.15,139.5,.54,240425729,25000.17,22.8,3.56,'
                  '1.28\n').encode()
        self.assertEqual(parse_index_bhavcopy(real),
                         ('2025-11-20', 26192.15))

    def test_index_range_idempotent_manifest_skip(self):
        files = {'ind_close_all_17112025':
                 index_csv('17-Nov-2025', '25900'),
                 'ind_close_all_18112025':
                 index_csv('18-Nov-2025', '26000')}

        def fetch(url, timeout_seconds=None, config=None):
            for key, payload in files.items():
                if key in url:
                    return payload
            raise MissingDayError(url)

        first = ingest_index_range(
            self.conn, '2025-11-17', '2025-11-19', transport=fetch,
            sleep=lambda s: None, progress_stream=False)
        self.assertEqual(first['days_ok'], 2)
        self.assertEqual(first['missing'], ['2025-11-19'])
        second = ingest_index_range(
            self.conn, '2025-11-17', '2025-11-19', transport=fetch,
            sleep=lambda s: None, progress_stream=False)
        self.assertEqual(second['days_skipped_manifest'], 2)
        self.assertEqual(second['rows'], 0)
        n = self.conn.execute(
            'SELECT COUNT(*) AS n FROM index_bars').fetchone()['n']
        self.assertEqual(n, 2)

    def test_index_range_zero_days_fails_closed(self):
        def fetch(url, timeout_seconds=None, config=None):
            raise IngestError('HTTP 403')

        with self.assertRaises(IngestError):
            ingest_index_range(
                self.conn, '2025-11-17', '2025-11-18',
                transport=fetch, sleep=lambda s: None,
                progress_stream=False)


class TradesZeroRootCauseTests(unittest.TestCase):
    """Debt ISINs (IN0...) sort before equity INE...: the old
    alphabetical universe was non-EQ debt that can never fill."""

    def setUp(self):
        self.conn = warehouse.connect(':memory:')
        days = []
        day = date(2023, 1, 2)
        while len(days) < 500:
            if day.weekday() < 5:
                days.append(day)
            day += timedelta(days=1)
        bars = []
        # 150 govt-debt style ISINs, series GS, sorting first.
        for n in range(150):
            isin = 'IN002%04d01' % n
            for d in days[::25]:
                bars.append(Bar(d.isoformat(), 'GS%d' % n, 'GS', isin,
                                100.0, 100.5, 99.5, 100.0, 100.0,
                                1000, 100000.0))
        # 3 liquid EQ stocks with a trending sine (S1 breakouts).
        for s, isin in enumerate(
                ('INE000A01001', 'INE000A01002', 'INE000A01003')):
            for i, d in enumerate(days):
                price = (100.0 + 30.0 * math.sin(i / 22.0 + s)
                         + i * 0.05)
                bars.append(Bar(d.isoformat(), 'EQ%d' % s, 'EQ', isin,
                                price, price * 1.01, price * 0.99,
                                price, price, 100000,
                                price * 100000))
                if s == 0:
                    warehouse.upsert_index_bar(
                        self.conn, 'NIFTY50', d.isoformat(),
                        10000.0 + i * 10.0)
        warehouse.upsert_bars(self.conn, bars)
        rebuild_adjusted(self.conn)
        self.store = SqliteStore()

    def tearDown(self):
        self.conn.close()

    def test_universe_is_eq_only_and_trades_positive(self):
        out = lab.run_lab(self.conn, self.store, '1', publish=False,
                          log=lambda line: None)
        self.assertGreater(out['trades'], 0)
        self.assertGreater(out['counters']['signals'], 0)
        self.assertGreater(out['counters']['entries'], 0)
        self.assertGreater(out['index_bars'], 0)
        bench = [r for r in out['equity']
                 if r['benchmark'] is not None]
        self.assertTrue(bench)


if __name__ == '__main__':
    unittest.main()
