"""SM-8 shadow runner tests: schema contract, multi-day forward run,
bear/choppy zero-entry, DD pause, stop exit + Groww charges, idempotency,
zero paper_v2 writes, feature-flag CLI."""
import importlib.util
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
ROOT = HERE.parents[1]
spec = importlib.util.spec_from_file_location(
    "swing15k_shadow_runner", HERE / "swing15k_shadow_runner.py")
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)

from research.swing_15k.charges import round_trip_charges  # noqa: E402


def make_db(regime="bull", regime_date="2026-12-21"):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT,"
                 " open REAL, high REAL, low REAL, close REAL,"
                 " volume INTEGER, PRIMARY KEY(trade_date, symbol))")
    conn.execute("CREATE TABLE market_regime_daily(trade_date TEXT"
                 " PRIMARY KEY, regime_raw TEXT, regime TEXT,"
                 " inputs_json TEXT, policy_version TEXT, computed_at TEXT)")
    conn.execute("INSERT INTO market_regime_daily VALUES(?,?,?,?,?,?)",
                 (regime_date, regime, regime, "{}", "v1", "t"))
    # Track A sentinel: must never be written by the shadow runner.
    conn.execute("CREATE TABLE paper_v2_positions(symbol TEXT, qty INTEGER)")
    conn.execute("INSERT INTO paper_v2_positions VALUES('TRACKA', 7)")
    conn.commit()
    return conn


def add_bar(conn, date, symbol, open_, high, low, close):
    conn.execute("INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,100000)",
                 (date, symbol, open_, high, low, close))
    conn.commit()


def set_regime(conn, date, regime):
    conn.execute("INSERT OR REPLACE INTO market_regime_daily VALUES"
                 "(?,?,?,?,?,?)", (date, regime, regime, "{}", "v1", "t"))
    conn.commit()


def candidate(symbol="AAA", sector="Bank", score=85.0, entry=100.0,
              stop=95.0, strategy="S15K-A"):
    return {"symbol": symbol, "strategy_id": strategy, "score": score,
            "entry_ref": entry, "stop_price": stop, "sector": sector}


