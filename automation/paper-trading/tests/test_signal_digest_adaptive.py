"""B02: Telegram digests include adaptive all-17 like S1-S7.

Morning FINAL digest and evening action sheet carry every adaptive
sleeve (101-109, 201-208) labelled simulated paper, never a hand-buy
instruction. Stale adaptive picks (blocked adaptive_eod) are
labelled STALE and not listed as fillable. Fake query only.
"""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import signal_digest as sd

IST = ZoneInfo('Asia/Kolkata')
ALL17 = list(range(101, 110)) + list(range(201, 209))


def s_picks():
    return [{'strategy': s, 'symbol': 'AAA-EQ', 'state': 'FINAL',
             'label': 'TOP_PICK', 'bar_date': '2026-12-31',
             'ref_close': 1000.0, 'shares_at_limit': 15,
             'indicative_stop': {'level': 900.0},
             'sleeve_status': 'sleeve 0 open',
             'finalized_at': '2027-01-01T09:10:00+05:30'}
            for s in range(1, 8)]


def adaptive_picks(bar_date='2026-12-31'):
    return [{'strategy': sid, 'symbol': 'S%d-EQ' % sid,
             'bar_date': bar_date, 'ref_close': 100.0,
             'shares_at_limit': 150, 'fillable': 1, 'sleeve_open': 0}
            for sid in ALL17]


class AdaptiveDigestTests(unittest.TestCase):
    def test_morning_final_includes_all_17(self):
        kind, msg = sd.build_digest(
            s_picks(), now=datetime(2027, 1, 1, 9, 15, tzinfo=IST),
            adaptive_picks=adaptive_picks())
        self.assertEqual(kind, 'final')
        self.assertIn('Adaptive paper picks (simulated', msg)
        self.assertIn('not a hand-buy instruction', msg)
        for sid in ALL17:
            self.assertIn('(%d) S%d:' % (sid, sid), msg)
        self.assertIn('A8 (208)', msg)

    def test_morning_missing_strategy_says_no_pick(self):
        picks = [p for p in adaptive_picks() if p['strategy'] != 208]
        kind, msg = sd.build_digest(
            s_picks(), now=datetime(2027, 1, 1, 9, 15, tzinfo=IST),
            adaptive_picks=picks)
        self.assertEqual(kind, 'final')
        self.assertIn('A8 (208): no pick', msg)

    def test_morning_stale_adaptive_labelled_not_listed(self):
        kind, msg = sd.build_digest(
            s_picks(), now=datetime(2027, 1, 1, 9, 15, tzinfo=IST),
            adaptive_picks=adaptive_picks(bar_date='2026-12-29'))
        self.assertEqual(kind, 'final')
        self.assertIn('STALE (bar_date 2026-12-29)', msg)
        self.assertNotIn('(208) S208:', msg)

    def test_evening_includes_all_17_and_open_positions(self):
        kind, msg = sd.build_evening_digest(
            s_picks(), exits=[], journal={'available': True,
                                           'entries_today': 1},
            now=datetime(2026, 12, 31, 18, 15, tzinfo=IST),
            adaptive_picks=adaptive_picks(),
            adaptive_positions=[{
                'strategy': 205, 'symbol': 'AAA-EQ', 'qty': 136,
                'entry_price': 110.0, 'entry_date': '2027-01-01'}])
        self.assertEqual(kind, 'evening')
        for sid in ALL17:
            self.assertIn('(%d) S%d:' % (sid, sid), msg)
        self.assertIn('Adaptive paper open positions (simulated, '
                      '1/17 sleeves):', msg)
        self.assertIn('A5 (205) AAA 136 sh', msg)

    def test_load_adaptive_picks_fail_soft(self):
        def boom(sql, args=()):
            raise RuntimeError('no such table: adaptive_top_picks')
        self.assertIsNone(sd.load_adaptive_picks(boom))
        self.assertIsNone(sd.load_adaptive_positions(boom))
        kind, msg = sd.build_digest(
            s_picks(), now=datetime(2027, 1, 1, 9, 15, tzinfo=IST),
            adaptive_picks=None)
        self.assertEqual(kind, 'final')
        self.assertIn('not available yet', msg)


if __name__ == '__main__':
    unittest.main()
