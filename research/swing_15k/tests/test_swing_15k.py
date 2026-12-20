"""Fixture smoke tests for the swing-15k shadow sleeve.

These prove mechanics/arithmetic on synthetic fixtures only -- never
real-history performance.  Real archive replay waits for post-1-Jan export.
"""
import unittest

from research.swing_15k import (Bar, allocate, back_adjust, candidate_rejections,
                                classify_regime, composite_score,
                                delivery_charges, evaluate_a, evaluate_b,
                                evaluate_c, gap_skip, replay,
                                replay_all_brokers, sector_relative_rank,
                                size_position, slot_cap,
                                unadjusted_split_suspected)
from research.swing_15k.strategies import c_review_keep


def bars_from_closes(closes, volume=1000):
    return [Bar(f"d{i:04d}", c - 0.2, c + 0.5, c - 0.5, c, volume)
            for i, c in enumerate(closes)]


def guard_ok(**over):
    cand = {"in_nifty500_pit": True, "series": "EQ", "adv_inr": 50_00_00_000,
            "atr_pct": 2.0, "earnings_week": False, "prev_close": 100.0,
            "close": 101.0}
    cand.update(over)
    return cand


class SizingTests(unittest.TestCase):
    def test_risk_200_ticket_band_never_15k(self):
        wide = size_position(100.0, 93.0)          # 7% stop
        self.assertTrue(wide.ok)
        self.assertEqual(wide.qty, 28)             # floor(200/7)
        self.assertAlmostEqual(wide.ticket_inr, 2800.0)   # ~Rs2,857 ideal
        self.assertLessEqual(wide.risk_inr, 200.0)
        self.assertIn("below_min_ticket_risk_cap_wins", wide.reasons)
        tight = size_position(100.0, 96.5)         # 3.5% stop, uncapped ~5,714
        self.assertEqual(tight.qty, 50)            # capped at Rs5,000 ticket
        self.assertAlmostEqual(tight.ticket_inr, 5000.0)
        self.assertLess(tight.risk_inr, 200.0)

    def test_stop_band_rules(self):
        self.assertFalse(size_position(100.0, 92.0).ok)      # >7% rejects
        widened = size_position(100.0, 99.0)                 # <3.5% widens
        self.assertTrue(widened.ok)
        self.assertAlmostEqual(widened.stop, 96.5)
        self.assertFalse(size_position(4000.0, 3800.0).ok)   # qty<2 shares


class ChargeTests(unittest.TestCase):
    def test_verified_preset_totals_5000_each_side(self):
        # Hand arithmetic: see charges.py docstring.
        self.assertEqual(delivery_charges("groww_angel", 5000, 5000).total, 46.52)
        self.assertEqual(delivery_charges("fyers", 5000, 5000).total, 61.27)
        self.assertEqual(delivery_charges("upstox", 5000, 5000).total, 81.92)

    def test_brokerage_caps_and_floors(self):
        big = delivery_charges("groww_angel", 100_000, 100_000)
        self.assertEqual(big.brokerage, 40.0)      # Rs20 cap per side
        small = delivery_charges("groww_angel", 1000, 1000)
        self.assertEqual(small.brokerage, 10.0)    # Rs5 floor per side
        self.assertEqual(delivery_charges("fyers", 1000, 1000).brokerage, 6.0)
        with self.assertRaises(ValueError):
            delivery_charges("unknown", 1, 1)


class RegimeAndGuardTests(unittest.TestCase):
    def test_bear_cash_choppy_no_entry(self):
        self.assertEqual(classify_regime(90, 100, -0.1, 35), "bear")
        self.assertEqual(slot_cap("bear"), 0)
        self.assertEqual(classify_regime(101, 100, 0.1, 50), "pullback")
        self.assertEqual(slot_cap("pullback"), 2)
        self.assertEqual(classify_regime(110, 100, 0.5, 70), "bull")
        self.assertEqual(slot_cap("bull"), 3)
        self.assertEqual(classify_regime(99, 100, 0.5, 70), "choppy")
        self.assertEqual(slot_cap("choppy"), 0)
        self.assertEqual(classify_regime(None, 100, 0.5, 70), "unclassified")
        self.assertEqual(slot_cap("unclassified"), 0)
        self.assertEqual(slot_cap("nonsense"), 0)

    def test_earnings_unknown_fails_closed(self):
        self.assertEqual(candidate_rejections(guard_ok()), [])
        self.assertIn("earnings_week_or_unknown",
                      candidate_rejections(guard_ok(earnings_week=True)))
        self.assertIn("earnings_week_or_unknown",
                      candidate_rejections(guard_ok(earnings_week="unknown")))
        cand = guard_ok()
        del cand["earnings_week"]
        self.assertIn("earnings_week_or_unknown", candidate_rejections(cand))

    def test_universe_guards(self):
        self.assertIn("pit_universe_absent_or_not_constituent",
                      candidate_rejections(guard_ok(in_nifty500_pit=False)))
        for series in ("BE", "BZ", "ASM", "GSM"):
            self.assertIn("series_or_surveillance_blocked",
                          candidate_rejections(guard_ok(series=series)))
        self.assertIn("adv_below_20cr",
                      candidate_rejections(guard_ok(adv_inr=10_00_00_000)))
        self.assertIn("atr_pct_out_of_band",
                      candidate_rejections(guard_ok(atr_pct=4.0)))

    def test_gap_skip_1_5pct(self):
        self.assertFalse(gap_skip(101.5, 100.0))
        self.assertTrue(gap_skip(101.51, 100.0))
        self.assertTrue(gap_skip(100.0, 0.0))


