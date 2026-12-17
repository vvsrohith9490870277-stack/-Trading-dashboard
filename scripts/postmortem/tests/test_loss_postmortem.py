"""WP-52.1 loss post-mortem tests (fixtures only; no Turso access)."""
import json
import sqlite3
import sys
import tempfile
import types
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
POSTMORTEM = HERE.parent
sys.path.insert(0, str(POSTMORTEM))

import extract_ledger  # noqa: E402
import loss_postmortem as pm  # noqa: E402

FIXTURE = POSTMORTEM / "fixtures" / "fixture_trades.json"


def fixture_trades():
    return json.loads(FIXTURE.read_text())["trades"]


def fake_regime_module():
    mod = types.ModuleType("market_regime")
    mod.classify_day = lambda inputs, policy: "bear"
    mod.apply_hysteresis = lambda raw, days=2: list(raw)
    mod.fitness_for = lambda sid, regime, matrix: (
        "not" if regime == "bear" else "best")
    return mod


class BucketTests(unittest.TestCase):
    def test_one_trade_per_bucket_with_regime_module(self):
        report = pm.analyse(fixture_trades(), regime_module=fake_regime_module())
        by_id = {t["trade_id"]: t["primary_bucket"] for t in report["trades"]}
        self.assertEqual(by_id["FIX-BUG-1"], "app_execution_bug")
        self.assertEqual(by_id["FIX-CHG-1"], "charges_slippage_drag")
        self.assertEqual(by_id["FIX-REG-1"], "regime_mismatch")
        self.assertEqual(by_id["FIX-EDGE-1"], "strategy_edge")
        # Every closed trade gets exactly one primary bucket.
        self.assertEqual(sum(b["count"] for b in report["buckets"].values()),
                         len(fixture_trades()))

    def test_gross_win_net_loss_is_charges_bucket(self):
        trade = [t for t in fixture_trades() if t["trade_id"] == "FIX-CHG-1"][0]
        self.assertGreater(trade["gross_paise"], 0)
        self.assertLessEqual(trade["net_paise"], 0)
        out = pm.classify_trade(trade, regime_module=fake_regime_module())
        self.assertEqual(out["primary_bucket"], "charges_slippage_drag")
        self.assertIn("gross_win_net_loss", out["secondary_flags"])

    def test_regime_pending_path_never_guesses(self):
        trade = [t for t in fixture_trades() if t["trade_id"] == "FIX-REG-1"][0]
        out = pm.classify_trade(trade, regime_module=None)
        self.assertNotEqual(out["primary_bucket"], "regime_mismatch")
        self.assertIn("regime_pending_wp_52_6a", out["secondary_flags"])
        report = pm.analyse(fixture_trades(), regime_module=None)
        self.assertEqual(report["regime_status"], "pending WP-52.6a")
        self.assertEqual(report["buckets"]["regime_mismatch"]["count"], 0)

    def test_bug_flags_each_trigger(self):
        base = dict(fixture_trades()[3])  # clean strategy-edge trade
        cases = [
            ("execution_path_fallback_open", {"entry_execution_path": "FALLBACK_OPEN"}),
            ("execution_path_ltp_legacy", {"exit_execution_path": "LTP_LEGACY"}),
            ("fill_after_eligible_date", {"exit_date": "2026-12-11"}),
            ("late_exit_vs_first_qualifying_close",
             {"first_qualifying_exit_date": "2026-12-08"}),
            ("duplicate_fill", {"duplicate_fill": True}),
            ("orphan_fill", {"orphan_fill": True}),
            ("outage_or_stale_mark_session", {"outage_sessions": ["2026-12-04"]}),
            ("fill_vs_bhavcopy_open_beyond_modelled_plus_25bps",
             {"entry_price": 402.0}),  # 50bps adverse vs 400 open, modelled 8
        ]
        for flag, patch in cases:
            trade = {**base, **patch}
            out = pm.classify_trade(trade, regime_module=fake_regime_module())
            self.assertEqual(out["primary_bucket"], "app_execution_bug", flag)
            self.assertIn(flag, out["secondary_flags"], flag)

    def test_fill_within_modelled_plus_25bps_is_not_bug(self):
        base = dict(fixture_trades()[3])
        trade = {**base, "entry_price": 401.0}  # 25bps adverse, limit is 33bps
        out = pm.classify_trade(trade, regime_module=fake_regime_module())
        self.assertEqual(out["primary_bucket"], "strategy_edge")

    def test_small_sample_labelled_insufficient(self):
        report = pm.analyse(fixture_trades(), regime_module=fake_regime_module())
        self.assertTrue(report["insufficient_sample"])
        self.assertIn("insufficient sample", report["sample_label"])
        many = [dict(fixture_trades()[3], trade_id=f"T{i}") for i in range(30)]
        report30 = pm.analyse(many, regime_module=fake_regime_module())
        self.assertFalse(report30["insufficient_sample"])


