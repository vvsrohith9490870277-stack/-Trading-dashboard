"""Worker restart backoff, paused_auth loop stop, and resume (F-03).

Grok's settled decisions (2026-12-04 22:10):
- Restart backoff goes 5, 10, 20, 40, 60 s and stays at 60 s; it
  resets only after the worker has run healthily for 10 minutes.
- After 5 consecutive paused_auth exits within 30 minutes, the
  worker stops restarting; /health shows worker.state
  "stopped_auth_loop". It resumes only when a new valid token is
  stored (the token store changes) or on a manual restart.

The worker reports an auth exit to the supervisor with a dedicated
exit code (engine.WORKER_PAUSED_AUTH_EXIT_CODE = 2): engine.py
`worker` exits 2 when automation.worker() returns paused_auth, and
0 for every other status, exactly as before.
"""
import os
import subprocess
import sys
import time
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import render_app as ra
import render_state as rs
import token_store as ts

IST = e.IST
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=IST)


class FakeClock:
    """Controllable clock for time.time() (epoch seconds)."""

    def __init__(self, t):
        self.t = t

    def time(self):
        return self.t.timestamp()

    def now(self):
        return self.t

    def advance(self, seconds):
        self.t += timedelta(seconds=seconds)


class FakeProc:
    """A finished (or running) child process for Worker.poll()."""

    def __init__(self, rc):
        self.rc = rc
        self.pid = 99999

    def poll(self):
        return self.rc


class WorkerBackoffTests(unittest.TestCase):
    def test_backoff_sequence(self):
        """Backoff follows (5, 10, 20, 40, 60, 60, ...) across
        Worker recreations instead of resetting to 5 s."""
        clock = FakeClock(T0)
        backoffs = []
        idx = 0
        with mock.patch.object(time, 'time', clock.time):
            for _ in range(7):
                w = ra.Worker(['x'], {}, backoff_idx=idx)
                w.proc = FakeProc(1)
                w.started_at = clock.time()
                self.assertEqual(w.poll(), 'crashed')
                backoffs.append(w.next_start - clock.time())
                idx = w.backoff_idx
                clock.advance(backoffs[-1] + 1)
        self.assertEqual(backoffs, [5, 10, 20, 40, 60, 60, 60])

    def test_backoff_resets_after_healthy_run(self):
        """A worker that runs healthily for 10 minutes resets the
        backoff, so the next crash waits 5 s again."""
        clock = FakeClock(T0)
        with mock.patch.object(time, 'time', clock.time):
            w = ra.Worker(['x'], {}, backoff_idx=3)
            w.proc = FakeProc(None)  # still running
            w.started_at = clock.time()
            clock.advance(599)
            self.assertEqual(w.poll(), 'running')
            self.assertEqual(w.backoff_idx, 3)
            clock.advance(1)  # 600 s of healthy running
            self.assertEqual(w.poll(), 'running')
            self.assertEqual(w.backoff_idx, 0)
            w.proc = FakeProc(1)
            self.assertEqual(w.poll(), 'crashed')
            self.assertEqual(w.next_start - clock.time(), 5)

    def test_paused_auth_exit_recorded(self):
        clock = FakeClock(T0)
        with mock.patch.object(time, 'time', clock.time):
            w = ra.Worker(['x'], {})
            w.proc = FakeProc(ra.WORKER_PAUSED_AUTH_EXIT_CODE)
            w.started_at = clock.time()
            self.assertEqual(w.poll(), 'crashed')
        self.assertEqual(w.last_exit_code,
                         ra.WORKER_PAUSED_AUTH_EXIT_CODE)
        self.assertEqual(len(w.auth_exit_times), 1)

    def test_crash_exit_not_recorded_as_auth(self):
        clock = FakeClock(T0)
        with mock.patch.object(time, 'time', clock.time):
            w = ra.Worker(['x'], {})
            w.proc = FakeProc(1)
            w.started_at = clock.time()
            self.assertEqual(w.poll(), 'crashed')
        self.assertEqual(w.last_exit_code, 1)
        self.assertEqual(w.auth_exit_times, [])

    def test_paused_auth_exit_code_matches_engine(self):
        self.assertEqual(ra.WORKER_PAUSED_AUTH_EXIT_CODE,
                         e.WORKER_PAUSED_AUTH_EXIT_CODE)
        self.assertEqual(
            e._worker_exit_code({'status': 'paused_auth'}), 2)
        self.assertEqual(e._worker_exit_code({'status': 'ok'}), 0)
        self.assertEqual(e._worker_exit_code({'status': 'idle'}), 0)
        self.assertEqual(e._worker_exit_code(None), 0)


