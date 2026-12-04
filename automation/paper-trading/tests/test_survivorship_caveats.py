"""C3 survivorship disclosure (audit C3).

No backtest or research figure is exposed without the survivorship
warning. Every screen that shows historical figures must contain the
word "survivorship", and so must the data files behind them. Removing
the warning from any one file fails this test.
"""

import json
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[3]

SCREENS = [
    "src/App.jsx",
    "src/Beginner.jsx",
    "src/StrategyWorkspace.jsx",
    "src/portal/StrategyTester.jsx",
    "src/portal/PaperVsResearch.jsx",
    "src/portal/StrategyComparison.jsx",
    "src/portal/StockDetail.jsx",
    "src/portal/AdaptiveEngine.jsx",
]


class SurvivorshipCaveatsTests(unittest.TestCase):
    def test_every_screen_names_survivorship(self):
        for rel in SCREENS:
            text = (REPO / rel).read_text(encoding="utf-8")
            self.assertIn("survivorship", text.lower(), rel)

    def test_shared_caveat_string_names_survivorship(self):
        utils = (REPO / "src/utils.js").read_text(encoding="utf-8")
        self.assertIn("survivorship-biased", utils)

    def test_historical_export_caveats_name_survivorship(self):
        history = json.loads(
            (REPO / "public/data/historical.json").read_text(encoding="utf-8")
        )
        self.assertIn("survivorship", " ".join(history["caveats"]).lower())

    def test_every_stock_backtest_file_names_survivorship(self):
        files = sorted(
            (REPO / "public/data/stock-backtests").rglob("*.json")
        )
        self.assertTrue(files)
        missing = []
        for path in files:
            data = json.loads(path.read_text(encoding="utf-8"))
            caveats = " ".join(data.get("caveats", [])).lower()
            if "survivorship" not in caveats:
                missing.append(str(path.relative_to(REPO)))
        self.assertEqual(missing, [])


if __name__ == "__main__":
    unittest.main()
