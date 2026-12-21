"""SM-W54-1 tests: parsers, ISIN continuity, adjustment, quarantine,
idempotent delta.  Offline, isolated SQLite only."""
import io
import unittest
import zipfile

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import (
    bonus_factor, dividend_factor, parse_corp_action_text,
    rebuild_adjusted, rights_factor, split_factor)
from research.backtest_lab.bhavcopy_ingest import (
    IngestError, MissingDayError, ingest_delta, ingest_range)
from research.backtest_lab.bhavcopy_parsers import (
    Bar, ParseError, bhavcopy_url, parse_bhavcopy)
from research.backtest_lab.config import (
    BacktestConfig, assert_db_url_allowed, config_hash,
    pit_confidence_note, resolve_local_db)

LEGACY = (
    'SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,'
    'TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n'
    'MOTHERSUMI,EQ,100,110,95,105,105,99,10000,1050000,'
    '02-JAN-2020,500,INE775A01035\n'
    'RELIANCE,EQ,1500,1520,1490,1510,1510,1495,20000,30200000,'
    '02-JAN-2020,900,INE002A01018\n')

UDIFF = (
    'TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,TckrSymb,'
    'SctySrs,XpryDt,OpnPric,HghPric,LwPric,ClsPric,LastPric,'
    'PrvsClsgPric,TtlTradgVol,TtlTrfVal\n'
    '2024-07-08,2024-07-08,CM,NSE,STK,1,INE775A01035,MOTHERSON,EQ,,'
    '108,112,106,110,110,105,12000,1320000\n'
    '2024-07-08,2024-07-08,CM,NSE,IDX,2,,NIFTY,, ,24000,24100,23900,'
    '24050,24050,23980,0,0\n')


def bar(day, symbol='ACME', isin='INE000A01001', close=100.0,
        volume=1000, series='EQ'):
    return Bar(day, symbol, series, isin, close, close * 1.02,
               close * 0.98, close, close, volume, close * volume)


def zip_bytes(csv_text, name='bhav.csv'):
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w') as archive:
        archive.writestr(name, csv_text)
    return buf.getvalue()


class ParserTests(unittest.TestCase):
    def test_legacy_parse(self):
        result = parse_bhavcopy(LEGACY)
        self.assertEqual(result.format, 'legacy')
        self.assertEqual(len(result.bars), 2)
        first = result.bars[0]
        self.assertEqual(first.symbol, 'MOTHERSUMI')
        self.assertEqual(first.isin, 'INE775A01035')
        self.assertEqual(first.trade_date, '2020-01-02')
        self.assertEqual(first.volume, 10000)

    def test_udiff_parse_skips_index_counted(self):
        result = parse_bhavcopy(UDIFF)
        self.assertEqual(result.format, 'cm-udiff')
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.skipped_non_equity, 1)
        self.assertEqual(result.bars[0].symbol, 'MOTHERSON')
        self.assertEqual(result.bars[0].close, 110.0)

    def test_unknown_header_fails_closed(self):
        with self.assertRaises(ParseError):
            parse_bhavcopy('FOO,BAR\n1,2\n')

    def test_bad_row_skipped_counted_not_whole_day(self):
        # W55 real-data: isolated bad-OHLC row quarantines alone.
        bad = LEGACY.replace('100,110,95,105', '100,90,95,105')
        result = parse_bhavcopy(bad)
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.skipped_bad_rows, 1)
        self.assertIn('line 2', result.skipped_bad_examples[0])

    def test_bad_isin_skipped_counted_not_whole_day(self):
        result = parse_bhavcopy(LEGACY.replace('INE775A01035', 'XXXX'))
        self.assertEqual(len(result.bars), 1)
        self.assertEqual(result.skipped_bad_rows, 1)

    def test_empty_file_fails_closed(self):
        with self.assertRaises(ParseError):
            parse_bhavcopy('')

    def test_url_format_switch(self):
        self.assertIn('cm05JUL2024bhav', bhavcopy_url('2024-07-05'))
        self.assertIn('BhavCopy_NSE_CM_0_0_0_20240708',
                      bhavcopy_url('2024-07-08'))


class WarehouseTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def test_isin_continuity_across_renames(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', 'MOTHERSUMI', 'INE775A01035'),
            bar('2024-07-08', 'MOTHERSON', 'INE775A01035'),
            bar('2025-08-01', 'ZOMATO', 'INE758T01015'),
            bar('2025-08-11', 'ETERNAL', 'INE758T01015'),
        ])
        self.assertEqual(
            warehouse.isin_for_symbol(self.conn, 'MOTHERSUMI',
                                      '2020-06-01'), 'INE775A01035')
        self.assertEqual(
            warehouse.isin_for_symbol(self.conn, 'MOTHERSON',
                                      '2024-07-09'), 'INE775A01035')
        self.assertEqual(
            warehouse.symbol_on(self.conn, 'INE758T01015',
                                '2025-08-05'), 'ZOMATO')
        self.assertEqual(
            warehouse.symbol_on(self.conn, 'INE758T01015',
                                '2025-08-12'), 'ETERNAL')
        self.assertEqual(warehouse.bar_count(self.conn), 4)

    def test_upsert_idempotent(self):
        bars = [bar('2020-01-02'), bar('2020-01-03')]
        warehouse.upsert_bars(self.conn, bars)
        warehouse.upsert_bars(self.conn, bars)
        self.assertEqual(warehouse.bar_count(self.conn), 2)

    def test_merger_terminates_never_splices(self):
        warehouse.upsert_bars(self.conn, [
            bar('2023-07-12', 'HDFC', 'INE001A01036', 2800.0),
            bar('2023-07-13', 'HDFCBANK', 'INE040A01034', 1650.0),
        ])
        warehouse.record_merger(self.conn, 'INE001A01036',
                                'INE040A01034', '2023-07-13')
        self.assertEqual(warehouse.termination(self.conn,
                                               'INE001A01036'),
                         ('2023-07-13', 'INE040A01034'))
        self.assertIsNone(warehouse.termination(self.conn,
                                                'INE040A01034'))
        stats = rebuild_adjusted(self.conn)
        self.assertEqual(stats['quarantined_jumps'], 0)

    def test_pit_membership_asof(self):
        warehouse.upsert_pit_membership(
            self.conn, 'NIFTY500', 'INE000A01001', 'ACME',
            '2015-01-01', '2018-12-31', 'fixture', 'strong')
        self.assertEqual(len(warehouse.pit_members_on(
            self.conn, 'NIFTY500', '2016-06-01')), 1)
        self.assertEqual(warehouse.pit_members_on(
            self.conn, 'NIFTY500', '2019-06-01'), [])


class AdjusterTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')

    def tearDown(self):
        self.conn.close()

    def adjusted(self, day, isin='INE000A01001'):
        return self.conn.execute(
            'SELECT * FROM adjusted_bars WHERE isin = ? '
            'AND trade_date = ?', (isin, day)).fetchone()

    def test_factor_math_exact(self):
        self.assertEqual(split_factor(10, 5), 0.5)
        self.assertEqual(bonus_factor(1, 1), 0.5)
        self.assertAlmostEqual(bonus_factor(1, 2), 2 / 3)
        # Rights 1:2 at Rs50, cum Rs100 -> (200+50)/300, capped at 1.
        self.assertAlmostEqual(rights_factor(1, 2, 50, 100), 250 / 300)
        self.assertEqual(rights_factor(1, 2, 500, 100), 1.0)
        self.assertAlmostEqual(dividend_factor(5, 100), 0.95)
        with self.assertRaises(ValueError):
            dividend_factor(100, 100)

    def test_split_1_2_price_and_volume(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', close=200.0, volume=1000),
            bar('2020-01-03', close=102.0, volume=2100),
        ])
        action = parse_corp_action_text(
            'Face Value Split From Rs 10/- To Rs 5/-')
        self.assertEqual(action.status, 'parsed')
        warehouse.record_corp_action(
            self.conn, 'INE000A01001', '2020-01-03', action.kind,
            action.ratio_text, factor=action.factor,
            volume_factor=action.volume_factor)
        stats = rebuild_adjusted(self.conn)
        self.assertEqual(stats['quarantined_jumps'], 0)
        pre = self.adjusted('2020-01-02')
        self.assertEqual(pre['adj_close'], 100.0)
        self.assertEqual(pre['adj_volume'], 2000.0)
        self.assertEqual(self.adjusted('2020-01-03')['adj_close'], 102.0)

    def test_bonus_1_1_price_and_volume(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', close=200.0, volume=1000),
            bar('2020-01-03', close=101.0, volume=2000),
        ])
        action = parse_corp_action_text('Bonus 1:1')
        warehouse.record_corp_action(
            self.conn, 'INE000A01001', '2020-01-03', action.kind,
            action.ratio_text, factor=action.factor,
            volume_factor=action.volume_factor)
        rebuild_adjusted(self.conn)
        pre = self.adjusted('2020-01-02')
        self.assertEqual(pre['adj_close'], 100.0)
        self.assertEqual(pre['adj_volume'], 2000.0)

    def test_dividend_only_total_return_series(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', close=100.0),
            bar('2020-01-03', close=96.0),
        ])
        action = parse_corp_action_text('Dividend Rs 5 Per Share')
        warehouse.record_corp_action(
            self.conn, 'INE000A01001', '2020-01-03', action.kind,
            action.ratio_text, volume_factor=action.volume_factor,
            dividend_inr=action.dividend_inr)
        rebuild_adjusted(self.conn)
        pre = self.adjusted('2020-01-02')
        self.assertEqual(pre['adj_close'], 100.0)   # price untouched
        self.assertEqual(pre['tr_close'], 95.0)     # TR adjusted
        self.assertEqual(pre['adj_volume'], 1000.0)  # volume untouched

    def test_jump_over_35pct_quarantined(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', close=100.0),
            bar('2020-01-03', close=150.0),
            bar('2020-01-06', close=151.0),
        ])
        stats = rebuild_adjusted(self.conn)
        self.assertEqual(stats['quarantined_jumps'], 1)
        rows = warehouse.open_quarantine(self.conn)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['trade_date'], '2020-01-03')
        self.assertAlmostEqual(rows[0]['jump_pct'], 0.5)
        # Idempotent rebuild: still exactly one quarantine row.
        rebuild_adjusted(self.conn)
        self.assertEqual(len(warehouse.open_quarantine(self.conn)), 1)

    def test_demerger_break_no_jump_quarantine(self):
        warehouse.upsert_bars(self.conn, [
            bar('2020-01-02', close=100.0),
            bar('2020-01-03', close=60.0),
        ])
        action = parse_corp_action_text('Demerger')
        self.assertEqual(action.status, 'break')
        warehouse.record_corp_action(
            self.conn, 'INE000A01001', '2020-01-03', action.kind,
            action.ratio_text, status=action.status)
        stats = rebuild_adjusted(self.conn)
        self.assertEqual(stats['quarantined_jumps'], 0)
        self.assertEqual(self.adjusted('2020-01-03')['break_flag'], 1)

    def test_unparsed_action_quarantined_never_guessed(self):
        action = parse_corp_action_text('Scheme Of Arrangement')
        self.assertEqual(action.status, 'quarantined')
        self.assertIsNone(action.factor)
        rights = parse_corp_action_text('Rights 1:2')
        self.assertEqual(rights.status, 'quarantined')
        self.assertIsNone(rights.factor)


class IngestTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')
        self.calls = []

    def tearDown(self):
        self.conn.close()

    def transport_for(self, mapping):
        def fetch(url, timeout_seconds=None, config=None):
            self.calls.append(url)
            for key, payload in mapping.items():
                if key in url:
                    return payload
            raise MissingDayError(url)
        return fetch

    def test_delta_idempotent_second_run_writes_nothing(self):
        legacy_day = LEGACY  # dated 02-JAN-2020 (Thursday)
        fetch = self.transport_for({'cm02JAN2020': zip_bytes(legacy_day)})
        first = ingest_range(self.conn, '2020-01-02', '2020-01-02',
                             transport=fetch, sleep=lambda s: None)
        self.assertEqual(first['rows'], 2)
        self.assertEqual(warehouse.bar_count(self.conn), 2)
        second = ingest_range(self.conn, '2020-01-02', '2020-01-02',
                              transport=fetch, sleep=lambda s: None)
        self.assertEqual(second['days_skipped_manifest'], 1)
        self.assertEqual(second['rows'], 0)
        self.assertEqual(warehouse.bar_count(self.conn), 2)
        # Delta from latest stored date: already current next morning
        # only fetches the new day, which is a holiday here.
        delta = ingest_delta(self.conn, today='2020-01-03',
                             transport=fetch, sleep=lambda s: None)
        self.assertEqual(delta['missing'], ['2020-01-03'])
        self.assertEqual(warehouse.bar_count(self.conn), 2)

    def test_all_missing_range_fails_loudly(self):
        fetch = self.transport_for({})
        with self.assertRaises(IngestError):
            ingest_range(self.conn, '2020-01-02', '2020-01-03',
                         transport=fetch, sleep=lambda s: None)

    def test_wrong_dated_file_rejected(self):
        fetch = self.transport_for({'cm03JAN2020': zip_bytes(LEGACY)})
        with self.assertRaises(IngestError):
            ingest_range(self.conn, '2020-01-03', '2020-01-03',
                         transport=fetch, sleep=lambda s: None)


class ConfigTests(unittest.TestCase):
    def test_config_hash_stable_and_sensitive(self):
        self.assertEqual(config_hash(), config_hash(BacktestConfig()))
        self.assertNotEqual(
            config_hash(),
            config_hash(BacktestConfig(slippage_bps=10.0)))

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            BacktestConfig(jump_gate=1.5)
        with self.assertRaises(ValueError):
            BacktestConfig(charges_model='nope')

    def test_pit_confidence_tiers(self):
        self.assertIn('strong', pit_confidence_note('2016-01-01'))
        self.assertIn('usable', pit_confidence_note('2014-01-01'))
        self.assertIn('indicative', pit_confidence_note('2010-01-01'))

    def test_forbidden_db_denylist(self):
        with self.assertRaises(ValueError):
            assert_db_url_allowed('libsql://tradinghistory-x.turso.io')
        with self.assertRaises(ValueError):
            assert_db_url_allowed('paper_v1')
        self.assertEqual(assert_db_url_allowed('libsql://db2.example'),
                         'libsql://db2.example')

    def test_resolve_local_db_precedence(self):
        self.assertEqual(
            str(resolve_local_db('/tmp/a.sqlite',
                                 {'LOCAL_OHLCV_DB': '/tmp/b.sqlite'})),
            '/tmp/a.sqlite')
        self.assertEqual(
            str(resolve_local_db(None,
                                 {'LOCAL_OHLCV_DB': '/tmp/b.sqlite'})),
            '/tmp/b.sqlite')


if __name__ == '__main__':
    unittest.main()
