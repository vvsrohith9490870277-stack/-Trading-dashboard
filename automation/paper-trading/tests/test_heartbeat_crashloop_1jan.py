"""1 Jan 2027: worker heartbeat crash loop and boot migrate crash loop.

30 Dec 14:08:35 IST the live DB refused writes (Turso monthly write
quota, helper code BLOCKED). Render logs show the worker's monitor
cycle fail with BLOCKED, three more blocked batch writes, then
{"status": "failed", "error": "BLOCKED"} and exit 1. From 15:36 IST and
through 31 Dec every service start died in render_app.main ->
rs.migrate(store) with "SQL write operations are forbidden (writes are
blocked ...)" and Render restarted it (~110 crashes on 31 Dec).

These tests pin:
- heartbeat writes are best-effort: a blocked heartbeat never kills the
  worker loop, and the failure is logged once per class;
- a monitor cycle whose own writes are blocked fails that cycle only
  (no fill without persistence) and the worker keeps polling;
- boot migrate refused by write block -> supervisor stays up degraded,
  /health reports store_write_blocked; other migrate errors still raise;
- lease acquire/renew write failures never crash the supervisor, and a
  lease that cannot be renewed for LEASE_LOST_SECONDS stops the worker;
- >5 worker exits in 10 minutes -> longer exponential restart backoff
  and /health reasons.worker = worker_crash_loop.
"""
import json
import sys
import time
import unittest
import uuid
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import test_engine as fixtures
import engine as e
import automation as a
import render_app as ra
import render_lease as rl
import render_state as rs

BLOCK_MSG = ('turso_error:Operation was blocked: SQL write operations are '
             'forbidden (writes are blocked, do you need to upgrade your plan?)')


class HeartbeatBlockedTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp

    def block(self, heartbeat_only=True, exc=None):
        db = self.db
        orig = db.batch
        calls = []

        def blocked(stm, *args, **kw):
            sql = ' '.join(s for s, _ in stm) if stm else ''
            if not heartbeat_only or 'paper_monitor_health' in sql:
                calls.append(sql[:60])
                raise (exc or RuntimeError('BLOCKED'))
            return orig(stm, *args, **kw)
        db.batch = blocked
        self.addCleanup(lambda: setattr(db, 'batch', orig))
        return calls

    def test_blocked_heartbeat_keeps_worker_alive_and_monitoring(self):
        self.block(heartbeat_only=True)
        cycles = []

        def mon(db, api):
            cycles.append(1)
            return {'status': 'ok', 'fills': 0, 'fresh_quotes': 1}
        with mock.patch.object(e, 'monitor', mon):
            r = a.worker(e, self.db, sleep=lambda _: None, max_polls=3,
                         api_factory=lambda: object())
        self.assertEqual(r['status'], 'session_finished')
        self.assertEqual(len(cycles), 3)

    def test_blocked_monitor_writes_fail_cycle_not_process(self):
        calls = self.block(heartbeat_only=False)
        cycles = []

        def mon(db, api):
            cycles.append(1)
            db.batch([('INSERT INTO paper_fills(namespace) VALUES(?)', (e.NS,))])
        with mock.patch.object(e, 'monitor', mon):
            r = a.worker(e, self.db, sleep=lambda _: None, max_polls=3,
                         api_factory=lambda: object())
        self.assertEqual(r['status'], 'session_finished')
        self.assertGreaterEqual(len(cycles), 3)
        self.assertEqual(self.db.query(
            'SELECT COUNT(*) AS n FROM paper_fills WHERE namespace=?',
            (e.NS,))[0]['n'], 0)

    def test_heartbeat_failure_logged_once_per_class(self):
        self.block(heartbeat_only=True)
        a._HEARTBEAT_WRITE_FAILURES.clear()
        logged = []
        orig_log = e.log

        def spy(kind, **data):
            logged.append(kind)
            return orig_log(kind, **data)
        with mock.patch.object(e, 'log', spy), \
                mock.patch.object(e, 'monitor', lambda db, api: {'status': 'ok', 'fills': 0}):
            a.worker(e, self.db, sleep=lambda _: None, max_polls=4,
                     api_factory=lambda: object())
        self.assertEqual(logged.count('store_write_blocked'), 1)

    def test_heartbeat_returns_true_when_written(self):
        a._HEARTBEAT_WRITE_FAILURES.clear()
        self.assertTrue(a.heartbeat(e, self.db, 'healthy'))
        row = self.db.query('SELECT status FROM paper_monitor_health WHERE namespace=?', (e.NS,))
        self.assertEqual(row[0]['status'], 'healthy')

    def test_classifier(self):
        self.assertTrue(a.store_write_blocked(RuntimeError('BLOCKED')))
        self.assertTrue(rs and ra.store_write_blocked(rs.TursoHttpError(BLOCK_MSG)))
        self.assertFalse(a.store_write_blocked(RuntimeError('HELPER_TIMEOUT')))


