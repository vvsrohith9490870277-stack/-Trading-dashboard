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


def _code_created_ddl():
    """DDL of the tables the app creates in code (not in schema.sql /
    render_schema.sql): the Support Agent's extended tables and the
    adaptive logging tables."""
    import adaptive_logging
    import support_agent
    return (support_agent.EXTENDED_SUPPORT_SCHEMA + ';\n'
            + adaptive_logging.SCHEMA + ';\n'
            + 'CREATE TABLE IF NOT EXISTS support_monitor_findings('
              'ts TEXT NOT NULL, severity TEXT NOT NULL,'
              ' code TEXT NOT NULL, detail_json TEXT NOT NULL,'
              ' namespace TEXT NOT NULL);\n'
            + 'CREATE TABLE IF NOT EXISTS paper_outage_checks('
              'namespace TEXT NOT NULL, session_day TEXT NOT NULL,'
              ' checked_at TEXT NOT NULL,'
              ' PRIMARY KEY(namespace, session_day));\n'
            # 2026-12-25 plan classification: DDL copied from the
            # production definitions named in daily_db_sync.py
            # (live/candidate_shadow.py, live/adaptive_top_picks.py,
            # live/adaptive_daily.py, adaptive_sim_trades.py,
            # live/circuit_bands.py, support_finding_verify.py,
            # live/adaptive_summary.py, live/regime_daily.py);
            # swing15k + demo DDL are read from their real files.
            # index_ohlcv has no production DDL: fixture shape only
            # (tests/render_mem_fixture.py), plan must skip it.
            + 'CREATE TABLE IF NOT EXISTS adaptive_candidate_daily('
              'namespace TEXT NOT NULL, strategy INTEGER NOT NULL,'
              ' trade_date TEXT NOT NULL, equity_paise INTEGER NOT'
              ' NULL, mode TEXT NOT NULL, simulated INTEGER NOT NULL,'
              ' recorded_at TEXT NOT NULL,'
              ' PRIMARY KEY(namespace, strategy, trade_date));\n'
            + 'CREATE TABLE IF NOT EXISTS adaptive_candidate_trades('
              'namespace TEXT NOT NULL, strategy INTEGER NOT NULL,'
              ' symbol TEXT NOT NULL, entry_date TEXT NOT NULL,'
              ' exit_date TEXT, qty INTEGER NOT NULL,'
              ' entry_price REAL NOT NULL, exit_price REAL,'
              ' net_pnl_paise INTEGER, mode TEXT NOT NULL,'
              ' simulated INTEGER NOT NULL, recorded_at TEXT NOT'
              ' NULL, PRIMARY KEY(namespace, strategy, symbol,'
              ' entry_date));\n'
            + 'CREATE TABLE IF NOT EXISTS'
              ' adaptive_candidate_positions('
              'namespace TEXT NOT NULL, strategy INTEGER NOT NULL,'
              ' symbol TEXT NOT NULL, sector TEXT,'
              ' entry_date TEXT NOT NULL, entry_price REAL NOT NULL,'
              ' qty INTEGER NOT NULL, stop_level REAL,'
              ' regime_at_entry TEXT, source TEXT, mode TEXT NOT'
              ' NULL, simulated INTEGER NOT NULL,'
              ' recorded_at TEXT NOT NULL,'
              ' PRIMARY KEY(namespace, strategy, symbol,'
              ' entry_date));\n'
            + 'CREATE TABLE IF NOT EXISTS adaptive_top_picks('
              'namespace TEXT NOT NULL,bar_date TEXT NOT NULL,'
              'strategy INTEGER NOT NULL,rank INTEGER NOT NULL,'
              'symbol TEXT,ref_close REAL,shares_at_limit INTEGER,'
              'fillable INTEGER,fill_note TEXT,fitness TEXT,'
              'regime TEXT,computed_at TEXT,'
              'PRIMARY KEY(namespace,bar_date,strategy,rank));\n'
            + 'CREATE TABLE IF NOT EXISTS'
              ' adaptive_live_track_a_equity('
              'namespace TEXT NOT NULL,trade_date TEXT NOT NULL,'
              'strategy INTEGER NOT NULL,equity_paise INTEGER NOT'
              ' NULL,cash_paise INTEGER NOT NULL,'
              'market_value_paise INTEGER NOT NULL,'
              'open_positions INTEGER NOT NULL,basis TEXT NOT NULL,'
              'source_hash TEXT NOT NULL,recorded_at TEXT NOT NULL,'
              'PRIMARY KEY(namespace,trade_date,strategy));\n'
            + 'CREATE TABLE IF NOT EXISTS adaptive_sim_trades('
              'namespace TEXT NOT NULL,spawn_id TEXT NOT NULL,'
              'strategy INTEGER NOT NULL,session_day TEXT NOT NULL,'
              'symbol TEXT NOT NULL,side TEXT,'
              'entry_date TEXT NOT NULL,entry_price REAL NOT NULL,'
              'exit_date TEXT NOT NULL,exit_price REAL NOT NULL,'
              'exit_reason TEXT,qty INTEGER NOT NULL,'
              'pnl_paise INTEGER NOT NULL,track TEXT,'
              'recorded_at TEXT NOT NULL,'
              'PRIMARY KEY(namespace, spawn_id, symbol, entry_date,'
              ' exit_date));\n'
            + 'CREATE TABLE IF NOT EXISTS index_ohlcv('
              'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
              ' open REAL, high REAL, low REAL, close REAL,'
              ' volume INTEGER, turnover REAL, source TEXT,'
              ' loaded_at TEXT, PRIMARY KEY(trade_date, symbol));\n'
            + 'CREATE TABLE IF NOT EXISTS nse_price_band_archive('
              'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
              ' series TEXT NOT NULL, name TEXT, band_raw TEXT,'
              ' band_pct REAL, static_band INTEGER NOT NULL,'
              ' remarks TEXT, source TEXT NOT NULL,'
              ' data_hash TEXT NOT NULL, recorded_at TEXT NOT NULL,'
              ' PRIMARY KEY(trade_date, symbol));\n'
            + 'CREATE TABLE IF NOT EXISTS'
              ' support_finding_verifications('
              'namespace TEXT NOT NULL, finding_id TEXT NOT NULL,'
              ' verifier_id TEXT NOT NULL, verdict TEXT NOT NULL,'
              ' evidence_json TEXT NOT NULL,'
              ' recorded_at TEXT NOT NULL,'
              ' PRIMARY KEY(namespace, finding_id, verifier_id));\n'
            + 'CREATE TABLE IF NOT EXISTS dashboard_daily_summary('
              'book TEXT NOT NULL,view TEXT NOT NULL,'
              'trade_date TEXT NOT NULL,payload_json TEXT NOT NULL,'
              'computed_at TEXT NOT NULL,'
              'PRIMARY KEY(book,view,trade_date));\n'
            + 'CREATE TABLE IF NOT EXISTS market_regime_daily('
              'trade_date TEXT PRIMARY KEY, regime_raw TEXT,'
              ' regime TEXT, inputs_json TEXT, policy_version TEXT,'
              ' computed_at TEXT);\n'
            + (HERE.parent / 'swing15k_shadow_schema.sql').read_text()
            + '\n'
            + (HERE.parents[2] / 'server'
               / 'demo-schema.sql').read_text()
            + '\n')


