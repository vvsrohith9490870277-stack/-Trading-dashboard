import tempfile
import unittest
from pathlib import Path

from realmoney.fill_log import (append_fill, compute_slippage,
                                load_fills, make_fill, summarise_fills)


class FillLogTests(unittest.TestCase):
    def test_slippage_sign_convention(self):
        rs, bps = compute_slippage('BUY', 10, 500, 505)
        self.assertEqual((rs, bps), (50.0, 100.0))
        rs, bps = compute_slippage('SELL', 10, 500, 495)
        self.assertEqual((rs, bps), (50.0, 100.0))
        rs, _ = compute_slippage('BUY', 10, 500, 495)
        self.assertEqual(rs, -50.0)

    def test_append_load_summary_round_trip(self):
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / 'fill_log.csv'
            append_fill(path, make_fill('2027-01-04', 'ABC', 'BUY',
                                        10, 500, 500.5, '09:20',
                                        18.0))
            append_fill(path, make_fill('2027-01-08', 'ABC', 'SELL',
                                        10, 525, 524.75, '10:05',
                                        31.0))
            fills = load_fills(path)
            self.assertEqual(len(fills), 2)
            summary = summarise_fills(fills)
            self.assertEqual(summary['fills'], 2)
            self.assertIsNotNone(summary['worst_fill'])
            self.assertEqual(len(summary['round_trips']), 1)
            # paper 250, real 242.50 - 49 charges = 193.50
            self.assertEqual(summary['paper_vs_real_pnl_gap_rs'],
                             -56.5)
            self.assertTrue(summary['fill_gap_within_limit'])

    def test_fill_gap_over_half_percent_fails_limit(self):
        fills = [make_fill('2027-01-04', 'ABC', 'BUY', 10, 500, 510)]
        summary = summarise_fills(fills)
        self.assertEqual(summary['average_fill_gap_pct'], 2.0)
        self.assertFalse(summary['fill_gap_within_limit'])

    def test_empty_summary_unverified(self):
        summary = summarise_fills([])
        self.assertIsNone(summary['fill_gap_within_limit'])
        self.assertIn('no_real_fills_logged', summary['unverified'])

    def test_invalid_fill_rejected(self):
        with self.assertRaises(ValueError):
            make_fill('2027-01-04', 'ABC', 'BUY', 0, 500, 500)


if __name__ == '__main__':
    unittest.main()