class FakeProc:
    def __init__(self, rc):
        self.rc = rc
        self.pid = 99999

    def poll(self):
        return self.rc


class CrashLoopCapTests(unittest.TestCase):
    def run_crashes(self, n, gap):
        clock = {'t': datetime(2027, 1, 1, 10, 0, tzinfo=e.IST).timestamp()}
        waits = []
        times = []
        idx = 0
        with mock.patch.object(time, 'time', lambda: clock['t']):
            for _ in range(n):
                w = ra.Worker(['x'], {}, backoff_idx=idx, restart_times=times)
                w.proc = FakeProc(1)
                w.started_at = clock['t']
                w.poll()
                waits.append(round(w.next_start - clock['t']))
                times = w.restart_times
                idx = w.backoff_idx
                clock['t'] += gap
        return waits

    def test_more_than_five_exits_in_10min_backs_off_longer(self):
        waits = self.run_crashes(9, 61)
        self.assertEqual(waits[:5], [5, 10, 20, 40, 60])
        self.assertEqual(waits[5:], [120, 240, 300, 300])

    def test_slow_crashes_keep_normal_ladder(self):
        waits = self.run_crashes(8, 601)
        self.assertEqual(waits, [5, 10, 20, 40, 60, 60, 60, 60])


class BlockedStore:
    """Wraps a store; writes raise the Turso write-block error."""

    def __init__(self, inner, block_writes=True):
        self.inner = inner
        self.block_writes = block_writes

    def __getattr__(self, name):
        return getattr(self.inner, name)

    def _blocked(self, sql):
        head = sql.lstrip().split(None, 1)[0].upper() if sql.strip() else ''
        return self.block_writes and head not in ('SELECT', 'WITH')

    def execute(self, sql, args=()):
        if self._blocked(sql):
            raise rs.TursoHttpError(BLOCK_MSG)
        return self.inner.execute(sql, args)

    def execute_many(self, stmts):
        if any(self._blocked(s) for s, _ in stmts):
            raise rs.TursoHttpError(BLOCK_MSG)
        return self.inner.execute_many(stmts)

    def affected_rows(self, sql, args=()):
        if self._blocked(sql):
            raise rs.TursoHttpError(BLOCK_MSG)
        return self.inner.affected_rows(sql, args)


