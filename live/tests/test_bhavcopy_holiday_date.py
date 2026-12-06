"""Holiday-date sec_bhavdata_full files must end no_session, not parsed.

The sec_bhavdata_full CSV has spaces after the commas: headers are
' SERIES', ' DATE1', ... and values are ' EQ', ' 14-Aug-2023'.
csv.DictReader keeps those spaces, so r.get('DATE1') missed and the
date check never ran; the series filter missed too, so every row
defaulted to EQ. No NSE network is used; all fixtures are tiny
synthetic files, and fetch_official is monkeypatched with fakes.
"""
import io, os, sys, tempfile, unittest, urllib.error, zipfile
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parent
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

import bhavcopy_backfill as bb

SEC_HDR = ('SYMBOL,SERIES,DATE1,PREV_CLOSE,OPEN_PRICE,HIGH_PRICE,LOW_PRICE,'
           'LAST_PRICE,CLOSE_PRICE,AVG_PRICE,TTL_TRD_QNTY,TURNOVER_LACS,'
           'NO_OF_TRADES,DELIV_QTY,DELIV_PER')
UDIFF_HDR = ['TradDt', 'FinInstrmTp', 'TckrSymb', 'SctySrs', 'ISIN',
             'OpnPric', 'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TtlTrfVal']


def sec_csv(date1, rows, spaced=True):
    """rows: list of (symbol, series, close). One row per symbol."""
    hdr = SEC_HDR.replace(',', ', ') if spaced else SEC_HDR
    lines = [hdr]
    for symbol, series, close in rows:
        vals = [symbol, series, date1, '10', '10', '11', '9', '10.2',
                str(close), '10.3', '50', '0.05', '3', '20', '40']
        lines.append(', '.join(vals) if spaced else ','.join(vals))
    return '\n'.join(lines) + '\n'


def udiff_zip(day, symbol='AAA'):
    s = io.StringIO()
    s.write(','.join(UDIFF_HDR) + '\n')
    s.write(','.join([day, 'STK', symbol, 'EQ', 'IN1', '100', '101', '99',
                      '100.5', '10', '20']) + '\n')
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        z.writestr('BhavCopy.csv', s.getvalue())
    return b.getvalue()


def legacy_zip(day, symbol='AAA'):
    csv_text = ('SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,TOTTRDQTY,'
                'TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN\n'
                f'{symbol},EQ,100,101,99,100.5,100.5,99,10,1000,{day},1,IN1\n')
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        d = day[8:10] + {'01': 'JAN', '02': 'FEB', '03': 'MAR', '04': 'APR',
                         '05': 'MAY', '06': 'JUN', '07': 'JUL', '08': 'AUG',
                         '09': 'SEP', '10': 'OCT', '11': 'NOV',
                         '12': 'DEC'}[day[5:7]] + day[:4]
        z.writestr(f'cm{d}bhav.csv', csv_text)
    return b.getvalue()


def http_error(url, code):
    return urllib.error.HTTPError(url, code, f'http_{code}', hdrs=None, fp=None)