class ChargesTests(unittest.TestCase):
    def test_fill_charges_hand_computed_15k(self):
        # Rs15,000 turnover = 1,500,000 paise, frozen charge_rates.json.
        self.assertEqual(pm.fill_charges_paise(1_500_000, "BUY")["total"], 4142)
        self.assertEqual(
            pm.fill_charges_paise(1_500_000, "SELL", overnight_dp=True)["total"],
            5392)
        # Round trip Rs95.34; with 8bps slippage each side Rs119.34.
        self.assertEqual(4142 + 5392, 9534)

    def test_recost_at_15k_hand_computed(self):
        trade = {"entry_price": 100.0, "exit_price": 101.0}
        out = pm.recost_at_15k(trade)
        self.assertEqual(out["shares"], 150)
        self.assertEqual(out["gross_paise"], 15000)
        self.assertEqual(out["charges_paise"], 4142 + 5393)
        self.assertEqual(out["net_paise"], 15000 - 9535)
        # 8bps slippage on each leg turnover: 1200 + 1212 paise.
        self.assertEqual(out["slippage_paise"], 2412)
        self.assertEqual(out["net_with_slippage_paise"], 15000 - 9535 - 2412)

    def test_recost_not_fillable_above_15k(self):
        out = pm.recost_at_15k({"entry_price": 20000.0, "exit_price": 21000.0})
        self.assertEqual(out["shares"], 0)
        self.assertFalse(out["fillable"])


class CappedVsShadowTests(unittest.TestCase):
    def test_capped_vs_shadow_comparison(self):
        report = pm.analyse(fixture_trades(), regime_module=fake_regime_module())
        comp = report["capped_vs_shadow"]
        # 4 of 5 fixture trades carry a matched shadow net.
        self.assertEqual(comp["matched_trades"], 4)
        self.assertEqual(comp["capped_net_paise"], -390000 - 15000 - 480000 - 270000)
        self.assertEqual(comp["shadow_net_paise"], -120000 - 15000 - 200000 - 90000)
        self.assertEqual(comp["delta_paise"],
                         comp["shadow_net_paise"] - comp["capped_net_paise"])
        self.assertIn("2026-11-26", comp["note"])


class ExtractClientTests(unittest.TestCase):
    def test_extract_client_is_select_only(self):
        calls = []

        class FakeRO:
            def query(self, sql, args=()):
                calls.append(sql)
                return [{"n": 1}]

            def batch(self, statements):  # must never be reached
                raise AssertionError("batch reached")

        client = extract_ledger.SelectOnlyClient(FakeRO())
        self.assertEqual(client.query("SELECT 1"), [{"n": 1}])
        for bad in ("INSERT INTO t VALUES (1)", "UPDATE t SET x=1",
                    "DELETE FROM t", "DROP TABLE t", "SELECT 1; SELECT 2",
                    "PRAGMA table_info(t)", "WITH x AS (SELECT 1) DELETE FROM t"):
            with self.assertRaises(PermissionError, msg=bad):
                client.query(bad)
        with self.assertRaises(PermissionError):
            client.batch([("INSERT INTO t VALUES (1)", ())])
        with self.assertRaises(PermissionError):
            client.write("INSERT INTO t VALUES (1)")
        self.assertEqual(calls, ["SELECT 1"])

    def test_extract_writes_local_sqlite_and_prints_rows_read(self):
        rows = {
            "paper_closed_trades": [
                {"namespace": "paper_v2", "book": "capped", "strategy": 1,
                 "trade_id": "S1", "net_pnl_paise": -100,
                 "closed_at": "2026-11-27T10:00:00"}],
            "paper_fills": [],
            "paper_signals": [],
            "paper_fill_costs": [],
            "paper_shadow_signals": [],
            "paper_shadow_costs": [],
            "paper_outages": [],
            "paper_untradeable_flags": [],
            "bhavcopy_series_archive": [],
            "daily_ohlcv": [],
            "market_regime_daily": [],
        }

        class FakeRO:
            def query(self, sql, args=()):
                for table, table_rows in rows.items():
                    if f"FROM {table}" in sql:
                        return list(table_rows)
                return []

        printed = []
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / "ledger.sqlite"
            counts = extract_ledger.extract(
                extract_ledger.SelectOnlyClient(FakeRO()), out,
                namespace="paper_v2", closed_from="2026-11-19",
                closed_to="2026-12-17", log=printed.append)
            self.assertEqual(counts["paper_closed_trades"], 1)
            self.assertTrue(any("paper_closed_trades" in line for line in printed))
            con = sqlite3.connect(out)
            got = con.execute(
                "SELECT trade_id, net_pnl_paise FROM paper_closed_trades").fetchall()
            con.close()
            self.assertEqual(got, [("S1", -100)])

    def test_extract_queries_are_bounded_selects(self):
        for sql in extract_ledger.build_queries(
                "paper_v2", "2026-11-19", "2026-12-17").values():
            self.assertTrue(sql.lstrip().upper().startswith("SELECT"), sql)
            self.assertIn("LIMIT", sql.upper(), sql)


