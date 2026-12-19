"""N2 per-job peak_rss_mb + child rows_read telemetry tests (W52).

Standalone: job_telemetry.py is not wired into render_app.py here.
No real DB, no network: migration tests use a temp SQLite file.
"""
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import job_telemetry as jt

CHILD = (
    "import time\n"
    "buf = bytearray(30 * 1024 * 1024)\n"
    "for i in range(0, len(buf), 4096):\n"
    "    buf[i] = 1\n"
    "time.sleep(30)\n"
)
PARENT = (
    "import subprocess, sys, time\n"
    "child = subprocess.Popen([sys.executable, '-c', %r])\n"
    "print(child.pid, flush=True)\n"
    "time.sleep(30)\n" % CHILD
)


@unittest.skipUnless(os.path.isdir('/proc'), 'needs Linux /proc')
class TestProcessTreeRssSampler(unittest.TestCase):
    def test_tree_peak_includes_child_allocation(self):
        proc = subprocess.Popen(
            [sys.executable, '-c', PARENT],
            stdout=subprocess.PIPE, text=True)
        child_pid = None
        try:
            child_pid = int(proc.stdout.readline().strip())
            sampler = jt.ProcessTreeRssSampler(proc.pid)
            deadline = time.time() + 10
            while time.time() < deadline:
                sampler.sample()
                if sampler.peak_rss_mb > 35:
                    break
                time.sleep(0.1)
            # Parent python (~10-15MB) + child with 30MB touched.
            self.assertGreater(sampler.peak_rss_mb, 35)
            # Tree total must exceed the root process alone: the
            # child's allocation is counted, not just the parent.
            self.assertGreater(jt.tree_rss_mb(proc.pid),
                               jt.process_rss_mb(proc.pid) + 15)
            self.assertGreater(jt.process_rss_mb(child_pid), 25)
        finally:
            if child_pid:
                try:
                    os.kill(child_pid, 9)
                except OSError:
                    pass
            proc.kill()
            proc.wait(timeout=10)
            proc.stdout.close()

    def test_exited_pid_fails_soft(self):
        proc = subprocess.Popen([sys.executable, '-c', 'pass'])
        proc.wait(timeout=10)
        sampler = jt.ProcessTreeRssSampler(proc.pid)
        self.assertEqual(sampler.sample(), 0.0)
        self.assertEqual(sampler.peak_rss_mb, 0.0)
        self.assertEqual(jt.tree_rss_mb(proc.pid), 0.0)
        self.assertEqual(jt.process_rss_mb(999999999), 0.0)

    def test_cap_check(self):
        sampler = jt.ProcessTreeRssSampler(os.getpid(), cap_mb=300)
        sampler.sample()
        self.assertGreater(sampler.peak_rss_mb, 0)
        self.assertTrue(sampler.within_cap())
        tiny = jt.ProcessTreeRssSampler(os.getpid(), cap_mb=0.001)
        tiny.sample()
        self.assertFalse(tiny.within_cap())
        uncapped = jt.ProcessTreeRssSampler(os.getpid(), cap_mb=None)
        uncapped.sample()
        self.assertTrue(uncapped.within_cap())

    def test_missing_proc_root_fails_soft(self):
        sampler = jt.ProcessTreeRssSampler(
            os.getpid(), proc_root='/nonexistent-proc')
        self.assertEqual(sampler.sample(), 0.0)
        self.assertEqual(sampler.peak_rss_mb, 0.0)


