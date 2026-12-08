"""--db turso mode for the Bhavcopy backfill (Option A).

No production Turso is touched anywhere in this file: the Turso opener is
monkeypatched to a recording fake backed by a temp SQLite file, and the
credential check is tested with stripped env. The real Turso path
(engine.DB -> node db.mjs) is the engine's own wrapper, covered by the
engine/live suites; these tests prove the backfill's wiring around it.

The fake Turso DB is a LocalDB (same .batch()/.query() interface as the
engine's Turso wrapper), so an ingest that lands rows in the fake proves
the statements the backfill would send to Turso.
"""
import io, json, os, sys, tempfile, unittest, urllib.error, zipfile
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import bhavcopy_backfill as bb
import adaptive_daily as ad

HDR = ['TradDt', 'FinInstrmTp', 'TckrSymb', 'SctySrs', 'ISIN', 'OpnPric', 'HghPric', 'LwPric', 'ClsPric', 'TtlTradgVol', 'TtlTrfVal']


def udiff_zip(day, symbol='AAA'):
    s = io.StringIO(); s.write(','.join(HDR) + '\n')
    s.write(','.join([day, 'STK', symbol, 'EQ', 'IN1', '100', '101', '99', '100.5', '10', '20']) + '\n')
    b = io.BytesIO()
    with zipfile.ZipFile(b, 'w') as z: z.writestr('BhavCopy.csv', s.getvalue())
    return b.getvalue()


def http_error(url, code):
    return urllib.error.HTTPError(url, code, f'http_{code}', hdrs=None, fp=None)


class FakeSession:
    def warmup(self): return self


class RecordingDB:
    """LocalDB plus the engine.DB surface the backfill uses, recording calls."""
    def __init__(self, path):
        self.inner = ad.LocalDB(str(path))
        self.helper_enabled = False
        self.queries = []
        self.batches = 0
    def enable_helper(self):
        self.helper_enabled = True
    def query(self, sql, args=()):
        self.queries.append((sql, tuple(args)))
        return self.inner.query(sql, args)
    def batch(self, statements):
        statements = list(statements)
        self.batches += 1
        return self.inner.batch(statements)
    def close_helper(self):
        pass


