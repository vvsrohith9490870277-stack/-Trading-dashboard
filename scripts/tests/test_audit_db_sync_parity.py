"""N3 tests: read-only DB sync parity auditor. Zero network, temp SQLite only."""
import contextlib
import io
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import audit_db_sync_parity as auditor


def make_db(path, rows=((1, "2026-12-18", "RELIANCE-EQ", 10.5),
                        (2, "2026-12-18", "TCS-EQ", 20.0),
                        (3, "2026-12-17", "INFY-EQ", 30.25)),
            extra_table=True):
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE paper_signals "
                 "(id INTEGER PRIMARY KEY, trade_date TEXT, symbol TEXT, price REAL)")
    conn.executemany("INSERT INTO paper_signals VALUES (?,?,?,?)", rows)
    if extra_table:
        conn.execute("CREATE TABLE render_job_runs "
                     "(id INTEGER PRIMARY KEY, recorded_at TEXT, job TEXT, status TEXT)")
        conn.execute("INSERT INTO render_job_runs VALUES "
                     "(1,'2026-12-18T19:00:00+05:30','db_sync','ok')")
    conn.commit()
    conn.close()
    return str(path)


class ParityTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.src = make_db(self.dir / "source.db")
        self.tgt = make_db(self.dir / "target.db")

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *args):
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            code = auditor.main(list(args))
        return code, out.getvalue()

    def test_identical_dbs_pass_exit_0(self):
        code, out = self.run_main("--source", self.src, "--target", self.tgt)
        self.assertEqual(code, 0)
        self.assertIn("PASS", out)
        report = auditor.audit(self.src, self.tgt)
        self.assertTrue(report["ok"])
        self.assertEqual({t["table"]: t["status"] for t in report["tables"]},
                         {"paper_signals": "PASS", "render_job_runs": "PASS"})

    def test_missing_row_is_drift_with_exact_table_and_delta(self):
        conn = sqlite3.connect(self.tgt)
        conn.execute("DELETE FROM paper_signals WHERE id=2")
        conn.commit(); conn.close()
        code, out = self.run_main("--source", self.src, "--target", self.tgt, "--json")
        self.assertEqual(code, 1)
        report = json.loads(out)
        self.assertFalse(report["ok"])
        row = next(t for t in report["tables"] if t["table"] == "paper_signals")
        self.assertEqual(row["status"], "DRIFT")
        self.assertEqual(row["delta"]["window_count"], -1)
        other = next(t for t in report["tables"] if t["table"] == "render_job_runs")
        self.assertEqual(other["status"], "PASS")

    def test_stale_timestamp_is_drift(self):
        conn = sqlite3.connect(self.tgt)
        conn.execute("UPDATE render_job_runs SET recorded_at='2026-12-17T19:00:00+05:30'")
        conn.commit(); conn.close()
        report = auditor.audit(self.src, self.tgt)
        row = next(t for t in report["tables"] if t["table"] == "render_job_runs")
        self.assertEqual(row["status"], "DRIFT")
        self.assertFalse(row["delta"]["latest_match"])

    def test_missing_table_handled_cleanly(self):
        tgt = make_db(self.dir / "partial.db", extra_table=False)
        code, out = self.run_main("--source", self.src, "--target", tgt, "--json")
        self.assertEqual(code, 1)
        report = json.loads(out)
        row = next(t for t in report["tables"] if t["table"] == "render_job_runs")
        self.assertEqual(row["status"], "MISSING_TABLE")
        self.assertEqual(row["missing_in"], "target")

    def test_tables_filter_limits_scope(self):
        report = auditor.audit(self.src, self.tgt, tables=["paper_signals"])
        self.assertEqual([t["table"] for t in report["tables"]], ["paper_signals"])

    def test_schema_drift_detected(self):
        conn = sqlite3.connect(self.tgt)
        conn.execute("ALTER TABLE paper_signals ADD COLUMN note TEXT")
        conn.commit(); conn.close()
        report = auditor.audit(self.src, self.tgt, tables=["paper_signals"])
        self.assertEqual(report["tables"][0]["status"], "DRIFT")
        self.assertIn("schema", report["tables"][0]["reasons"])

    def test_old_row_outside_window_not_scanned(self):
        # Bounded-window contract: a difference older than the window is
        # intentionally not read (low read budget), so it reports PASS.
        rows = [(1, "2026-12-18", "RELIANCE-EQ", 10.5),
                (2, "2026-01-05", "TCS-EQ", 20.0)]
        src = make_db(self.dir / "s2.db", rows=rows, extra_table=False)
        altered_old = [rows[0], (2, "2026-01-05", "TCS-EQ", 99.0)]
        tgt = make_db(self.dir / "t2.db", rows=altered_old, extra_table=False)
        report = auditor.audit(src, tgt, tables=["paper_signals"], window_days=7)
        self.assertEqual(report["tables"][0]["status"], "PASS")
        wide = auditor.audit(src, tgt, tables=["paper_signals"], window_days=400)
        self.assertEqual(wide["tables"][0]["status"], "DRIFT")

    def test_forbidden_write_statements_raise(self):
        for sql in ("INSERT INTO t VALUES (1)", "UPDATE t SET x=1",
                    "DELETE FROM t", "DROP TABLE t", "ALTER TABLE t ADD x",
                    "CREATE TABLE t (x)", "REPLACE INTO t VALUES (1)",
                    "VACUUM", "ATTACH 'x.db' AS x",
                    "SELECT 1; DELETE FROM t", "PRAGMA journal_mode=WAL"):
            with self.assertRaises(auditor.WriteGuardError, msg=sql):
                auditor.guard_sql(sql)
        auditor.guard_sql("SELECT MAX(trade_date) FROM paper_signals")
        auditor.guard_sql('PRAGMA table_info("paper_signals")')

    def test_opened_connection_is_read_only(self):
        conn = auditor.open_readonly(self.src)
        try:
            with self.assertRaises(sqlite3.Error):
                conn.execute("INSERT INTO paper_signals VALUES (9,'2026-12-18','X',1)")
            with self.assertRaises(sqlite3.Error):
                conn.execute("DROP TABLE paper_signals")
        finally:
            conn.close()

    def test_archive_target_refused(self):
        for name in ("paper_v1.db", "tradinghistory-rohithvvs.db"):
            code, out = self.run_main("--source", self.src,
                                      "--target", str(self.dir / name))
            self.assertEqual(code, 2, name)
            self.assertIn("refused", out.lower())

    def test_remote_spec_refused_zero_network(self):
        for spec in ("libsql://example.invalid/db", "https://example.invalid/db",
                     "wss://example.invalid/db"):
            with self.assertRaises(auditor.WriteGuardError, msg=spec):
                auditor.open_readonly(spec)
        source = Path(auditor.__file__).read_text()
        for banned in ("import socket", "import urllib", "import requests",
                       "http.client"):
            self.assertNotIn(banned, source)

    def test_missing_file_is_error_not_created(self):
        missing = self.dir / "nope.db"
        code, _ = self.run_main("--source", str(missing), "--target", self.tgt)
        self.assertEqual(code, 2)
        self.assertFalse(missing.exists())


if __name__ == "__main__":
    unittest.main()
