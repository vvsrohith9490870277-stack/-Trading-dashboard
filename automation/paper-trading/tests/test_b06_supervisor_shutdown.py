import json
import sys
import threading
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import render_app as ra
import render_jobs as rj
import render_state as rs


class B06SupervisorShutdownTests(unittest.TestCase):
    def setUp(self):
        self.store = rs.SqliteStore(':memory:')
        rs.migrate(self.store)
        self.sup = object.__new__(ra.Supervisor)
        self.sup.store = self.store
        self.sup.namespace = 'test_b06'
        self.sup.config = {'job_shutdown_wait_seconds': 0.05}
        self.sup.worker = None
        self.sup.lease_held = False
        self.sup.stopping = False
        self.sup._job_thread = None
        self.sup._current_job = None

    def tearDown(self):
        self.store.close()

    def _seed_running(self):
        self.store.execute(
            'INSERT INTO render_job_runs(namespace,job,trade_date,status,'
            'started_at) VALUES(?,?,?,?,?)',
            ('test_b06', 'db_sync', '2027-01-01', 'running',
             '2027-01-01T13:34:44'))
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace,job,session_day,attempt,'
            'status,owner_id,claimed_unix,lease_until_unix,started_at,'
            'result_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            ('test_b06', 'db_sync', '2027-01-01', 1, 'running', 'owner',
             1, 91, '2027-01-01T13:34:44', json.dumps({'starts': [1]})))

    def test_shutdown_records_running_job_interrupted(self):
        self._seed_running()
        release = threading.Event()
        self.sup._current_job = ('db_sync', '2027-01-01')
        self.sup._job_thread = threading.Thread(
            target=release.wait, kwargs={'timeout': 5}, daemon=True)
        self.sup._job_thread.start()
        try:
            self.sup.shutdown()
            row = self.store.execute(
                'SELECT status,error_code,finished_at FROM render_job_runs '
                'WHERE namespace=? AND job=?', ('test_b06', 'db_sync'))[0]
            self.assertEqual(row['status'], 'error')
            self.assertEqual(row['error_code'], 'supervisor_shutdown')
            self.assertIsNotNone(row['finished_at'])
            prow = self.store.execute(
                'SELECT status,exit_code,result_json FROM paper_job_runs '
                'WHERE namespace=? AND job=?', ('test_b06', 'db_sync'))[0]
            self.assertEqual(prow['status'], 'error')
            self.assertEqual(prow['exit_code'], 1)
            self.assertEqual(json.loads(prow['result_json'])['error'],
                             'supervisor_shutdown')
            self.assertEqual(json.loads(prow['result_json'])['starts'], [1])
            # Idempotent: second shutdown does not rewrite the finish.
            first = row['finished_at']
            self.sup.shutdown()
            row2 = self.store.execute(
                'SELECT finished_at FROM render_job_runs WHERE namespace=?',
                ('test_b06',))[0]
            self.assertEqual(row2['finished_at'], first)
        finally:
            release.set()

    def test_shutdown_waits_for_job_to_finish_cleanly(self):
        self._seed_running()
        self.sup.config = {'job_shutdown_wait_seconds': 2}
        self.sup._current_job = ('db_sync', '2027-01-01')

        def finish():
            rj.mark_job_interrupted  # attribute must exist for B06 fix
            self.store.execute(
                "UPDATE render_job_runs SET status='ok',finished_at=? "
                'WHERE namespace=?', ('2027-01-01T13:40:00', 'test_b06'))
            self.sup._current_job = None

        self.sup._job_thread = threading.Thread(target=finish, daemon=True)
        self.sup._job_thread.start()
        self.sup.shutdown()
        row = self.store.execute(
            'SELECT status,error_code FROM render_job_runs WHERE namespace=?',
            ('test_b06',))[0]
        self.assertEqual(row['status'], 'ok')
        self.assertIsNone(row['error_code'])

    def test_shutdown_without_job_writes_nothing(self):
        self.sup.shutdown()
        rows = self.store.execute(
            'SELECT COUNT(*) AS n FROM render_job_runs WHERE namespace=?',
            ('test_b06',))
        self.assertEqual(rows[0]['n'], 0)


if __name__ == '__main__':
    unittest.main()