class HolidayDateTests(unittest.TestCase):
    def setUp(self):
        self._orig_fetch = bb.fetch_official

    def tearDown(self):
        bb.fetch_official = self._orig_fetch

    # --- Test 1: holiday file, spaced format, rejected on every path ---
    def test_holiday_file_spaced_parse_raises_mismatch(self):
        text = sec_csv('14-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(p, '2023-08-15')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    def test_holiday_file_spaced_offline_is_no_session(self):
        text = sec_csv('14-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'sec_bhavdata_full_15082023.csv').write_text(text)
            got = bb.obtain_session_file('2023-08-15', Path(td), offline=True, gap=0)
        self.assertEqual(got['status'], 'no_session')
        self.assertIn('mismatch', (got.get('error') or '') + (got.get('note') or ''))

    def test_holiday_file_spaced_online_fake_fetch_is_no_session(self):
        text = sec_csv('14-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)

        def fetch(url, dest, timeout, retries=3, gap=1.0, session=None):
            if 'sec_bhavdata_full' in url:
                Path(dest).write_text(text)
                return Path(dest)
            raise http_error(url, 404)

        bb.fetch_official = fetch
        with tempfile.TemporaryDirectory() as td:
            got = bb.obtain_session_file('2023-08-15', Path(td), offline=False, gap=0)
        self.assertEqual(got['status'], 'no_session')
        self.assertIn('mismatch', (got.get('error') or '') + (got.get('note') or ''))

    def test_holiday_file_spaced_main_counts_no_session(self):
        text = sec_csv('14-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / 'sec_bhavdata_full_15082023.csv').write_text(text)
            db_path = Path(td) / 'adaptive.sqlite'
            env = dict(os.environ, ADAPTIVE_LIVE_DB=str(db_path))
            with mock.patch.dict(os.environ, env):
                out = bb.main(['--dates', '2023-08-15', '--offline-dir', td])
        self.assertEqual(out['parsed_days'], 0)
        self.assertEqual(out['coverage'], 0)
        self.assertEqual([x['date'] for x in out['no_session']], ['2023-08-15'])
        self.assertEqual([r['status'] for r in out['detail']], ['no_session'])

    # --- Test 2: correct-date file, same spaced format, accepted ---
    def test_correct_date_file_spaced_is_accepted(self):
        text = sec_csv('15-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            rows, raw, form, source = bb.parse_official_file(p, '2023-08-15')
        self.assertEqual(form, 'sec_bhavdata_full')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['symbol'], 'HFCL-EQ')
        self.assertEqual(rows[0]['trade_date'], '2023-08-15')
        # NOTE: close is None on main here — the spaced ' CLOSE_PRICE' key
        # is missed too. The close assertion lives in the series test.

    # --- Test 3: header-whitespace cases ---
    def test_header_spaces_only_holiday_is_rejected(self):
        # Spaces only in the header, values clean.
        hdr = SEC_HDR.replace(',', ', ')
        text = hdr + '\nHFCL,EQ,14-Aug-2023,10,10,11,9,10.2,10.5,10.3,50,0.05,3,20,40\n'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(p, '2023-08-15')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    def test_values_spaces_only_holiday_is_rejected(self):
        # Spaces only in the values, header clean.
        text = sec_csv('14-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=True)
        text = text.replace(SEC_HDR.replace(',', ', '), SEC_HDR)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(p, '2023-08-15')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    def test_header_tab_and_trailing_space_holiday_is_rejected(self):
        hdr = SEC_HDR.replace(',', ',\t').replace('DATE1', 'DATE1 ')
        text = hdr + '\nHFCL,EQ,14-Aug-2023,10,10,11,9,10.2,10.5,10.3,50,0.05,3,20,40\n'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(p, '2023-08-15')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    def test_no_spaces_correct_date_is_accepted(self):
        text = sec_csv('15-Aug-2023', [('HFCL', 'EQ', 10.5)], spaced=False)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            rows, raw, form, source = bb.parse_official_file(p, '2023-08-15')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['symbol'], 'HFCL-EQ')
        self.assertEqual(rows[0]['trade_date'], '2023-08-15')

    # --- Test 4: series filter with spaced columns ---
    def test_series_filter_with_spaced_columns(self):
        rows_in = [('AAA', 'EQ', 10.5), ('BBB', 'BE', 11.5), ('CCC', 'N1', 12.5)]
        text = sec_csv('15-Aug-2023', rows_in, spaced=True)
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            rows, raw, form, source = bb.parse_official_file(p, '2023-08-15')
        got = {r['symbol']: r['series'] for r in rows}
        # BE is kept with series BE; the archive key stays <BASE>-EQ by the
        # PIT convention (pit_archive.canonical_symbol: archive and most
        # paper tables use <BASE>-EQ even when the series column is BE/BZ).
        self.assertEqual(got, {'AAA-EQ': 'EQ', 'BBB-EQ': 'BE'})
        closes = {r['symbol']: r['close'] for r in rows}
        self.assertEqual(closes, {'AAA-EQ': 10.5, 'BBB-EQ': 11.5})

    # --- Test 5: UDiFF and legacy fixtures unchanged ---
    def test_udiff_zip_same_rows_and_mismatch_as_before(self):
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / 'udiff-2026-07-23.csv.zip'
            zp.write_bytes(udiff_zip('2026-07-23'))
            rows, raw, form, source = bb.parse_official_file(zp, '2026-07-23')
        self.assertEqual(form, 'udiff')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['symbol'], 'AAA-EQ')
        self.assertEqual(rows[0]['trade_date'], '2026-07-23')
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / 'udiff-2026-07-23.csv.zip'
            zp.write_bytes(udiff_zip('2026-07-22'))
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(zp, '2026-07-23')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    def test_legacy_zip_same_rows_and_mismatch_as_before(self):
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / 'cm23JUL2026bhav.csv.zip'
            zp.write_bytes(legacy_zip('2026-07-23'))
            rows, raw, form, source = bb.parse_official_file(zp, '2026-07-23')
        self.assertEqual(form, 'legacy_cm')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['symbol'], 'AAA-EQ')
        self.assertEqual(rows[0]['trade_date'], '2026-07-23')
        with tempfile.TemporaryDirectory() as td:
            zp = Path(td) / 'cm23JUL2026bhav.csv.zip'
            zp.write_bytes(legacy_zip('2026-07-22'))
            with self.assertRaises(ValueError) as ctx:
                bb.parse_official_file(zp, '2026-07-23')
        self.assertIn('trade_date_mismatch', str(ctx.exception))

    # --- Test 6: mixed-date file behaves as on main (unspaced) ---
    def test_mixed_date_file_unspaced_keeps_requested_date_only(self):
        rows_in = [('AAA', 'EQ', 10.5), ('BBB', 'EQ', 11.5)]
        text = sec_csv('14-Aug-2023', rows_in[:1], spaced=False)
        text += ','.join(['BBB', 'EQ', '15-Aug-2023', '10', '10', '11', '9',
                          '10.2', '11.5', '10.3', '50', '0.05', '3', '20', '40']) + '\n'
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / 'sec_bhavdata_full_15082023.csv'
            p.write_text(text)
            rows, raw, form, source = bb.parse_official_file(p, '2023-08-15')
        self.assertEqual([r['symbol'] for r in rows], ['BBB-EQ'])
        self.assertEqual(rows[0]['trade_date'], '2023-08-15')


if __name__ == '__main__':
    unittest.main()