class SplitGuardTests(unittest.TestCase):
    def test_unadjusted_half_price_flagged(self):
        self.assertTrue(unadjusted_split_suspected(100.0, 50.0))   # <=50%
        self.assertTrue(unadjusted_split_suspected(100.0, 49.0))
        self.assertFalse(unadjusted_split_suspected(100.0, 95.0))
        self.assertIn("unadjusted_split_suspected",
                      candidate_rejections(guard_ok(prev_close=200.0, close=100.0)))

    def test_back_adjust_half_factor_scales_volume(self):
        bars = [Bar("d1", 100, 102, 98, 100, 1000), Bar("d2", 51, 52, 50, 51, 2100)]
        adj = back_adjust(bars, "d2", 0.5)
        self.assertEqual(adj[0].close, 50.0)
        self.assertEqual(adj[0].volume, 2000.0)    # split-adjusted volume
        self.assertEqual(adj[1].close, 51.0)
        with self.assertRaises(ValueError):
            back_adjust(bars, "d2", 0.0)
        with self.assertRaises(ValueError):
            back_adjust(bars, "d2", 1.5)


class StrategyTests(unittest.TestCase):
    def test_a_leader_base_breakout(self):
        closes = [100 + 0.15 * i for i in range(200)] + \
                 [130 + (i % 5) * 0.4 for i in range(59)] + [132.8]
        bars = bars_from_closes(closes)
        bars[-1] = Bar(bars[-1].date, 132.0, 132.9, 131.8, 132.8, 2000)
        sig, failed = evaluate_a("AAA", "IT", bars, rs63_percentile=85)
        self.assertEqual(failed, [])
        self.assertEqual(sig.strategy, "S15K-A")
        self.assertAlmostEqual(sig.max_entry, sig.reference_price * 1.015)
        sig2, failed2 = evaluate_a("AAA", "IT", bars, rs63_percentile=50)
        self.assertIsNone(sig2)
        self.assertIn("rs63>=80", failed2)

    def test_b_pullback_reclaim_and_regime_gate(self):
        closes = [60 + 0.2 * i for i in range(180)] + \
                 [96 + 0.8 * i for i in range(20)] + \
                 [110, 108.5, 107, 105.5, 104, 102.5, 101.5, 100.5,
                  101.5, 100.8, 102.3, 103.8]
        bars = bars_from_closes(closes)
        sig, failed = evaluate_b("BBB", "IT", bars, 75, "bull")
        self.assertEqual(failed, [])
        self.assertGreaterEqual(sig.features["reward_r"], 1.8)
        sig2, failed2 = evaluate_b("BBB", "IT", bars, 75, "choppy")
        self.assertIsNone(sig2)
        self.assertIn("regime_not_bull_or_pullback", failed2)

    def test_c_sector_needs_8_names(self):
        def row(sym, sector, ret):
            return {"symbol": sym, "sector": sector, "ret63_pct": ret,
                    "atr_pct": 2.0, "close": 100.0, "sma20": 98.0,
                    "sma50": 95.0, "sma200": 90.0, "rs_excess_pct": 5.0,
                    "rs63_percentile": 80}
        rows = [row(f"S{i}", "IT", 10 + i) for i in range(8)] + \
               [row(f"T{i}", "BANK", 20 + i) for i in range(7)]
        ranked = sector_relative_rank(rows)
        self.assertEqual({r["sector"] for r in ranked}, {"IT"})  # BANK skipped
        top = min(ranked, key=lambda r: r["sector_rank"])
        sig, failed = evaluate_c(top, "d0001")
        self.assertEqual(failed, [])
        self.assertEqual(sig.strategy, "S15K-C")
        self.assertTrue(c_review_keep(90, 82))     # within 10pp hysteresis
        self.assertFalse(c_review_keep(90, 79))


