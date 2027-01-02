"""B27 DB2 read burn (2 Jan 2027): index ensure + hot-read seeks.

Causes pinned here (Trading Bot EQP on a055aa7, DB2 25.47M reads in
the period, Dec 27-28M/day, free quota 500M/month):
 1. daily_ohlcv_symbol_trade_date_idx probably never built: building
    it scans ~430K rows, past the store's 10 s HTTP timeout, and the
    failure was swallowed. Every scan bar-snapshot build (63 chunks
    of 11 symbols) then scanned the table per chunk (~27M rows).
 2. Qualifier index sat in GATE_G3_DEFERRED, never created: exit-plan
    reverse-walked ~150K qualifier rows per dashboard call.
 3. untradeable substr(observed_at,1,10)=? defeated indexes:
    1.2-1.5M rows/day of full quote-audit scans.
 4. ledger events view scanned ~400K paper_events twice per call
    (JS side: tests/read-budget.test.js).
 5. support consume_checkpoint walked every event of the namespace
    (~400K) and sorted, every cycle.

Local SQLite only: no Turso, no network, no credentials.
"""
import io
import json
import sqlite3
import sys
import unittest
from contextlib import redirect_stderr
from datetime import date, datetime, time as dtime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(HERE))

import read_budget_indexes as rbi
import render_health as rh
import render_state as rs
import untradeable as ut

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'


def engine_conn():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.executescript((ROOT / 'schema.sql').read_text())
    c.executescript((ROOT / 'render_schema.sql').read_text())
    return c


def plan(conn, sql, args=()):
    return [r[3] for r in conn.execute('EXPLAIN QUERY PLAN ' + sql, args)]


class FakeDB:
    """db.query/batch over a sqlite connection, recording statements."""

    def __init__(self, conn):
        self.c = conn
        self.sql = []

    def query(self, sql, args=()):
        self.sql.append((sql, tuple(args)))
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def batch(self, stm):
        for sql, args in stm:
            self.c.execute(sql, args)
        self.c.commit()

    def positions(self):
        return []


