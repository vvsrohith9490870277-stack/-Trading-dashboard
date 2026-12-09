"""Backfill resume speed: --retry-missing checks the filled set once.

A restart used to re-check all 630 dates one by one: a full parse of each
date's local zip plus one Turso COUNT query per date without a valid local
file. Now main() fetches the filled set with ONE DISTINCT query and only
runs the per-date local-file check for dates outside it. What counts as
missing is unchanged: archive rows or a valid local file mean "filled";
a corrupt/partial local file still counts as missing.

No production Turso is touched: the Turso opener is monkeypatched to a
RecordingDB backed by a temp SQLite file. No network is used (--offline-dir
plus no fetchers).
"""
import io, json, os, sys, tempfile, unittest, zipfile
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


ARCHIVE_INSERT = ('INSERT OR REPLACE INTO bhavcopy_series_archive'
                  '(trade_date,symbol,series,open,high,low,close,volume,turnover,isin,source,data_hash,recorded_at) '
                  'VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)')


def archive_row(day):
    return (day, 'AAA-EQ', 'EQ', 100.0, 101.0, 99.0, 100.5, 10, 20.0,
            'IN1', 'NSE_BHAVCOPY_UDIFF', 'hash', day + 'T00:00:00+00:00')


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


class BrokenDB:
    """A db whose every query fails (proves the filled-set fallback)."""
    def query(self, sql, args=()):
        raise RuntimeError('TURSO_OPERATION_FAILED')
    def batch(self, statements):
        raise RuntimeError('TURSO_OPERATION_FAILED')


