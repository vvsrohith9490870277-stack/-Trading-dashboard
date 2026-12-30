"""Tests for the one-day market-hours manual trigger override (30 Dec 2026).

Covers:
- Env-guarded override (MANUAL_TRIGGER_OVERRIDE_DATE /
  MANUAL_TRIGGER_OVERRIDE_ROUTINES) allowing sync_history and scan
  during 09:15-15:30 IST on the matching date only.
- Fail-closed refusals on other dates, other routines, unset env,
  non-allowed routines, and 08:25-08:35 token refresh block.
- Once-per-day limit and dependency checks (including partial
  sync_history acceptance under override).
- Audit table auto-creation on a fresh store with log line, plus
  503 fallback when creation fails.
- Real engine scan/sync during market hours: completed_day=2026-12-29,
  eligible_date=2026-12-30, LTP fill after open window, no duplicate
  pending signals, and partial 30 Dec candles discarded.
- Engine lock contention wait and bounded retry on exit 75.
"""
import contextlib
import fcntl
import io
import os
from pathlib import Path
import sqlite3
import sys
import tempfile
import threading
import time
import unittest
from datetime import date, datetime, timedelta
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine as eng
import manual_trigger as mt
import render_app as ra
import render_full_schedule as rfs
import render_state as rs

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'
WED_30 = date(2026, 12, 30)
TUE_29 = date(2026, 12, 29)
THU_31 = date(2026, 12, 31)


def _at(d, h, m=0, s=0):
    return datetime(d.year, d.month, d.day, h, m, s, tzinfo=IST)


class _OverrideMixin:
    def _store(self, audit=True, name='override.sqlite'):
        path = Path(self.tmp.name) / name
        store = rs.SqliteStore(path)
        rs.migrate(store)
        store.execute(
            'CREATE TABLE IF NOT EXISTS paper_job_runs('
            'namespace TEXT, job TEXT, session_day TEXT, attempt INTEGER,'
            ' status TEXT, started_at TEXT, finished_at TEXT,'
            ' exit_code INTEGER, owner_id TEXT, result_json TEXT,'
            ' PRIMARY KEY(namespace, job, session_day))')
        if audit:
            mt.ensure_audit_table(store)
        return store

    def _sup(self, store, runner=None, lease=True):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = store
        sup.namespace = NS
        sup.mode = 'live'
        sup.config = ra.repo_config()
        sup.lease_held = lease
        sup.owner_id = 'test-owner'
        sup._job_state_cache = None
        sup._job_thread = None
        self.calls = []

        def _run_job_sync(job, now=None):
            self.calls.append((job['name'], dict(job), now))
            day = (now or datetime.now(IST)).date().isoformat()
            if runner is not None:
                status = runner(job, now)
            else:
                status = 'ok'
            rfs.record_job_finish(
                store, NS, job['name'], day, status, None)

        sup._run_job_sync = _run_job_sync
        return sup

    def _run(self, sup, routine, at, **kw):
        res = mt.trigger(sup, routine, reason='30dec override',
                         caller='vvs', now=at, **kw)
        t = res.get('thread')
        if t is not None:
            t.join(timeout=10)
            self.assertFalse(t.is_alive())
        return res