class EnsureIndexesTests(unittest.TestCase):
    def test_qualifier_and_events_recorded_indexes_are_ensured(self):
        names = dict(rbi.READ_BUDGET_INDEXES)
        self.assertIn(
            'paper_qualifier_states_ns_strategy_symbol_bar_idx', names)
        self.assertIn('ON paper_qualifier_states'
                      '(namespace,strategy,symbol,bar_date)',
                      names['paper_qualifier_states_ns_strategy_symbol_bar_idx'])
        self.assertIn('paper_events_ns_recorded_idx', names)
        self.assertIn('ON paper_events(namespace,recorded_at,event_id)',
                      names['paper_events_ns_recorded_idx'])
        # Gate G3 opened: nothing is deferred any more.
        self.assertEqual(rbi.GATE_G3_DEFERRED_INDEXES, ())
        schema = (ROOT / 'schema.sql').read_text()
        for name in ('paper_qualifier_states_ns_strategy_symbol_bar_idx',
                     'paper_events_ns_recorded_idx'):
            self.assertIn('CREATE INDEX IF NOT EXISTS ' + name, schema)

    def test_ddl_uses_60s_timeout_and_one_bounded_retry(self):
        calls = []

        class Flaky:
            def execute(self, sql, args=(), timeout=None):
                calls.append((sql, timeout))
                if len(calls) == 1:
                    raise TimeoutError('ddl timed out')
                return []

        out = rbi.ensure_read_indexes(Flaky())
        self.assertEqual(out['skipped'], {})
        self.assertEqual(len(out['created_or_present']),
                         len(rbi.READ_BUDGET_INDEXES))
        # First index: 2 attempts, both with the 60 s DDL ceiling.
        self.assertEqual(calls[0][1], 60)
        self.assertEqual(calls[1], calls[0])
        self.assertTrue(all(t == rbi.DDL_TIMEOUT_SECONDS
                            for _, t in calls))
        self.assertEqual(rbi.DDL_TIMEOUT_SECONDS, 60)
        self.assertEqual(len(calls), len(rbi.READ_BUDGET_INDEXES) + 1)

    def test_skipped_index_is_logged_by_name_and_error_class_only(self):
        class Blocked:
            def execute(self, sql, args=(), timeout=None):
                raise RuntimeError(
                    'blocked libsql://secret-host token=secret')

        buf = io.StringIO()
        with redirect_stderr(buf):
            out = rbi.ensure_read_indexes(Blocked())
        log = buf.getvalue()
        self.assertEqual(out['created_or_present'], [])
        self.assertTrue(all(v == 'RuntimeError'
                            for v in out['skipped'].values()))
        for name, _ in rbi.READ_BUDGET_INDEXES:
            self.assertIn('read_index_skipped name=%s error=RuntimeError'
                          % name, log)
        self.assertNotIn('secret', log)
        self.assertNotIn('secret', json.dumps(out))
        # Kept for /health.
        self.assertEqual(rbi.last_ensure_result()['skipped'],
                         out['skipped'])

    def test_missing_table_is_not_retried(self):
        calls = []

        class Missing:
            def execute(self, sql, args=(), timeout=None):
                calls.append(sql)
                raise RuntimeError('no such table: daily_ohlcv')

        with redirect_stderr(io.StringIO()):
            out = rbi.ensure_read_indexes(Missing())
        self.assertEqual(len(calls), len(rbi.READ_BUDGET_INDEXES))
        self.assertTrue(all(v == 'missing_table'
                            for v in out['skipped'].values()))

    def test_total_budget_caps_boot_stall_and_skips_rest(self):
        # B27 rework (blocking): ensure runs in migrate() before the
        # HTTP server binds; 15 indexes x 2 x 60 s = 1800 s worst
        # case. A store that always times out (fake clock advanced by
        # each statement timeout, i.e. fake sleep) must return within
        # ENSURE_TOTAL_BUDGET_SECONDS with the rest skipped
        # budget_exhausted, and migrate/boot continues (no raise).
        self.assertEqual(rbi.ENSURE_TOTAL_BUDGET_SECONDS, 120)
        now = [0.0]
        calls = []

        class Slow:
            def execute(self, sql, args=(), timeout=None):
                calls.append(timeout)
                now[0] += timeout  # statement burns its whole ceiling
                raise TimeoutError('ddl timed out')

        with redirect_stderr(io.StringIO()):
            out = rbi.ensure_read_indexes(Slow(), clock=lambda: now[0])
        self.assertLessEqual(now[0], rbi.ENSURE_TOTAL_BUDGET_SECONDS)
        self.assertEqual(calls, [60, 60])  # one index, one retry, done
        self.assertEqual(out['created_or_present'], [])
        names = [n for n, _ in rbi.READ_BUDGET_INDEXES]
        self.assertEqual(out['skipped'][names[0]], 'TimeoutError')
        for name in names[1:]:
            self.assertEqual(out['skipped'][name], 'budget_exhausted')
        self.assertEqual(rbi.last_ensure_result()['skipped'],
                         out['skipped'])

    def test_statement_timeout_clamped_to_budget_remaining(self):
        now = [0.0]
        calls = []

        class Slow:
            def execute(self, sql, args=(), timeout=None):
                calls.append(timeout)
                now[0] += timeout
                raise TimeoutError('ddl timed out')

        with redirect_stderr(io.StringIO()):
            rbi.ensure_read_indexes(Slow(), budget=90,
                                    clock=lambda: now[0])
        # min(60, remaining): 60 then only 30 left for the retry.
        self.assertEqual(calls, [60, 30])
        self.assertEqual(now[0], 90)

    def test_fast_sql_error_is_never_retried(self):
        calls = []

        class Fast:
            def execute(self, sql, args=(), timeout=None):
                calls.append(sql)
                raise RuntimeError('turso_error:syntax error')

        with redirect_stderr(io.StringIO()):
            out = rbi.ensure_read_indexes(Fast())
        self.assertEqual(len(calls), len(rbi.READ_BUDGET_INDEXES))
        self.assertTrue(all(v == 'RuntimeError'
                            for v in out['skipped'].values()))

    def test_connection_error_is_retried_once(self):
        calls = []

        class FlakyConn:
            def execute(self, sql, args=(), timeout=None):
                calls.append(sql)
                if len(calls) == 1:
                    raise ConnectionError('reset')
                return []

        out = rbi.ensure_read_indexes(FlakyConn())
        self.assertEqual(out['skipped'], {})
        self.assertEqual(len(calls), len(rbi.READ_BUDGET_INDEXES) + 1)

    def test_ensure_is_idempotent_on_real_sqlite(self):
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            store = rs.SqliteStore(Path(tmp) / 'b27.sqlite')
            store.conn.executescript((ROOT / 'schema.sql').read_text())
            store.conn.execute(
                'CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL,'
                ' symbol TEXT NOT NULL, PRIMARY KEY(trade_date,symbol))')
            store.conn.commit()
            first = rs.migrate(store)
            second = rs.migrate(store)
            self.assertEqual(first['indexes']['skipped'], {})
            self.assertEqual(second['indexes'], first['indexes'])
            store.close()

    def test_turso_store_timeout_override_reaches_http(self):
        session = mock.MagicMock()
        resp = mock.MagicMock()
        resp.status_code = 200
        resp.json.return_value = {'results': [
            {'type': 'ok', 'response': {'type': 'execute', 'result': {
                'cols': [], 'rows': []}}},
            {'type': 'ok', 'response': {'type': 'close'}}]}
        session.post.return_value = resp
        store = rs.TursoHttpStore('libsql://example.invalid', 'tok',
                                  session=session)
        store.execute('CREATE INDEX IF NOT EXISTS x ON t(a)', timeout=60)
        self.assertEqual(session.post.call_args.kwargs['timeout'], 60)
        store.execute('SELECT 1')
        self.assertEqual(session.post.call_args.kwargs['timeout'], 10)