class SupervisorAuthLoopTests(unittest.TestCase):
    """Drive the real Supervisor._manage_worker with a scripted
    crash command, on a fake clock."""

    def setUp(self):
        self.tmp = Path(__file__).resolve().parent / (
            'test_auth_loop-%s.sqlite' % os.getpid())
        self.store = rs.SqliteStore(str(self.tmp))
        rs.migrate(self.store)
        self.key = ts.generate_key()
        self.env_patch = mock.patch.dict(
            os.environ, {'TOKEN_ENC_KEY': self.key})
        self.env_patch.start()
        self.clock = FakeClock(T0)
        self.time_patch = mock.patch.object(time, 'time', self.clock.time)
        self.time_patch.start()

    def tearDown(self):
        self.time_patch.stop()
        self.env_patch.stop()
        try:
            self.tmp.unlink()
        except FileNotFoundError:
            pass

    def _put_token(self, issued_at):
        ts.TokenStore(self.store).put_token({
            'access_token': 'FAKE-ACCESS-1',
            'refresh_token': 'FAKE-REFRESH-1',
            'issued_at': issued_at})

    def _sup(self, exit_code=2):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup.store = self.store
        sup.namespace = 'paper_test_ns'
        sup.mode = 'live'
        sup.owner_id = 'test'
        sup.config = {'calendar_valid_from': '2026-01-01',
                      'calendar_valid_through': '2026-12-31',
                      'regular_session': ['09:15', '15:30'],
                      'holidays': [], 'special_sessions': {}}
        sup.lease_held = True
        sup.stopping = False
        sup.store_error = None
        sup.started_at = self.clock.time() - 60
        sup.last_tick_at = self.clock.time()
        sup.last_lease_renew_at = self.clock.time()
        sup.last_flag = 'render'
        sup.breakers = {}
        sup.worker = None
        sup._auth_loop_stopped = None
        sup._fyers_auth = None
        sup._worker_window_open = lambda now=None: True
        sup._child_env = lambda: dict(os.environ)
        cmd = [sys.executable, '-c',
               'import time; time.sleep(0.05); exit(%d)' % exit_code]
        sup._worker_cmd = lambda: cmd
        return sup

    def _wait_for_exit(self, proc, timeout=5.0):
        # time.time is faked; monotonic is real, so use it directly.
        import time as _real_time
        deadline = _real_time.monotonic() + timeout
        while proc is not None and proc.poll() is None \
                and _real_time.monotonic() < deadline:
            _real_time.sleep(0.01)

    def _tick(self, sup, advance=70):
        """One _manage_worker tick; waits (real time) for the child
        to exit so the next tick sees the crash."""
        self.clock.advance(advance)
        sup._manage_worker(now=self.clock.now())
        w = sup.worker
        if w is not None and w.proc is not None:
            self._wait_for_exit(w.proc)

    def _drive_crashes(self, sup, n, advance=70):
        """Drive n crash detections; returns the worker after."""
        for _ in range(2 * n + 1):
            self._tick(sup, advance=advance)
            if getattr(sup, '_auth_loop_stopped', None) is not None:
                break
        return sup

    def test_five_paused_auth_exits_stop_worker(self):
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 5)
        stopped = sup._auth_loop_stopped
        self.assertIsNotNone(stopped, 'worker did not stop')
        self.assertEqual(stopped['count'], 5)
        self.assertIsNone(sup.worker)
        # Further ticks do not restart it.
        for _ in range(3):
            self._tick(sup)
        self.assertIsNone(sup.worker)
        self.assertIsNotNone(sup._auth_loop_stopped)

    def test_four_exits_do_not_stop(self):
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 4)
        self.assertIsNone(sup._auth_loop_stopped)
        self.assertIsNotNone(sup.worker)

    def test_exits_spread_over_30min_do_not_stop(self):
        """Crashes 10 minutes apart never reach 5 within 30 min."""
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 6, advance=600)
        self.assertIsNone(sup._auth_loop_stopped)
        self.assertIsNotNone(sup.worker)

    def test_generic_crash_never_stops(self):
        """Exit code 1 (a plain crash) never counts as paused_auth,
        however many restarts."""
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=1)
        self._drive_crashes(sup, 6)
        self.assertIsNone(sup._auth_loop_stopped)
        self.assertIsNotNone(sup.worker)

    def test_new_token_resumes_worker(self):
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 5)
        self.assertIsNotNone(sup._auth_loop_stopped)
        # A new token, issued this token day, resumes the worker.
        self.clock.advance(3600)
        self._put_token(self.clock.now().isoformat())
        self._tick(sup)
        self.assertIsNone(sup._auth_loop_stopped)
        self.assertIsNotNone(sup.worker)

    def test_same_token_does_not_resume(self):
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 5)
        self.assertIsNotNone(sup._auth_loop_stopped)
        self.clock.advance(3600)
        self._tick(sup)
        self.assertIsNotNone(sup._auth_loop_stopped)
        self.assertIsNone(sup.worker)

    def test_stale_token_does_not_resume(self):
        """A token stored before today's 06:30 is not a new valid
        token, so the stopped worker stays stopped."""
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 5)
        self.assertIsNotNone(sup._auth_loop_stopped)
        # It is now ~09:15; a token issued 05:00 is already dead.
        self.clock.advance(3600)
        self._put_token('2026-12-04T05:00:00+05:30')
        self._tick(sup)
        self.assertIsNotNone(sup._auth_loop_stopped)
        self.assertIsNone(sup.worker)

    def test_health_shows_stopped_auth_loop(self):
        self._put_token('2026-12-04T02:49:00+05:30')
        sup = self._sup(exit_code=2)
        self._drive_crashes(sup, 5)
        snap = sup.snapshot('render')
        self.assertEqual(snap['worker']['state'], 'stopped_auth_loop')
        self.assertEqual(snap['state'], 'degraded')


if __name__ == '__main__':
    unittest.main()
