"""Tests for scripts/estimate_jan1_quota.py (N5, ops/post-jan1-quota-plan-w52).

Pure/offline: no network, no Turso. Run IST then UTC:
  TZ=Asia/Kolkata python3 -m unittest scripts.tests.test_estimate_jan1_quota
or directly: python3 scripts/tests/test_estimate_jan1_quota.py
"""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "scripts"))
import estimate_jan1_quota as eq  # noqa: E402


def base_kwargs(**over):
    kw = dict(
        current_reads=10_000_000,
        current_writes=500_000,
        table_counts={"paper_qualifier_states": 2_000_000,
                      "daily_ohlcv": 421_000},
        ledger_extract_rows=50_000,
        archive_rows=421_000,
        daily_reads=5_000_000,
        daily_writes=100_000,
        days_remaining=20,
    )
    kw.update(over)
    return kw


class EstimateTests(unittest.TestCase):
    def test_safe_budget_is_go(self):
        r = eq.estimate(**base_kwargs())
        self.assertEqual(r["verdict"], "GO")
        # G3 index: reads+writes = table rows each; extract/archive read-only.
        self.assertEqual(r["tasks"]["gate_g3_indexes"]["reads"], 2_000_000)
        self.assertEqual(r["tasks"]["gate_g3_indexes"]["writes"], 2_000_000)
        self.assertEqual(r["tasks"]["wp52_1_ledger_extract"]["reads"], 50_000)
        self.assertEqual(r["tasks"]["wp52_1_ledger_extract"]["writes"], 0)
        self.assertEqual(r["tasks"]["archive_export"]["reads"], 421_000)
        self.assertEqual(r["tasks"]["steady_state"]["reads"], 100_000_000)
        self.assertEqual(r["projected_reads"],
                         10_000_000 + 2_000_000 + 50_000 + 421_000 + 100_000_000)
        self.assertLessEqual(r["projected_reads"], r["read_hold_threshold"])
        self.assertLessEqual(r["projected_writes"], r["write_hold_threshold"])

    def test_reads_over_80pct_is_hold(self):
        r = eq.estimate(**base_kwargs(current_reads=350_000_000))
        self.assertEqual(r["verdict"], "HOLD")
        self.assertTrue(any("reads" in reason for reason in r["hold_reasons"]))
        self.assertGreater(r["projected_reads"], 400_000_000)  # 80% of 500M

    def test_writes_over_85pct_is_hold(self):
        r = eq.estimate(**base_kwargs(current_writes=7_000_000))
        self.assertEqual(r["verdict"], "HOLD")
        self.assertTrue(any("writes" in reason for reason in r["hold_reasons"]))
        self.assertGreater(r["projected_writes"], 8_500_000)  # 85% of 10M

    def test_exactly_at_threshold_is_go(self):
        # Projected reads exactly 400M must not HOLD (rule is strictly >).
        kw = base_kwargs(current_reads=0, table_counts={},
                         ledger_extract_rows=0, archive_rows=0,
                         daily_reads=20_000_000, daily_writes=0,
                         days_remaining=20)
        r = eq.estimate(**kw)
        self.assertEqual(r["projected_reads"], 400_000_000)
        self.assertEqual(r["verdict"], "GO")

    def test_missing_table_and_zero_division_safety(self):
        r = eq.estimate(**base_kwargs(table_counts={}))
        self.assertEqual(r["tasks"]["gate_g3_indexes"]["reads"], 0)
        self.assertTrue(any("paper_qualifier_states" in w
                            for w in r["warnings"]))
        with self.assertRaises(ValueError):
            eq.estimate(**base_kwargs(read_quota=0))
        with self.assertRaises(ValueError):
            eq.estimate(**base_kwargs(write_quota=-1))
        with self.assertRaises(ValueError):
            eq.estimate(**base_kwargs(current_reads=-5))

    def test_deterministic_json_output(self):
        a = eq.estimate(**base_kwargs())
        b = eq.estimate(**base_kwargs())
        self.assertEqual(json.dumps(a, sort_keys=True),
                         json.dumps(b, sort_keys=True))
        # JSON-serialisable as-is, stable key order in CLI output.
        self.assertEqual(json.loads(json.dumps(a))["verdict"], "GO")

    def test_batch_split_recommendation_on_hold(self):
        r = eq.estimate(**base_kwargs(current_reads=399_000_000,
                                      daily_reads=0, days_remaining=10))
        self.assertEqual(r["verdict"], "HOLD")
        rec = r["recommendation"]
        # Headroom to 400M after current+steady: 1M < task reads 2,471,000,
        # so the recommendation must name a batch split / deferral.
        self.assertIn("batch", rec.lower())
        self.assertGreaterEqual(r["recommended_days_for_tasks"], 1)

    def test_days_remaining_from_as_of(self):
        self.assertEqual(eq.days_remaining_in_month("2027-01-01"), 30)
        self.assertEqual(eq.days_remaining_in_month("2027-01-31"), 0)
        self.assertEqual(eq.days_remaining_in_month("2027-02-01"), 27)

    def test_sqlite_table_counts_read_only(self):
        with tempfile.TemporaryDirectory() as td:
            db = Path(td) / "local.db"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE paper_qualifier_states (id INTEGER)")
            conn.executemany("INSERT INTO paper_qualifier_states VALUES (?)",
                             [(i,) for i in range(7)])
            conn.commit(); conn.close()
            counts = eq.table_counts_from_sqlite(
                str(db), ["paper_qualifier_states", "no_such_table"])
            self.assertEqual(counts["paper_qualifier_states"], 7)
            self.assertNotIn("no_such_table", counts)

    def test_cli_json_go_and_hold_exit_codes(self):
        script = str(ROOT / "scripts" / "estimate_jan1_quota.py")
        go = subprocess.run(
            [sys.executable, script, "--current-reads", "1000000",
             "--current-writes", "100000", "--daily-reads", "1000000",
             "--daily-writes", "10000", "--days-remaining", "10",
             "--ledger-rows", "1000", "--archive-rows", "2000",
             "--table-counts-json", '{"paper_qualifier_states": 3000}',
             "--json"], capture_output=True, text=True)
        self.assertEqual(go.returncode, 0, go.stderr)
        self.assertEqual(json.loads(go.stdout)["verdict"], "GO")
        hold = subprocess.run(
            [sys.executable, script, "--current-reads", "499000000",
             "--current-writes", "100000", "--json"],
            capture_output=True, text=True)
        self.assertEqual(hold.returncode, 1, hold.stderr)
        self.assertEqual(json.loads(hold.stdout)["verdict"], "HOLD")


if __name__ == "__main__":
    unittest.main()