class HealthIndexesTests(unittest.TestCase):
    def _snap(self, indexes):
        return rh.build_snapshot(
            mode='live', namespace=NS, active_runner='render',
            lease_held=True, lease=None,
            worker={'state': 'running'}, jobs={}, uptime_seconds=1,
            memory_mb=10, indexes=indexes)

    def test_health_reports_indexes_ok_and_skipped(self):
        snap = self._snap({'created_or_present': ['a_idx', 'b_idx'],
                           'skipped': {}})
        self.assertIs(snap['indexes_ok'], True)
        self.assertEqual(snap['indexes_skipped'], {})
        self.assertEqual(snap['indexes_created_or_present'],
                         ['a_idx', 'b_idx'])
        snap = self._snap({'created_or_present': ['a_idx'],
                           'skipped': {'daily_ohlcv_symbol_trade_date_idx':
                                       'TimeoutError'}})
        self.assertIs(snap['indexes_ok'], False)
        self.assertEqual(
            snap['indexes_skipped'],
            {'daily_ohlcv_symbol_trade_date_idx': 'TimeoutError'})

    def test_health_indexes_unknown_before_ensure_runs(self):
        snap = self._snap(None)
        self.assertIsNone(snap['indexes_ok'])
        self.assertEqual(snap['indexes_skipped'], {})


class DailyOhlcvSeekTests(unittest.TestCase):
    """Cause 1: bar_snapshot chunk read (engine.py chunk query)."""

    SQL = ('SELECT symbol,trade_date,open,high,low,close,volume'
           ' FROM daily_ohlcv WHERE symbol IN ('
           + ','.join('?' * 11)
           + ') AND trade_date<=? ORDER BY symbol,trade_date')

    def _conn(self):
        c = sqlite3.connect(':memory:')
        c.execute('CREATE TABLE daily_ohlcv('
                  'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
                  ' open REAL, high REAL, low REAL, close REAL,'
                  ' volume INTEGER, PRIMARY KEY(trade_date, symbol))')
        base = date(2025, 1, 1)
        c.executemany(
            'INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?)',
            [((base + timedelta(days=d)).isoformat(), 'SYM%03d-EQ' % s,
              100.0, 101.0, 99.0, 100.5, 1000)
             for s in range(100) for d in range(250)])
        c.execute('ANALYZE')
        c.commit()
        return c

    def test_chunk_read_seeks_symbol_index_no_scan(self):
        c = self._conn()
        args = ['SYM%03d-EQ' % s for s in range(11)] + ['2025-09-01']
        before = plan(c, self.SQL, args)
        self.assertFalse(any('daily_ohlcv_symbol_trade_date_idx' in l
                             for l in before), before)
        c.execute(dict(rbi.READ_BUDGET_INDEXES)
                  ['daily_ohlcv_symbol_trade_date_idx'])
        after = plan(c, self.SQL, args)
        self.assertTrue(any(
            'SEARCH daily_ohlcv USING INDEX '
            'daily_ohlcv_symbol_trade_date_idx' in l for l in after),
            after)
        self.assertFalse(any(l.startswith('SCAN daily_ohlcv')
                             for l in after), after)
        self.assertFalse(any('TEMP B-TREE' in l for l in after), after)