_CODE_CREATED_DDL = _code_created_ddl()


def _build_db(path):
    conn = sqlite3.connect(str(path))
    conn.row_factory = sqlite3.Row
    schema = (HERE.parent / 'schema.sql').read_text()
    render_schema = (HERE.parent / 'render_schema.sql').read_text()
    conn.executescript(schema + '\n' + render_schema + '\n'
                       + DAILY_OHLCV_DDL + ';\n' + _CODE_CREATED_DDL)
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
        self.src_conn.commit()

    def _seed_unplanned(self, names=('paper_mystery',)):
        # Tables the plan does not know: never copied, and (since
        # the 2027-01-01 fix) the run must report partial/exit 3
        # instead of a silent ok.
        for name in names:
            self.src_conn.execute(
                'CREATE TABLE %s(id INTEGER PRIMARY KEY,'
                ' note TEXT)' % name)
            self.src_conn.execute(
                "INSERT INTO %s VALUES(1, 'surprise')" % name)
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
        # Fail-closed: an unplanned source table is never copied,
        # so the run is partial/exit 3 (not a silent ok) while the
        # planned tables still copy exactly as before.
        self._seed_mixed()
        self._seed_unplanned()
        report, code = self._run()
        self.assertEqual(code, 3)
        self.assertEqual(report['status'], 'partial')
        target = report['targets']['db1']
        self.assertEqual(target['status'], 'partial')
        self.assertEqual(target['unplanned'], ['paper_mystery'])
        self.assertGreater(target['written'], 0)
        self.assertEqual(len(self._tgt_rows('paper_signals')), 2)
        # The unknown table is never created on the target at all.
        names = {r[0] for r in self.tgt_conn.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('paper_mystery', names)
        entry = target['tables']['paper_mystery']
        self.assertIn('not in table plan', entry['reason'])
        # The compact summary (survives the stdout tail) names it.
        summary = report['summary']['targets']['db1']
        self.assertEqual(summary['unplanned_count'], 1)
        self.assertEqual(summary['unplanned_tables'],
                         ['paper_mystery'])
        self.assertNotIn('capped_count', summary)

    def test_no_unplanned_tables_stays_ok(self):
        # Boundary: complete plan -> ok/exit 0, empty lists.
        self._seed_mixed()
        report, code = self._run()
        self.assertEqual(code, 0)
        self.assertEqual(report['status'], 'ok')
        self.assertEqual(report['targets']['db1']['unplanned'], [])
        summary = report['summary']['targets']['db1']
        self.assertNotIn('unplanned_count', summary)
        self.assertNotIn('capped_count', summary)

    def test_unplanned_dry_run_partial_and_writes_nothing(self):
        self._seed_mixed()
        self._seed_unplanned()
        report, code = self._run(dry_run=True)
        self.assertEqual(code, 3)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(self.target.batches, 0)
        self.assertEqual(len(self._tgt_rows('paper_signals')), 0)

    def test_unplanned_rerun_idempotent_still_partial(self):
        self._seed_mixed()
        self._seed_unplanned()
        self._run()
        first = len(self._tgt_rows('paper_signals'))
        report, code = self._run()
        self.assertEqual(code, 3)
        self.assertEqual(len(self._tgt_rows('paper_signals')), first)

    def test_many_unplanned_summary_names_bounded(self):
        # Boundary: summary names at most SUMMARY_TABLE_NAMES_MAX,
        # count stays exact, full list stays in the report.
        self._seed_mixed()
        names = tuple('paper_mystery_%02d' % i
                      for i in range(dds.SUMMARY_TABLE_NAMES_MAX + 3))
        self._seed_unplanned(names)
        report, code = self._run()
        self.assertEqual(code, 3)
        self.assertEqual(report['targets']['db1']['unplanned'],
                         sorted(names))
        summary = report['summary']['targets']['db1']
        self.assertEqual(summary['unplanned_count'], len(names))
        self.assertEqual(len(summary['unplanned_tables']),
                         dds.SUMMARY_TABLE_NAMES_MAX)

    def test_capped_table_named_in_summary(self):
        self._seed_mixed()
        with mock.patch.dict(dds.PLAN['paper_pnl'], {'cap': 1}):
            report, code = self._run()
        self.assertEqual(code, 3)
        summary = report['summary']['targets']['db1']
        self.assertEqual(summary['capped_count'], 1)
        self.assertEqual(summary['capped_tables'], ['paper_pnl'])
        self.assertNotIn('unplanned_count', summary)

    def test_utc_now_uses_ist_window_and_market_guard(self):
        # 13:30 UTC == 19:00 IST: outside market hours, window
        # start is the IST date minus WINDOW_DAYS.
        from datetime import timezone
        self._seed_mixed()
        report, code = self._run(
            now=datetime(2026, 12, 11, 13, 30,
                         tzinfo=timezone.utc))
        self.assertEqual(code, 0)
        self.assertEqual(report['window_start'], '2026-12-08')
        # 04:00 UTC == 09:30 IST: inside market hours, refused.
        report, code = self._run(
            now=datetime(2026, 12, 11, 4, 0,
                         tzinfo=timezone.utc))
        self.assertEqual(code, 2)
        self.assertEqual(report['status'],
                         'market_hours_refused')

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

    def test_raised_caps_cover_measured_3day_volume(self):
        # Measured 3-day window counts, 9-11 Dec 2026 catch-up
        # dry-run (total 184,771). The old caps were below real
        # volume for quote_audit/events/archive, and the ascending
        # window query dropped the newest rows on a cap hit.
        measured = {
            'paper_quote_audit': 41798,
            'paper_events': 41272,
            'bhavcopy_series_archive': 78027,
            'paper_qualifier_states': 9688,
        }
        expected_caps = {
            'paper_quote_audit': 150000,
            'paper_events': 100000,
            'bhavcopy_series_archive': 160000,
            'paper_qualifier_states': 50000,
        }
        for table, count in measured.items():
            cap = dds.PLAN[table]['cap']
            self.assertEqual(cap, expected_caps[table], table)
            self.assertGreaterEqual(cap, 2 * count, table)
        self.assertEqual(dds.TOTAL_ROW_CAP, 400000)
        self.assertGreaterEqual(dds.TOTAL_ROW_CAP, 2 * 184771)

    def test_raised_table_still_exits_3_on_small_test_cap(self):
        # Raising the caps must not weaken the partial signal: with
        # a small test cap, paper_events still truncates, is listed
        # as capped, and the run exits 3.
        self.src_conn.executemany(
            'INSERT INTO paper_events(namespace,event_id,run_id,'
            'session_day,source_at,recorded_at,event_type,severity,'
            'outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            [('paper_v2', 'ev-%d' % i, 'run-1', '2026-12-11',
              '2026-12-11T09:15:00', '2026-12-11T09:15:00',
              'QUOTE', 'INFO', 'OK', '{}') for i in range(3)])
        self.src_conn.commit()
        with mock.patch.dict(dds.PLAN['paper_events'], {'cap': 2}):
            report, code = self._run()
        self.assertEqual(code, 3)
        self.assertEqual(report['status'], 'partial')
        self.assertEqual(len(self._tgt_rows('paper_events')), 2)
        self.assertIn('paper_events',
                      report['targets']['db1']['capped'])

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

    def test_archive_markers_refuse_paper_v1_and_tradinghistory(self):
        for url in (
                'libsql://tradinghistory-rohithvvs.aws.turso.io',
                'libsql://TradingHistory-RohithVVS.aws.turso.io',
                'libsql://paper_v1.example',
                'libsql://paper-v1-rohithvvs99.aws.turso.io'):
            self.assertTrue(dds.is_archive_url(url), url)
            with self.assertRaises(ValueError, msg=url):
                dds.TursoStore(env_overrides={
                    'TURSO_DATABASE_URL': url,
                    'TURSO_AUTH_TOKEN': 'x'})

    def test_real_database_urls_with_account_suffix_are_not_refused(self):
        # 'rohithvvs99' is the account suffix of EVERY Turso DB URL
        # (live, copy, DB1): it must never be an archive marker.
        for url in (
                'libsql://trading-paper-v2-rohithvvs99.aws-ap-south-1.turso.io',
                'libsql://trading-paper-v2-copy-rohithvvs99.aws-ap-south-1.turso.io'):
            self.assertFalse(dds.is_archive_url(url), url)
            dds.TursoStore(env_overrides={
                'TURSO_DATABASE_URL': url, 'TURSO_AUTH_TOKEN': 'x'})

    def test_paper_v1_target_via_run_sync_fails_closed_nothing_written(
            self):
        env = {'TURSO_SYNC_TARGET_URL': 'libsql://paper-v1-x.turso.io',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok',
               'TURSO_DATABASE_URL': 'libsql://live.example'}
        report, code = dds.run_sync(
            now=NOW, dry_run=False, source=self.source, env=env)
        self.assertEqual(code, 1)
        self.assertEqual(report['status'], 'failed')
        self.assertIn('archive', report['error'])

    def test_paper_v1_source_refused(self):
        env = {'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok',
               'TURSO_DATABASE_URL': 'libsql://tradinghistory-rohithvvs.x'}
        report, code = dds.run_sync(now=NOW, dry_run=False, env=env)
        self.assertEqual(code, 1)
        self.assertIn('archive', report['error'])

    # -- table plan: code-created tables -------------------------------------
    def test_code_created_tables_are_copied_in_window(self):
        self.src_conn.execute(
            "INSERT INTO support_episodes(namespace, episode_id,"
            " session_day, expectation, detector, finding_id,"
            " base_severity, current_severity, status, opened_at,"
            " updated_at) VALUES('ns','e1','2026-12-11','x','d','f',"
            "'SEV2','SEV2','OPEN','2026-12-11T10:00:00',"
            "'2026-12-11T10:00:00')")
        self.src_conn.execute(
            "INSERT INTO paper_outage_checks VALUES"
            "('ns','2026-12-10','2026-12-10T19:00:00'),"
            "('ns','2026-11-01','2026-11-01T19:00:00')")
        self.src_conn.commit()
        report, code = self._run()
        self.assertEqual(code, 0, report)
        self.assertEqual(len(self._tgt_rows('support_episodes')), 1)
        self.assertEqual(
            [r['session_day'] for r in self._tgt_rows(
                'paper_outage_checks')], ['2026-12-10'])

    def test_excluded_support_and_runtime_tables_never_copied(self):
        self.src_conn.execute(
            "INSERT INTO support_monitor_findings VALUES"
            "('2026-12-11T10:00:00','SEV2','c','{}','ns')")
        self.src_conn.execute(
            "INSERT INTO support_heartbeats(namespace, session_day,"
            " heartbeat_at) VALUES('ns','2026-12-11',"
            "'2026-12-11T10:00:00')")
        self.src_conn.commit()
        report, code = self._run()
        self.assertEqual(code, 0, report)
        tables = report['targets']['db1']['tables']
        for name in ('support_monitor_findings', 'support_heartbeats',
                     'support_exports', 'paper_runner_lease',
                     'paper_runtime_kv', 'paper_monitor_health',
                     'paper_guardian_health'):
            self.assertEqual(tables[name]['written'], 0, name)
            self.assertTrue(tables[name]['reason'], name)
        self.assertEqual(
            len(self._tgt_rows('support_monitor_findings')), 0)
        self.assertEqual(len(self._tgt_rows('support_heartbeats')), 0)

    def test_optional_table_missing_on_source_is_not_a_failure(self):
        self.src_conn.execute('DROP TABLE support_episodes')
        self.src_conn.commit()
        report, code = self._run()
        self.assertEqual(code, 0, report)
        entry = report['targets']['db1']['tables']['support_episodes']
        self.assertIn('optional', entry['reason'])
        self.assertNotIn('support_episodes',
                         report['targets']['db1']['failed'])

    def test_required_table_missing_on_source_still_fails(self):
        self.src_conn.execute('DROP TABLE paper_fills')
        self.src_conn.commit()
        report, code = self._run()
        self.assertEqual(code, 3)
        self.assertIn('paper_fills', report['targets']['db1']['failed'])

    # -- plan hygiene ---------------------------------------------------------
    def test_every_planned_table_and_column_exists_in_schema(self):
        conn = sqlite3.connect(':memory:')
        schema = (HERE.parent / 'schema.sql').read_text()
        render_schema = (HERE.parent / 'render_schema.sql').read_text()
        conn.executescript(schema + '\n' + render_schema + '\n'
                           + DAILY_OHLCV_DDL + ';\n'
                           + _CODE_CREATED_DDL)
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

    # -- error-code preservation (2026-12-21 db_sync failure) -------------
    def test_write_error_preserves_turso_code(self):
        self._seed_signals()

        class FailingTarget:
            def batch(self, statements):
                raise dds.TursoError('SQLITE_ERROR')

        report, code = self._run(targets=[('db1', FailingTarget())])
        self.assertEqual(code, 3)
        reason = (report['targets']['db1']['tables']['paper_signals']
                  ['reason'])
        self.assertEqual(reason,
                         'write failed: TursoError:SQLITE_ERROR')

    def test_summary_names_first_error_and_survives_tail(self):
        self._seed_mixed()

        class FailingTarget:
            def batch(self, statements):
                raise dds.TursoError('HTTP_403')

        report, code = self._run(targets=[('db1', FailingTarget()),
                                          ('db3', FailingTarget())])
        self.assertEqual(code, 3)
        summary = report['summary']
        self.assertEqual(list(report.keys())[-1], 'summary')
        for name in ('db1', 'db3'):
            self.assertEqual(summary['targets'][name]['written'], 0)
            self.assertEqual(
                summary['targets'][name]['first_error'],
                'TursoError:HTTP_403')
            self.assertGreater(
                summary['targets'][name]['failed_count'], 3)
        line = json.dumps({'db_sync_summary': summary})
        self.assertLess(len(line), 500)
        # The tail the supervisor keeps must contain the error.
        tail = (json.dumps(report) + '\n' + line)[-2000:]
        self.assertIn('TursoError:HTTP_403', tail)

    def test_dead_target_fails_fast_after_three_same_errors(self):
        self._seed_mixed()
        calls = []

        class FailingTarget:
            def batch(self, statements):
                calls.append(1)
                raise dds.TursoError('HTTP_401')

        report, code = self._run(targets=[('db1', FailingTarget())])
        self.assertEqual(code, 3)
        # Not ~40 table attempts: stops after 3 same-error failures.
        self.assertEqual(len(calls), 3)
        reasons = [t.get('reason') or '' for t in
                   report['targets']['db1']['tables'].values()]
        self.assertTrue(any(r.startswith('target dead')
                            for r in reasons))

    def test_source_read_error_preserves_turso_code(self):
        self._seed_signals()
        real_query = self.source.query

        def failing_query(sql, args=()):
            if 'paper_signals' in sql and 'sqlite_master' not in sql:
                raise dds.TursoError('HTTP_502')
            return real_query(sql, args)

        self.source.query = failing_query
        report, code = self._run()
        self.assertEqual(code, 3)
        reason = (report['targets']['db1']['tables']['paper_signals']
                  ['reason'])
        self.assertEqual(reason, 'read failed: TursoError:HTTP_502')

    def test_source_table_list_error_preserves_turso_code(self):
        class DeadSource:
            def query(self, sql, args=()):
                raise dds.TursoError('HTTP_502')

        report, code = self._run(source=DeadSource())
        self.assertEqual(code, 1)
        self.assertEqual(report['targets']['db1']['error'],
                         'TursoError:HTTP_502')

    def test_unsafe_turso_code_sanitised_never_leaks(self):
        self.assertEqual(
            dds._error_label(
                dds.TursoError('libsql://secret-token@host')),
            'TursoError:turso_operation_failed')
        self.assertEqual(
            dds._sanitised_code('x' * 65), 'turso_operation_failed')
        self.assertEqual(dds._sanitised_code('HTTP_403'), 'HTTP_403')

    def test_non_turso_error_keeps_type_name_only(self):
        self.assertEqual(
            dds._error_label(ValueError('secret detail')), 'ValueError')

    def test_run_node_sanitises_stderr_code(self):
        proc = mock.Mock(
            returncode=1, stdout='',
            stderr='{"code": "libsql://secret-token@host"}')
        with mock.patch.object(dds.subprocess, 'run',
                               return_value=proc):
            with self.assertRaises(dds.TursoError) as ctx:
                dds._run_node('.', {}, {}, timeout_s=1)
        self.assertEqual(str(ctx.exception), 'turso_operation_failed')

    # -- 2026-12-25 plan classification -------------------------------------
    def test_2026_12_25_tables_classified_in_plan(self):
        # (mode, col, bound, cap) for window tables; every one is
        # optional (code-created / sidecar tables may not exist on
        # the source yet). Caps bounded, existing-plan style.
        window = {
            'adaptive_candidate_daily':
                ('trade_date', 'date', 5000),
            'adaptive_candidate_trades':
                ('entry_date', 'date', 20000),
            'adaptive_candidate_positions':
                ('recorded_at', 'ts', 5000),
            'adaptive_top_picks': ('bar_date', 'date', 5000),
            'adaptive_live_track_a_equity':
                ('trade_date', 'date', 5000),
            'adaptive_sim_trades': ('session_day', 'date', 20000),
            'nse_price_band_archive': ('recorded_at', 'ts', 20000),
            'support_finding_verifications':
                ('recorded_at', 'ts', 5000),
            'dashboard_daily_summary': ('computed_at', 'ts', 1000),
            'market_regime_daily': ('computed_at', 'ts', 1000),
            'swing15k_shadow_runs': ('run_date', 'date', 1000),
            'swing15k_shadow_candidates': ('run_date', 'date', 5000),
            'swing15k_shadow_positions': ('updated_at', 'ts', 5000),
            'swing15k_shadow_trades': ('exit_date', 'date', 5000),
        }
        for table, (col, bound, cap) in window.items():
            entry = dds.PLAN[table]
            self.assertEqual(entry['mode'], 'window', table)
            self.assertEqual(entry['col'], col, table)
            self.assertEqual(entry['bound'], bound, table)
            self.assertEqual(entry['cap'], cap, table)
            self.assertTrue(entry.get('optional'), table)
        # A trade closed in the window is copied even when it was
        # entered long before it (exit lands via extra_or).
        self.assertIn('exit_date >= ?',
                      dds.PLAN['adaptive_candidate_trades']
                      ['extra_or'])
        skips = {
            'index_ohlcv': 'no production CREATE TABLE',
            'paper_demo_trades': 'demo/test-only',
            'manual_trade_journal': 'AUTOINCREMENT',
            'paper_manual_trigger_audit': 'AUTOINCREMENT',
        }
        for table, needle in skips.items():
            entry = dds.PLAN[table]
            self.assertEqual(entry['mode'], 'skip', table)
            self.assertIn(needle, entry['reason'], table)
        # No table named in the 2026-12-25 audit is left unplanned.
        self.assertEqual(len(window) + len(skips), 18)

    def test_2026_12_25_ddl_exists_in_named_source_files(self):
        # The classification rests on real DDL, not guessed columns:
        # each window/skip table (except index_ohlcv, whose whole
        # point is that no production DDL exists) has its CREATE
        # TABLE in the file the plan comment names.
        root = HERE.parents[2]
        sources = {
            'adaptive_candidate_daily': 'live/candidate_shadow.py',
            'adaptive_candidate_trades': 'live/candidate_shadow.py',
            'adaptive_candidate_positions':
                'live/candidate_shadow.py',
            'adaptive_top_picks': 'live/adaptive_top_picks.py',
            'adaptive_live_track_a_equity': 'live/adaptive_daily.py',
            'adaptive_sim_trades':
                'automation/paper-trading/adaptive_sim_trades.py',
            'nse_price_band_archive': 'live/circuit_bands.py',
            'support_finding_verifications':
                'automation/paper-trading/support_finding_verify.py',
            'dashboard_daily_summary': 'live/adaptive_summary.py',
            'market_regime_daily': 'live/regime_daily.py',
            'swing15k_shadow_runs':
                'automation/paper-trading/swing15k_shadow_schema.sql',
            'swing15k_shadow_candidates':
                'automation/paper-trading/swing15k_shadow_schema.sql',
            'swing15k_shadow_positions':
                'automation/paper-trading/swing15k_shadow_schema.sql',
            'swing15k_shadow_trades':
                'automation/paper-trading/swing15k_shadow_schema.sql',
            'manual_trade_journal':
                'automation/paper-trading/schema.sql',
            'paper_manual_trigger_audit':
                'automation/paper-trading/schema.sql',
            'paper_demo_trades': 'server/demo-schema.sql',
        }
        for table, rel in sources.items():
            text = (root / rel).read_text()
            self.assertIn('CREATE TABLE IF NOT EXISTS ' + table,
                          text, '%s DDL not in %s' % (table, rel))
        self.assertEqual(dds.PLAN['index_ohlcv']['mode'], 'skip')

    def test_2026_12_25_window_tables_copy_and_skips_do_not(self):
        c = self.src_conn
        c.executemany(
            'INSERT INTO adaptive_candidate_daily VALUES'
            '(?,?,?,?,?,?,?)',
            [('adaptive_v1', 101, '2026-12-10', 100, 'shadow', 1,
              '2026-12-10T18:00:00'),
             ('adaptive_v1', 101, '2026-12-01', 90, 'shadow', 1,
              '2026-12-11T18:00:00')])  # restamped old row: no copy
        c.executemany(
            'INSERT INTO adaptive_candidate_trades VALUES'
            '(?,?,?,?,?,?,?,?,?,?,?,?)',
            # entered long ago, closed in window: copied via exit
            [('adaptive_v1', 101, 'RELIANCE', '2026-11-01',
              '2026-12-10', 10, 100.0, 110.0, 10000, 'shadow', 1,
              '2026-12-10T18:00:00'),
             # entered and closed before window: not copied
             ('adaptive_v1', 101, 'TCS', '2026-11-01',
              '2026-11-20', 10, 100.0, 110.0, 10000, 'shadow', 1,
              '2026-12-11T18:00:00'),
             # entered in window, still open: copied
             ('adaptive_v1', 102, 'INFY', '2026-12-11', None, 5,
              50.0, None, 0, 'shadow', 1, '2026-12-11T18:00:00')])
        c.executemany(
            'INSERT INTO swing15k_shadow_positions VALUES'
            '(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
            [('p-new', 'RELIANCE', 's1', 'x', '2026-11-01', 100.0,
              90.0, 95.0, 10, 100.0, 5, 105.0, 50.0, 'OPEN',
              '2026-12-11T18:00:00'),
             ('p-stale', 'TCS', 's1', 'x', '2026-11-01', 100.0,
              90.0, 95.0, 10, 100.0, 5, 105.0, 50.0, 'OPEN',
              '2026-11-20T18:00:00')])
        # Recomputed summary for an old trade_date: copied on
        # computed_at, not trade_date.
        c.execute(
            'INSERT INTO dashboard_daily_summary VALUES'
            "(?,?,?,?,?)",
            ('adaptive', 'overview', '2026-11-01', '{}',
             '2026-12-11T18:00:00'))
        # Skipped tables: rows exist on source, never land on target.
        c.execute(
            'INSERT INTO manual_trade_journal(trade_date,symbol,'
            "side,fill_price,qty,broker,created_at) VALUES"
            "('2026-12-11','RELIANCE','BUY',100.0,1,'groww',"
            "'2026-12-11T10:00:00')")
        c.execute(
            'INSERT INTO paper_manual_trigger_audit(namespace,'
            'routine,trigger_day,run_id,triggered_at,result) VALUES'
            "('paper_v2','scan','2026-12-11','r1',"
            "'2026-12-11T08:20:00','ok')")
        c.execute(
            'INSERT INTO paper_demo_trades VALUES'
            "('d1','paper_demo_v1',1,'Dummy Test','RELIANCE','BUY',"
            "1,100.0,'OPEN','2026-12-11T10:00:00',"
            "'MANUAL_TEST_NOT_LIVE','x')")
        c.execute(
            "INSERT INTO index_ohlcv(trade_date,symbol,close)"
            " VALUES('2026-12-11','NIFTY50-INDEX',25000.0)")
        c.commit()
        report, code = self._run()
        self.assertEqual(code, 0, report)
        self.assertEqual(
            [r['trade_date'] for r in
             self._tgt_rows('adaptive_candidate_daily')],
            ['2026-12-10'])
        self.assertEqual(
            {r['symbol'] for r in
             self._tgt_rows('adaptive_candidate_trades')},
            {'RELIANCE', 'INFY'})
        self.assertEqual(
            [r['position_id'] for r in
             self._tgt_rows('swing15k_shadow_positions')], ['p-new'])
        self.assertEqual(
            len(self._tgt_rows('dashboard_daily_summary')), 1)
        tables = report['targets']['db1']['tables']
        for name in ('manual_trade_journal',
                     'paper_manual_trigger_audit',
                     'paper_demo_trades', 'index_ohlcv'):
            self.assertEqual(len(self._tgt_rows(name)), 0, name)
            self.assertEqual(tables[name]['written'], 0, name)
            self.assertTrue(tables[name]['reason'], name)
        # Idempotent rerun: same rows, no duplicates.
        self._run()
        self.assertEqual(
            len(self._tgt_rows('adaptive_candidate_trades')), 2)

    # -- target identity (fingerprint, self/duplicate refusal) -------------
    def test_host_fingerprint_stable_and_leaks_nothing(self):
        fp = dds.host_fingerprint(
            'libsql://user:tok-secret@DB1.Example:8443/path?q=1')
        self.assertEqual(len(fp), 12)
        self.assertTrue(all(ch in '0123456789abcdef' for ch in fp))
        # Same physical DB, different spelling: same fingerprint.
        self.assertEqual(fp, dds.host_fingerprint(
            'https://db1.example/other'))
        self.assertEqual(fp, dds.host_fingerprint('db1.example'))
        # Different DB: different fingerprint.
        self.assertNotEqual(fp, dds.host_fingerprint(
            'libsql://db3.example'))
        # Neither host nor token material is in the fingerprint.
        self.assertNotIn('db1', fp)
        self.assertNotIn('tok-secret', fp)
        # Unidentifiable URLs fail closed (None), never a guess.
        for bad in ('', None, 'libsql://', 'libsql://exa mple',
                    'https://'):
            self.assertIsNone(dds.host_fingerprint(bad), bad)

    def test_self_sync_refused_by_fingerprint_not_spelling(self):
        # Source and db1 target are one physical DB spelled two
        # ways (scheme/case/port/path/token all differ): the old
        # exact-string check would have synced DB2 into itself.
        env = {'TURSO_DATABASE_URL':
                   'https://DB1.Example:443/some/path',
               'TURSO_SYNC_TARGET_URL':
                   'libsql://user:tok-secret@db1.example',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-secret-2'}
        report, code = self._run(env=env)
        self.assertEqual(code, 1)
        self.assertEqual(report['status'], 'failed')
        self.assertIn('self-sync', report['error'])
        self.assertIn('db1', report['error'])
        self.assertEqual(self.target.batches, 0)
        blob = json.dumps(report)
        self.assertNotIn('db1.example', blob)
        self.assertNotIn('tok-secret', blob)
        # TursoStore itself also refuses same-host source/target.
        with self.assertRaises(ValueError):
            dds.TursoStore(
                env_overrides={
                    'TURSO_DATABASE_URL': 'https://same.example',
                    'TURSO_AUTH_TOKEN': 'x'},
                source_url='libsql://same.example')

    def test_duplicate_targets_refused(self):
        # db1 and db3 labels pointing at one physical DB: writing
        # both would duplicate the copy and the report would claim
        # two databases were covered when only one was.
        env = {'TURSO_DATABASE_URL': 'libsql://src.example',
               'TURSO_SYNC_TARGET_URL': 'libsql://same.example',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-one',
               'TURSO_SYNC_TARGET2_URL': 'https://SAME.example:443',
               'TURSO_SYNC_TARGET2_AUTH_TOKEN': 'tok-two'}
        report, code = self._run(
            env=env,
            targets=[('db1', self.target),
                     ('db3', BatchOnlyTarget(self.tgt_conn))])
        self.assertEqual(code, 1)
        self.assertIn('same database', report['error'])
        self.assertIn('db1', report['error'])
        self.assertIn('db3', report['error'])
        self.assertEqual(self.target.batches, 0)
        blob = json.dumps(report)
        self.assertNotIn('same.example', blob)
        self.assertNotIn('tok-one', blob)
        self.assertNotIn('tok-two', blob)

    def test_unidentifiable_target_host_refused(self):
        env = {'TURSO_DATABASE_URL': 'libsql://src.example',
               'TURSO_SYNC_TARGET_URL': 'libsql://',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok'}
        report, code = self._run(env=env)
        self.assertEqual(code, 1)
        self.assertIn('no valid host', report['error'])
        self.assertEqual(self.target.batches, 0)

    def test_report_and_summary_carry_fingerprints_only(self):
        env = {'TURSO_DATABASE_URL': 'libsql://src.example',
               'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
               'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-db1',
               'TURSO_SYNC_TARGET2_URL': 'libsql://db3.example',
               'TURSO_SYNC_TARGET2_AUTH_TOKEN': 'tok-db3'}
        report, code = self._run(
            env=env,
            targets=[('db1', self.target),
                     ('db3', BatchOnlyTarget(self.tgt_conn))])
        self.assertEqual(code, 0, report)
        src_fp = dds.host_fingerprint('libsql://src.example')
        db1_fp = dds.host_fingerprint('libsql://db1.example')
        db3_fp = dds.host_fingerprint('libsql://db3.example')
        self.assertEqual(len({src_fp, db1_fp, db3_fp}), 3)
        self.assertEqual(report['source_fingerprint'], src_fp)
        self.assertEqual(
            report['targets']['db1']['target_fingerprint'], db1_fp)
        self.assertEqual(
            report['targets']['db3']['target_fingerprint'], db3_fp)
        summary = report['summary']
        self.assertEqual(summary['source_fingerprint'], src_fp)
        self.assertEqual(
            summary['targets']['db1']['target_fingerprint'], db1_fp)
        self.assertEqual(
            summary['targets']['db3']['target_fingerprint'], db3_fp)
        blob = json.dumps(report)
        for secret in ('src.example', 'db1.example', 'db3.example',
                       'tok-db1', 'tok-db3'):
            self.assertNotIn(secret, blob)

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
