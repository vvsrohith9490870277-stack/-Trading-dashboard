"""WP-B (Sprint W51, SM-9): archive top-up tool, fill coverage denominator,
and archive-visible-to-simulation fixture.

All fixtures are synthetic; fetch/ingest are fakes; no NSE, no Turso, no
production DB is touched. The coverage test runs the backfill script as a
subprocess in --probe --offline-dir mode exactly like
test_backfill_exit_code.py.
"""
import io, json, sqlite3, subprocess, sys, tempfile, unittest, zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import archive_topup as topup
import adaptive_daily as ad
import bhavcopy_backfill as bb
import pit_archive as pit

IST = ZoneInfo('Asia/Kolkata')
EVENING = datetime(2026, 12, 16, 17, 40, tzinfo=IST)
MARKET = datetime(2026, 12, 16, 10, 0, tzinfo=IST)
DAYS = ['2026-12-14', '2026-12-15', '2026-12-16']


class FakeDB:
    """LocalDB-shaped wrapper over in-memory sqlite with the archive table."""

    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row
        pit.init(self)

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def seed(self, day, n=3, source='NSE_BHAVCOPY_UDIFF'):
        pit.ingest_bhavcopy_series(
            self,
            [{'symbol': f'SYM{i}', 'series': 'EQ', 'close': 100 + i} for i in range(n)],
            trade_date=day, source=source)


def ok_fetch(rows=150):
    def fetch(day):
        return {'status': 'ok', 'source': 'NSE_BHAVCOPY_UDIFF',
                'rows': [{'symbol': f'S{i}', 'series': 'EQ', 'close': 10}
                         for i in range(rows)]}
    return fetch