class TestExtractChildRowsRead(unittest.TestCase):
    def test_s3_stderr_line(self):
        line = json.dumps({'rows_read': 12345,
                           'rows_read_source': 'libsql_result',
                           'statements': 7})
        self.assertEqual(jt.extract_child_rows_read(line), 12345)

    def test_multi_line_logs_sum_telemetry_only(self):
        text = '\n'.join([
            'starting job',
            json.dumps({'rows_read': 100, 'rows_read_source':
                        'libsql_result', 'statements': 2}),
            json.dumps({'ok': True, 'job': 'scan'}),
            json.dumps({'rows_read': 250, 'rows_read_source':
                        'libsql_result', 'statements': 3}),
            'done',
        ])
        self.assertEqual(jt.extract_child_rows_read(text), 350)

    def test_single_line_json_stdout_contract(self):
        # The child's one-line JSON result on stdout is parsed, not
        # disturbed; rows_read inside it counts once.
        text = json.dumps({'ok': True, 'rows_read': 42})
        self.assertEqual(jt.extract_child_rows_read(text), 42)

    def test_not_exposed_and_absent_return_none(self):
        line = json.dumps({'rows_read': None,
                           'rows_read_source': 'not_exposed',
                           'statements': 5})
        self.assertIsNone(jt.extract_child_rows_read(line))
        self.assertIsNone(jt.extract_child_rows_read('no telemetry'))
        self.assertIsNone(jt.extract_child_rows_read(''))
        self.assertIsNone(jt.extract_child_rows_read(None))

    def test_zero_is_real_zero_not_none(self):
        line = json.dumps({'rows_read': 0,
                           'rows_read_source': 'libsql_result',
                           'statements': 1})
        self.assertEqual(jt.extract_child_rows_read(line), 0)

    def test_bytes_and_camel_case_and_junk_values(self):
        self.assertEqual(
            jt.extract_child_rows_read(b'{"rowsRead": 9}\n'), 9)
        junk = '\n'.join([
            '{"rows_read": "lots"}',
            '{"rows_read": -5}',
            '{"rows_read": true}',
            'not json {rows_read: 3}',
            '{"rows_read": 11}',
        ])
        self.assertEqual(jt.extract_child_rows_read(junk), 11)


class TestTelemetryColumnsMigration(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.conn = sqlite3.connect(
            str(Path(self.tmp.name) / 'telemetry.sqlite'))
        self.conn.execute(
            'CREATE TABLE render_job_runs(namespace TEXT NOT NULL,'
            ' job TEXT NOT NULL, trade_date TEXT NOT NULL,'
            ' status TEXT NOT NULL, started_at TEXT,'
            ' finished_at TEXT, error_code TEXT,'
            ' PRIMARY KEY(namespace, job, trade_date))')
        self.conn.execute(
            "INSERT INTO render_job_runs VALUES"
            " ('paper_v2','scan','2026-12-18','ok',NULL,NULL,NULL)")
        self.conn.commit()

    def tearDown(self):
        self.conn.close()
        self.tmp.cleanup()

    def _columns(self):
        return [row[1] for row in self.conn.execute(
            'PRAGMA table_info(render_job_runs)')]

    def test_adds_columns_once_idempotent_rows_preserved(self):
        added = jt.ensure_job_telemetry_columns(self.conn)
        self.assertEqual(sorted(added), ['peak_rss_mb', 'rows_read'])
        self.assertIn('peak_rss_mb', self._columns())
        self.assertIn('rows_read', self._columns())
        # Second call is a no-op.
        self.assertEqual(jt.ensure_job_telemetry_columns(self.conn), [])
        rows = self.conn.execute(
            'SELECT namespace, job, status, peak_rss_mb, rows_read'
            ' FROM render_job_runs').fetchall()
        self.assertEqual(rows, [('paper_v2', 'scan', 'ok', None, None)])

    def test_record_job_telemetry_updates_existing_row(self):
        self.assertTrue(jt.record_job_telemetry(
            self.conn, 'paper_v2', 'scan', '2026-12-18',
            peak_rss_mb=123.5, rows_read=4567))
        row = self.conn.execute(
            'SELECT peak_rss_mb, rows_read FROM render_job_runs'
        ).fetchone()
        self.assertEqual(row, (123.5, 4567))
        # None preserves the stored value instead of wiping it.
        self.assertTrue(jt.record_job_telemetry(
            self.conn, 'paper_v2', 'scan', '2026-12-18',
            peak_rss_mb=None, rows_read=5000))
        row = self.conn.execute(
            'SELECT peak_rss_mb, rows_read FROM render_job_runs'
        ).fetchone()
        self.assertEqual(row, (123.5, 5000))
        # Unknown job row: no update, no exception, no new row.
        self.assertFalse(jt.record_job_telemetry(
            self.conn, 'paper_v2', 'nope', '2026-12-18',
            peak_rss_mb=1.0, rows_read=1))
        count = self.conn.execute(
            'SELECT COUNT(*) FROM render_job_runs').fetchone()[0]
        self.assertEqual(count, 1)

    def test_missing_table_fails_soft(self):
        conn = sqlite3.connect(':memory:')
        try:
            self.assertEqual(jt.ensure_job_telemetry_columns(conn), [])
        finally:
            conn.close()


if __name__ == '__main__':
    unittest.main()