class QualifierSeekTests(unittest.TestCase):
    """Cause 2: exit-plan latest qualifier per held pair."""

    SQL = ('SELECT q.strategy,q.symbol,q.bar_date,q.scanned_at,'
           'q.checklist_json FROM json_each(?) p CROSS JOIN '
           'paper_qualifier_states q ON q.rowid=(SELECT m.rowid FROM '
           'paper_qualifier_states m WHERE m.namespace=? AND '
           'm.strategy=CAST(json_extract(p.value,\'$[0]\') AS INTEGER) '
           'AND m.symbol=json_extract(p.value,\'$[1]\') '
           'ORDER BY m.bar_date DESC LIMIT 1) LIMIT ?')
    ARGS = ('[[2,"SYM1-EQ"],[3,"SYM2-EQ"]]', NS, 2)

    def test_latest_qualifier_seeks_index_no_reverse_walk(self):
        c = engine_conn()
        c.execute('DROP INDEX IF EXISTS '
                  'paper_qualifier_states_ns_strategy_symbol_bar_idx')
        base = date(2020, 1, 1)
        c.executemany(
            'INSERT OR IGNORE INTO paper_qualifier_states(namespace,'
            'bar_date,strategy,symbol,qualified,checklist_json,'
            'plan_json,scanned_at) VALUES(?,?,?,?,1,\'{}\',\'{}\',?)',
            [(NS, (base + timedelta(days=i // 50)).isoformat(),
              1 + (i % 7), 'SYM%d-EQ' % (i % 50),
              '2026-12-01T10:00:00+05:30') for i in range(5000)])
        c.execute('ANALYZE')
        c.commit()
        before = plan(c, self.SQL, self.ARGS)
        self.assertTrue(any('ANY(bar_date)' in l for l in before),
                        before)
        c.execute(dict(rbi.READ_BUDGET_INDEXES)
                  ['paper_qualifier_states_ns_strategy_symbol_bar_idx'])
        after = plan(c, self.SQL, self.ARGS)
        self.assertTrue(any(
            'SEARCH m USING COVERING INDEX '
            'paper_qualifier_states_ns_strategy_symbol_bar_idx '
            '(namespace=? AND strategy=? AND symbol=?)' in l
            for l in after), after)
        self.assertFalse(any('ANY(bar_date)' in l for l in after),
                         after)
        self.assertFalse(any(
            l.startswith('SCAN paper_qualifier_states') for l in after),
            after)


class UntradeableBatchTests(unittest.TestCase):
    """Cause 3: range bounds + one batch query."""

    def _conn(self):
        c = engine_conn()
        rows = []
        # Wed 2026-11-11: 3 companions accepted, watched symbol missing.
        for sym in ('TCS-EQ', 'INFY-EQ', 'HDFCBANK-EQ'):
            for hh in ('09:20:00', '10:20:00', '15:20:00'):
                rows.append((NS, sym, '2026-11-11T%s+05:30' % hh, 1))
        rows.append((NS, 'RELIANCE-EQ',
                     '2026-11-11T10:20:00+05:30', 0))
        # Boundary rows: last instant of prev day / first of next day.
        rows.append((NS, 'RELIANCE-EQ',
                     '2026-11-10T23:59:59+05:30', 1))
        rows.append((NS, 'RELIANCE-EQ',
                     '2026-11-12T00:00:00+05:30', 1))
        # Thu 2026-11-12: outage day (1 accepted symbol only).
        rows.append((NS, 'TCS-EQ', '2026-11-12T09:20:00+05:30', 1))
        rows.append((NS, 'INFY-EQ', '2026-11-12T09:20:00+05:30', 0))
        c.executemany(
            'INSERT INTO paper_quote_audit(namespace,symbol,'
            'observed_at,quote_at,price,accepted,reason) '
            'VALUES(?,?,?, ?,100,?,?)',
            [(ns, sym, at, at, acc, 'ok' if acc else 'stale')
             for ns, sym, at, acc in rows])
        c.execute('ANALYZE')
        c.commit()
        return c

    def test_batch_query_is_one_range_seek_no_scan(self):
        c = self._conn()
        db = FakeDB(c)
        out = ut._quote_sessions(db, NS, date(2026, 11, 11),
                                 date(2026, 11, 12))
        self.assertEqual(len(db.sql), 1)
        sql, args = db.sql[0]
        self.assertIn('observed_at>=?', sql)
        self.assertIn('observed_at<?', sql)
        self.assertNotIn('substr(observed_at,1,10)=?', sql)
        self.assertEqual(args, (NS, '2026-11-11T00:00:00+05:30',
                                '2026-11-13T00:00:00+05:30'))
        lines = plan(c, sql, args)
        self.assertTrue(any(
            l.startswith('SEARCH paper_quote_audit USING')
            and 'paper_quote_audit_ns_observed_idx' in l
            for l in lines), lines)
        self.assertFalse(any(l.startswith('SCAN paper_quote_audit')
                             for l in lines), lines)
        # Semantics: Wed usable, watched symbol not accepted that day
        # (boundary accepted rows belong to Tue/Thu); Thu outage.
        self.assertEqual(out['2026-11-11']['accepted_symbols'],
                         {'TCS-EQ', 'INFY-EQ', 'HDFCBANK-EQ'})
        self.assertTrue(out['2026-11-11']['monitor_ran'])
        self.assertEqual(out['2026-11-12']['accepted_symbols'],
                         {'TCS-EQ', 'RELIANCE-EQ'})

    def test_day_bounds_are_ist_half_open(self):
        self.assertEqual(
            ut._day_bounds('2026-11-11'),
            ('2026-11-11T00:00:00+05:30',
             '2026-11-12T00:00:00+05:30'))

    def test_evaluate_session_uses_one_quote_audit_query(self):
        c = self._conn()
        db = FakeDB(c)
        # Watched: pending BUY for the missing symbol since Tue.
        c.execute(
            "INSERT INTO paper_signals(id,namespace,strategy,symbol,"
            "bar_date,side,status,reason,created_at,eligible_date) "
            "VALUES('s1',?,1,'RELIANCE-EQ','2026-11-10','BUY',"
            "'pending','r','2026-11-10T16:00:00+05:30','2026-11-11')",
            (NS,))
        c.commit()
        e = mock.MagicMock()
        e.NS = NS
        e.session = lambda d: ((dtime(9, 15), dtime(15, 30))
                               if d.weekday() < 5 else ())
        e.now = lambda: datetime(2026, 11, 11, 16, 10, tzinfo=IST)
        with mock.patch.object(ut.al, 'emit'):
            out = ut.evaluate_session(e, db, '2026-11-11')
        quote_sql = [s for s, _ in db.sql if 'paper_quote_audit' in s]
        self.assertEqual(len(quote_sql), 1, quote_sql)
        self.assertEqual(out['warnings'], ['RELIANCE-EQ'])
        self.assertEqual(out['outage_sessions'], [])


class ConsumeCheckpointSeekTests(unittest.TestCase):
    """Cause 5: support consume_checkpoint recorded_at seek."""

    def test_checkpoint_query_seeks_ns_recorded_index(self):
        import support_agent as sa
        c = engine_conn()
        # support tables come from support_agent's own schema path;
        # create just the checkpoint table the query path touches.
        c.execute('CREATE TABLE IF NOT EXISTS support_checkpoints('
                  'namespace TEXT PRIMARY KEY,last_recorded_at TEXT,'
                  'last_event_id TEXT,last_decision_seq INTEGER,'
                  'updated_at TEXT)')
        base = date(2026, 11, 1)
        c.executemany(
            'INSERT INTO paper_events(namespace,event_id,run_id,'
            'session_day,source_at,recorded_at,event_type,severity,'
            'outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            [(NS, 'e%05d' % i, 'r',
              (base + timedelta(days=i % 28)).isoformat(),
              '2026-11-%02dT10:00:00+00:00' % (i % 28 + 1),
              '2026-11-%02dT10:00:00+00:00' % (i % 28 + 1),
              'monitor_tick', 'INFO', 'ok', '{}')
             for i in range(3000)])
        c.execute("INSERT INTO support_checkpoints VALUES(?,?,?,0,?)",
                  (NS, '2026-11-20T10:00:00+00:00', 'e00019',
                   '2026-11-20T10:00:00+00:00'))
        c.execute('ANALYZE')
        c.commit()
        db = FakeDB(c)
        out = sa.consume_checkpoint(db, NS, batch_limit=500)
        ev_sql = [(s, a) for s, a in db.sql
                  if 'FROM paper_events' in s]
        self.assertEqual(len(ev_sql), 1)
        sql, args = ev_sql[0]
        lines = plan(c, sql, args)
        self.assertTrue(any(
            'SEARCH paper_events USING INDEX '
            'paper_events_ns_recorded_idx (namespace=? AND '
            '(recorded_at,event_id)>(?,?))' in l for l in lines),
            lines)
        self.assertFalse(any(l.startswith('SCAN paper_events')
                             for l in lines), lines)
        self.assertFalse(any('TEMP B-TREE' in l for l in lines), lines)
        self.assertGreater(out['events_consumed'], 0)


if __name__ == '__main__':
    unittest.main()