class TopupTests(unittest.TestCase):
    def test_market_hours_refused_live_and_dry(self):
        for live in (False, True):
            r = topup.run_topup(FakeDB(), DAYS, live=live, fetch=ok_fetch(),
                                now_ist=MARKET, sleep=lambda s: None)
            self.assertEqual(r['exit_code'], 4)
            self.assertEqual(r['exit_reason'], 'market_hours_0915_1530_ist')
            self.assertEqual(r['detail'], [])

    def test_dry_run_plans_without_fetch_or_write(self):
        db = FakeDB(); db.seed(DAYS[0])
        calls = []
        r = topup.run_topup(db, DAYS, live=False,
                            fetch=lambda d: calls.append(d),
                            now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual(r['exit_code'], 0)
        self.assertEqual(calls, [])
        self.assertEqual(r['plan']['already_filled'], [DAYS[0]])
        self.assertEqual(r['todo'], DAYS[1:])
        n = db.query('SELECT COUNT(*) n FROM bhavcopy_series_archive')[0]['n']
        self.assertEqual(n, 3)  # only the seed; dry-run wrote nothing

    def test_live_ingests_missing_and_is_idempotent(self):
        db = FakeDB(); db.seed(DAYS[0])
        r = topup.run_topup(db, DAYS, live=True, fetch=ok_fetch(),
                            now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual((r['exit_code'], r['exit_reason']), (0, 'complete'))
        self.assertEqual(r['total_rows_ingested'], 300)
        # Second run: everything filled, nothing fetched, exit 0.
        calls = []
        r2 = topup.run_topup(db, DAYS, live=True,
                             fetch=lambda d: calls.append(d) or ok_fetch()(d),
                             now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual((r2['exit_code'], r2['exit_reason']), (0, 'nothing_missing'))
        self.assertEqual(calls, [])

    def test_not_yet_published_is_incomplete_not_no_session(self):
        db = FakeDB()
        r = topup.run_topup(db, DAYS[-1:], live=True,
                            fetch=lambda d: {'status': 'no_session', 'error': '404'},
                            now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual(r['exit_code'], 2)
        self.assertEqual(r['detail'][0]['status'], 'not_yet_published')

    def test_all_fetch_failed_exits_3(self):
        r = topup.run_topup(FakeDB(), DAYS, live=True,
                            fetch=lambda d: {'status': 'fetch_failed', 'error': 'HTTPError:403'},
                            now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual((r['exit_code'], r['exit_reason']), (3, 'all_fetch_failed'))

    def test_row_count_bounds_refuse_partial_and_oversize(self):
        for rows in (5, 7000):
            r = topup.run_topup(FakeDB(), DAYS[-1:], live=True, fetch=ok_fetch(rows),
                                now_ist=EVENING, sleep=lambda s: None)
            self.assertEqual(r['detail'][0]['status'], 'refused_row_count')
            self.assertEqual(r['exit_code'], 2)
            self.assertEqual(r['total_rows_ingested'], 0)

    def test_max_dates_bounds_and_defers_older(self):
        r = topup.run_topup(FakeDB(), DAYS, live=False, max_dates=2,
                            now_ist=EVENING, sleep=lambda s: None)
        self.assertEqual(r['todo'], DAYS[1:])
        self.assertEqual(r['deferred_beyond_max_dates'], [DAYS[0]])

    def test_estimate_arithmetic(self):
        b = topup.estimate_budget(100, with_bands=True)
        self.assertEqual(b['archive_rows'], [219000, 300000])
        self.assertEqual(b['live_db_writes'], [438000, 600000])
        self.assertEqual(b['sync_runs_needed_at_archive_cap'], [2, 2])
        self.assertEqual(b['nse_requests_minimum'], 200)


HDR = ['TradDt', 'FinInstrmTp', 'TckrSymb', 'SctySrs', 'ISIN', 'OpnPric',
       'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TtlTrfVal']


def udiff_zip(day):
    s = io.StringIO(); s.write(','.join(HDR) + '\n')
    s.write(','.join([day, 'STK', 'AAA', 'EQ', 'IN1', '100', '101', '99',
                      '100.5', '10', '20']) + '\n')
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z:
        z.writestr('BhavCopy.csv', s.getvalue())
    return b.getvalue()


class CoverageDenominatorTests(unittest.TestCase):
    def _run(self, files, dates):
        with tempfile.TemporaryDirectory() as t:
            for name, blob in files.items():
                (Path(t) / name).write_bytes(blob)
            r = subprocess.run(
                [sys.executable, str(HERE / 'bhavcopy_backfill.py'),
                 '--dates', dates, '--probe', '--offline-dir', t],
                capture_output=True, text=True, timeout=120)
        result = json.loads(r.stdout[r.stdout.index('{'):])
        return r, result

    def test_holiday_no_session_does_not_block_complete(self):
        # One real session ingested + one unknown-calendar holiday whose
        # file carries the previous session's TradDt (no_session).
        # Coverage over real sessions is 1/1: exit 0. Counting the
        # holiday gave 0.5 and exit 2 forever on a historical fill.
        r, result = self._run(
            {'udiff-2026-07-23.csv.zip': udiff_zip('2026-07-23'),
             'udiff-2026-07-24.csv.zip': udiff_zip('2026-07-23')},
            '2026-07-23,2026-07-24')
        self.assertEqual(r.returncode, 0, r.stdout + r.stderr)
        self.assertEqual(result['coverage'], 1.0)
        self.assertEqual(result['no_session_days'], 1)
        self.assertEqual(result['effective_days'], 1)

    def test_all_no_session_never_complete(self):
        r, result = self._run(
            {'udiff-2026-07-24.csv.zip': udiff_zip('2026-07-23')},
            '2026-07-24')
        self.assertEqual(r.returncode, 2, r.stdout + r.stderr)
        self.assertEqual(result['exit_reason'], 'nothing_ingested')


class ArchiveVisibleToSimulationTests(unittest.TestCase):
    """Synthetic archive rows unblock the adaptive coverage gate."""

    def _gate(self, db, day='2026-12-16'):
        covered = ad.covered_archive_dates(db, '2026-12-14')
        return covered, ad.evaluate_freshness(
            day, day, covered, DAYS, '2026-12-14', latest_index_bar=day)

    def test_blocked_without_archive_rows(self):
        covered, gate = self._gate(FakeDB())
        self.assertEqual(covered, set())
        self.assertEqual(gate['simulation_status'], 'BLOCKED_PIT_SERIES_ARCHIVE_P1')

    def test_synthetic_archive_rows_unblock_simulation(self):
        db = FakeDB()
        for d in DAYS:
            db.seed(d)
        covered, gate = self._gate(db)
        self.assertEqual(covered, set(DAYS))
        self.assertEqual(gate['simulation_status'], 'SIMULATED')
        self.assertEqual(gate['pit_series_coverage']['coverage'], 1.0)
        # PIT series read path sees the same rows the gate counted.
        self.assertEqual(pit.get_pit_series(db, 'SYM0', '2026-12-16'), 'EQ')

    def test_covered_dates_skip_scan_matches_distinct_and_filters_source(self):
        db = FakeDB()
        for d in DAYS:
            db.seed(d, n=5)
        db.seed('2026-12-11', n=5, source='SYNTHETIC_NOT_OFFICIAL')
        got = ad.covered_archive_dates(db, '2026-12-01')
        want = {r['trade_date'] for r in db.query(
            "SELECT DISTINCT trade_date FROM bhavcopy_series_archive"
            " WHERE trade_date>=? AND source LIKE 'NSE_BHAVCOPY%'",
            ('2026-12-01',))}
        self.assertEqual(got, want)
        self.assertNotIn('2026-12-11', got)
        self.assertEqual(ad.covered_archive_dates(db, '2026-12-15'),
                         {'2026-12-15', '2026-12-16'})


if __name__ == '__main__':
    unittest.main()


class ProxyFallbackTests(unittest.TestCase):
    def test_proxy_fetch_parses_valid_zip_and_sends_secret_header(self):
        seen = {}
        class Resp:
            headers = {'x-bhavcopy-form': 'udiff'}
            def read(self, n=-1):
                return udiff_zip('2026-12-16')
            def __enter__(self): return self
            def __exit__(self, *a): return False
        def opener(request, timeout=None):
            seen['url'] = request.full_url
            seen['secret'] = request.get_header('X-nse-bhavcopy-secret')
            seen['timeout'] = timeout
            return Resp()
        with tempfile.TemporaryDirectory() as t:
            got = topup.fetch_via_proxy(
                '2026-12-16', t, proxy_url='https://example.vercel.app/api/nse-bhavcopy',
                secret='sekret', opener=opener, timeout=9, max_bytes=100000)
        self.assertEqual(got['status'], 'ok')
        self.assertEqual(got['rows'][0]['symbol'], 'AAA-EQ')
        self.assertTrue(got['via_proxy'])
        self.assertIn('date=2026-12-16', seen['url'])
        self.assertEqual(seen['secret'], 'sekret')
        self.assertEqual(seen['timeout'], 9)

    def test_403_direct_fetch_falls_back_to_proxy_only(self):
        calls = []
        def direct(day):
            calls.append(('direct', day))
            return {'status': 'fetch_failed', 'error': 'udiff:HTTPError:403',
                    'attempts': [{'form': 'udiff', 'http_status': 403, 'outcome': 'http_403'}]}
        def proxy(day):
            calls.append(('proxy', day))
            return {'status': 'ok', 'source': 'NSE_BHAVCOPY_UDIFF', 'via_proxy': True,
                    'rows': [{'symbol': 'AAA', 'series': 'EQ', 'close': 1}]}
        fetch = topup.with_proxy_fallback(direct, proxy)
        self.assertEqual(fetch('2026-12-16')['status'], 'ok')
        self.assertEqual(calls, [('direct', '2026-12-16'), ('proxy', '2026-12-16')])
        # 404/no_session must not hit the proxy (not yet published stays honest).
        calls.clear()
        fetch2 = topup.with_proxy_fallback(
            lambda d: {'status': 'no_session', 'attempts': []}, proxy)
        self.assertEqual(fetch2('2026-12-16')['status'], 'no_session')
        self.assertEqual(calls, [])
