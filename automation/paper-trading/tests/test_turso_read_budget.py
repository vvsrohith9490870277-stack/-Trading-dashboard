"""Turso read budget (fix/turso-read-budget, approved 30 Nov 2026 18:31 IST).

Turso bills every row a statement scans, so the supervisor's periodic
reads must be index seeks over a bounded range and run no more often
than they are needed. These tests pin, per consumer:

  * the additive indexes (schema.sql / render_schema.sql /
    read_budget_indexes) and that render_state.migrate creates them
    without ever failing the boot;
  * EXPLAIN QUERY PLAN of the hot statements: no SCAN of a big table,
    no temp B-tree sort of a whole namespace;
  * the frequency policies (health refresh 5 min in market hours, 30 min
    otherwise; support agent every 30 min; the scheduler's job-state
    cache refreshed after each job and every 10 min);
  * the rows-read counter and the 8M/day WARN event.

Local SQLite only: no Turso, no Fyers, no network, no credentials.
"""
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import read_budget_indexes as rbi
import render_state as rs

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'
BIG = ('paper_events', 'paper_runs', 'paper_quote_audit', 'paper_decisions',
       'paper_fills', 'paper_job_runs', 'render_job_runs',
       'paper_price_bands', 'paper_signals')


def engine_conn():
    """In-memory SQLite with the engine schema.sql and render schema."""
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.executescript((ROOT / 'schema.sql').read_text())
    c.executescript((ROOT / 'render_schema.sql').read_text())
    return c


def plan(conn, sql, args=()):
    return [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, args)]


class PlanAssertions:
    def assert_indexed(self, conn, sql, args=(), index=None):
        lines = plan(conn, sql, args)
        msg = sql + '\n' + '\n'.join(lines)
        for line in lines:
            for t in BIG:
                self.assertFalse(line.startswith('SCAN ' + t), msg)
        if index:
            self.assertTrue(any(index in l for l in lines), msg)
        return lines


class RecordingStore:
    """Wraps a SqliteStore and records every statement."""

    def __init__(self, inner):
        self.inner = inner
        self.sql = []

    def execute(self, sql, args=()):
        self.sql.append((sql, tuple(args)))
        return self.inner.execute(sql, args)

    def execute_many(self, statements):
        return self.inner.execute_many(statements)

    def read_count(self):
        return self.inner.read_count()


def _store(tmp, engine=True):
    store = rs.SqliteStore(Path(tmp) / 'rb.sqlite')
    if engine:
        store.conn.executescript((ROOT / 'schema.sql').read_text())
    rs.migrate(store)
    return store