class BackfillTursoTests(unittest.TestCase):
    def setUp(self):
        self._orig_fetch = bb.fetch_official
        self._orig_session = bb.NseBrowserSession
        self._orig_open_turso = bb.open_turso_db
        self._orig_open_local = ad.open_adaptive_db
        self._orig_make_engine = bb._make_engine_db
        self._orig_sleep = bb.time.sleep
        self._orig_env_file = bb._turso_env_file
        self._orig_circuit = bb.cb.process_session_file
        self._orig_gate_open = bb.gate_open
        bb.NseBrowserSession = lambda timeout=30: FakeSession()
        bb.time.sleep = lambda s: None
        self._env = dict(os.environ)
        self._clean_state()

    def tearDown(self):
        bb.fetch_official = self._orig_fetch
        bb.NseBrowserSession = self._orig_session
        bb.open_turso_db = self._orig_open_turso
        ad.open_adaptive_db = self._orig_open_local
        bb._make_engine_db = self._orig_make_engine
        bb.time.sleep = self._orig_sleep
        bb._turso_env_file = self._orig_env_file
        bb.cb.process_session_file = self._orig_circuit
        bb.gate_open = self._orig_gate_open
        os.environ.clear(); os.environ.update(self._env)
        self._clean_state()

    def _clean_state(self):
        """Remove synthetic test zips left in the repo state dir by non-offline runs."""
        raw = bb.HERE.parent / 'state' / 'bhavcopy'
        if raw.exists():
            for p in raw.glob('udiff-2026-07-*.csv.zip'):
                p.unlink()

    def _offline_dir(self, td, day='2026-07-23'):
        (td / f'udiff-{day}.csv.zip').write_bytes(udiff_zip(day))
        return td

    def _fake_fetch(self, behaviour):
        def fetch(url, dest, timeout, retries=3, gap=1.0, session=None):
            form = 'udiff' if 'BhavCopy_NSE_CM' in url else ('legacy_cm' if '/cm' in url or 'bhav.csv.zip' in url else 'sec_bhavdata_full')
            action = behaviour.get(form)
            if action == '403':
                raise http_error(url, 403)
            if action == '404':
                raise http_error(url, 404)
            if action == 'ok_udiff':
                Path(dest).write_bytes(udiff_zip('2026-07-23'))
                return Path(dest)
            raise http_error(url, 403)
        return fetch

    def test_turso_mode_ingests_into_turso_db_not_local(self):
        """--db turso writes the archive through the Turso opener; local is untouched."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            self._offline_dir(td)
            turso_path = td / 'turso.sqlite'
            turso = RecordingDB(turso_path)
            import pit_archive as pit
            pit.init(turso)
            bb.open_turso_db = lambda: turso
            ad.open_adaptive_db = lambda: (_ for _ in ()).throw(AssertionError('local db must not open in turso mode'))
            out = bb.main(['--dates', '2026-07-23', '--offline-dir', str(td), '--db', 'turso'])
            self.assertEqual(out['detail'][0]['status'], 'ingested')
            rows = turso.query("SELECT trade_date, symbol, series FROM bhavcopy_series_archive")
            self.assertEqual([(r['trade_date'], r['symbol'], r['series']) for r in rows],
                             [('2026-07-23', 'AAA-EQ', 'EQ')])

    def test_local_mode_unchanged(self):
        """Default (no --db) still writes to the local file and never opens Turso."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            self._offline_dir(td)
            local_path = td / 'adaptive.sqlite'
            os.environ['ADAPTIVE_LIVE_DB'] = str(local_path)
            bb.open_turso_db = lambda: (_ for _ in ()).throw(AssertionError('turso db must not open in local mode'))
            out = bb.main(['--dates', '2026-07-23', '--offline-dir', str(td)])
            self.assertEqual(out['detail'][0]['status'], 'ingested')
            rows = ad.LocalDB(str(local_path)).query(
                "SELECT trade_date, symbol FROM bhavcopy_series_archive")
            self.assertEqual([(r['trade_date'], r['symbol']) for r in rows],
                             [('2026-07-23', 'AAA-EQ')])

    def test_invalid_db_choice_rejected(self):
        with self.assertRaises(SystemExit):
            bb.main(['--dates', '2026-07-23', '--db', 'bogus'])

    def test_turso_mode_missing_credentials_fails_fast(self):
        """No TURSO_DATABASE_URL / TURSO_AUTH_TOKEN anywhere -> clear error, no engine DB built."""
        for k in ('TURSO_DATABASE_URL', 'TURSO_AUTH_TOKEN', 'PAPER_ENV_FILE'):
            os.environ.pop(k, None)
        bb._turso_env_file = lambda: Path('/nonexistent-dir-xyz/.env')
        bb._make_engine_db = lambda: (_ for _ in ()).throw(AssertionError('engine DB must not be built without credentials'))
        with self.assertRaisesRegex(RuntimeError, 'turso_credentials_missing'):
            bb.open_turso_db()

    def test_turso_mode_env_file_without_keys_fails_fast(self):
        """A PAPER_ENV_FILE that lacks the keys does not fall back to (empty) process env."""
        with tempfile.TemporaryDirectory() as t:
            ef = Path(t) / '.env'
            ef.write_text('TURSO_DATABASE_URL=libsql://example.turso.io\n')
            os.environ.pop('TURSO_DATABASE_URL', None)
            os.environ.pop('TURSO_AUTH_TOKEN', None)
            os.environ['PAPER_ENV_FILE'] = str(ef)
            bb._make_engine_db = lambda: (_ for _ in ()).throw(AssertionError('engine DB must not be built without credentials'))
            with self.assertRaisesRegex(RuntimeError, 'turso_credentials_missing'):
                bb.open_turso_db()

    def test_open_turso_db_probes_and_inits_tables(self):
        """A real open probes Turso and creates the archive tables (fake engine DB)."""
        with tempfile.TemporaryDirectory() as t:
            fake = RecordingDB(Path(t) / 'turso.sqlite')
            bb._make_engine_db = lambda: fake
            os.environ['TURSO_DATABASE_URL'] = 'libsql://example.turso.io'
            os.environ['TURSO_AUTH_TOKEN'] = 'fake-token-for-test-only'
            db = bb.open_turso_db()
            self.assertIs(db, fake)
            self.assertTrue(fake.helper_enabled)
            self.assertTrue(any('SELECT 1' in q[0] for q in fake.queries))
            tables = {r['name'] for r in fake.query(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertIn('bhavcopy_series_archive', tables)
            self.assertIn('nse_price_band_archive', tables)

    def test_turso_mode_calls_gate_open(self):
        """Guards apply in Turso mode: gate_open runs before any fetch or ingest."""
        seen = {}
        bb.gate_open = lambda days: seen.setdefault('days', days)
        bb.cb.process_session_file = lambda *a, **k: {'status': 'missing'}
        bb.fetch_official = self._fake_fetch({'udiff': 'ok_udiff'})
        with tempfile.TemporaryDirectory() as t:
            turso = RecordingDB(Path(t) / 'turso.sqlite')
            import pit_archive as pit
            pit.init(turso)
            bb.open_turso_db = lambda: turso
            out = bb.main(['--dates', '2026-07-23', '--db', 'turso'])
            self.assertEqual(seen.get('days'), ['2026-07-23'])
            self.assertEqual(out['detail'][0]['status'], 'ingested')
            rows = turso.query("SELECT symbol FROM bhavcopy_series_archive")
            self.assertEqual([r['symbol'] for r in rows], ['AAA-EQ'])

    def test_turso_mode_aborts_after_three_consecutive_failures(self):
        """Max-3-consecutive-failures guard holds in Turso mode; the 4th day is never fetched."""
        calls = []
        def fetch(url, dest, timeout, retries=3, gap=1.0, session=None):
            calls.append(url)
            raise http_error(url, 403)
        bb.fetch_official = fetch
        bb.gate_open = lambda days: None
        bb.cb.process_session_file = lambda *a, **k: {'status': 'missing'}
        with tempfile.TemporaryDirectory() as t:
            turso = RecordingDB(Path(t) / 'turso.sqlite')
            import pit_archive as pit
            pit.init(turso)
            bb.open_turso_db = lambda: turso
            out = bb.main(['--dates', '2026-07-23,2026-07-24,2026-07-25,2026-07-26', '--db', 'turso'])
            statuses = [r['status'] for r in out['detail']]
            self.assertEqual(statuses, ['fetch_failed', 'fetch_failed', 'fetch_failed',
                                        'aborted_consecutive_failures'])
            self.assertEqual(len(calls), 9)  # 3 forms x 3 days; 4th day never attempted
            self.assertFalse(any('20260726' in u or '26JUL2026' in u or '26072026' in u for u in calls))


if __name__ == '__main__':
    unittest.main()