class AllocationTests(unittest.TestCase):
    def cand(self, sym, sector, score=90, risk=150, **over):
        c = {"symbol": sym, "sector": sector, "score": score, "risk_inr": risk}
        c.update(over)
        return c

    def test_score_weights_and_threshold(self):
        self.assertAlmostEqual(composite_score(100, 100, 100, 100), 100.0)
        accepted, rejected = allocate([self.cand("A", "IT", score=69)], "bull")
        self.assertEqual(accepted, [])
        self.assertEqual(rejected[0][1], "score_below_70_cash")

    def test_bear_choppy_drawdown_pause(self):
        for regime in ("bear", "choppy", "unclassified"):
            accepted, _ = allocate([self.cand("A", "IT")], regime)
            self.assertEqual(accepted, [], regime)
        accepted, rejected = allocate([self.cand("A", "IT")], "bull",
                                      sleeve_drawdown_inr=1500)
        self.assertEqual(accepted, [])
        self.assertEqual(rejected[0][1], "drawdown_pause")

    def test_sector_single_entry_cooldown_risk_caps(self):
        cands = [self.cand("A", "IT", 95), self.cand("B", "IT", 94),
                 self.cand("A", "BANK", 93), self.cand("C", "PHARMA", 92, risk=400),
                 self.cand("D", "AUTO", 91, sessions_since_stop=3)]
        accepted, rejected = allocate(cands, "bull")
        self.assertEqual([c["symbol"] for c in accepted], ["A"])
        reasons = {c["symbol"]: r for c, r in rejected}
        self.assertEqual(reasons["B"], "sector_cap_1")
        self.assertEqual(reasons["C"], "max_total_open_risk_500")
        self.assertEqual(reasons["D"], "cooldown_after_stop")
        # Pullback regime caps at 2 slots even with 3 sectors available.
        accepted2, _ = allocate([self.cand("A", "IT"), self.cand("B", "BANK"),
                                 self.cand("C", "AUTO")], "pullback")
        self.assertEqual(len(accepted2), 2)


def replay_fixture():
    """One winning A trade + one gap-through stop, deterministic dates."""
    bars = {"AAA": [], "BBB": []}
    closes_a = [100, 102, 104, 106, 108, 110, 112, 114, 116, 118,
                120, 122, 124, 126, 128, 130, 132, 134, 136, 138, 140]
    for i, c in enumerate(closes_a):
        bars["AAA"].append(Bar(f"d{i:02d}", c - 1, c + 1, c - 1.5, c, 1000))
    closes_b = [100, 99, 98, 90] + [90] * 17
    for i, c in enumerate(closes_b):
        open_ = 92 if i == 3 else c  # gap through the ~95 stop
        bars["BBB"].append(Bar(f"d{i:02d}", open_, c + 1, c - 1, c, 1000))
    base = {"sector": "IT", "strategy": "S15K-A", "score": 90, "regime": "bull",
            "atr": 2.0, "target": None, **guard_ok()}
    signals = [
        {**base, "date": "d00", "symbol": "AAA", "sector": "IT",
         "reference_price": 100.0, "max_entry": 101.5, "raw_stop": 95.0},
        {**base, "date": "d00", "symbol": "BBB", "sector": "BANK",
         "reference_price": 100.0, "max_entry": 101.5, "raw_stop": 95.0},
    ]
    return bars, signals


class ReplayTests(unittest.TestCase):
    def test_deterministic_fixture_replay_and_metrics(self):
        bars, signals = replay_fixture()
        result = replay(bars, signals, broker="groww_angel")
        again = replay(bars, signals, broker="groww_angel")
        self.assertEqual(result["trades"], again["trades"])   # deterministic
        self.assertEqual(len(result["trades"]), 2)
        by_symbol = {t["symbol"]: t for t in result["trades"]}
        self.assertEqual(by_symbol["BBB"]["exit_reason"], "stop_gap_through")
        self.assertLess(by_symbol["BBB"]["exit"], 95.0)       # min(stop,open)-slip
        self.assertGreater(by_symbol["AAA"]["net_pnl"], 0)
        m = result["metrics"]
        for key in ("net_pnl_inr", "charge_drag_pct_of_buy_turnover", "win_rate_pct",
                    "expectancy_inr", "expectancy_r", "profit_factor",
                    "max_drawdown_inr", "max_drawdown_pct", "calmar_period",
                    "sortino_annualised", "avg_mae_pct", "avg_mfe_pct",
                    "avg_holding_sessions"):
            self.assertIn(key, m)
        self.assertEqual(m["win_rate_pct"], 50.0)

    def test_net_pnl_per_broker(self):
        bars, signals = replay_fixture()
        results = replay_all_brokers(bars, signals)
        self.assertEqual(set(results), {"groww_angel", "fyers", "upstox"})
        nets = {b: r["metrics"]["net_pnl_inr"] for b, r in results.items()}
        self.assertGreater(nets["groww_angel"], nets["upstox"])

    def test_gap_skip_and_earnings_skip_in_replay(self):
        bars, signals = replay_fixture()
        bars["AAA"][1] = Bar("d01", 105, 106, 104, 105, 1000)  # gaps >1.5%
        signals[1] = {**signals[1], "earnings_week": "unknown"}
        result = replay(bars, signals)
        self.assertEqual(result["trades"], [])
        reasons = {r for _, _, r in result["skipped"]}
        self.assertIn("gap_skip_1.5pct", reasons)
        self.assertIn("earnings_week_or_unknown", reasons)

    def test_bear_regime_replay_takes_no_trades(self):
        bars, signals = replay_fixture()
        signals = [{**s, "regime": "bear"} for s in signals]
        self.assertEqual(replay(bars, signals)["trades"], [])


if __name__ == "__main__":
    unittest.main()