class ShadowRunnerTests(unittest.TestCase):
    def test_schema_contract_exact_columns(self):
        conn = make_db()
        runner.ensure_schema(conn)
        expected = {
            "swing15k_shadow_runs": ["run_date", "regime",
                "sleeve_capital_inr", "cash_inr", "open_risk_inr",
                "realized_pnl_inr", "unrealized_pnl_inr", "drawdown_inr",
                "paused_for_dd", "candidate_count", "notes", "updated_at"],
            "swing15k_shadow_candidates": ["run_date", "symbol",
                "strategy_id", "score", "entry_ref", "stop_price",
                "gap_skip_ceiling", "gtt_limit_price", "qty", "ticket_inr",
                "risk_inr", "sector", "status", "skip_reason"],
            "swing15k_shadow_positions": ["position_id", "symbol",
                "strategy_id", "sector", "entry_date", "entry_price",
                "stop_price", "trail_stop", "qty", "risk_inr", "days_held",
                "last_close", "unrealized_pnl_inr", "status", "updated_at"],
            "swing15k_shadow_trades": ["trade_id", "symbol", "strategy_id",
                "entry_date", "exit_date", "entry_price", "exit_price",
                "qty", "gross_pnl_inr", "charges_groww_inr",
                "net_pnl_groww_inr", "r_multiple", "exit_reason"],
        }
        for table, columns in expected.items():
            actual = [r[1] for r in conn.execute(
                f"PRAGMA table_info({table})")]
            self.assertEqual(actual, columns, table)

    def test_multi_day_fill_mark_stop_exit_and_charges(self):
        conn = make_db()
        day1 = runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        self.assertEqual(day1["candidate_count"], 1)
        cand = conn.execute("SELECT status, qty, gap_skip_ceiling,"
                            " gtt_limit_price, risk_inr FROM"
                            " swing15k_shadow_candidates").fetchone()
        self.assertEqual(cand[0], "ACCEPTED_PENDING")
        self.assertEqual(cand[1], 40)               # floor(200/5)
        self.assertAlmostEqual(cand[2], 101.5)      # +1.5% ceiling
        self.assertAlmostEqual(cand[3], 99.5)       # -0.5% GTT limit
        self.assertLessEqual(cand[4], 200.0)
        # Day 2: fills at open 100.5 (within ceiling), marks up.
        add_bar(conn, "2026-12-22", "AAA", 100.5, 104, 100, 103)
        runner.run_shadow_day(conn, "2026-12-22", [])
        pos = conn.execute("SELECT status, entry_price, unrealized_pnl_inr"
                           " FROM swing15k_shadow_positions").fetchone()
        self.assertEqual(pos[0], "OPEN")
        self.assertEqual(pos[1], 100.5)
        self.assertAlmostEqual(pos[2], 40 * 2.5)
        # Day 3: low through stop (95.5 re-anchored) -> stop exit.
        add_bar(conn, "2026-12-23", "AAA", 98, 99, 94, 95)
        day3 = runner.run_shadow_day(conn, "2026-12-23", [])
        trade = conn.execute("SELECT exit_price, gross_pnl_inr,"
                             " charges_groww_inr, net_pnl_groww_inr,"
                             " exit_reason FROM swing15k_shadow_trades"
                             ).fetchone()
        self.assertEqual(trade[4], "stop")
        self.assertAlmostEqual(trade[0], 95.5)
        self.assertAlmostEqual(trade[1], 40 * (95.5 - 100.5))
        self.assertAlmostEqual(
            trade[2],
            round_trip_charges("groww_angel", 40, 100.5, 95.5).total)
        self.assertAlmostEqual(trade[3], trade[1] - trade[2])
        self.assertAlmostEqual(day3["realized_pnl_inr"], trade[3])
        self.assertEqual(conn.execute(
            "SELECT status FROM swing15k_shadow_positions").fetchone()[0],
            "CLOSED")

    def test_gap_skip_cancels_pending(self):
        conn = make_db()
        runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        add_bar(conn, "2026-12-22", "AAA", 103, 104, 102, 103)  # >101.5
        runner.run_shadow_day(conn, "2026-12-22", [])
        self.assertEqual(conn.execute(
            "SELECT status FROM swing15k_shadow_positions").fetchone()[0],
            "CANCELLED")
        self.assertEqual(conn.execute(
            "SELECT COUNT(*) FROM swing15k_shadow_trades").fetchone()[0], 0)

    def test_bear_and_choppy_zero_entries(self):
        for regime in ("bear", "choppy"):
            conn = make_db(regime=regime)
            summary = runner.run_shadow_day(conn, "2026-12-21",
                                            [candidate()])
            self.assertEqual(summary["regime"], regime)
            row = conn.execute("SELECT status, skip_reason FROM"
                               " swing15k_shadow_candidates").fetchone()
            self.assertEqual(row[0], "SKIPPED")
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM swing15k_shadow_positions"
            ).fetchone()[0], 0)

    def test_slot_sector_score_and_risk_caps(self):
        conn = make_db()
        cands = [candidate("AAA", "Bank", 90), candidate("BBB", "Bank", 89),
                 candidate("CCC", "IT", 88), candidate("DDD", "Auto", 87),
                 candidate("EEE", "Pharma", 86),
                 candidate("FFF", "Metal", 60)]
        runner.run_shadow_day(conn, "2026-12-21", cands)
        rows = dict(conn.execute(
            "SELECT symbol, status || ':' || COALESCE(skip_reason,'')"
            " FROM swing15k_shadow_candidates").fetchall())
        self.assertTrue(rows["AAA"].startswith("ACCEPTED"))
        self.assertIn("sector_cap_1", rows["BBB"])
        self.assertTrue(rows["CCC"].startswith("ACCEPTED"))
        # Rs500 total-risk cap binds before 3 slots: min risk/position is
        # ~Rs175 (Rs5k ticket x 3.5% stop band), so 3 x 175 > 500.
        self.assertIn("max_total_open_risk_500", rows["DDD"])
        self.assertIn("max_total_open_risk_500", rows["EEE"])
        self.assertIn("score_below_70", rows["FFF"])
        open_risk = conn.execute(
            "SELECT SUM(risk_inr) FROM swing15k_shadow_positions"
        ).fetchone()[0]
        self.assertLessEqual(open_risk, 500.0)

    def test_drawdown_pause_blocks_new_entries(self):
        conn = make_db()
        runner.ensure_schema(conn)
        # Prior peak equity 16,600, realised loss brings equity to
        # 15,000-100=14,900 -> drawdown 1,700 >= 1,500 pause.
        conn.execute("INSERT INTO swing15k_shadow_runs VALUES"
                     "('2026-12-18','bull',15000,15000,0,1600,0,0,0,0,'','t')")
        conn.execute("INSERT INTO swing15k_shadow_trades VALUES"
                     "('x','ZZZ','S15K-A','2026-12-14','2026-12-21',100,90,"
                     "10,-100,0,-100,-0.5,'stop')")
        conn.commit()
        summary = runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        self.assertEqual(summary["paused_for_dd"], 1)
        self.assertGreaterEqual(summary["drawdown_inr"], 1500)
        row = conn.execute("SELECT status, skip_reason FROM"
                           " swing15k_shadow_candidates").fetchone()
        self.assertEqual(tuple(row), ("SKIPPED", "drawdown_pause"))

    def test_idempotent_rerun_same_date(self):
        conn = make_db()
        runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        again = runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        self.assertTrue(again["idempotent_noop"])
        for table in ("swing15k_shadow_runs", "swing15k_shadow_candidates",
                      "swing15k_shadow_positions"):
            self.assertEqual(conn.execute(
                f"SELECT COUNT(*) FROM {table}").fetchone()[0], 1, table)

    def test_zero_paper_v2_writes(self):
        conn = make_db()
        runner.run_shadow_day(conn, "2026-12-21", [candidate()])
        add_bar(conn, "2026-12-22", "AAA", 100.5, 104, 100, 103)
        runner.run_shadow_day(conn, "2026-12-22", [])
        self.assertEqual([tuple(r) for r in conn.execute(
            "SELECT * FROM paper_v2_positions").fetchall()],
            [("TRACKA", 7)])