# ---------------------------------------------------------------------------
class IndexTests(unittest.TestCase):
    # Indexes on tables no schema file creates are the exception:
    # daily_ohlcv is created outside both schema files (sync/cutover
    # path), so listing its index there would break fresh-DB boot/init
    # (CREATE INDEX on a missing table raises). Its creation path is
    # ensure_read_indexes() via render_state.migrate(), retried on
    # every boot.
    SCHEMA_EXCEPTION_INDEXES = {'daily_ohlcv_symbol_trade_date_idx'}

    def test_every_helper_index_is_in_a_schema_file(self):
        text = (ROOT / 'schema.sql').read_text() + \
            (ROOT / 'render_schema.sql').read_text()
        for name, sql in rbi.READ_BUDGET_INDEXES:
            if name in self.SCHEMA_EXCEPTION_INDEXES:
                self.assertNotIn('CREATE INDEX IF NOT EXISTS ' + name,
                                 text, name)
                continue
            self.assertIn('CREATE INDEX IF NOT EXISTS ' + name, text, name)
            self.assertTrue(sql.startswith('CREATE INDEX IF NOT EXISTS'))

    def test_migrate_creates_indexes_on_engine_tables(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = rs.SqliteStore(Path(tmp) / 'a.sqlite')
            store.conn.executescript((ROOT / 'schema.sql').read_text())
            out = rs.migrate(store)
            names = {r['name'] for r in store.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            for name, _ in rbi.READ_BUDGET_INDEXES:
                if name == 'daily_ohlcv_symbol_trade_date_idx':
                    # schema.sql does not create daily_ohlcv (sync/cutover
                    # path), so migrate skips this one until the table exists.
                    continue
                self.assertIn(name, names)
            self.assertEqual(
                out['indexes']['skipped'],
                {'daily_ohlcv_symbol_trade_date_idx': 'missing_table'})
            store.close()

    def test_migrate_on_bare_db_skips_missing_tables_without_raising(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = rs.SqliteStore(Path(tmp) / 'b.sqlite')
            out = rs.migrate(store)
            self.assertIn('paper_job_runs_day_idx',
                          out['indexes']['created_or_present'])
            self.assertEqual(out['indexes']['skipped']['paper_events_type_idx'],
                             'missing_table')
            store.close()

    def test_index_failure_never_raises_or_leaks_message(self):
        class Blocked:
            def execute(self, sql, args=()):
                raise RuntimeError('SQL read operations are forbidden libsql://secret-host')
        out = rbi.ensure_read_indexes(Blocked())
        self.assertEqual(out['created_or_present'], [])
        self.assertTrue(all(v == 'RuntimeError' for v in out['skipped'].values()))
        self.assertNotIn('secret', json.dumps(out))


# ---------------------------------------------------------------------------
class DailyOhlcvTests(PlanAssertions, unittest.TestCase):
    """fix/turso-read-quota-daily-ohlcv: daily_ohlcv(symbol, trade_date).

    The table's PK is (trade_date, symbol), so the batched symbol-IN
    history query (engine.read_history) and the symbol-first lookups
    scan the whole table. The new index turns them into seeks.
    Local SQLite only: no Turso, no Fyers, no network, no credentials.
    """

    def _ohlcv_conn(self, symbols=200, days=250):
        c = sqlite3.connect(':memory:')
        c.execute('CREATE TABLE daily_ohlcv('
                  'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
                  ' open REAL, high REAL, low REAL, close REAL,'
                  ' volume INTEGER, turnover REAL, source TEXT,'
                  ' loaded_at TEXT, PRIMARY KEY(trade_date, symbol))')
        base = date(2025, 1, 1)
        rows = []
        for s in range(symbols):
            sym = 'SYM%03d-EQ' % s
            for d in range(days):
                day = (base + timedelta(days=d)).isoformat()
                rows.append((day, sym, 100.0, 101.0, 99.0, 100.5,
                             1000, 100500.0, 'TEST', '2025-01-01T10:00:00'))
        c.executemany('INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?,?,?,?)',
                      rows)
        c.execute('ANALYZE')
        c.commit()
        return c

    def _batch_history_sql(self, n):
        return ('SELECT symbol,trade_date,open,high,low,close,volume'
                ' FROM daily_ohlcv WHERE symbol IN ('
                + ','.join('?' * n)
                + ') AND trade_date<=? ORDER BY symbol,trade_date')

    def _index_sql(self):
        return dict(rbi.READ_BUDGET_INDEXES)[
            'daily_ohlcv_symbol_trade_date_idx']

    def test_index_is_registered(self):
        names = dict(rbi.READ_BUDGET_INDEXES)
        self.assertIn('daily_ohlcv_symbol_trade_date_idx', names)
        self.assertTrue(names['daily_ohlcv_symbol_trade_date_idx']
                        .startswith('CREATE INDEX IF NOT EXISTS'))
        self.assertIn('ON daily_ohlcv(symbol, trade_date)',
                      names['daily_ohlcv_symbol_trade_date_idx'])

    def test_migrate_creates_index_when_table_exists(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = rs.SqliteStore(Path(tmp) / 'c.sqlite')
            store.conn.execute('CREATE TABLE daily_ohlcv('
                               'trade_date TEXT NOT NULL,'
                               ' symbol TEXT NOT NULL,'
                               ' PRIMARY KEY(trade_date, symbol))')
            store.conn.commit()
            out = rs.migrate(store)
            self.assertIn('daily_ohlcv_symbol_trade_date_idx',
                          out['indexes']['created_or_present'])
            self.assertNotIn('daily_ohlcv_symbol_trade_date_idx',
                             out['indexes']['skipped'])
            store.close()

    def test_migrate_skips_index_when_table_missing(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = rs.SqliteStore(Path(tmp) / 'd.sqlite')
            out = rs.migrate(store)
            self.assertEqual(
                out['indexes']['skipped']
                ['daily_ohlcv_symbol_trade_date_idx'],
                'missing_table')
            store.close()

    def test_batched_history_uses_index_not_scan(self):
        c = self._ohlcv_conn()
        syms = ['SYM%03d-EQ' % s for s in range(25)]
        sql = self._batch_history_sql(25)
        before = plan(c, sql, syms + ['2025-09-01'])
        # No usable index: the planner range-scans the PK on
        # trade_date<=? (every row up to the target) and sorts.
        self.assertFalse(any('daily_ohlcv_symbol_trade_date_idx' in l
                             for l in before), before)
        self.assertTrue(any('TEMP B-TREE' in l for l in before), before)
        c.execute(self._index_sql())
        after = plan(c, sql, syms + ['2025-09-01'])
        self.assertTrue(any('daily_ohlcv_symbol_trade_date_idx' in l
                            for l in after), after)
        self.assertFalse(any(l.startswith('SCAN daily_ohlcv')
                             for l in after), after)
        self.assertFalse(any('TEMP B-TREE' in l for l in after), after)

    def test_coverage_and_point_lookup_use_index(self):
        c = self._ohlcv_conn()
        c.execute(self._index_sql())
        cov = plan(c, 'SELECT symbol,MAX(trade_date) AS dmax'
                      ' FROM daily_ohlcv GROUP BY symbol')
        self.assertTrue(any('daily_ohlcv_symbol_trade_date_idx' in l
                            for l in cov), cov)
        self.assertFalse(any(l == 'SCAN daily_ohlcv' for l in cov), cov)
        # A point lookup is already a 1-row seek on the PK
        # (trade_date, symbol); the new index is not needed there.
        pt = plan(c, 'SELECT close FROM daily_ohlcv'
                     ' WHERE symbol=? AND trade_date=?',
                  ('SYM000-EQ', '2025-06-01'))
        self.assertTrue(any('SEARCH daily_ohlcv USING INDEX' in l
                            for l in pt), pt)
        self.assertFalse(any(l.startswith('SCAN') for l in pt), pt)


    def test_coverage_seeks_use_symbol_index(self):
        # WP-52.3: sync/repair coverage is per-symbol seeks on
        # daily_ohlcv_symbol_trade_date_idx, not a GROUP BY symbol
        # scan of the whole index or a trade_date-range scan.
        import history_repair as hr
        c = self._ohlcv_conn()
        c.execute(self._index_sql())
        syms = ['SYM%03d-EQ' % s for s in range(50)]
        for agg in ('MIN', 'MAX'):
            args = []
            for sym in syms:
                args += [sym, sym]
            lines = plan(c, hr.extreme_sql(len(syms), agg), args)
            self.assertTrue(any(
                'SEARCH daily_ohlcv USING COVERING INDEX '
                'daily_ohlcv_symbol_trade_date_idx' in l
                for l in lines), lines)
            self.assertFalse(any(l.startswith('SCAN daily_ohlcv')
                                 for l in lines), lines)
        lines = plan(c, hr.presence_sql(len(syms)),
                     syms + ['2025-06-01', '2025-09-01'])
        self.assertTrue(any('daily_ohlcv_symbol_trade_date_idx' in l
                            for l in lines), lines)
        self.assertFalse(any(l.startswith('SCAN daily_ohlcv')
                             for l in lines), lines)
        # Snapshot probe: one PK-prefix seek on the target date.
        lines = plan(c, 'SELECT COUNT(*) n,SUM(close) sc,'
                        'SUM(volume) sv FROM daily_ohlcv '
                        'WHERE trade_date=?', ('2025-09-01',))
        self.assertTrue(any(l.startswith('SEARCH daily_ohlcv')
                            for l in lines), lines)
        self.assertFalse(any(l.startswith('SCAN daily_ohlcv')
                             for l in lines), lines)
        # The whole-index GROUP BY form must not come back.
        for name in ('engine.py', 'history_repair.py'):
            src = (ROOT / name).read_text()
            self.assertNotIn('FROM daily_ohlcv GROUP BY symbol', src,
                             name)


# ---------------------------------------------------------------------------
class HealthTests(PlanAssertions, unittest.TestCase):
    def test_last_quote_query_is_one_index_seek(self):
        import render_health as rh
        c = engine_conn()
        lines = self.assert_indexed(c, rh.LAST_QUOTE_SQL, (NS,),
                                    index='paper_events_type_idx')
        self.assertFalse(any('TEMP B-TREE' in l for l in lines), lines)

    def test_refresh_uses_the_indexed_quote_query(self):
        import render_health as rh
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordingStore(_store(tmp))
            rh.refresh_store_fields(store, NS, 'live', now=datetime(2026, 11, 30, 10, 0, tzinfo=IST))
            quote = [s for s, _ in store.sql if 'quote_batch_response' in s]
            self.assertEqual(quote, [rh.LAST_QUOTE_SQL])
            store.inner.close()

    def test_refresh_interval_5_min_in_market_hours_30_otherwise(self):
        import render_health as rh
        with mock.patch.dict(os.environ, {}, clear=False):
            os.environ.pop('RENDER_HEALTH_REFRESH_S', None)
            os.environ.pop('RENDER_HEALTH_OFFHOURS_REFRESH_S', None)
            mon = lambda h, m=0: datetime(2026, 11, 30, h, m, tzinfo=IST)
            self.assertEqual(rh.health_refresh_seconds(mon(10)), 300)
            self.assertEqual(rh.health_refresh_seconds(mon(9, 15)), 300)
            self.assertEqual(rh.health_refresh_seconds(mon(15, 29)), 300)
            self.assertEqual(rh.health_refresh_seconds(mon(15, 30)), 1800)
            self.assertEqual(rh.health_refresh_seconds(mon(9, 14)), 1800)
            self.assertEqual(rh.health_refresh_seconds(mon(22)), 1800)
            sat = datetime(2026, 11, 28, 11, 0, tzinfo=IST)
            self.assertEqual(rh.health_refresh_seconds(sat), 1800)
            # Env overrides still apply to each window.
            os.environ['RENDER_HEALTH_REFRESH_S'] = '120'
            os.environ['RENDER_HEALTH_OFFHOURS_REFRESH_S'] = '900'
            self.assertEqual(rh.health_refresh_seconds(mon(10)), 120)
            self.assertEqual(rh.health_refresh_seconds(mon(22)), 900)
            os.environ.pop('RENDER_HEALTH_REFRESH_S')
            os.environ.pop('RENDER_HEALTH_OFFHOURS_REFRESH_S')
            # No argument still works (callers that pass no clock).
            self.assertIn(rh.health_refresh_seconds(), (300, 1800))

    def test_supervisor_skips_refresh_inside_the_window(self):
        import render_app as ra
        import render_health as rh
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup._health_cache = rh.new_health_cache()
        sup._health_cache['refreshed_at'] = 1000.0
        with mock.patch.object(rh, 'health_refresh_seconds', return_value=1800), \
                mock.patch.object(ra.time, 'time', return_value=1000.0 + 1700), \
                mock.patch.object(rh, 'refresh_store_fields') as rf:
            sup._refresh_health_store()
            rf.assert_not_called()


# ---------------------------------------------------------------------------
class SchedulerTests(PlanAssertions, unittest.TestCase):
    def test_job_table_reads_are_day_bounded_index_seeks(self):
        import render_jobs as rj
        import render_full_schedule as rfs
        c = engine_conn()
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordingStore(_store(tmp, engine=False))
            rj.last_run_times(store, NS, since_day='2026-11-29')
            rj.open_breakers(store, NS, '2026-11-30')
            rfs.completed_jobs_today(store, NS, '2026-11-30')
            store.inner.close()
        self.assertEqual(len(store.sql), 4)
        for sql, args in store.sql:
            self.assert_indexed(c, sql, args, index='_day_idx')
        self.assertIn('2026-11-29', store.sql[0][1])

    def test_last_run_times_default_bound_is_yesterday(self):
        import render_jobs as rj
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp, engine=False)
            for day, fin in (('2026-11-20', '2026-11-20T03:30:00'),
                             ('2026-11-29', '2026-11-29T03:30:00'),
                             ('2026-11-30', '2026-11-30T03:30:00')):
                store.execute(
                    'INSERT INTO paper_job_runs(namespace,job,session_day,attempt,status,owner_id,'
                    'claimed_unix,lease_until_unix,finished_at) VALUES(?,?,?,?,?,?,?,?,?)',
                    (NS, 'scan' if day != '2026-11-20' else 'old', day, 1, 'ok', 'o', 0, 0, fin))
            out = rj.last_run_times(store, NS, now=datetime(2026, 11, 30, 10, 0, tzinfo=IST))
            self.assertEqual(set(out), {'scan'})
            self.assertEqual(out['scan'].date().isoformat(), '2026-11-30')
            store.close()

    def _sup(self, store):
        import render_app as ra
        import render_health as rh
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.namespace = NS
        sup.mode = 'live'
        sup.owner_id = 'render:h:1:1'
        sup.config = json.loads((ROOT / 'config.json').read_text())
        sup.lease_held = True
        sup.stopping = False
        sup.breakers = {}
        sup._job_thread = None
        sup._boot_actions_done = True
        sup._health_cache = rh.new_health_cache()
        sup.worker = None
        self.calls = []
        sup._job_runner = lambda job: (lambda name: self.calls.append(name) or {'exit_code': 0})
        return sup

    def _job_reads(self, store):
        return [s for s, _ in store.sql if 'job_runs' in s and s.lstrip().upper().startswith('SELECT')]

    def test_idle_ticks_use_the_cached_job_state_for_10_minutes(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordingStore(_store(tmp, engine=False))
            sup = self._sup(store)
            fri = lambda h, m: datetime(2026, 11, 20, h, m, tzinfo=IST)
            # 20:00 Friday: scan, EOD and the B08 evening catch-up
            # jobs done, every slot passed: idle.
            import render_jobs as rj
            for name in ('scan', 'eod', 'evening_action_digest',
                         'audit_export', 'surveillance_snapshot'):
                rj.run_job(store.inner, NS, name, '2026-11-20', owner_id='o',
                           runner=lambda n: {'exit_code': 0})
            sup._manage_jobs(now=fri(20, 0))
            first = len(self._job_reads(store))
            self.assertGreater(first, 0)
            for minute in range(1, 10):
                sup._manage_jobs(now=fri(20, minute))
            self.assertEqual(len(self._job_reads(store)), first)
            sup._manage_jobs(now=fri(20, 10))
            self.assertGreater(len(self._job_reads(store)), first)
            self.assertEqual(self.calls, [])
            store.inner.close()

    def test_due_job_is_rechecked_fresh_and_cache_dropped_after_it_runs(self):
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordingStore(_store(tmp, engine=False))
            sup = self._sup(store)
            fri = lambda h, m: datetime(2026, 11, 20, h, m, tzinfo=IST)
            sup._manage_jobs(now=fri(8, 16))   # preflight due at 08:15
            if sup._job_thread is not None:
                sup._job_thread.join(10)
            self.assertEqual(self.calls, ['preflight'])
            self.assertIsNone(sup._job_state_cache)
            # Another process completes the scan; the next due tick
            # re-reads before starting anything, so it is not re-run.
            import render_jobs as rj
            rj.run_job(store.inner, NS, 'scan', '2026-11-20', owner_id='o',
                       runner=lambda n: {'exit_code': 0})
            import render_full_schedule as rfs
            rfs.record_job_start(store.inner, NS, 'scan', '2026-11-20')
            rfs.record_job_finish(store.inner, NS, 'scan', '2026-11-20', 'ok') \
                if hasattr(rfs, 'record_job_finish') else None
            sup._manage_jobs(now=fri(8, 46))
            if sup._job_thread is not None:
                sup._job_thread.join(10)
            self.assertNotIn('scan', self.calls)
            store.inner.close()


# ---------------------------------------------------------------------------
class OutageTests(PlanAssertions, unittest.TestCase):
    def _engine(self, today):
        e = mock.MagicMock()
        e.NS = NS
        e.IST = IST
        e.CFG = {'worker_coverage_credit_seconds': 90, 'outage_min_monitor_coverage': 0.5,
                 'outage_lookback_sessions': 5}
        e.session = lambda d: (dtime(9, 15), dtime(15, 30)) if d.weekday() < 5 else ()
        e.now = lambda: datetime.combine(today, dtime(8, 0), tzinfo=IST)
        e.COMPLETED_CUTOFF = dtime(16, 0)
        e.js = json.dumps
        return e

    class DB:
        def __init__(self, conn):
            self.c = conn
            self.sql = []

        def query(self, sql, args=()):
            self.sql.append((sql, tuple(args)))
            return [dict(r) for r in self.c.execute(sql, args).fetchall()]

        def batch(self, stm):
            for sql, args in stm:
                self.c.execute(sql, args)

    def test_coverage_query_uses_time_range_not_substr(self):
        import automation as au
        c = engine_conn()
        db = self.DB(c)
        e = self._engine(date(2026, 11, 30))
        au.monitor_coverage(e, db, date(2026, 11, 27))
        sql, args = db.sql[-1]
        self.assertNotIn('substr', sql)
        self.assert_indexed(c, sql, args, index='paper_runs_ns_kind_at_idx')

    def test_past_sessions_are_checked_once(self):
        import automation as au
        c = engine_conn()
        db = self.DB(c)
        today = date(2026, 11, 30)
        e = self._engine(today)
        c.execute("INSERT INTO paper_scan_batches(namespace,bar_date,scanned_at,status,report_json) VALUES(?,?,?,?,?)",
                  (NS, '2026-11-20', '2026-11-20T08:50:00+05:30', 'ok', '{}'))
        with mock.patch.object(au.al, 'emit'):
            first = au.record_outages(e, db)
            self.assertTrue(first['checked_sessions'])
            n_first = len([s for s, _ in db.sql if 'paper_runs' in s])
            db.sql.clear()
            second = au.record_outages(e, db)
        self.assertEqual(second['checked_sessions'], [])
        self.assertEqual([s for s, _ in db.sql if 'paper_runs' in s], [])
        self.assertGreater(n_first, 0)
        # The outage rows themselves are unchanged by the skip.
        self.assertEqual(first['new_records'] and len(first['new_records']) > 0, True)
        self.assertEqual(second['new_records'], [])


# ---------------------------------------------------------------------------
class SupportMonitorTests(PlanAssertions, unittest.TestCase):
    def test_snapshot_queries_are_index_ranges_without_substr(self):
        import support_monitor as sm
        c = engine_conn()
        with tempfile.TemporaryDirectory() as tmp:
            store = RecordingStore(_store(tmp))
            now = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
            cfg = json.loads((ROOT / 'config.json').read_text())
            sm.fetch_snapshot(store, NS, NS, cfg, {}, now)
            store.inner.close()
        for sql, args in store.sql:
            self.assertNotIn('substr', sql)
            self.assert_indexed(c, sql, args)

    def test_snapshot_day_filter_matches_the_substr_rule(self):
        import support_monitor as sm
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            for i, at in enumerate(('2026-11-29T15:00:00+05:30', '2026-11-30T09:20:00+05:30',
                                    '2026-11-30T15:29:00+05:30', '2026-12-01T09:20:00+05:30')):
                store.execute('INSERT INTO paper_fills(namespace,strategy,symbol,side,qty,price,quote_at,filled_at,reason,signal_id,realized_pnl,cashflow)'
                              ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                              (NS, 1, 'ABB-EQ', 'BUY', 1, 10.0, at, at, 'r', 's%d' % i, 0, -10.0))
                store.execute('INSERT INTO paper_decisions(namespace,seq,correlation_id,decision_type,strategy,symbol,signal_id,cause,rule,execution_path,source_at,recorded_at,prev_hash,entry_hash,payload_json)'
                              ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',
                              (NS, i + 1, 'c%d' % i, 'EXIT', 7, 'ABB-EQ', 'x%d' % i, 'c', 'r', 'p', at, at, 'h', 'h', '{}'))
            now = datetime(2026, 11, 30, 11, 0, tzinfo=IST)
            cfg = json.loads((ROOT / 'config.json').read_text())
            snap, _ = sm.fetch_snapshot(store, NS, NS, cfg, {}, now)
            self.assertEqual(sorted(f['filled_at'] for f in snap['fills_without_decision']),
                             ['2026-11-30T09:20:00+05:30', '2026-11-30T15:29:00+05:30'])
            self.assertEqual(len(snap['s7_exit_decisions']), 2)
            store.close()


# ---------------------------------------------------------------------------
class SupportAgentTests(PlanAssertions, unittest.TestCase):
    def test_default_interval_is_30_minutes_and_trading_days_only(self):
        import support_agent_render as sar
        self.assertEqual(sar.DEFAULT_INTERVAL_S, 1800)
        self.assertEqual(sar.agent_interval_seconds({}), 1800)
        cfg = json.loads((ROOT / 'config.json').read_text())
        sat = datetime(2026, 11, 28, 11, 0, tzinfo=IST)
        self.assertFalse(sar.in_agent_window(cfg, sat))

    def test_bands_query_uses_the_trade_date_index(self):
        c = engine_conn()
        self.assert_indexed(c, 'SELECT * FROM paper_price_bands WHERE trade_date=?',
                            ('2026-11-30',), index='paper_price_bands_date_idx')

    def _seed(self, tdb, upto):
        import support_agent as sa
        prev = sa.GENESIS
        rows = []
        for seq in range(1, upto + 1):
            at = '2026-11-%02dT10:%02d:00+05:30' % (27 if seq < 4 else 30, seq)
            payload = {'price': 10.0, 'quantity': 1}
            body = {'namespace': NS, 'seq': seq, 'correlation_id': 'c%d' % seq, 'decision_type': 'ENTRY',
                    'strategy': 1, 'symbol': 'ABB-EQ', 'signal_id': 's%d' % seq, 'cause': 'x', 'rule': 'y',
                    'execution_path': 'LTP', 'source_at': at, 'recorded_at': at, 'payload': payload}
            import hashlib
            h = hashlib.sha256((prev + '\n' + sa._stable_json(body)).encode('utf8')).hexdigest()
            rows.append((NS, seq, 'c%d' % seq, 'ENTRY', 1, 'ABB-EQ', 's%d' % seq, 'x', 'y', 'LTP', at, at, prev, h, json.dumps(payload)))
            prev = h
        return rows

    def test_cached_detector_reads_are_incremental_and_results_identical(self):
        import support_agent as sa

        class TDB:
            def __init__(self):
                self.c = engine_conn()
                self.sql = []

            def query(self, sql, args=()):
                self.sql.append((sql, tuple(args)))
                return [dict(r) for r in self.c.execute(sql, args).fetchall()]

            def batch(self, stm):
                for sql, args in stm:
                    self.c.execute(sql, args)

        rows = self._seed(None, 6)
        ins = ('INSERT INTO paper_decisions(namespace,seq,correlation_id,decision_type,strategy,symbol,signal_id,cause,rule,execution_path,'
               'source_at,recorded_at,prev_hash,entry_hash,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)')
        ev = ('INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json)'
              ' VALUES(?,?,?,?,?,?,?,?,?,?)')
        cached, plain = TDB(), TDB()
        for t in (cached, plain):
            t.batch([(ins, r) for r in rows[:4]])
            t.batch([(ev, (NS, 'e1', 'r', '2026-11-30', '2026-11-30T09:16:00+05:30', '2026-11-30T09:16:00+05:30',
                           'monitor_completed', 'INFO', 'ok', '{}'))])
        store_c, store_p = sa.SupportStore(':memory:'), sa.SupportStore(':memory:')
        cache = sa.DetectorReadCache()
        day = '2026-11-30'
        out1 = sa.run_v3_production_detectors(store_c, NS, day, now_at=day + 'T10:30:00+05:30',
                                              trading_db=cached, read_cache=cache)
        sa.run_v3_production_detectors(store_p, NS, day, now_at=day + 'T10:30:00+05:30', trading_db=plain)
        # New decisions and events arrive; the second cached cycle reads only the tail.
        for t in (cached, plain):
            t.batch([(ins, r) for r in rows[4:]])
            t.batch([(ev, (NS, 'e2', 'r', day, day + 'T10:40:00+05:30', day + 'T10:40:00+05:30',
                           'monitor_completed', 'INFO', 'ok', '{}'))])
        cached.sql.clear()
        out2 = sa.run_v3_production_detectors(store_c, NS, day, now_at=day + 'T11:00:00+05:30',
                                              trading_db=cached, read_cache=cache)
        res_p = sa.run_v3_production_detectors(store_p, NS, day, now_at=day + 'T11:00:00+05:30', trading_db=plain)
        dec = [s for s, a in cached.sql if 'FROM paper_decisions' in s]
        self.assertTrue(dec)
        for s in dec:
            self.assertTrue('seq>?' in s.replace(' ', '') or 'recorded_at>=?' in s.replace(' ', ''), s)
        self.assertFalse(any('FROM paper_signals WHERE namespace=?' == s.strip()[-len('FROM paper_signals WHERE namespace=?'):]
                             for s, _ in cached.sql))
        strip = lambda out: sorted((r.get('detector'), r.get('correlation_id'), r.get('created')) for r in out['results'])
        self.assertEqual(strip(out2), strip(res_p))
        self.assertEqual(
            sorted((f['detector'], f['correlation_id'], f['status']) for f in sa.current_findings(store_c, NS, day)),
            sorted((f['detector'], f['correlation_id'], f['status']) for f in sa.current_findings(store_p, NS, day)))
        # A tampered old decision is still caught: the cache re-verifies the whole chain once per day.
        self.assertTrue(cache.full_verify_day(NS) == day)
        store_c.close()
        store_p.close()

    def test_render_agent_passes_a_persistent_read_cache(self):
        import support_agent_render as sar
        agent = sar.Agent(mock.MagicMock(), NS, {})
        self.assertIsNotNone(agent.read_cache)
        cfg = json.loads((ROOT / 'config.json').read_text())
        agent.config = cfg
        agent._tables_ensured = True
        with mock.patch.object(sar.sa, 'run_v3_production_detectors', return_value={'results': []}) as run:
            agent.cycle(now=datetime(2026, 11, 30, 11, 0, tzinfo=IST))
        self.assertIs(run.call_args.kwargs['read_cache'], agent.read_cache)


# ---------------------------------------------------------------------------
class RowsReadCounterTests(unittest.TestCase):
    def _resp(self, results):
        r = mock.MagicMock()
        r.status_code = 200
        r.json.return_value = {'results': results}
        return r

    def test_turso_rows_read_from_responses(self):
        session = mock.MagicMock()
        ok = lambda rows_read: {'type': 'ok', 'response': {'type': 'execute', 'result': {
            'cols': [{'name': 'n'}], 'rows': [[{'type': 'integer', 'value': '1'}]], 'rows_read': rows_read}}}
        session.post.return_value = self._resp([ok(1234), {'type': 'ok', 'response': {'type': 'close'}}])
        store = rs.TursoHttpStore('libsql://example.invalid', 'tok', session=session)
        store.execute('SELECT 1 AS n')
        store.execute('SELECT 1 AS n')
        self.assertEqual(store.rows_read_total(), 2468)
        self.assertEqual(store.rows_read_source(), 'turso_response_rows_read')
        self.assertEqual(store.read_count(), 2)

    def test_proxy_when_rows_read_is_absent(self):
        session = mock.MagicMock()
        session.post.return_value = self._resp([
            {'type': 'ok', 'response': {'type': 'execute', 'result': {'cols': [], 'rows': []}}},
            {'type': 'ok', 'response': {'type': 'close'}}])
        store = rs.TursoHttpStore('libsql://example.invalid', 'tok', session=session)
        store.execute('SELECT 1')
        self.assertEqual(store.rows_read_source(), 'query_count_proxy')
        self.assertEqual(store.rows_read_total(), 1)

    def test_health_exposes_rows_read_and_warns_once_over_8m(self):
        import render_health as rh
        import read_budget as rb
        with tempfile.TemporaryDirectory() as tmp:
            store = _store(tmp)
            meter = rb.ReadMeter(store, NS, warn_rows=8_000_000)
            now = datetime(2026, 11, 30, 12, 0, tzinfo=IST)
            store.rows_read_total = lambda: 7_000_000
            store.rows_read_source = lambda: 'turso_response_rows_read'
            f = meter.sample(now)
            self.assertEqual(f['rows_read_today'], 7_000_000)
            self.assertEqual(f['rows_read_source'], 'turso_response_rows_read')
            self.assertFalse(f['over_budget'])
            store.rows_read_total = lambda: 8_500_000
            f = meter.sample(now + timedelta(minutes=5))
            self.assertTrue(f['over_budget'])
            meter.sample(now + timedelta(minutes=10))
            warns = store.execute("SELECT severity, data_json FROM paper_events WHERE namespace=? AND event_type='turso_read_budget_exceeded'", (NS,))
            self.assertEqual(len(warns), 1)
            self.assertEqual(warns[0]['severity'], 'WARN')
            self.assertEqual(json.loads(warns[0]['data_json'])['rows_read_today'], 8_500_000)
            # The day total survives a restart (persisted in paper_runtime_kv).
            meter2 = rb.ReadMeter(store, NS, warn_rows=8_000_000)
            store.rows_read_total = lambda: 100
            f = meter2.sample(now + timedelta(minutes=15))
            self.assertEqual(f['rows_read_today'], 8_500_100)
            # A standby supervisor (no lease) never writes.
            standby = rb.ReadMeter(store, NS, warn_rows=1)
            before = store.execute('SELECT COUNT(*) AS n FROM paper_events')[0]['n']
            standby.sample(now + timedelta(minutes=20), persist=False)
            self.assertEqual(store.execute('SELECT COUNT(*) AS n FROM paper_events')[0]['n'], before)
            # A new IST day starts from zero.
            f = meter2.sample(datetime(2026, 12, 1, 9, 0, tzinfo=IST))
            self.assertEqual(f['rows_read_today'], 0)
            store.close()


if __name__ == '__main__':
    unittest.main()
