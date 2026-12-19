"""WP-52.8 overlay lever tests: each of the 5 levers on/off (fixture)."""
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import adaptive_overlays as ov


class OverlayPolicyTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.policy = ov.load_overlay_policy()

    def test_policy_provisional_g1_five_levers(self):
        self.assertIn('provisional', self.policy['status'])
        self.assertIn('G1', self.policy['status'])
        self.assertEqual(sorted(self.policy['levers']),
                         ['regime_gate', 'sector_cap', 'time_stop',
                          'trail', 'vol_sizing'])

    def test_regime_gate_on_off(self):
        p = self.policy
        self.assertTrue(ov.regime_gate_allows('best', 'bull', p, enabled=True))
        self.assertTrue(ov.regime_gate_allows('partial', 'bear', p, enabled=True))
        self.assertFalse(ov.regime_gate_allows('not', 'bear', p, enabled=True))
        self.assertTrue(ov.regime_gate_allows('not', 'bear', p, enabled=False))
        # Unclassified is never guessed into a block or a pass by fitness:
        # policy says allow (documented provisional choice).
        self.assertTrue(ov.regime_gate_allows('unclassified', 'unclassified',
                                              p, enabled=True))

    def test_vol_sizing_on_off(self):
        p = self.policy
        off = ov.vol_sized_qty(50000, 100.0, 10.0, p, enabled=False)
        on = ov.vol_sized_qty(50000, 100.0, 10.0, p, enabled=True)
        self.assertEqual(off, 500)
        # risk budget 10% of notional / (2 x ATR) = 5000 / 20 = 250
        self.assertEqual(on, 250)
        self.assertLess(on, off)
        # Calm stock: value cap binds, never above the notional.
        self.assertEqual(ov.vol_sized_qty(50000, 100.0, 0.5, p, enabled=True),
                         500)
        self.assertEqual(ov.vol_sized_qty(15000, 100.0, 10.0, p, enabled=True),
                         75)
        self.assertEqual(ov.vol_sized_qty(50000, 100.0, None, p, enabled=True),
                         500)

    def test_sector_cap_on_off(self):
        p = self.policy
        open_pos = [{'sector': 'Bank', 'notional_inr': 30000},
                    {'sector': 'Bank', 'notional_inr': 30000},
                    {'sector': 'Bank', 'notional_inr': 30000}]
        self.assertFalse(ov.sector_cap_allows(open_pos, 'Bank', 30000, p,
                                              enabled=True))
        self.assertTrue(ov.sector_cap_allows(open_pos, 'Bank', 30000, p,
                                             enabled=False))
        self.assertTrue(ov.sector_cap_allows(open_pos, 'Pharma', 30000, p,
                                             enabled=True))
        # Deployed-share cap: 25% of the Rs5L sleeve = Rs1.25L per sector.
        two_big = [{'sector': 'Bank', 'notional_inr': 60000},
                   {'sector': 'Bank', 'notional_inr': 60000}]
        self.assertFalse(ov.sector_cap_allows(two_big, 'Bank', 10000, p,
                                              enabled=True))
        self.assertTrue(ov.sector_cap_allows([], None, 50000, p, enabled=True))

    def test_time_stop_on_off(self):
        p = self.policy
        kw = dict(sessions_held=20, entry_price=100.0, close=99.0,
                  high_water_close=101.0, atr14_at_entry=2.0)
        self.assertEqual(ov.overlay_exit_reason(p, enabled={'time_stop'}, **kw),
                         'overlay_time_stop')
        self.assertIsNone(ov.overlay_exit_reason(p, enabled=set(), **kw))
        kw['close'] = 101.0  # profitable: no time stop
        self.assertIsNone(ov.overlay_exit_reason(p, enabled={'time_stop'}, **kw))
        kw['close'] = 99.0
        kw['sessions_held'] = 19
        self.assertIsNone(ov.overlay_exit_reason(p, enabled={'time_stop'}, **kw))

    def test_trail_on_off(self):
        p = self.policy
        kw = dict(sessions_held=5, entry_price=100.0, close=104.0,
                  high_water_close=110.0, atr14_at_entry=2.0)
        # trail level = 110 - 2.5 x 2 = 105; close 104 breaches it
        self.assertEqual(ov.overlay_exit_reason(p, enabled={'trail'}, **kw),
                         'overlay_trail')
        self.assertIsNone(ov.overlay_exit_reason(p, enabled=set(), **kw))
        kw['close'] = 106.0
        self.assertIsNone(ov.overlay_exit_reason(p, enabled={'trail'}, **kw))

    def test_entry_decision_combines_levers(self):
        p = self.policy
        blocked = ov.entry_decision(
            fitness='not', regime='bear', sector='Bank',
            open_positions=[], notional_inr=50000, entry_price=100.0,
            atr14=10.0, policy=p, enabled=True)
        self.assertFalse(blocked['allowed'])
        self.assertEqual(blocked['blocked_reason'], 'regime_gate')
        allowed = ov.entry_decision(
            fitness='best', regime='bull', sector='Bank',
            open_positions=[], notional_inr=50000, entry_price=100.0,
            atr14=10.0, policy=p, enabled=True)
        self.assertTrue(allowed['allowed'])
        self.assertEqual(allowed['qty'], 250)
        off = ov.entry_decision(
            fitness='not', regime='bear', sector='Bank',
            open_positions=[], notional_inr=50000, entry_price=100.0,
            atr14=10.0, policy=p, enabled=False)
        self.assertTrue(off['allowed'])
        self.assertEqual(off['qty'], 500)


if __name__ == '__main__':
    unittest.main()
