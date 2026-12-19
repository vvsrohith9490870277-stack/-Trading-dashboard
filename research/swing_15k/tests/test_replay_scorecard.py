"""SM-6 scorecard tests: metrics math, regime slices, 5 go-live gates,
seeded bootstrap reproducibility, CLI fixture-smoke + read-only --db."""
import json
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

from research.swing_15k.charges import delivery_charges
from research.swing_15k.scorecard import (bootstrap_drawdown, compute_metrics,
                                          go_live_verdict, scorecard)

ROOT = Path(__file__).resolve().parents[3]
CLI = ROOT / "scripts" / "replay_swing15k_vs_track_a.py"


def trade(entry=100.0, exit_price=120.0, qty=40, regime="BULL",
          entry_date="2027-01-04", exit_date="2027-01-25", risk=200.0):
    return {"symbol": "FIX", "qty": qty, "entry": entry, "exit": exit_price,
            "entry_date": entry_date, "exit_date": exit_date,
            "regime": regime, "risk_inr": risk}


def passing_trades(n=20, **over):
    # Gross +Rs800/trade on Rs4,000 ticket: charges ~Rs38 -> drag <5%.
    return [trade(**over) for _ in range(n)]


class MetricsTests(unittest.TestCase):
    def test_net_charges_slippage_exact(self):
        m = compute_metrics([trade()], broker="groww_angel",
                            slippage_bps=15)
        charges = delivery_charges("groww_angel", 4000.0, 4800.0).total
        self.assertEqual(m["total_charges_inr"], charges)
        self.assertAlmostEqual(m["total_slippage_inr"], 8800 * 0.0015)
        self.assertAlmostEqual(m["net_pnl_inr"], 800 - charges - 13.2)
        self.assertEqual(m["gross_profit_inr"], 800.0)
        self.assertAlmostEqual(m["charge_drag_pct_of_gross_profit"],
                               charges / 800 * 100, places=3)
        self.assertEqual(m["total_turnover_inr"], 8800.0)
        self.assertEqual(m["avg_holding_days"], 21.0)
        self.assertEqual(m["equity_source"], "derived_from_trades")

    def test_per_broker_drag_differs(self):
        card = scorecard({"S15K-A": passing_trades()})
        drags = {b: card["S15K-A"][b]["metrics"]
                 ["charge_drag_pct_of_gross_profit"]
                 for b in ("groww_angel", "fyers", "upstox")}
        self.assertEqual(len(set(drags.values())), 3)
        self.assertGreater(drags["upstox"], drags["groww_angel"])

    def test_regime_slicing_and_unknown_bucket(self):
        trades = passing_trades(3) + [trade(regime="bear"),
                                      trade(regime=None)]
        entry = scorecard({"S15K-A": trades},
                          brokers=("groww_angel",))["S15K-A"]["groww_angel"]
        self.assertEqual(entry["regimes"]["BULL"]["closed_trades"], 3)
        self.assertEqual(entry["regimes"]["BEAR"]["closed_trades"], 1)
        self.assertEqual(entry["regimes"]["UNKNOWN"]["closed_trades"], 1)
        self.assertNotIn("CHOPPY", entry["regimes"])

    def test_combined_pools_s15k_only_never_track_a(self):
        card = scorecard({"S15K-A": passing_trades(2),
                          "S15K-B": passing_trades(3),
                          "TRACK_A": passing_trades(7)},
                         brokers=("groww_angel",))
        combined = card["COMBINED"]["groww_angel"]["metrics"]
        self.assertEqual(combined["closed_trades"], 5)

    def test_supplied_daily_equity_drawdown_and_cagr(self):
        equity = [("2027-01-01", 15000.0), ("2027-02-01", 16000.0),
                  ("2027-03-01", 15500.0), ("2027-04-01", 16500.0)]
        m = compute_metrics(passing_trades(), equity_series=equity)
        self.assertEqual(m["equity_source"], "supplied_daily")
        self.assertEqual(m["max_drawdown_inr"], 500.0)
        self.assertIsNotNone(m["cagr_pct"])
        self.assertIsNotNone(m["sharpe_annualised"])
        self.assertIsNotNone(m["calmar"])

    def test_cagr_none_for_short_span(self):
        m = compute_metrics([trade()])
        self.assertIsNone(m["cagr_pct"])


