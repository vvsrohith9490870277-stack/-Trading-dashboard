"""Tests for live/mirror_old_db.py — nightly one-way mirror new DB -> old DB.

Uses two temp libSQL files under automation/paper-trading/tests/test_*.sqlite
via TursoWrite(test_database=...) — never the live Turso DBs, Render or Fyers.
Skips when @libsql/client cannot be resolved (same rule as the live suite:
run npm ci in the repo root or automation/paper-trading).
"""
import contextlib
import io
import json
import subprocess
import sys
import unittest
import uuid
from datetime import datetime
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]  # live/
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(LIB))

import mirror_old_db
from mirror_old_db import IST, check_guard, in_window, redact, run_mirror, verify_mirror
from turso_write import TursoWrite
import i22_alert
import support_agent

JOB_RUNS_DDL = ('CREATE TABLE IF NOT EXISTS render_job_runs (namespace TEXT,'
                ' job TEXT, trade_date TEXT, status TEXT,'
                ' PRIMARY KEY(namespace, job, trade_date))')

# The five fixture tables, as the real specs from the module (same PK,
# strategy, key, tail and index requirement as production).
FIXTURE_TABLES = ('paper_positions', 'paper_fills', 'paper_events',
                  'paper_signals', 'bhavcopy_series_archive')

NOW = datetime(2026, 12, 11, 19, 30, tzinfo=IST)  # in the 18:45-23:59 window
DAY = '2026-12-11'


def libsql_available():
    """True only if @libsql/client resolves from automation/paper-trading."""
    r = subprocess.run(['node', '-e', "require('@libsql/client'); console.log('OK')"],
                       capture_output=True, text=True, cwd=str(LIB))
    return r.stdout.strip() == 'OK'


class ProxyClient:
    """Wraps a TursoWrite and faults batch() calls for failure tests."""

    def __init__(self, inner, fail_on=None, fail_error=None):
        self.inner = inner
        self.calls = []          # (sql, args) per batch() call
        self.fail_on = fail_on or set()   # 1-based batch() call numbers to fail
        self.fail_error = fail_error or RuntimeError('proxy failure')
        self._n = 0

    def query(self, sql, args=()):
        return self.inner.query(sql, args)

    def batch(self, statements):
        self._n += 1
        self.calls.append(statements)
        if self._n in self.fail_on:
            raise self.fail_error
        return self.inner.batch(statements)