class SupervisorBlockedTests(unittest.TestCase):
    def setUp(self):
        import tempfile
        self.tmp = tempfile.NamedTemporaryFile(suffix='.sqlite', delete=False)
        self.tmp.close()
        self.inner = rs.SqliteStore(self.tmp.name)
        rs.migrate(self.inner)
        self.addCleanup(lambda: Path(self.tmp.name).unlink(missing_ok=True))

    def sup(self, store):
        return ra.Supervisor(store, 'paper_v2', 'paper', 'render:test:1:1')

    def test_boot_migrate_write_blocked_starts_degraded(self):
        store = BlockedStore(self.inner)
        started = {}

        class FakeHttp:
            def __init__(self, *a, **k):
                self.supervisor = None

            def serve_forever(self):
                pass

            def shutdown(self):
                pass
        sup_holder = {}
        real_sup = ra.Supervisor

        def make(*args, **kw):
            s = real_sup(*args, **kw)
            sup_holder['s'] = s
            return s

        def one_tick(self, now=None):
            self.stopping = True
            return None
        with mock.patch.object(rs, 'open_store_from_env', lambda: store), \
                mock.patch.object(ra, 'ThreadingHTTPServer', FakeHttp), \
                mock.patch.object(ra, 'Supervisor', make), \
                mock.patch.object(ra.signal, 'signal', lambda *a: None), \
                mock.patch.object(ra.threading, 'Thread', lambda *a, **k: mock.Mock()), \
                mock.patch.object(ra.sar, 'start_agent_thread', lambda *a, **k: None), \
                mock.patch.object(ra.rk, 'start_keepalive_thread', lambda *a, **k: None), \
                mock.patch.object(ra.sm, 'start_monitor_thread', lambda *a, **k: None), \
                mock.patch.object(real_sup, 'shutdown', lambda self: None), \
                mock.patch.object(real_sup, 'tick', one_tick):
            rc = ra.main([])
        self.assertEqual(rc, 0)
        # The snapshot main() built at boot, before the loop stopped.
        snap = sup_holder['s'].last_snapshot
        self.assertEqual(snap['reasons'].get('store'), 'store_write_blocked')
        self.assertEqual(snap.get('state'), 'degraded')

    def test_boot_migrate_other_error_still_raises(self):
        store = BlockedStore(self.inner)

        def boom(s):
            raise rs.TursoHttpError('turso_error:no such table: x')
        with mock.patch.object(rs, 'open_store_from_env', lambda: store), \
                mock.patch.object(rs, 'migrate', boom):
            with self.assertRaises(rs.TursoHttpError):
                ra.main([])

    def test_lease_acquire_blocked_does_not_raise_and_runs_no_worker(self):
        s = self.sup(BlockedStore(self.inner))
        s.last_flag = 'render'
        with mock.patch.object(rl, 'get_active_runner', lambda store, ns: 'render'):
            snap = s.tick()
        self.assertFalse(s.lease_held)
        self.assertIsNone(s.worker)
        self.assertEqual(snap['reasons'].get('store'), 'store_write_blocked')

    def test_renew_failure_loses_lease_after_120s_and_stops_worker(self):
        s = self.sup(BlockedStore(self.inner))
        s.lease_held = True
        clock = {'t': 1000.0}
        s.last_lease_renew_at = clock['t']
        stopped = []
        worker = mock.Mock()
        worker.stop.side_effect = lambda: stopped.append(1)
        s.worker = worker
        with mock.patch.object(time, 'time', lambda: clock['t']):
            clock['t'] += 45
            s.renew_lease()
            self.assertTrue(s.lease_held)
            self.assertEqual(stopped, [])
            clock['t'] += rl.LEASE_LOST_SECONDS
            s.renew_lease()
        self.assertFalse(s.lease_held)
        self.assertEqual(stopped, [1])
        self.assertIsNone(s.worker)

    def test_health_reports_worker_crash_loop(self):
        s = self.sup(self.inner)
        w = mock.Mock()
        w.describe.return_value = {'state': 'crashed', 'pid': None, 'rss_mb': 0,
                                   'restarts': 7, 'restarts_10m': 7,
                                   'last_heartbeat_age_s': None}
        s.worker = w
        snap = s.snapshot('render')
        self.assertEqual(snap['reasons'].get('worker'), 'worker_crash_loop')


class HealthAndLeaseExpiryTests(unittest.TestCase):
    def health(self, payload):
        import io
        h = ra._Handler.__new__(ra._Handler)
        h.path = '/health'
        h.server = mock.Mock()
        h.server.supervisor.last_snapshot = payload
        h.wfile = io.BytesIO()
        codes = []
        h.send_response = codes.append
        h.send_header = lambda *a: None
        h.end_headers = lambda: None
        h.do_GET()
        return codes[0], json.loads(h.wfile.getvalue().decode())

    def test_write_blocked_health_is_200_but_body_stays_degraded(self):
        code, body = self.health({'ok': False, 'state': 'degraded',
                                  'reasons': {'store': 'store_write_blocked'}})
        self.assertEqual(code, 200)
        self.assertFalse(body['ok'])
        self.assertEqual(body['state'], 'degraded')

    def test_other_unhealthy_states_keep_503(self):
        code, _ = self.health({'ok': False, 'state': 'degraded', 'reasons': {}})
        self.assertEqual(code, 503)

    def test_tick_stops_worker_when_lease_confirmation_is_stale(self):
        import tempfile
        with tempfile.TemporaryDirectory() as d:
            store = rs.SqliteStore(str(Path(d) / 's.sqlite'))
            rs.migrate(store)
            blocked = BlockedStore(store)
            s = ra.Supervisor(blocked, 'paper_v2', 'paper', 'render:test:1:1')
            s.lease_held = True
            s.last_lease_renew_at = time.time() - rl.LEASE_LOST_SECONDS - 1
            worker = mock.Mock()
            s.worker = worker
            with mock.patch.object(rl, 'get_active_runner', lambda store, ns: 'render'):
                s.tick()
            self.assertFalse(s.lease_held)
            self.assertIsNone(s.worker)
            worker.stop.assert_called_once()
            store.conn.close()


if __name__ == '__main__':
    unittest.main()
