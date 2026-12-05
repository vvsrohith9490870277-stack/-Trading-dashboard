"""C3 Option 3: S4 survivorship measurement (research only).

Tests pin:
  * the membership walk-back: anchor (751 tradeable + 1 dummy stripped),
    segment sizes, every boundary matching its change, the Mar 2025
    revocations (TIRUMALCHM stays in, RAYMONDLSL already in from Mar 21),
    and the Mar->Sep 2025 transition being exactly the Aug 2025 review;
  * the S4 engine on synthetic bars: 200-bar warmup, crossover EVENT
    (not bullish state), close > SMA200 required, next-open fills,
    one long per symbol, final-bar signals pending, demerger spans,
    rename-aware membership;
  * the bhavcopy parsers (UDiFF + legacy CM) on synthetic zips.
"""
import csv
import importlib.util
import io
import json
import unittest
import zipfile
from pathlib import Path

RESEARCH = Path(__file__).resolve().parents[3] / "research" / "c3-option3"


def load_module(name):
    spec = importlib.util.spec_from_file_location(
        name, RESEARCH / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


build_membership = load_module("build_membership")
s4 = load_module("s4_backtest")
load_bhavcopy = load_module("load_bhavcopy")

CHANGES = json.loads(
    (RESEARCH / "membership_changes.json").read_text())
SEGMENTS = json.loads(
    (RESEARCH / "membership_segments.json").read_text())
RENAMES = CHANGES["renames"]


def bars(closes, opens=None, start="2025-01-01"):
    """Synthetic daily bars. Opens default to the same day's close."""
    import datetime
    d0 = datetime.date.fromisoformat(start)
    out = []
    for i, c in enumerate(closes):
        d = d0 + datetime.timedelta(days=i)
        o = opens[i] if opens else c
        out.append((d.isoformat(), float(o), float(c) + 1,
                    float(c) - 1, float(c)))
    return out


def segment_on(date):
    return next(s for s in SEGMENTS["segments"]
                if s["from"] <= date < s["to"])


class MembershipTests(unittest.TestCase):
    def test_anchor(self):
        anchor, per_file, dummies = build_membership.load_anchor(CHANGES)
        self.assertEqual(len(anchor), 751)
        self.assertEqual(per_file["data/nifty500_2026-12-04.csv"], 501)
        self.assertEqual(per_file["data/niftymicrocap250_2026-12-04.csv"],
                         251)
        self.assertEqual(dummies, ["DUMMYINXGN"])

    def test_segment_sizes_and_boundaries(self):
        self.assertEqual(
            SEGMENTS["validation"]["problems"], [])
        for seg in SEGMENTS["segments"]:
            self.assertTrue(745 <= len(seg["members"]) <= 760,
                            f"{seg['from']} has {len(seg['members'])}")

    def test_mar_2025_revocations(self):
        # TIRUMALCHM's exclusion was revoked: it stays in after Mar 28.
        self.assertIn("TIRUMALCHM",
                      set(segment_on("2025-04-02")["members"]))
        # RAYMONDLSL entered Mar 21 (ISEC replacement), not Mar 28.
        self.assertIn("RAYMONDLSL",
                      set(segment_on("2025-03-25")["members"]))
        self.assertNotIn("ISEC",
                         set(segment_on("2025-03-25")["members"]))
        # AKZOINDIA entered Mar 28, so it is absent just before.
        self.assertNotIn("AKZOINDIA",
                         set(segment_on("2025-03-27")["members"]))
        self.assertIn("AKZOINDIA",
                       set(segment_on("2025-04-02")["members"]))

    def test_mar_to_sep_2025_is_exactly_the_aug_review(self):
        mar = set(segment_on("2025-04-02")["members"])
        sep = set(segment_on("2025-10-02")["members"])
        review = next(c for c in CHANGES["changes"]
                      if c["effective"] == "2025-09-30")
        # Plus the PEL/KITEX swap preponed to Sep 23, a week before the
        # review took effect, and the off-cycle entries in between:
        # SUNDRMFAST (Apr 11, QUESS out) and ADVENTHTL (Jul 18 dummy-in).
        # QUESS left Apr 11 but re-entered in the review, so it is in
        # both segments and in neither diff -- even though it is in the
        # review's IN list.
        self.assertEqual(mar - sep, set(review["out"]) | {"PEL"})
        self.assertEqual(sep - mar,
                         (set(review["in"]) | {"KITEX", "SUNDRMFAST",
                                               "ADVENTHTL"}) - {"QUESS"})

    def test_renames_show_in_segments(self):
        # SUNDARMHLD in Sep 2025, TSFINV from Oct 16 2025.
        self.assertIn("SUNDARMHLD",
                      set(segment_on("2025-10-01")["members"]))
        self.assertIn("TSFINV",
                      set(segment_on("2025-10-20")["members"]))
        self.assertNotIn("SUNDARMHLD",
                         set(segment_on("2025-10-20")["members"]))
        # TATAMOTORS before Oct 14 2025, TMPV from then.
        self.assertIn("TATAMOTORS",
                      set(segment_on("2025-10-13")["members"]))
        self.assertIn("TMPV",
                      set(segment_on("2025-10-15")["members"]))
        # AKZOINDIA before Apr 15 2026, JSWDULUX from then; JSWDULUX
        # leaves in the Sep 2026 review.
        self.assertIn("JSWDULUX",
                      set(segment_on("2026-05-01")["members"]))
        self.assertNotIn("JSWDULUX",
                         set(segment_on("2026-10-01")["members"]))

    def test_member_on(self):
        segs = SEGMENTS["segments"]
        self.assertTrue(s4.member_on("AVL", "2025-04-01", segs, RENAMES))
        self.assertFalse(s4.member_on("AVL", "2025-10-01", segs, RENAMES))
        # Same company under its new symbol after the rename.
        self.assertTrue(
            s4.member_on("TSFINV", "2025-10-20", segs, RENAMES))
        self.assertFalse(
            s4.member_on("TSFINV", "2026-10-01", segs, RENAMES))

    def test_symbol_as_of(self):
        self.assertEqual(s4.symbol_as_of("TMPV", "2025-10-13", RENAMES),
                         "TATAMOTORS")
        self.assertEqual(s4.symbol_as_of("TMPV", "2025-10-14", RENAMES),
                         "TMPV")
        self.assertEqual(s4.symbol_as_of("TSFINV", "2025-10-15", RENAMES),
                         "SUNDARMHLD")
        self.assertEqual(s4.symbol_as_of("TSFINV", "2025-10-16", RENAMES),
                         "TSFINV")


class S4EngineTests(unittest.TestCase):
    def test_entry_after_warmup_fills_next_open(self):
        # 200 flat bars at 100, then a rising ramp. The cross-up fires
        # during the ramp; the fill is the next session's open.
        closes = [100.0] * 200 + [101, 103, 106, 110, 115, 121, 128, 136,
                                   145, 155, 166, 178, 191, 205, 220, 236,
                                   253, 271, 290, 310, 330, 350, 370, 390,
                                   410, 430, 450, 470, 490, 510, 530, 550]
        opens = [c + 0.5 for c in closes]
        trades, open_pos, _ = s4.run_symbol(
            "TEST", bars(closes, opens), lambda d: True)
        self.assertEqual(len(trades), 0)  # never exits: still rising
        self.assertIsNotNone(open_pos)
        # Entry price is an open, not a close, and after index 199.
        self.assertIn(open_pos["entry_price"], opens)
        entry_idx = closes.index(open_pos["entry_price"] - 0.5)
        self.assertGreaterEqual(entry_idx, 200)

    def test_no_entry_before_warmup(self):
        # Rising from bar 0: EMA20 crosses EMA50 up within a few bars,
        # but index < 199, so no entry is possible.
        closes = [100.0 + i * 0.5 for i in range(150)]
        trades, open_pos, _ = s4.run_symbol(
            "TEST", bars(closes), lambda d: True)
        self.assertEqual(trades, [])
        self.assertIsNone(open_pos)

    def test_cross_up_below_sma200_is_not_an_entry(self):
        # Long decline (SMA200 stays high), then a bounce that crosses
        # the EMAs up while the close is still below SMA200. No entry,
        # and no entry later either: the cross-up EVENT has passed.
        closes = [200.0 - i * 0.5 for i in range(200)]
        closes += [100 + i * 2 for i in range(30)]  # bounce to 158
        closes += [158.0] * 40  # flat: no fresh cross
        trades, open_pos, _ = s4.run_symbol(
            "TEST", bars(closes), lambda d: True)
        self.assertEqual(trades, [])
        self.assertIsNone(open_pos)

    def test_exit_on_cross_down_and_return_maths(self):
        closes = [100.0] * 200
        closes += [102, 105, 109, 114, 120, 127, 135, 144, 154, 165]
        closes += [165, 160, 152, 141, 128, 114, 100, 88, 78, 70, 64, 60,
                   58, 57, 57, 58, 60, 63]
        opens = [c + 1 for c in closes]
        trades, open_pos, _ = s4.run_symbol(
            "TEST", bars(closes, opens), lambda d: True)
        self.assertEqual(len(trades), 1)
        t = trades[0]
        self.assertAlmostEqual(
            t["return_pct"],
            (t["exit_price"] / t["entry_price"] - 1) * 100)
        # Exit fill is the session after the exit signal, and after entry.
        self.assertGreater(t["exit_date"], t["entry_date"])
        self.assertGreater(t["exit_date"], t["exit_signal_date"])
        self.assertIsNone(open_pos)

    def test_final_bar_signal_stays_pending(self):
        # 200 flat bars, a dip (EMA20 falls below EMA50), then one big
        # jump on the very last bar: the cross-up fires on the last bar,
        # so there is no next session to fill at.
        closes = [100.0] * 200 + [90.0] * 10 + [200.0]
        trades, open_pos, diag = s4.run_symbol(
            "TEST", bars(closes), lambda d: True)
        self.assertEqual(trades, [])
        self.assertIsNone(open_pos)
        self.assertEqual(diag["skipped_entry_no_fill"], 1)

    def test_reentry_after_exit(self):
        closes = [100.0] * 200
        closes += [102, 105, 109, 114, 120, 127, 135, 144, 154, 165]
        closes += [160, 152, 141, 128, 114, 100, 88, 78, 70, 64, 60, 58]
        closes += [60, 65, 72, 81, 92, 105, 120, 137, 156, 177, 200, 225]
        closes += [250, 275, 300, 325, 350, 375, 400, 425, 450, 475]
        trades, open_pos, _ = s4.run_symbol(
            "TEST", bars(closes), lambda d: True)
        # One closed trade (first rise and fall) plus a second entry on
        # the second rise, still open at the end of the series.
        self.assertEqual(len(trades), 1)
        self.assertIsNotNone(open_pos)
        self.assertEqual(open_pos["signal_date"], "2025-08-20")

    def test_demerger_span(self):
        self.assertEqual(
            s4.spans_demerger("TMPV", "2025-10-10", "2025-10-20"),
            "2025-10-14")
        self.assertIsNone(
            s4.spans_demerger("TMPV", "2025-10-15", "2025-11-01"))
        self.assertIsNone(
            s4.spans_demerger("RELIANCE", "2025-10-10", "2025-10-20"))

    def test_summarise_groups_by_exit_year_and_excludes_demergers(self):
        trades = [
            {"symbol": "A", "exit_date": "2025-03-01", "return_pct": 10.0,
             "demerger_date": None},
            {"symbol": "B", "exit_date": "2025-06-01", "return_pct": -4.0,
             "demerger_date": None},
            {"symbol": "TMPV", "exit_date": "2025-11-01",
             "return_pct": -30.0, "demerger_date": "2025-10-14"},
            {"symbol": "C", "exit_date": "2024-12-01", "return_pct": 50.0,
             "demerger_date": None},
        ]
        out = s4.summarise(trades, year=2025)
        self.assertEqual(out["closed_trades"], 2)
        self.assertAlmostEqual(out["win_rate_pct"], 50.0)
        self.assertAlmostEqual(out["mean_gross_return_pct"], 3.0)
        self.assertAlmostEqual(out["median_gross_return_pct"], 3.0)
        self.assertEqual(out["excluded_demerger_spanning"]["closed_trades"],
                         1)
        self.assertAlmostEqual(
            out["excluded_demerger_spanning"]["mean_gross_return_pct"],
            -30.0)


class BhavcopyLoaderTests(unittest.TestCase):
    def _zip(self, name, header, rows):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            body = header + "\n" + "\n".join(rows) + "\n"
            z.writestr(name, body)
        buf.seek(0)
        return buf

    def test_parse_udiff(self):
        import tempfile
        header = ("TradDt,BizDt,Sgmt,Src,FinInstrmTp,FinInstrmId,ISIN,"
                  "TckrSymb,SctySrs,XpryDt,FininstrmActlXpryDt,StrkPric,"
                  "OptnTp,FinInstrmNm,OpnPric,HghPric,LwPric,ClsPric,"
                  "LastPric,PrvsClsgPric,UndrlygPric,SttlmPric,OpnIntrst,"
                  "ChngInOpnIntrst,TtlTradgVol,TtlTrfVal,TtlNbOfTxsExctd,"
                  "SsnId,NewBrdLotQty,Rmks,Rsvd1,Rsvd2,Rsvd3,Rsvd4")
        row = ("2025-01-02,2025-01-02,CM,NSE,STK,1,INE000A01001,TEST,EQ,"
               ",,,,TEST LTD,100,105,99,103,103,100,,103,,,1000,103000,10,"
               "F1,1,,,,,")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "udiff-2025-01-02.csv.zip"
            p.write_bytes(self._zip(
                "BhavCopy_NSE_CM_0_0_0_20250102_F_0000.csv",
                header, [row]).read())
            got = list(load_bhavcopy.parse_udiff(p))
        self.assertEqual(got, [("2025-01-02", "TEST", "EQ",
                                "100", "105", "99", "103")])

    def test_parse_legacy_cm(self):
        import tempfile
        header = ("SYMBOL,SERIES,OPEN,HIGH,LOW,CLOSE,LAST,PREVCLOSE,"
                  "TOTTRDQTY,TOTTRDVAL,TIMESTAMP,TOTALTRADES,ISIN,")
        row = "TEST,EQ,100,105,99,103,103,100,1000,103000,02-JAN-2025,10,INE000A01001,"
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "cm02JAN2025bhav.csv.zip"
            p.write_bytes(self._zip("cm02JAN2025bhav.csv", header,
                                    [row]).read())
            got = list(load_bhavcopy.parse_legacy_cm(p))
        self.assertEqual(got, [("2025-01-02", "TEST", "EQ",
                                "100", "105", "99", "103")])

    def test_canonical_follows_renames(self):
        renames = load_bhavcopy.rename_map(RENAMES)
        self.assertEqual(load_bhavcopy.canonical("TATAMOTORS", renames),
                         "TMPV")
        self.assertEqual(load_bhavcopy.canonical("SUNDARMHLD", renames),
                         "TSFINV")
        self.assertEqual(load_bhavcopy.canonical("RELIANCE", renames),
                         "RELIANCE")


if __name__ == "__main__":
    unittest.main()