class CliTests(unittest.TestCase):
    def run_cli(self, db, *args, env=None):
        full_env = {**os.environ, **(env or {})}
        full_env.pop("SWING15K_SHADOW_ENABLED", None)
        if env:
            full_env.update(env)
        return subprocess.run(
            [sys.executable, str(HERE / "swing15k_shadow_runner.py"),
             "--db", db, "--as-of", "2026-12-21", *args],
            capture_output=True, text=True, cwd=ROOT, env=full_env)

    def make_file_db(self, tmp):
        db = str(Path(tmp) / "shadow.sqlite")
        conn = sqlite3.connect(db)
        conn.execute("CREATE TABLE market_regime_daily(trade_date TEXT"
                     " PRIMARY KEY, regime TEXT)")
        conn.execute("INSERT INTO market_regime_daily VALUES"
                     "('2026-12-21','bull')")
        conn.commit()
        conn.close()
        return db

    def test_live_refused_without_flag_and_dry_run_writes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.make_file_db(tmp)
            proc = self.run_cli(db, "--live")
            self.assertEqual(proc.returncode, 2)
            self.assertIn("SWING15K_SHADOW_ENABLED_not_1", proc.stdout)
            proc = self.run_cli(db, "--dry-run")
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(json.loads(proc.stdout)["mode"], "dry_run")
            conn = sqlite3.connect(db)
            tables = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'")}
            self.assertNotIn("swing15k_shadow_runs", tables)
            conn.close()

    def test_live_with_flag_writes_shadow_only(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = self.make_file_db(tmp)
            proc = self.run_cli(db, "--live",
                                env={"SWING15K_SHADOW_ENABLED": "1"})
            self.assertEqual(proc.returncode, 0, proc.stderr)
            conn = sqlite3.connect(db)
            self.assertEqual(conn.execute(
                "SELECT COUNT(*) FROM swing15k_shadow_runs").fetchone()[0],
                1)
            conn.close()


if __name__ == "__main__":
    unittest.main()