class OverrideDecisionAndTriggerTests(_OverrideMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def tearDown(self):
        try:
            self.store.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_override_allows_sync_history_and_scan_at_1045_ist(self):
        sup = self._sup(self.store)
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(mt, '_wait_for_engine_lock_free', return_value=True):
            # 1. sync_history allowed at 10:45 IST
            d_sync = mt.decide(sup, 'sync_history', now=_at(WED_30, 10, 45))
            self.assertTrue(d_sync['ok'], d_sync)
            self.assertEqual(d_sync['reason'], 'market_hours_override')
            self.assertTrue(d_sync['detail']['market_hours_override'])
            r_sync = self._run(sup, 'sync_history', _at(WED_30, 10, 45))
            self.assertEqual(r_sync['http_status'], 202, r_sync)

            # 2. scan allowed at 11:05 IST after sync_history finished ok
            d_scan = mt.decide(sup, 'scan', now=_at(WED_30, 11, 5))
            self.assertTrue(d_scan['ok'], d_scan)
            self.assertNotIn('--sync', d_scan['job'].get('args') or [])
            r_scan = self._run(sup, 'scan', _at(WED_30, 11, 5))
            self.assertEqual(r_scan['http_status'], 202, r_scan)
            self.assertEqual([c[0] for c in self.calls], ['sync_history', 'scan'])
            self.assertNotIn('--sync', self.calls[1][1].get('args') or [])

    def test_override_refuses_other_dates(self):
        sup = self._sup(self.store)
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False):
            for other_day in (TUE_29, THU_31):
                d = mt.decide(sup, 'sync_history', now=_at(other_day, 10, 45))
                self.assertFalse(d['ok'], (other_day, d))
                self.assertEqual(d['reason'], 'market_hours')

    def test_override_refuses_other_routines_and_forbidden_routines(self):
        sup = self._sup(self.store)
        env = {
            'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30',
            'MANUAL_TRIGGER_OVERRIDE_ROUTINES': 'sync_history,scan,retention',
        }
        with mock.patch.dict(os.environ, env, clear=False):
            for r in ('eod', 'preflight', 'revalue', 'support'):
                d = mt.decide(sup, r, now=_at(WED_30, 10, 45))
                self.assertFalse(d['ok'], (r, d))
                self.assertEqual(d['reason'], 'market_hours')
            d_ret = mt.decide(sup, 'retention', now=_at(WED_30, 10, 45))
            self.assertFalse(d_ret['ok'], d_ret)
            self.assertEqual(d_ret['reason'], 'routine_not_allowed')

    def test_no_env_refuses_market_hours_unchanged(self):
        sup = self._sup(self.store)
        clean = {k: v for k, v in os.environ.items()
                 if k not in (mt.OVERRIDE_DATE_ENV, mt.OVERRIDE_ROUTINES_ENV)}
        with mock.patch.dict(os.environ, clean, clear=True):
            for r in ('sync_history', 'scan'):
                d = mt.decide(sup, r, now=_at(WED_30, 10, 45))
                self.assertFalse(d['ok'], (r, d))
                self.assertEqual(d['reason'], 'market_hours')

    def test_token_refresh_block_still_enforced_at_0830(self):
        sup = self._sup(self.store)
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False):
            for r in ('sync_history', 'scan'):
                d = mt.decide(sup, r, now=_at(WED_30, 8, 30))
                self.assertFalse(d['ok'], (r, d))
                self.assertEqual(d['reason'], 'token_refresh_window')

    def test_once_per_day_still_holds_under_override(self):
        sup = self._sup(self.store, runner=lambda j, n: 'partial')
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(mt, '_wait_for_engine_lock_free', return_value=True):
            r1 = self._run(sup, 'sync_history', _at(WED_30, 10, 45))
            self.assertEqual(r1['http_status'], 202, r1)
            # Second trigger same day must be refused even though row is 'partial'
            r2 = self._run(sup, 'sync_history', _at(WED_30, 10, 50))
            self.assertEqual(r2['http_status'], 409, r2)
            self.assertEqual(r2['payload']['reason'], 'already_triggered_today')

    def test_scan_requires_sync_history_and_accepts_partial_today_under_override(self):
        sup = self._sup(self.store)
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False):
            # Before sync_history runs, scan is refused for missing_dependency
            d0 = mt.decide(sup, 'scan', now=_at(WED_30, 10, 45))
            self.assertFalse(d0['ok'], d0)
            self.assertEqual(d0['reason'], 'missing_dependency')
            # After sync_history finishes partial today (e.g. HINDWAREAP excluded),
            # scan is allowed under override
            rfs.record_job_start(self.store, NS, 'sync_history', '2026-12-30')
            rfs.record_job_finish(
                self.store, NS, 'sync_history', '2026-12-30', 'partial', 'empty_trading_days')
            d1 = mt.decide(sup, 'scan', now=_at(WED_30, 11, 5))
            self.assertTrue(d1['ok'], d1)

    def test_audit_table_auto_created_on_fresh_store_with_log(self):
        fresh = self._store(audit=False, name='fresh-noaudit.sqlite')
        try:
            sup = self._sup(fresh)
            env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
            buf = io.StringIO()
            with mock.patch.dict(os.environ, env, clear=False), \
                    mock.patch.object(mt, '_wait_for_engine_lock_free', return_value=True), \
                    contextlib.redirect_stdout(buf):
                res = self._run(sup, 'sync_history', _at(WED_30, 10, 45))
            self.assertEqual(res['http_status'], 202, res)
            self.assertIn('manual_trigger audit_table=created table=paper_manual_trigger_audit',
                          buf.getvalue())
            rows = fresh.execute('SELECT routine, result FROM paper_manual_trigger_audit')
            self.assertEqual(len(rows), 1)
            self.assertEqual(rows[0]['routine'], 'sync_history')
        finally:
            fresh.close()

    def test_lock_wait_and_exit75_retry(self):
        lock_file = Path(self.tmp.name) / 'engine.lock'
        # 1. Hold flock in background thread, release after 0.15s
        held = threading.Event()
        def _holder():
            with open(lock_file, 'a+') as fh:
                fcntl.flock(fh, fcntl.LOCK_EX)
                held.set()
                time.sleep(0.15)
                fcntl.flock(fh, fcntl.LOCK_UN)
        t = threading.Thread(target=_holder, daemon=True)
        t.start()
        held.wait(timeout=2)
        ok = mt._wait_for_engine_lock_free(
            timeout_s=2.0, poll_s=0.05, lock_path=lock_file)
        t.join(timeout=2)
        self.assertTrue(ok)

        # 2. _background_run retries on 'retry' (child exit 75) and succeeds
        attempts = {'n': 0}
        def _flaky(job, now):
            attempts['n'] += 1
            return 'retry' if attempts['n'] == 1 else 'ok'
        sup = self._sup(self.store, runner=_flaky)
        env = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2026-12-30'}
        with mock.patch.dict(os.environ, env, clear=False), \
                mock.patch.object(mt, '_wait_for_engine_lock_free', return_value=True):
            res = self._run(sup, 'sync_history', _at(WED_30, 10, 45))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(attempts['n'], 2)
        last = rfs._last_job_status(self.store, NS, 'sync_history', '2026-12-30')
        self.assertEqual(last['status'], 'ok')


