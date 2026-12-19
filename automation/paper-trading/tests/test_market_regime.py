"""WP-52.6a: market regime classifier + fitness matrix (provisional G1 defaults)."""
import json
import unittest
from pathlib import Path

import market_regime as mr

ROOT = Path(__file__).resolve().parents[1]
POLICY = json.loads((ROOT / 'regime_policy.json').read_text(encoding='utf8'))
MATRIX = json.loads((ROOT / 'strategy_fitness.json').read_text(encoding='utf8'))
IDS = list(range(1, 8)) + list(range(101, 110)) + list(range(201, 209))


def inputs(**over):
    base = {
        'index_close': 110.0, 'sma50': 105.0, 'sma200': 100.0,
        'sma200_slope_20': 0.01, 'breadth_above_sma50': 0.65,
        'breadth_above_sma200': 0.70, 'vol_20_ann': 0.12,
        'vol_1y_median_ann': 0.12,
    }
    base.update(over)
    return base


class ClassifyTest(unittest.TestCase):
    def test_bull(self):
        self.assertEqual(mr.classify_day(inputs(), POLICY), 'bull')

    def test_bear_checked_before_others(self):
        got = mr.classify_day(inputs(index_close=90.0, sma50=95.0,
                                     sma200_slope_20=-0.02,
                                     breadth_above_sma50=0.20,
                                     breadth_above_sma200=0.25,
                                     vol_20_ann=0.30), POLICY)
        self.assertEqual(got, 'bear')

    def test_pullback(self):
        got = mr.classify_day(inputs(index_close=102.0, sma50=106.0,
                                     breadth_above_sma50=0.40), POLICY)
        self.assertEqual(got, 'pullback')

    def test_choppy(self):
        got = mr.classify_day(inputs(index_close=101.0, sma50=100.5,
                                     sma200_slope_20=0.001,
                                     breadth_above_sma50=0.50,
                                     breadth_above_sma200=0.52), POLICY)
        self.assertEqual(got, 'choppy')

    def test_unclassified_on_contradiction(self):
        # Above both SMAs but breadth collapsed: never guessed.
        got = mr.classify_day(inputs(breadth_above_sma50=0.20,
                                     breadth_above_sma200=0.25), POLICY)
        self.assertEqual(got, 'unclassified')

    def test_unclassified_on_missing_or_bad_inputs(self):
        for bad in ({}, inputs(index_close=None), inputs(sma200=0),
                    inputs(breadth_above_sma50=1.5),
                    inputs(vol_20_ann=float('nan'))):
            self.assertEqual(mr.classify_day(bad, POLICY), 'unclassified')

    def test_policy_is_provisional(self):
        self.assertIn('provisional until VVS approves Gate G1',
                      POLICY['status'])
        self.assertEqual(POLICY['hysteresis_days'], 2)


class HysteresisTest(unittest.TestCase):
    def test_single_day_flip_ignored_two_day_flip_taken(self):
        raw = ['bull', 'bull', 'bear', 'bull', 'bear', 'bear', 'bear']
        self.assertEqual(mr.apply_hysteresis(raw, days=2),
                         ['bull', 'bull', 'bull', 'bull', 'bull', 'bear', 'bear'])

    def test_empty_and_days_one(self):
        self.assertEqual(mr.apply_hysteresis([], days=2), [])
        self.assertEqual(mr.apply_hysteresis(['bull', 'bear'], days=1),
                         ['bull', 'bear'])

    def test_unclassified_needs_two_days_too(self):
        self.assertEqual(
            mr.apply_hysteresis(['bull', 'unclassified', 'bull'], days=2),
            ['bull', 'bull', 'bull'])


class FitnessTest(unittest.TestCase):
    def test_all_24_ids_all_regimes(self):
        for sid in IDS:
            for regime in ('bull', 'pullback', 'choppy', 'bear'):
                self.assertIn(mr.fitness_for(sid, regime, MATRIX),
                              ('best', 'partial', 'not'), (sid, regime))

    def test_unclassified_regime_and_unknown_id(self):
        self.assertEqual(mr.fitness_for(1, 'unclassified', MATRIX),
                         'unclassified')
        self.assertEqual(mr.fitness_for(999, 'bull', MATRIX), 'unclassified')

    def test_matrix_shape_and_provisional(self):
        self.assertIn('provisional until VVS approves Gate G1',
                      MATRIX['status'])
        self.assertEqual(sorted(int(k) for k in MATRIX['strategies']), IDS)
        # Trend strategies are never "best" in a bear regime (long-only).
        for sid in IDS:
            self.assertNotEqual(mr.fitness_for(sid, 'bear', MATRIX), 'best')

    def test_no_db_client_or_forbidden_imports(self):
        src = (ROOT / 'market_regime.py').read_text(encoding='utf8')
        for bad in ('sqlite3', 'libsql', 'requests', 'import engine',
                    'fyers', 'turso'):
            self.assertNotIn(bad, src.lower())
        import adaptive_guard as guard
        result = guard.forbidden_import_violations(
            entry_modules=('market_regime',))
        self.assertEqual(result['violations'], [])


if __name__ == '__main__':
    unittest.main()
