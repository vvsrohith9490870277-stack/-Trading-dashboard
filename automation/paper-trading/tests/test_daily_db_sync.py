"""Tests for the daily DB sync (daily_db_sync.py, VVS 2026-12-11).

Local temp SQLite only: two databases built from schema.sql +
render_schema.sql + the daily_ohlcv DDL, one as the source (DB2) and
one as the target (DB1). No Turso, no network, no node.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import daily_db_sync as dds

IST = ZoneInfo('Asia/Kolkata')
# Friday 2026-12-11 19:00 IST: the scheduled slot. Window start is
# 2026-12-08 (3 days back).
NOW = datetime(2026, 12, 11, 19, 0, tzinfo=IST)
MARKET_NOW = datetime(2026, 12, 11, 10, 0, tzinfo=IST)

DAILY_OHLCV_DDL = (
    'CREATE TABLE IF NOT EXISTS daily_ohlcv('
    'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
    ' open REAL, high REAL, low REAL, close REAL, volume INTEGER,'
    ' turnover REAL, source TEXT, loaded_at TEXT,'
    ' PRIMARY KEY(trade_date, symbol))')


def _build_db(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    schema = (HERE.parent / 'schema.sql').read_text()
    render_schema = (HERE.parent / 'render_schema.sql').read_text()
    conn.executescript(schema + '\n' + render_schema + '\n'
                       + DAILY_OHLCV_DDL)
    conn.commit()
    return conn


class SqliteFake:
    """A store over a sqlite3 connection, speaking the sync's
    .query/.batch protocol."""

    def __init__(self, conn):
        self.conn = conn
        self.batches = 0

    def query(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        return [dict(r) for r in cur.fetchall()]

    def batch(self, statements):
        self.batches += 1
        for st in statements:
            self.conn.execute(st['sql'], st['args'])
        self.conn.commit()


class BatchOnlyTarget(SqliteFake):
    """A target that physically cannot be read: no .query at all, so
    any target read by the sync would raise AttributeError."""

    query = None


class SyncTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src_conn = _build_db(Path(self.tmp.name) / 'src.sqlite')
        self.tgt_conn = _build_db(Path(self.tmp.name) / 'tgt.sqlite')
        self.source = SqliteFake(self.src_conn)
        self.target = BatchOnlyTarget(self.tgt_conn)
        self.env = {'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
                    'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-db1'}

    def tearDown(self):
        self.src_conn.close()
        self.tgt_conn.close()
        self.tmp.cleanup()

    # -- seeding helpers -------------------------------------------------
    def _seed_signals(self):
        # In-window signal, old signal, old signal filled in-window.
        self.src_conn.executemany(
            'INSERT INTO paper_signals(namespace,id,strategy,symbol,'
            'bar_date,side,status,reason,created_at,eligible_date)'
            ' VALUES(?,?,?,?,?,?,?,?,?,?)',
            [('paper_v2', 'sig-new', 1, 'RELIANCE', '2026-12-11',
              'BUY', 'pending', 'r', '2026-12-11T09:00:00',
              '2026-12-11'),
             ('paper_v2', 'sig-old', 1, 'TCS', '2026-12-01',
              'BUY', 'pending', 'r', '2026-12-01T09:00:00',
              '2026-12-01'),
             ('paper_v2', 'sig-old-filled', 1, 'INFY', '2026-12-01',
              'BUY', 'filled', 'r', '2026-12-01T09:00:00',
              '2026-12-01')])
        self.src_conn.execute(
            'INSERT INTO paper_fills(namespace,signal_id,strategy,'
            'symbol,side,qty,price,quote_at,filled_at,reason,'
            'realized_pnl,cashflow,execution_path)'
            ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
            ('paper_v2', 'sig-old-filled', 1, 'INFY', 'BUY', 10,
             100.0, '2026-12-10T09:15:00', '2026-12-10T09:15:00', 'r',
             0.0, -1000.0, 'LTP_LEGACY'))
        self.src_conn.commit()

    def _seed_mixed(self):
        self._seed_signals()
        self.src_conn.executemany(
            'INSERT INTO paper_pnl(namespace,day,as_of,report_json)'
            ' VALUES(?,?,?,?)',
            [('paper_v2', '2026-12-07', '2026-12-07T18:00:00', '{}'),
             ('paper_v2', '2026-12-08', '2026-12-08T18:00:00', '{}'),
             ('paper_v2', '2026-12-11', '2026-12-11T18:00:00', '{}')])
        self.src_conn.executemany(
            'INSERT INTO daily_ohlcv(trade_date,symbol,close)'
            ' VALUES(?,?,?)',
            [('2026-12-07', 'RELIANCE', 100.0),
             ('2026-12-09', 'RELIANCE', 101.0)])
        # Backfill: OLD trade_date, RECENT recorded_at -> must copy.
        # Recent trade_date, OLD recorded_at -> must not copy.
        self.src_conn.executemany(
            'INSERT INTO bhavcopy_series_archive(trade_date,symbol,'
            'series,close,source,data_hash,recorded_at)'
            ' VALUES(?,?,?,?,?,?,?)',
            [('2024-10-11', 'RELIANCE', 'EQ', 100.0, 'bhav',
              'h1', '2026-12-10T20:00:00'),
             ('2026-12-11', 'TCS', 'EQ', 200.0, 'bhav', 'h2',
              '2026-11-01T20:00:00')])
        self.src_conn.execute(
            'INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?)',
            ('paper_v2', 'k1', 'v1'))
        # Skipped runtime state: must never land on the target.
        self.src_conn.execute(
            'INSERT INTO paper_runtime_kv(scope,key,value,updated_at)'
            ' VALUES(?,?,?,?)',
            ('paper_v2', 'budget', '{}', '2026-12-11T19:00:00'))
        self.src_conn.execute(
            'INSERT INTO paper_runner_lease(namespace,owner_id,'
            'owner_kind,epoch,acquired_unix,expires_unix,heartbeat_at,'
            'detail_json) VALUES(?,?,?,?,?,?,?,?)',
            ('paper_v2', 'o1', 'render', 1, 1, 9999999999,
             '2026-12-11T19:00:00', '{}'))
        self.src_conn.execute(
            'INSERT INTO paper_monitor_health(namespace,pid,'
            'heartbeat_at,status,detail_json) VALUES(?,?,?,?,?)',
            ('paper_v2', 1, '2026-12-11T19:00:00', 'ok', '{}'))
        # A table the plan does not know: never copied.
        self.src_conn.execute(
            'CREATE TABLE paper_mystery(id INTEGER PRIMARY KEY,'
            ' note TEXT)')
        self.src_conn.execute(
            "INSERT INTO paper_mystery VALUES(1, 'surprise')")
        self.src_conn.commit()

    def _run(self, **kw):
        kw.setdefault('now', NOW)
        kw.setdefault('dry_run', False)
        kw.setdefault('source', self.source)
        kw.setdefault('targets', [('db1', self.target)])
        kw.setdefault('env', self.env)
        return dds.run_sync(**kw)

    def _tgt_rows(self, table):
        return self.tgt_conn.execute(
            'SELECT * FROM %s' % table).fetchall()

    # -- window + catch-up ----------------------------------------------
    def test_window_copies_recent_only_and_catches_up_missed_day(self):
        self._seed_mixed()
        report, code = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'ok')
        # paper_pnl: 2026-12-07 is outside the 3-day window.
        days = {r['day'] for r in self._tgt_rows('paper_pnl')}
        self.assertEqual(days, {'2026-12-08', '2026-12-11'})
        # daily_ohlcv: only the in-window date.
        ohlcv = {(r['trade_date'], r['symbol'])
                 for r in self._tgt_rows('daily_ohlcv')}
        self.assertEqual(ohlcv, {('2026-12-09', 'RELIANCE')})
        # Catch-up: a row from 2026-12-09 (two days ago, "missed"
        # because no sync ran on 2026-12-09/10) is still copied by
        # the 2026-12-11 run -- that is the 3-day window working.
        self.assertIn(('2026-12-09', 'RELIANCE'), ohlcv)

    def test_bhavcopy_window_is_recorded_at_not_trade_date(self):
        self._seed_mixed()
        self._run()
        rows = {(r['trade_date'], r['symbol'])
                for r in self._tgt_rows('bhavcopy_series_archive')}
        # Old trade date, freshly recorded (backfill) -> copied.
        self.assertIn(('2024-10-11', 'RELIANCE'), rows)
        # Fresh trade date, recorded long ago -> not copied.
        self.assertNotIn(('2026-12-11', 'TCS'), rows)

    def test_signal_status_change_via_fill_is_copied(self):
        self._seed_mixed()
        self._run()
        ids = {r['id'] for r in self._tgt_rows('paper_signals')}
        self.assertIn('sig-new', ids)
        # Created 10 days ago, but filled in-window: copied via the
        # fill join, so the target does not keep a stale 'pending'.
        self.assertIn('sig-old-filled', ids)
        self.assertNotIn('sig-old', ids)

    def test_small_tables_copied_whole_and_runtime_state_skipped(self):
        self._seed_mixed()
        report, code = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(
            [(r['key'], r['value'])
             for r in self._tgt_rows('paper_meta')],
            [('k1', 'v1')])
        self.assertEqual(len(self._tgt_rows('paper_runtime_kv')), 0)
        self.assertEqual(len(self._tgt_rows('paper_runner_lease')), 0)
        self.assertEqual(len(self._tgt_rows('paper_monitor_health')), 0)
        self.assertEqual(
            report['targets']['db1']['tables']['paper_runtime_kv']
            ['reason'], 'per-database runtime state (read-budget'
            ' counters, active-runner flag); copying it would corrupt'
            ' the target\'s own counters')
        self.assertIn(
            'heartbeat',
            report['targets']['db1']['tables']
            ['paper_monitor_health']['reason'])

    def test_unknown_table_skipped_not_copied(self):
        self._seed_mixed()
        report, code = self._run()
        self.assertEqual(code, 0)
        # The unknown table is never created on the target at all.
        names = {r[0] for r in self.tgt_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('paper_mystery', names)
        entry = report['targets']['db1']['tables']['paper_mystery']
        self.assertIn('not in table plan', entry['reason'])

    # -- idempotency ------------------------------------------------------
    def test_idempotent_rerun_writes_same_rows_without_duplication(self):
        self._seed_mixed()
        self._run()
        first = {t: len(self._tgt_rows(t)) for t in
                 ('paper_signals', 'paper_fills', 'paper_pnl',
                  'daily_ohlcv', 'bhavcopy_series_archive')}
        self._run()
        second = {t: len(self._tgt_rows(t)) for t in first}
        self.assertEqual(first, second)
        self.assertEqual(first['paper_signals'], 2)
        self.assertEqual(first['paper_fills'], 1)

    # -- dry-run / no-op / market hours -----------------------------------
    def test_dry_run_writes_nothing_but_reports_would_write(self):
        self._seed_mixed()
        report, code = self._run(dry_run=True)
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'dry_run')
        self.assertEqual(self.target.batches, 0)
        self.assertEqual(len(self._tgt_rows('paper_signals')), 0)
        sig = report['targets']['db1']['tables']['paper_signals']
        self.assertEqual(sig['would_write'], 2)
        self.assertEqual(sig['written'], 0)

    def test_target_unset_is_a_noop_exiting_zero(self):
        self._seed_mixed()
        report, code = dds.run_sync(now=NOW, dry_run=False,
                                    source=self.source,
                                    targets=[('db1', self.target)],
                                    env={})
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'target_not_configured')
        self.assertEqual(self.target.batches, 0)

    def test_half_configured_target_is_not_used(self):
        report, code = dds.run_sync(
            now=NOW, dry_run=False, source=self.source,
            targets=[('db1', self.target)],
            env={'TURSO_SYNC_TARGET_URL': 'libsql://db1.example'})
        self.assertEqual(report['status'], 'target_not_configured')
        self.assertEqual(report['half_configured'], ['db1'])

    def test_market_hours_refused(self):
        self._seed_mixed()
        report, code = self._run(now=MARKET_NOW)
        self.assertEqual(code, 2)
        self.assertEqual(report['status'], 'market_hours_refused')
        self.assertEqual(self.target.batches, 0)
        self.assertEqual(len(self._tgt_rows('paper_signals')), 0)

    def test_market_hours_boundaries(self):
        self.assertTrue(dds.in_market_hours(
            datetime(2026, 12, 11, 9, 15, tzinfo=IST)))
        self.assertFalse(dds.in_market_hours(
            datetime(2026, 12, 11, 9, 14, tzinfo=IST)))
        self.assertFalse(dds.in_market_hours(
            datetime(2026, 12, 11, 15, 30, tzinfo=IST)))
        self.assertTrue(dds.in_market_hours(
            datetime(2026, 12, 11, 15, 29, tzinfo=IST)))

    # -- caps ---------------------------------------------------------------
    def test_per_table_cap_enforced_and_reported_partial(self):
        self._seed_mixed()
        with mock.patch.dict(dds.PLAN['paper_pnl'],
                             {'cap': 1}):
            report, code = self._run()
        self.assertEqual(code, 3)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(len(self._tgt_rows('paper_pnl')), 1)
        self.assertIn('paper_pnl',
                      report['targets']['db1']['capped'])

    def test_total_cap_truncates_and_marks_partial(self):
        self._seed_mixed()
        rep = dds.sync_target(self.source, dds.WriteOnlyStore(
            self.target), NOW, dry_run=False, total_cap=3)
        self.assertEqual(rep['status'], 'partial')
        self.assertTrue(rep['total_cap_hit'])
        self.assertLessEqual(rep['written'], 3)

    # -- target safety ------------------------------------------------------
    def test_target_is_never_read(self):
        # The target fake has no .query at all (BatchOnlyTarget);
        # every run above already proves the sync never needs one.
        self._seed_mixed()
        report, code = self._run()
        self.assertEqual(code, 0)
        self.assertFalse(hasattr(dds.WriteOnlyStore(self.target),
                                'query'))

    def test_archive_target_refused_and_same_db_refused(self):
        with self.assertRaises(ValueError):
            dds.TursoStore(env_overrides={
                'TURSO_DATABASE_URL':
                    'libsql://tradinghistory-rohithvvs.aws.turso.io',
                'TURSO_AUTH_TOKEN': 'x'})
        with self.assertRaises(ValueError):
            dds.TursoStore(
                env_overrides={
                    'TURSO_DATABASE_URL': 'libsql://same.example',
                    'TURSO_AUTH_TOKEN': 'x'},
                source_url='libsql://same.example')

    def test_target_child_env_overrides_and_never_reads_box_env(self):
        seen = {}

        def fake_runner(root, payload, env, timeout_s):
            seen['env'] = dict(env)
            seen['payload'] = payload
            return []

        store = dds.TursoStore(env_overrides={
            'TURSO_DATABASE_URL': 'libsql://db1.example',
            'TURSO_AUTH_TOKEN': 'tok-db1'},
            source_url='libsql://db2.example',
            runner=fake_runner)
        store.query('SELECT 1 AS one')
        self.assertEqual(seen['env']['TURSO_DATABASE_URL'],
                         'libsql://db1.example')
        self.assertEqual(seen['env']['TURSO_AUTH_TOKEN'], 'tok-db1')
        self.assertEqual(seen['env']['PAPER_ENV_FILE'],
                         dds._TARGET_ENV_FILE)
        self.assertEqual(seen['payload']['action'], 'query')

    def test_second_target_from_target2_env(self):
        configs, half = dds.target_configs({
            'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
            'TURSO_SYNC_TARGET_AUTH_TOKEN': 't1',
            'TURSO_SYNC_TARGET2_URL': 'libsql://db3.example',
            'TURSO_SYNC_TARGET2_AUTH_TOKEN': 't3'})
        self.assertEqual([c['name'] for c in configs], ['db1', 'db3'])
        self.assertEqual(half, [])

    # -- plan hygiene ---------------------------------------------------------
    def test_every_planned_table_and_column_exists_in_schema(self):
        conn = sqlite3.connect(':memory:')
        schema = (HERE.parent / 'schema.sql').read_text()
        render_schema = (HERE.parent / 'render_schema.sql').read_text()
        conn.executescript(schema + '\n' + render_schema + '\n'
                           + DAILY_OHLCV_DDL)
        tables = {}
        for (name,) in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"):
            cols = {r[1] for r in conn.execute(
                'PRAGMA table_info(%s)' % name)}
            tables[name] = cols
        for entry in dds._TABLE_PLAN:
            table = entry['table']
            self.assertIn(table, tables, 'plan table missing: %s'
                          % table)
            if entry['mode'] == 'window':
                self.assertIn(entry['col'], tables[table],
                              '%s missing column %s'
                              % (table, entry['col']))

    def test_plan_has_no_silent_full_copies(self):
        for entry in dds._TABLE_PLAN:
            self.assertIn(entry['mode'], ('window', 'small', 'skip'))
            if entry['mode'] == 'skip':
                self.assertTrue(entry.get('reason'))
            else:
                self.assertIsInstance(entry['cap'], int)
                self.assertGreater(entry['cap'], 0)

    # -- schedule + engine wiring --------------------------------------------
    def test_schedule_has_19_00_db_sync_in_live_and_trial(self):
        data = json.loads(
            (HERE.parent / 'render_schedule.json').read_text())
        for jobs in (data['jobs'],
                     data['modes']['trial']['jobs']):
            found = [j for j in jobs if j.get('name') == 'db_sync']
            self.assertEqual(len(found), 1)
            self.assertEqual(found[0]['command'], 'db-sync')
            self.assertEqual(found[0]['time'], '19:00')
            self.assertTrue(found[0]['enabled'])

    def test_engine_registers_db_sync_as_supervision_command(self):
        import engine
        self.assertIn('db-sync', engine.SUPERVISION_COMMANDS)
        self.assertIn('db-sync', engine.MUTATING_COMMANDS)


if __name__ == '__main__':
    unittest.main()