class BackfillResumeTests(unittest.TestCase):
    def setUp(self):
        self._orig_session = bb.NseBrowserSession
        self._orig_open_turso = bb.open_turso_db
        self._orig_open_local = ad.open_adaptive_db
        self._orig_sleep = bb.time.sleep
        self._orig_circuit = bb.cb.process_session_file
        self._orig_gate_open = bb.gate_open
        self._orig_record = bb.nsr.NO_SESSION_RECORD
        bb.time.sleep = lambda s: None
        bb.cb.process_session_file = lambda *a, **k: {'status': 'missing'}
        bb.gate_open = lambda days: None
        self._env = dict(os.environ)

    def tearDown(self):
        bb.NseBrowserSession = self._orig_session
        bb.open_turso_db = self._orig_open_turso
        ad.open_adaptive_db = self._orig_open_local
        bb.time.sleep = self._orig_sleep
        bb.cb.process_session_file = self._orig_circuit
        bb.gate_open = self._orig_gate_open
        bb.nsr.NO_SESSION_RECORD = self._orig_record
        os.environ.clear(); os.environ.update(self._env)

    def _fake_db(self, td, filled_days):
        import pit_archive as pit
        fake = RecordingDB(td / 'turso.sqlite')
        pit.init(fake)
        if filled_days:
            fake.batch([(ARCHIVE_INSERT, archive_row(d)) for d in filled_days])
        fake.queries.clear()
        return fake

    def _dates(self):
        return '2026-07-23,2026-07-24,2026-07-27,2026-07-28,2026-07-29'

    def test_retry_missing_issues_one_archive_query_and_processes_only_missing(self):
        """Restart with 2 dates filled: ONE DISTINCT query, no per-date
        COUNTs, and only the missing date is processed — twice in a row."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            # 2026-07-29 has a valid local file but no archive rows.
            (td / 'udiff-2026-07-29.csv.zip').write_bytes(udiff_zip('2026-07-29'))
            # 2026-07-27 is a known no_session date.
            record = td / 'bhavcopy_no_session.json'
            record.write_text(json.dumps({'2026-07-27': {'status': 'no_session', 'recorded_at': '2026-07-28T00:00:00+00:00'}}))
            bb.nsr.NO_SESSION_RECORD = record
            fake = self._fake_db(td, ['2026-07-23', '2026-07-24'])
            bb.open_turso_db = lambda: fake
            ad.open_adaptive_db = lambda: (_ for _ in ()).throw(AssertionError('local db must not open in turso mode'))
            out = bb.main(['--dates', self._dates(), '--retry-missing',
                           '--offline-dir', str(td), '--db', 'turso'])
            self.assertEqual([(r['date'], r['status']) for r in out['detail']],
                             [('2026-07-27', 'no_session_known'), ('2026-07-28', 'missing_offline')])
            self.assertEqual(out['days_requested'], 1)
            self.assertEqual(out['skipped_known_no_session'], ['2026-07-27'])
            self.assertEqual(len(fake.queries), 1)
            self.assertIn('DISTINCT trade_date', fake.queries[0][0])
            self.assertFalse(any('COUNT(*)' in q[0] for q in fake.queries))
            # Second run: still one query, still nothing new processed.
            fake.queries.clear()
            out2 = bb.main(['--dates', self._dates(), '--retry-missing',
                            '--offline-dir', str(td), '--db', 'turso'])
            self.assertEqual([(r['date'], r['status']) for r in out2['detail']],
                             [('2026-07-27', 'no_session_known'), ('2026-07-28', 'missing_offline')])
            self.assertEqual(len(fake.queries), 1)
            self.assertIn('DISTINCT trade_date', fake.queries[0][0])

    def test_date_is_missing_uses_filled_set_without_per_date_queries(self):
        """A filled date is answered from the set: no parse, no query.
        A date outside the set with no local file is missing, still with
        no per-date COUNT."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            fake = self._fake_db(td, ['2026-07-23'])
            filled = bb.filled_trade_dates(fake)
            self.assertEqual(filled, {'2026-07-23'})
            self.assertEqual(len(fake.queries), 1)
            self.assertIn('DISTINCT trade_date', fake.queries[0][0])
            fake.queries.clear()
            self.assertFalse(bb.date_is_missing('2026-07-23', td, fake, filled=filled))
            self.assertTrue(bb.date_is_missing('2026-07-24', td, fake, filled=filled))
            self.assertEqual(fake.queries, [])

    def test_date_is_missing_keeps_parse_based_local_check(self):
        """For dates outside the filled set the local file still decides
        by parsing, not by mere existence: a valid file means filled, a
        wrong-date or empty zip still means missing."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            fake = self._fake_db(td, ['2026-07-23'])
            filled = bb.filled_trade_dates(fake)
            # Valid local file, no archive rows -> not missing.
            (td / 'udiff-2026-07-24.csv.zip').write_bytes(udiff_zip('2026-07-24'))
            self.assertFalse(bb.date_is_missing('2026-07-24', td, fake, filled=filled))
            # Wrong-date file (parses, but TradDt mismatches) -> missing.
            (td / 'udiff-2026-07-24.csv.zip').write_bytes(udiff_zip('2026-07-22'))
            self.assertTrue(bb.date_is_missing('2026-07-24', td, fake, filled=filled))
            # Zip with no CSV at all -> missing.
            b = io.BytesIO()
            with zipfile.ZipFile(b, 'w') as z: z.writestr('notes.txt', 'nothing here')
            (td / 'udiff-2026-07-24.csv.zip').write_bytes(b.getvalue())
            self.assertTrue(bb.date_is_missing('2026-07-24', td, fake, filled=filled))
            # No local file at all -> missing.
            (td / 'udiff-2026-07-24.csv.zip').unlink()
            self.assertTrue(bb.date_is_missing('2026-07-24', td, fake, filled=filled))
            # A filled date stays filled even with a corrupt local file
            # (archive rows win, exactly as before).
            (td / 'udiff-2026-07-23.csv.zip').write_bytes(udiff_zip('2026-07-22'))
            self.assertFalse(bb.date_is_missing('2026-07-23', td, fake, filled=filled))

    def test_date_is_missing_falls_back_to_per_date_count_when_filled_is_none(self):
        """Without the filled set the old per-date COUNT query still runs
        (the fallback when the DISTINCT query could not be made)."""
        with tempfile.TemporaryDirectory() as t:
            td = Path(t)
            fake = self._fake_db(td, ['2026-07-23'])
            self.assertFalse(bb.date_is_missing('2026-07-23', td, fake))
            self.assertEqual(len(fake.queries), 1)
            self.assertIn('COUNT(*)', fake.queries[0][0])
            self.assertEqual(fake.queries[0][1], ('2026-07-23',))
            self.assertTrue(bb.date_is_missing('2026-07-24', td, fake))
            self.assertEqual(len(fake.queries), 2)

    def test_filled_trade_dates_returns_none_without_db_or_on_query_failure(self):
        """No DB (probe/no-ingest) or a failing query -> None, so the
        caller falls back to the per-date check instead of trusting an
        empty set."""
        self.assertIsNone(bb.filled_trade_dates(None))
        self.assertIsNone(bb.filled_trade_dates(BrokenDB()))


if __name__ == '__main__':
    unittest.main()