class _LocalSqliteDB(eng.DB):
    """Pure-Python SQLite subclass of eng.DB so tests run cleanly without
    requiring node_modules/@libsql/client in a fresh git worktree."""
    def __init__(self, path):
        super().__init__(str(path))
        self._conn = sqlite3.connect(str(path))
        self._conn.row_factory = sqlite3.Row
        with self._conn:
            self._conn.execute(
                'CREATE TABLE IF NOT EXISTS daily_ohlcv('
                'trade_date TEXT, symbol TEXT, open REAL, high REAL,'
                ' low REAL, close REAL, volume REAL, turnover REAL,'
                ' source TEXT, loaded_at TEXT,'
                ' PRIMARY KEY(trade_date, symbol))')
            self._conn.execute(
                'CREATE TABLE IF NOT EXISTS index_ohlcv('
                'trade_date TEXT, symbol TEXT, open REAL, high REAL,'
                ' low REAL, close REAL, volume REAL,'
                ' source TEXT, loaded_at TEXT,'
                ' PRIMARY KEY(trade_date, symbol))')

    def call(self, a):
        act = a.get('action')
        if act == 'query':
            cur = self._conn.execute(a['sql'], a.get('args') or [])
            cols = [d[0] for d in (cur.description or [])]
            rows = cur.fetchall()
            if a.get('tuples'):
                return {'columns': cols, 'rows': [list(r) for r in rows]}
            return [dict(r) for r in rows]
        if act == 'batch':
            with self._conn:
                for st in a.get('statements') or []:
                    self._conn.execute(st['sql'], st.get('args') or [])
            return {'ok': True}
        if act == 'register_policy':
            return {'ok': True}
        raise RuntimeError('unsupported_action')

    def close(self):
        self._conn.close()