class GateTests(unittest.TestCase):
    def verdict(self, trades, equity=None):
        metrics = compute_metrics(trades, equity_series=equity)
        return go_live_verdict(metrics, trades)

    def test_all_gates_pass(self):
        v = self.verdict(passing_trades(20))
        self.assertEqual(v["verdict"], "PASS")
        self.assertEqual(v["reasons"], [])
        self.assertTrue(all(g["pass"] for g in v["gates"]))

    def test_insufficient_sample_never_passes(self):
        v = self.verdict(passing_trades(2))
        self.assertEqual(v["verdict"], "FAIL")
        self.assertEqual(v["reasons"], ["INSUFFICIENT_SAMPLE"])

    def test_bear_and_choppy_entry_fails_gate4(self):
        for regime in ("BEAR", "CHOPPY"):
            trades = passing_trades(19) + [trade(regime=regime)]
            v = self.verdict(trades)
            self.assertEqual(v["verdict"], "FAIL")
            self.assertIn("zero_bear_or_choppy_entries", v["reasons"])

    def test_drawdown_at_1500_fails_gate2(self):
        equity = [("2027-01-01", 15000.0), ("2027-02-01", 13500.0),
                  ("2027-03-01", 17000.0)]
        v = self.verdict(passing_trades(20), equity=equity)
        self.assertIn("max_drawdown_below_1500_inr", v["reasons"])

    def test_high_charge_drag_fails_gate3(self):
        # Tiny gross profit per trade: charges swamp it.
        trades = [trade(exit_price=101.0) for _ in range(20)]
        v = self.verdict(trades)
        self.assertIn("charge_drag_below_25pct_of_gross_profit",
                      v["reasons"])

    def test_negative_net_fails_gate1_and_drag_none_fails_closed(self):
        trades = [trade(exit_price=90.0) for _ in range(20)]
        metrics = compute_metrics(trades)
        self.assertIsNone(metrics["charge_drag_pct_of_gross_profit"])
        v = go_live_verdict(metrics, trades)
        self.assertIn("positive_net_after_charges_and_15bps_slippage",
                      v["reasons"])
        self.assertIn("charge_drag_below_25pct_of_gross_profit",
                      v["reasons"])


class BootstrapTests(unittest.TestCase):
    def test_seeded_reproducible(self):
        trades = passing_trades(10) + [trade(exit_price=92.0)
                                       for _ in range(10)]
        first = bootstrap_drawdown(trades, seed=42, n=1000)
        second = bootstrap_drawdown(trades, seed=42, n=1000)
        self.assertEqual(first, second)
        self.assertGreater(first["p95_max_drawdown_inr"], 0)
        self.assertGreaterEqual(first["worst_max_drawdown_inr"],
                                first["p95_max_drawdown_inr"])

    def test_empty_trades_zero(self):
        self.assertEqual(bootstrap_drawdown([])["p95_max_drawdown_inr"], 0.0)


class CliTests(unittest.TestCase):
    def run_cli(self, *args):
        return subprocess.run([sys.executable, str(CLI), *args],
                              capture_output=True, text=True, cwd=ROOT)

    def test_fixture_smoke_writes_stamped_json_and_md(self):
        with tempfile.TemporaryDirectory() as tmp:
            out_json, out_md = f"{tmp}/s.json", f"{tmp}/s.md"
            proc = self.run_cli("--fixture-smoke", "--out-json", out_json,
                                "--out-md", out_md)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            report = json.loads(Path(out_json).read_text())
            self.assertIn("FIXTURE SMOKE ONLY", report["stamp"])
            self.assertIn("NOT REAL HISTORY PROOF",
                          Path(out_md).read_text())
            for strategy in ("S15K-A", "S15K-B", "S15K-C", "TRACK_A",
                             "COMBINED"):
                self.assertIn(strategy, report["scorecard"])
                self.assertEqual(
                    set(report["scorecard"][strategy]),
                    {"groww_angel", "fyers", "upstox"})

    def test_db_mode_read_only_and_regime_join(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = f"{tmp}/export.sqlite"
            conn = sqlite3.connect(db)
            conn.execute("CREATE TABLE swing15k_shadow_runs"
                         "(run_date TEXT PRIMARY KEY, regime TEXT)")
            conn.execute("CREATE TABLE swing15k_shadow_trades"
                         "(trade_id TEXT PRIMARY KEY, symbol TEXT,"
                         " strategy_id TEXT, entry_date TEXT, exit_date TEXT,"
                         " entry_price REAL, exit_price REAL, qty INTEGER,"
                         " gross_pnl_inr REAL, r_multiple REAL)")
            conn.execute("INSERT INTO swing15k_shadow_runs VALUES"
                         "('2027-01-04','bull')")
            conn.execute("INSERT INTO swing15k_shadow_trades VALUES"
                         "('t1','FIX','S15K-A','2027-01-04','2027-01-25',"
                         "100,120,40,800,3.5)")
            conn.commit()
            conn.close()
            before = Path(db).read_bytes()
            out_json = f"{tmp}/s.json"
            proc = self.run_cli("--db", db, "--broker", "angel",
                                "--start", "2027-01-01", "--end",
                                "2027-03-31", "--out-json", out_json)
            self.assertEqual(proc.returncode, 0, proc.stderr)
            self.assertEqual(Path(db).read_bytes(), before)  # read-only
            report = json.loads(Path(out_json).read_text())
            self.assertIsNone(report["stamp"])
            entry = report["scorecard"]["S15K-A"]["groww_angel"]
            self.assertEqual(entry["metrics"]["closed_trades"], 1)
            self.assertIn("BULL", entry["regimes"])
            self.assertTrue(any("track_a_trades table absent" in n
                                for n in report["notes"]))


if __name__ == "__main__":
    unittest.main()