class MirrorTests(unittest.TestCase):
    def setUp(self):
        if not libsql_available():
            self.skipTest('@libsql/client not resolvable (run npm ci in automation/paper-trading)')
        self.src_path = LIB / 'tests' / ('test_mirror_src_' + uuid.uuid4().hex + '.sqlite')
        self.tgt_path = LIB / 'tests' / ('test_mirror_tgt_' + uuid.uuid4().hex + '.sqlite')
        self.addCleanup(lambda: self.src_path.unlink(missing_ok=True))
        self.addCleanup(lambda: self.tgt_path.unlink(missing_ok=True))
        self.source = TursoWrite(test_database=self.src_path)
        self.target = TursoWrite(test_database=self.tgt_path)
        self.specs = [s for s in mirror_old_db.TABLES if s.name in FIXTURE_TABLES]
        self.assertEqual([s.name for s in self.specs], list(FIXTURE_TABLES))
        # Support tables on the source, from the real schema strings, so the
        # mirror's alert path (append_finding + send_alert) works as in prod.
        self.source.batch([(support_agent.SCHEMA, ()),
                           (support_agent.EXTENDED_SUPPORT_SCHEMA, ()),
                           (i22_alert.DELIVERIES_SCHEMA, ())])
        self.alerts = []  # (channel, message, target) via the fake transport

    def fake_transport(self, channel, message, target):
        self.alerts.append((channel, message, target))

    def seed(self, fills=0, archive_dates=(), events=0, positions=0, signals=()):
        """Seed the source fixture tables with full real-schema rows."""
        if positions:
            self.source.batch([(
                'INSERT OR REPLACE INTO paper_positions'
                '(namespace,strategy,symbol,qty,entry_price,entry_at,'
                ' high_water,mark_price,mark_at,updated_at,pending_exit)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?)',
                ('paper_v2', 1, 'SYM%d' % i, 10 + i, 100.0 + i,
                 '2026-12-11T09:15:00+05:30', 100.0 + i, 101.0 + i,
                 '2026-12-11T10:00:00+05:30', '2026-12-11T10:00:00+05:30', 0))
                for i in range(positions)])
        if fills:
            self.source.batch([(
                'INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,'
                ' side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                ('paper_v2', 'sig-%04d' % i, 1, 'SYM%d' % (i % 5), 'BUY',
                 5 + i, 100.0 + i, '2026-12-11T09:15:00+05:30',
                 '2026-12-11T09:15:00+05:30', 'test', 0.0, -500.0))
                for i in range(fills)])
        if events:
            self.source.batch([(
                'INSERT OR REPLACE INTO paper_events'
                '(namespace,event_id,run_id,session_day,source_at,recorded_at,'
                ' event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('paper_v2', 'ev-%04d' % i, 'run-1', '2026-12-11',
                 '2026-12-11T10:00:00+05:30',
                 '2026-12-11T%02d:%02d:00+05:30' % (10 + i // 60, i % 60),
                 'note', 'INFO', 'ok', '{}'))
                for i in range(events)])
        for day in archive_dates:
            self.source.batch([(
                'INSERT OR REPLACE INTO bhavcopy_series_archive'
                '(trade_date,symbol,series,open,high,low,close,volume,'
                ' turnover,isin,source,data_hash,recorded_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (day, 'SYM%d' % i, 'EQ', 99.0 + i, 101.0 + i, 98.0 + i,
                 100.0 + i, 1000 + i, 100000.0 + i, 'INE%04d' % i,
                 'bhavcopy', 'hash-%04d' % i, '2026-12-11T10:00:00+05:30'))
                for i in range(100)])
        for day, status in signals:
            self.source.batch([(
                'INSERT INTO paper_signals(namespace,id,strategy,symbol,'
                ' bar_date,side,status,reason,created_at,eligible_date)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('paper_v2', 'sig-%s-1' % day, 1, 'SYM0', day, 'BUY', status,
                 'test', '2026-12-11T09:15:00+05:30', '2026-12-12'))])

    def create_source_fixture(self, with_signals_index=True):
        # The source gets the REAL schema.sql (same as production): the
        # mirror copies real rows, so the fixture must have the real NOT
        # NULL columns. The mirror's own ensure does the same on the target.
        mirror_old_db.ensure_target_schema(self.source)
        if not with_signals_index:
            self.source.batch([('DROP INDEX idx_paper_signals_bar_date', ())])

    def mirror(self, **kw):
        kw.setdefault('now', NOW)
        kw.setdefault('session_day', DAY)
        kw.setdefault('tables', self.specs)
        kw.setdefault('transport', self.fake_transport)
        kw.setdefault('env', {'NTFY_TOPIC': 'test-topic'})
        kw.setdefault('sleep', lambda s: None)
        return run_mirror(self.source, self.target, **kw)

    def target_rows(self, table, order=''):
        return self.target.query('SELECT * FROM %s %s' % (table, order))

    @staticmethod
    def _canon(rows):
        """Order-insensitive row comparison (a re-copy can move rowids)."""
        return sorted(tuple(sorted(r.items())) for r in rows)

    # ---- guard / window / redact (unit) ----

    def test_guard_refuses_source_equals_target(self):
        ok, reason = check_guard('libsql://trading-paper-v2-copy-x.turso.io',
                                 'libsql://trading-paper-v2-copy-x.turso.io')
        self.assertFalse(ok)
        self.assertEqual(reason, 'target_equals_source')

    def test_guard_refuses_denylisted_target(self):
        for bad in ('rohithvvs', 'tradinghistory', 'paper_v1'):
            ok, reason = check_guard(
                'libsql://trading-paper-v2-copy-x.turso.io',
                'libsql://trading-paper-v2-%s.turso.io' % bad)
            self.assertFalse(ok, bad)
            self.assertEqual(reason, 'target_denylisted')

    def test_guard_refuses_target_that_is_the_copy_db(self):
        ok, reason = check_guard('libsql://trading-paper-v2-copy-x.turso.io',
                                 'libsql://trading-paper-v2-copy-x.turso.io')
        self.assertFalse(ok)

    def test_guard_refuses_wrong_target_name(self):
        ok, reason = check_guard('libsql://trading-paper-v2-copy-x.turso.io',
                                 'libsql://some-other-db.turso.io')
        self.assertFalse(ok)
        self.assertEqual(reason, 'target_not_trading_paper_v2')

    def test_guard_refuses_source_that_is_not_the_copy_db(self):
        ok, reason = check_guard('libsql://trading-paper-v2-x.turso.io',
                                 'libsql://trading-paper-v2-x.turso.io')
        self.assertFalse(ok)
        self.assertIn(reason, ('target_equals_source', 'source_not_copy_db'))

    def test_guard_accepts_valid_pair(self):
        ok, reason = check_guard('libsql://trading-paper-v2-copy-x.turso.io',
                                 'libsql://trading-paper-v2-x.turso.io')
        self.assertTrue(ok)
        self.assertEqual(reason, 'ok')

    def test_guard_local_mode_skips_url_checks(self):
        ok, _ = check_guard(None, None)
        self.assertTrue(ok)

    def test_same_local_file_refused(self):
        self.create_source_fixture()
        out = run_mirror(self.source, self.source, now=NOW, session_day=DAY,
                         source_path=self.src_path, target_path=self.src_path,
                         tables=self.specs)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(out['reason'], 'source_equals_target')

    def test_window(self):
        for hh, mm, want in ((18, 44, False), (18, 45, True), (19, 30, True),
                             (23, 59, True), (0, 30, False), (10, 0, False),
                             (8, 30, False), (15, 30, False)):
            self.assertEqual(in_window(datetime(2026, 12, 11, hh, mm, tzinfo=IST)),
                             want, (hh, mm))

    def test_window_refusal_is_clean(self):
        self.create_source_fixture()
        self.seed(fills=5, positions=2)
        out = run_mirror(self.source, self.target,
                         now=datetime(2026, 12, 11, 10, 0, tzinfo=IST),
                         session_day=DAY, tables=self.specs)
        self.assertEqual(out['status'], 'refused')
        self.assertEqual(self.target.query(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='paper_fills'"), [])
        self.assertEqual(self.alerts, [])

    def test_redact_removes_urls_and_tokens(self):
        text = ('db libsql://trading-paper-v2-copy-x.turso.io token'
                ' SECRET123 and eyJhbGciOiJIUzI1NiJ9.payload')
        out = redact(text)
        self.assertNotIn('SECRET123', out)
        self.assertNotIn('trading-paper-v2-copy-x.turso.io', out)
        self.assertNotIn('eyJhbGciOiJIUzI1NiJ9', out)

    # ---- copy strategies ----

    def test_incremental_id_table_and_idempotent_rerun(self):
        self.create_source_fixture()
        self.seed(fills=12, positions=3, events=4,
                  archive_dates=('2026-12-10',), signals=(('2026-12-10', 'open'),))
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(len(self.target_rows('paper_fills')), 12)
        self.assertEqual(len(self.target_rows('paper_positions')), 3)
        self.assertEqual(len(self.target_rows('paper_events')), 4)
        self.assertEqual(len(self.target_rows('bhavcopy_series_archive')), 100)
        self.assertEqual(len(self.target_rows('paper_signals')), 1)
        # Second run copies nothing and the target is unchanged.
        before = {t: self._canon(self.target_rows(t)) for t in FIXTURE_TABLES}
        out2 = self.mirror()
        self.assertEqual(out2['status'], 'ok', out2)
        # Re-copies by design, not new rows: positions 3 (whole table) +
        # archive 100 (boundary date) + signals 1 (tail) + events 1 (ts
        # boundary). The target content is unchanged (asserted below).
        self.assertEqual(out2['rows_written'], 105)
        for t in FIXTURE_TABLES:
            self.assertEqual(self._canon(self.target_rows(t)), before[t], t)
        # Watermarks advanced to the max keys.
        wm = {r['table_name']: r['watermark'] for r in
              self.source.query('SELECT table_name, watermark FROM mirror_state')}
        self.assertEqual(wm['paper_fills'], '12')
        self.assertEqual(wm['bhavcopy_series_archive'], '2026-12-10')

    def test_date_table_boundary_recopy_is_idempotent(self):
        self.create_source_fixture()
        self.seed(archive_dates=('2026-12-09', '2026-12-10'))
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(len(self.target_rows('bhavcopy_series_archive')), 200)
        # A new row for the boundary date (late backfill row) is picked up
        # by the boundary re-copy, and nothing is duplicated.
        self.source.batch([(
            'INSERT OR REPLACE INTO bhavcopy_series_archive'
            '(trade_date,symbol,series,open,high,low,close,volume,turnover,'
            ' isin,source,data_hash,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('2026-12-10', 'LATE1', 'EQ', 998.0, 999.0, 997.0, 999.0, 100,
             99900.0, 'INELATE1', 'bhavcopy', 'hash-late1',
             '2026-12-11T10:00:00+05:30'))])
        out2 = self.mirror()
        self.assertEqual(out2['status'], 'ok', out2)
        rows = self.target_rows('bhavcopy_series_archive')
        self.assertEqual(len(rows), 201)
        self.assertEqual([r for r in rows if r['symbol'] == 'LATE1'][0]['close'], 999.0)

    def test_tail_recopy_picks_up_status_change(self):
        # paper_signals has a 10-day tail: a status change on an old bar_date
        # (inside the tail) is re-copied; a change older than the tail is not.
        self.create_source_fixture()
        self.seed(signals=(('2026-12-01', 'open'), ('2026-12-10', 'open')))
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(len(self.target_rows('paper_signals')), 2)
        # Status change on the newest date (inside the tail).
        self.source.batch([("UPDATE paper_signals SET status='filled'"
                            " WHERE bar_date='2026-12-10'", ())])
        out2 = self.mirror()
        self.assertEqual(out2['status'], 'ok', out2)
        rows = self.target_rows('paper_signals')
        self.assertEqual([r['status'] for r in rows if r['bar_date'] == '2026-12-10'],
                         ['filled'])

    def test_whole_table_picks_up_mutations(self):
        self.create_source_fixture()
        self.seed(positions=2)
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        self.source.batch([("UPDATE paper_positions SET qty=42"
                            " WHERE symbol='SYM0'", ())])
        out2 = self.mirror()
        self.assertEqual(out2['status'], 'ok', out2)
        rows = self.target_rows('paper_positions')
        self.assertEqual([r['qty'] for r in rows if r['symbol'] == 'SYM0'], [42.0])

    def test_list_dates_skip_scan(self):
        self.create_source_fixture()
        self.seed(archive_dates=('2026-12-01', '2026-12-03', '2026-12-05'))
        dates = mirror_old_db.list_dates(self.source, 'bhavcopy_series_archive',
                                         'trade_date', '2026-12-02')
        self.assertEqual(dates, ['2026-12-03', '2026-12-05'])

    def test_first_run_copies_everything(self):
        self.create_source_fixture()
        self.seed(fills=7, archive_dates=('2026-12-08', '2026-12-09', '2026-12-10'))
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(len(self.target_rows('paper_fills')), 7)
        self.assertEqual(len(self.target_rows('bhavcopy_series_archive')), 300)

    # ---- resume, caps, failures ----

    def test_resume_after_crash_mid_table(self):
        self.create_source_fixture()
        self.seed(fills=10, positions=2, events=5,
                  archive_dates=('2026-12-08', '2026-12-09', '2026-12-10'))
        # Batch calls on the target: 1=tables, 2=known indexes (the
        # ensure is two batches now that both new indexes' tables are
        # in schema.sql, so there is no unknown-index batch), 3=positions,
        # 4=fills, 5=events, 6-7=archive 2026-12-08, 8-9=archive 2026-12-09,
        # 10-11=archive 2026-12-10. Crash on call 8 (mid-table: the
        # first batch of 2026-12-09).
        proxy = ProxyClient(self.target, fail_on={8},
                            fail_error=RuntimeError('simulated crash'))
        out = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                         tables=self.specs, transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'}, batch_size=50,
                         sleep=lambda s: None)
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['bhavcopy_series_archive']['status'], 'error')
        # Watermark stayed at the last fully-copied date; later tables were
        # still attempted (the crash was per-table, not a run abort).
        wm = {r['table_name']: r['watermark'] for r in
              self.source.query('SELECT table_name, watermark FROM mirror_state')}
        self.assertEqual(wm['bhavcopy_series_archive'], '2026-12-08')
        # A clean re-run completes and the target matches the source.
        out2 = self.mirror(batch_size=50)
        self.assertEqual(out2['status'], 'ok', out2)
        self.assertEqual(len(self.target_rows('bhavcopy_series_archive')), 300)
        self.assertEqual(len(self.target_rows('paper_fills')), 10)

    def test_caps_stop_cleanly_and_resume(self):
        self.create_source_fixture()
        self.seed(fills=300, positions=2)
        out = self.mirror(max_read=100, max_write=100, batch_size=50)
        self.assertEqual(out['status'], 'incomplete', out)
        self.assertTrue(out['capped'])
        self.assertEqual(out['rows_written'], 100)
        # Positions took 2 of the 100-row cap, so fills copied 98.
        self.assertEqual(len(self.target_rows('paper_fills')), 98)
        # Positions (full table, first) copied; the cap stopped the run
        # before the later tables.
        self.assertEqual(len(self.target_rows('paper_positions')), 2)
        self.assertEqual(out['tables']['bhavcopy_series_archive']['status'], 'skipped')
        # Next run with normal caps resumes and finishes.
        out2 = self.mirror()
        self.assertEqual(out2['status'], 'ok', out2)
        self.assertEqual(len(self.target_rows('paper_fills')), 300)

    def test_deadline_stops_cleanly(self):
        self.create_source_fixture()
        self.seed(fills=10)
        out = self.mirror(deadline_minutes=0)
        self.assertEqual(out['status'], 'incomplete', out)
        self.assertEqual(out['reason'], 'deadline')
        self.assertEqual(self.target_rows('paper_fills'), [])

    def test_target_blocked_stops_at_once_with_one_alert(self):
        self.create_source_fixture()
        self.seed(fills=10, positions=2, events=5)
        # Calls 1-2 = ensure (tables, known indexes), call 3 = first
        # copy batch -> BLOCKED.
        proxy = ProxyClient(self.target, fail_on={3},
                            fail_error=RuntimeError('TURSO_BLOCKED: database is blocked'))
        out = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                         tables=self.specs, transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['reason'], 'target_blocked')
        self.assertEqual(len(proxy.calls), 3)  # stopped at once, no more writes
        # Exactly one finding raised (SEV3 is recorded by the support path
        # but not delivered to ntfy — only SEV1/SEV2 deliver — so the fake
        # transport is not called for it).
        findings = self.source.query(
            "SELECT severity FROM support_findings WHERE detector='mirror_old_db'")
        self.assertEqual([f['severity'] for f in findings], ['SEV3'])
        self.assertEqual(self.alerts, [])
        self.assertEqual(out['alert']['status'], 'skipped')
        # last_error recorded on the __run__ row.
        rows = self.source.query("SELECT last_error FROM mirror_state"
                                 " WHERE table_name='__run__'")
        self.assertEqual(len(rows), 1)
        self.assertIn('blocked', rows[0]['last_error'])

    def test_transient_error_retried_at_most_twice_then_succeeds(self):
        self.create_source_fixture()
        self.seed(positions=2, fills=5)
        # Calls 3 and 4 (the positions chunk: call 3 is the first
        # positions write, call 4 its first retry) fail transiently;
        # the 3rd attempt (call 5) succeeds.
        proxy = ProxyClient(self.target, fail_on={3, 4},
                            fail_error=ConnectionError('network timeout'))
        out = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                         tables=self.specs, transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out['status'], 'ok', out)
        pos_calls = [c for c in proxy.calls
                     if any('INSERT OR REPLACE INTO paper_positions' in str(s)
                            for s, _ in c)]
        self.assertEqual(len(pos_calls), 3)  # 1 try + 2 retries
        self.assertEqual(len(self.target_rows('paper_positions')), 2)

    def test_transient_error_gives_up_after_two_retries(self):
        self.create_source_fixture()
        self.seed(positions=2, fills=5)
        proxy = ProxyClient(self.target, fail_on={3, 4, 5},
                            fail_error=ConnectionError('network timeout'))
        out = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                         tables=self.specs, transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['paper_positions']['status'], 'error')
        pos_calls = [c for c in proxy.calls
                     if any('INSERT OR REPLACE INTO paper_positions' in str(s)
                            for s, _ in c)]
        self.assertEqual(len(pos_calls), 3)  # never more than 3 attempts
        # The failure was per-table: the next table still copied.
        self.assertEqual(len(self.target_rows('paper_fills')), 5)

    def test_missing_index_skips_table(self):
        self.create_source_fixture(with_signals_index=False)
        self.seed(fills=5, signals=(('2026-12-10', 'open'),))
        out = self.mirror()
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['paper_signals']['status'], 'error')
        self.assertEqual(out['tables']['paper_signals']['error'], 'missing_index')
        self.assertEqual(self.target_rows('paper_signals'), [])
        self.assertEqual(len(self.target_rows('paper_fills')), 5)

    def test_missing_column_on_target_skips_table(self):
        self.create_source_fixture()
        self.seed(positions=2, fills=5)
        # Target positions table without the qty column; ensure is a no-op
        # for an existing table, so the copy must fail per-table, not alter it.
        self.target.batch([('CREATE TABLE IF NOT EXISTS paper_positions'
                            ' (namespace TEXT, strategy TEXT, symbol TEXT,'
                            ' updated_at TEXT,'
                            ' PRIMARY KEY(namespace, strategy, symbol))', ())])
        out = self.mirror()
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['paper_positions']['status'], 'error')
        self.assertEqual(len(self.target_rows('paper_fills')), 5)

    def test_missing_source_table_is_per_table_error(self):
        # A table missing from the source (e.g. a code-created table not
        # yet created there) must be a per-table error, never a crash of
        # the whole run -- in the copy and in the dry-run count alike.
        self.create_source_fixture()
        self.seed(positions=2, fills=5)
        missing = mirror_old_db.TableSpec('paper_no_such_table', ('id',))
        specs = [self.specs[0], missing, self.specs[1]]
        out = self.mirror(tables=specs)
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['paper_no_such_table']['status'],
                         'error')
        self.assertEqual(len(self.target_rows('paper_fills')), 5)
        # Dry-run: counts for the real tables, error for the missing one.
        out = self.mirror(tables=specs, dry_run=True)
        self.assertEqual(out['status'], 'failed', out)
        self.assertEqual(out['tables']['paper_positions']['would_copy'], 2)
        self.assertEqual(out['tables']['paper_no_such_table']['status'],
                         'error')

    def test_sev2_after_two_failed_nights(self):
        self.create_source_fixture()
        self.seed(fills=5)
        # Night 1: target blocked -> SEV3. Only fills is seeded, so
        # the first (and only) copy batch is call 3.
        proxy = ProxyClient(self.target, fail_on={3},
                            fail_error=RuntimeError('TURSO_BLOCKED: blocked'))
        out1 = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                          tables=self.specs, transport=self.fake_transport,
                          env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out1['status'], 'failed')
        findings = self.source.query(
            "SELECT severity FROM support_findings WHERE detector='mirror_old_db'"
            " ORDER BY status_seq")
        self.assertEqual([f['severity'] for f in findings], ['SEV3'])
        # SEV3 is recorded, not delivered to ntfy (only SEV1/SEV2 deliver).
        self.assertEqual(self.alerts, [])
        # Night 2 (next day): blocked again -> SEV2, because the previous
        # run also failed.
        proxy2 = ProxyClient(self.target, fail_on={3},
                             fail_error=RuntimeError('TURSO_BLOCKED: blocked'))
        out2 = run_mirror(self.source, proxy2,
                          now=datetime(2026, 12, 12, 19, 30, tzinfo=IST),
                          session_day='2026-12-12', tables=self.specs,
                          transport=self.fake_transport,
                          env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out2['status'], 'failed')
        findings = self.source.query(
            "SELECT severity FROM support_findings WHERE detector='mirror_old_db'"
            " ORDER BY session_day")
        self.assertEqual([f['severity'] for f in findings], ['SEV3', 'SEV2'])
        # Only the SEV2 was delivered (once); the SEV3 was recorded only.
        self.assertEqual(len(self.alerts), 1)

    # ---- dry-run / verify / no-op / secrets ----

    def test_dry_run_writes_nothing(self):
        self.create_source_fixture()
        self.seed(fills=8, positions=2, archive_dates=('2026-12-10',))
        out = self.mirror(dry_run=True)
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(out['tables']['paper_fills']['would_copy'], 8)
        self.assertEqual(out['tables']['bhavcopy_series_archive']['would_copy'], 100)
        # A dry run never touches the target: its tables do not even exist.
        self.assertEqual(self.target.query(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='paper_fills'"), [])
        self.assertEqual(self.source.query('SELECT * FROM mirror_state'), [])

    def test_dry_run_outside_window_still_counts(self):
        # The window guards the write job; a dry run writes nothing and
        # is the manual diagnostic, so it works at any hour.
        self.create_source_fixture()
        self.seed(fills=8, positions=2)
        out = run_mirror(self.source, self.target,
                         now=datetime(2026, 12, 11, 10, 0, tzinfo=IST),
                         session_day=DAY, tables=self.specs, dry_run=True,
                         transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'},
                         sleep=lambda s: None)
        self.assertEqual(out['status'], 'ok', out)
        self.assertEqual(out['tables']['paper_fills']['would_copy'], 8)
        self.assertEqual(self.target.query(
            "SELECT name FROM sqlite_master WHERE type='table'"
            " AND name='paper_fills'"), [])
        self.assertEqual(self.alerts, [])

    def test_verify_matches_then_reports_mismatch(self):
        self.create_source_fixture()
        self.seed(fills=6, positions=2)
        out = self.mirror()
        self.assertEqual(out['status'], 'ok', out)
        v = verify_mirror(self.source, self.target, tables=self.specs)
        self.assertEqual(v['status'], 'ok')
        for t in ('paper_fills', 'paper_positions'):
            self.assertEqual(v['tables'][t]['status'], 'match', t)
        # Delete the max-id fill and one position on the target.
        self.target.batch([('DELETE FROM paper_fills WHERE id=6', ()),
                           ("DELETE FROM paper_positions WHERE symbol='SYM0'", ())])
        v2 = verify_mirror(self.source, self.target, tables=self.specs)
        self.assertEqual(v2['status'], 'mismatch')
        self.assertEqual(v2['tables']['paper_fills']['status'], 'mismatch')
        self.assertEqual(v2['tables']['paper_positions']['status'], 'mismatch')

    def test_env_unset_is_noop(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            rc = mirror_old_db.main(argv=[], env={})
        self.assertEqual(rc, 0)
        out = json.loads(buf.getvalue().strip().splitlines()[-1])
        self.assertEqual(out['status'], 'disabled')
        self.assertEqual(out['reason'], 'mirror_disabled')
        self.assertEqual(self.alerts, [])

    def test_no_secret_in_summary(self):
        self.create_source_fixture()
        self.seed(positions=2, fills=5)
        # Target positions table without qty -> per-table error; the error
        # text must never carry the (fake) URLs passed for the guard.
        self.target.batch([('CREATE TABLE IF NOT EXISTS paper_positions'
                            ' (namespace TEXT, strategy TEXT, symbol TEXT,'
                            ' updated_at TEXT,'
                            ' PRIMARY KEY(namespace, strategy, symbol))', ())])
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            out = run_mirror(
                self.source, self.target, now=NOW, session_day=DAY,
                tables=self.specs, transport=self.fake_transport,
                env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None,
                source_url='libsql://trading-paper-v2-copy-SECRET_SOURCE_ABC.turso.io',
                target_url='libsql://trading-paper-v2-SECRET_TOKEN_XYZ.turso.io')
        printed = buf.getvalue()
        self.assertNotIn('SECRET_SOURCE_ABC', json.dumps(out))
        self.assertNotIn('SECRET_TOKEN_XYZ', json.dumps(out))
        self.assertNotIn('SECRET_SOURCE_ABC', printed)
        self.assertNotIn('SECRET_TOKEN_XYZ', printed)

    def test_schema_ensure_never_issues_drop_or_alter(self):
        self.create_source_fixture()
        proxy = ProxyClient(self.target)
        out = run_mirror(self.source, proxy, now=NOW, session_day=DAY,
                         tables=self.specs, transport=self.fake_transport,
                         env={'NTFY_TOPIC': 'test-topic'}, sleep=lambda s: None)
        self.assertEqual(out['status'], 'ok', out)
        # Ensure is two batches: tables, known indexes. (There is no
        # unknown-index batch now that both new indexes' tables are in
        # schema.sql.)
        ensure_stmts = [sql for call in proxy.calls[:2] for sql, _ in call]
        self.assertTrue(ensure_stmts, 'ensure must send DDL')
        for sql in ensure_stmts:
            upper = sql.strip().upper()
            self.assertTrue(upper.startswith('CREATE TABLE IF NOT EXISTS')
                            or upper.startswith('CREATE INDEX IF NOT EXISTS'),
                            sql[:80])
            self.assertNotIn('DROP', upper)
            self.assertNotIn('ALTER', upper)

    def test_other_jobs_status_untouched_by_mirror_failure(self):
        # The mirror never touches render_job_runs; a failed mirror run
        # leaves another job's recorded status exactly as it was.
        self.create_source_fixture()
        self.seed(positions=2)
        self.source.batch([(JOB_RUNS_DDL, ()),
                           ('INSERT INTO render_job_runs'
                            '(namespace,job,trade_date,status) VALUES(?,?,?,?)',
                            ('paper_v2', 'scan', '2026-12-11', 'ok'))])
        self.target.batch([('CREATE TABLE IF NOT EXISTS paper_positions'
                            ' (namespace TEXT, strategy TEXT, symbol TEXT,'
                            ' updated_at TEXT,'
                            ' PRIMARY KEY(namespace, strategy, symbol))', ())])
        out = self.mirror()
        self.assertEqual(out['status'], 'failed', out)
        rows = self.source.query('SELECT * FROM render_job_runs')
        self.assertEqual(rows, [{'namespace': 'paper_v2', 'job': 'scan',
                                 'trade_date': '2026-12-11', 'status': 'ok'}])


if __name__ == '__main__':
    unittest.main()