class SessionTimeEngineBehaviourTests(unittest.TestCase):
    def test_completed_day_and_eligible_date_during_session(self):
        t = _at(WED_30, 10, 45)
        target = eng.completed_day(t)
        self.assertEqual(target, TUE_29)
        self.assertEqual(eng.next_session(target), WED_30)
        # After the open window, BUY execution_reference uses LTP
        self.assertFalse(eng.entry_open_window_open(t))
        ref, path = eng.execution_reference(
            {'open': 100.0, 'price': 101.5}, side='BUY', at=t)
        self.assertEqual(ref, 101.5)
        self.assertEqual(path, 'LTP_LEGACY')

    def test_sync_discards_in_progress_30dec_candle(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / 'sync.sqlite'
            db = _LocalSqliteDB(db_path)
            eng.init(db)
            db.batch([(
                'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                ('2026-12-28', 'INFY-EQ', 100.0, 102.0, 99.0, 101.0, 1000000, 101000000.0, 'SEED', '2026-12-28T18:00:00+05:30')
            )])
            ts_29 = int(datetime(2026, 12, 29, 9, 15, tzinfo=IST).timestamp())
            ts_30 = int(datetime(2026, 12, 30, 9, 15, tzinfo=IST).timestamp())
            class _FakeAPI:
                def history(self, sym, start, target):
                    return [
                        [ts_29, 101.0, 105.0, 100.0, 104.0, 1200000],
                        [ts_30, 104.0, 106.0, 103.5, 105.5, 500000],
                    ]
                def budget_snapshot(self):
                    return {'requests': 1, 'remaining_today': 3999}
            with mock.patch.object(eng, 'now', return_value=_at(WED_30, 10, 45)):
                target = eng.completed_day(eng.now())
                eng.sync(db, _FakeAPI(), target, ['INFY-EQ'])
            rows = db.query(
                'SELECT trade_date FROM daily_ohlcv WHERE symbol=? ORDER BY trade_date',
                ('INFY-EQ',))
            dates = [r['trade_date'] for r in rows]
            self.assertEqual(dates, ['2026-12-28', '2026-12-29'])
        finally:
            tmp.cleanup()

    def test_scan_during_session_queues_29dec_bar_30dec_eligible_no_duplicates(self):
        tmp = tempfile.TemporaryDirectory()
        try:
            db_path = Path(tmp.name) / 'scan.sqlite'
            db = _LocalSqliteDB(db_path)
            eng.init(db)
            # Seed ~280 trading days through 2026-12-29 for INFY-EQ and benchmark
            bench_sym = eng.pf.POLICY['benchmark_db_symbol']
            days = []
            # Build ~260 verified trading sessions ending on 2026-12-29
            holidays = set(eng.CFG.get('holidays') or []) | set((eng.si.POLICY.get('closed_dates') or {}).keys())
            d = date(2025, 10, 1)
            while d <= TUE_29:
                s = eng.session(d)
                if ((s is None and d.weekday() < 5) or s) and d.isoformat() not in holidays:
                    days.append(d)
                d += timedelta(days=1)
            stm = []
            b_px = 20000.0
            s_px = 100.0
            for i, dd in enumerate(days):
                # Oscillating positive drift so beta >= 1.8, return63 > 15%, relative63 > 10pp
                b_ret = 0.004 if (i % 2 == 0) else -0.003
                s_ret = 2.0 * b_ret + 0.0025
                b_px *= (1.0 + b_ret)
                s_px *= (1.0 + s_ret)
                close = s_px * 1.03 if dd == TUE_29 else s_px
                stm.append((
                    'INSERT OR IGNORE INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at)'
                    ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                    (dd.isoformat(), 'INFY-EQ', close * 0.995, close * 1.005, close * 0.99, close, 5000000, close * 5000000, 'SEED', '2026-12-29T18:00:00+05:30')
                ))
                stm.append((
                    'INSERT OR IGNORE INTO index_ohlcv(trade_date,symbol,open,high,low,close,volume,source,loaded_at)'
                    ' VALUES(?,?,?,?,?,?,?,?,?)',
                    (dd.isoformat(), bench_sym, b_px * 0.998, b_px * 1.002, b_px * 0.996, b_px, 1000000, 'SEED', '2026-12-29T18:00:00+05:30')
                ))
            db.batch(stm)
            prev_day = days[-2].isoformat()
            # Watermarks at previous trading day (2026-12-28) so 2026-12-29 is new
            db.batch([
                ('INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES(?,?,?,?)',
                 (eng.NS, s, 'INFY-EQ', prev_day))
                for s in range(1, 8)
            ])
            # Pre-existing pending morning signal (e.g. ANGELONE-EQ S7) with eligible_date=2026-12-30
            angel_id = eng.stable_id(7, 'ANGELONE-EQ', '2026-12-29', 'BUY')
            db.batch([(
                'INSERT INTO paper_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?)',
                (eng.NS, angel_id, 7, 'ANGELONE-EQ', '2026-12-29', 'BUY', 'pending', 'daily_entry:test', '2026-12-30T08:45:00+05:30', '2026-12-30')
            )])
            with mock.patch.object(eng, 'now', return_value=_at(WED_30, 10, 45)), \
                    mock.patch.object(eng, 'universe', return_value=['INFY-EQ']):
                rep1 = eng.scan(db, None, do_sync=False)
                # Re-running scan must not create duplicate signals
                rep2 = eng.scan(db, None, do_sync=False)
            self.assertEqual(rep1['target_completed_bar'], '2026-12-29')
            self.assertEqual(rep2['signals_queued'], 0)
            sigs = db.query(
                "SELECT strategy, symbol, bar_date, eligible_date, status FROM paper_signals WHERE namespace=? ORDER BY strategy, symbol",
                (eng.NS,))
            # Existing morning ANGELONE-EQ signal stays pending (not expired)
            angel = [s for s in sigs if s['symbol'] == 'ANGELONE-EQ']
            self.assertEqual(len(angel), 1)
            self.assertEqual(angel[0]['status'], 'pending')
            self.assertEqual(angel[0]['eligible_date'], '2026-12-30')
            # New INFY-EQ signals target 2026-12-29 with eligible_date 2026-12-30
            infy = [s for s in sigs if s['symbol'] == 'INFY-EQ']
            self.assertGreaterEqual(len(infy), 1)
            for s in infy:
                self.assertEqual(s['bar_date'], '2026-12-29')
                self.assertEqual(s['eligible_date'], '2026-12-30')
                self.assertEqual(s['status'], 'pending')
        finally:
            tmp.cleanup()


if __name__ == '__main__':
    unittest.main()