class LocalLedgerTests(unittest.TestCase):
    def test_reconstruct_trades_from_local_sqlite(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "ledger.sqlite"
            con = sqlite3.connect(path)
            con.executescript(
                """
                CREATE TABLE paper_closed_trades(namespace,book,strategy,trade_id,net_pnl_paise,closed_at);
                CREATE TABLE paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow,execution_path);
                CREATE TABLE paper_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date);
                CREATE TABLE paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise);
                CREATE TABLE bhavcopy_series_archive(trade_date,symbol,series,open,high,low,close,volume,turnover,isin,source,data_hash,recorded_at);
                CREATE TABLE paper_outages(namespace,session_day,kind,detected_at,detail_json);
                """)
            con.execute("INSERT INTO paper_closed_trades VALUES "
                        "('paper_v2','capped',1,'SELL1',-15000,'2026-11-30T10:00:00')")
            con.execute("INSERT INTO paper_closed_trades VALUES "
                        "('paper_v2','shadow',1,'SH1',-5000,'2026-11-30T10:00:00')")
            con.execute("INSERT INTO paper_fills VALUES "
                        "(1,'paper_v2','BUY1',1,'FIXCHG','BUY',300,100.0,'q','2026-11-23T09:15:00','r',0,0,'FEED_OPEN')")
            con.execute("INSERT INTO paper_fills VALUES "
                        "(2,'paper_v2','SELL1',1,'FIXCHG','SELL',300,101.0,'q','2026-11-30T09:15:00','r',0,0,'FEED_OPEN')")
            con.execute("INSERT INTO paper_signals VALUES "
                        "('paper_v2','BUY1',1,'FIXCHG','2026-11-20','BUY','FILLED','r','c','2026-11-23')")
            con.execute("INSERT INTO paper_signals VALUES "
                        "('paper_v2','SELL1',1,'FIXCHG','2026-11-27','SELL','FILLED','r','c','2026-11-30')")
            con.execute("INSERT INTO paper_fill_costs VALUES "
                        "('paper_v2',1,'2026-11-23',1,'FIXCHG','INE','BUY',3000000,'v','{}',20000,'e',0,0)")
            con.execute("INSERT INTO paper_fill_costs VALUES "
                        "('paper_v2',2,'2026-11-30',1,'FIXCHG','INE','SELL',3030000,'v','{}',25000,'e',0,0)")
            con.execute("INSERT INTO bhavcopy_series_archive VALUES "
                        "('2026-11-23','FIXCHG','EQ',100.0,101,99,100.5,1000,1,'INE','s','h','r')")
            con.execute("INSERT INTO bhavcopy_series_archive VALUES "
                        "('2026-11-30','FIXCHG','EQ',101.0,102,100,101.5,1000,1,'INE','s','h','r')")
            con.commit()
            con.close()
            trades = pm.load_trades_from_sqlite(path, namespace="paper_v2")
            self.assertEqual(len(trades), 1)
            trade = trades[0]
            self.assertEqual(trade["gross_paise"], 30000)
            self.assertEqual(trade["charges_paise"], 45000)
            self.assertEqual(trade["net_paise"], -15000)
            self.assertEqual(trade["entry_bhav_open"], 100.0)


class ReportTests(unittest.TestCase):
    def test_fixture_report_marks_real_report_pending_extract(self):
        report = pm.analyse(fixture_trades(), regime_module=None, source="fixture")
        md = pm.render_markdown(report)
        self.assertIn("pending extract", md)
        self.assertIn("pending WP-52.6a", md)
        self.assertIn("insufficient sample", md)
        # Confirmed-bug fix proposals are written only, never applied.
        self.assertTrue(report["fix_proposals"])
        self.assertIn("proposal", md.lower())


if __name__ == "__main__":
    unittest.main()
