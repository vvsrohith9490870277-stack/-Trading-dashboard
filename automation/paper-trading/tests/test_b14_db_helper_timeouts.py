"""B14: DB helper stdin write can hang with no timeout.

_roundtrip wrote+flushed to helper stdin under the lock before
starting the response timeout: a hung helper that stops reading
stdin blocks the write (pipe full) forever, holding the lock and
stalling the job. Fix: bounded write, kill helper, clear log,
no retry of a write whose outcome is unknown.
"""
import sys, threading, time, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import db_helper as dbh

CFG = {'query_timeout_seconds': 1, 'batch_timeout_seconds': 1,
       'start_timeout_seconds': 1, 'shutdown_timeout_seconds': 1,
       'restart_window_seconds': 60, 'max_restarts': 3,
       'read_retries': 0, 'write_connect_retries': 0,
       'per_call_read_retries': 0, 'retry_backoff_seconds': 0}


class BlockingStdin:
    def write(self, _data):
        threading.Event().wait(30)
    def flush(self):
        pass
    def close(self):
        pass


class FakeProc:
    pid = 99999
    def __init__(self):
        self.stdin = BlockingStdin()
        self.stdout = None
        self.killed = False
    def poll(self):
        return None if not self.killed else -9
    def kill(self):
        self.killed = True
    def wait(self, timeout=None):
        return -9


class B14TimeoutTests(unittest.TestCase):
    def test_blocked_stdin_write_times_out_and_logs(self):
        logs = []
        helper = dbh.Helper(Path('.'), None, CFG,
                            per_call=lambda a: {},
                            log=lambda ev, **kw: logs.append((ev, kw)))
        helper.proc = FakeProc()
        started = time.monotonic()
        with self.assertRaises(Exception):
            helper._roundtrip({'action': 'batch',
                               'statements': []}, timeout=1)
        self.assertLess(time.monotonic() - started, 10)
        self.assertTrue(helper.proc is None or helper.proc.killed
                        or logs)
        self.assertTrue(any('timeout' in ev for ev, _ in logs),
                        logs)


if __name__ == '__main__':
    unittest.main()
