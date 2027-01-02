import unittest
from datetime import date, timedelta

from realmoney.shadow_tracker import replay_shadow


def row(day, symbol='ABC', entry=500, stop=475, exit_price=525,
        hold=3, **kw):
    d = date(2027, 1, 4) + timedelta(days=day)
    out = {'symbol': symbol, 'entry_date': d.isoformat(),
           'exit_date': (d + timedelta(days=hold)).isoformat(),
           'entry_price': entry, 'stop': stop,
           'exit_price': exit_price}
    out.update(kw)
    return out


class ShadowTrackerTests(unittest.TestCase):
    def test_qty_from_risk_and_one_stock_at_a_time(self):
        out = replay_shadow([row(0), row(1, symbol='XYZ')],
                            config={'planned_risk_inr': 150})
        self.assertEqual(out['completed_trades'], 1)
        self.assertEqual(out['trades'][0]['qty'], 6)
        self.assertEqual(out['skipped'][0]['reason'],
                         'slot_full_stage1')

    def test_gap_doubles_loss_recorded_as_actual(self):
        # Entry 500 stop 475 risk 150 -> 6 shares; gap exit 450
        # loses 300, double the planned 150. Never clamped.
        out = replay_shadow([row(0, exit_price=450)],
                            config={'planned_risk_inr': 150})
        trade = out['trades'][0]
        self.assertEqual(trade['pnl_rs'], -300.0)
        self.assertTrue(trade['gap_or_circuit_loss_beyond_stop'])

    def test_stage1_pause_at_750(self):
        ledger = [row(i * 7, exit_price=450) for i in range(5)]
        out = replay_shadow(ledger, config={'planned_risk_inr': 150})
        self.assertTrue(out['paused'])
        self.assertEqual(len(out['pause_events']), 1)
        # 3 x -300 = -900 crosses -750; later rows skipped.
        self.assertEqual(out['completed_trades'], 3)
        self.assertTrue(any('paused' in s['reason']
                            for s in out['skipped']))

    def test_missed_entry_skip_never_chase(self):
        out = replay_shadow([row(0, missed_entry=True), row(7)])
        self.assertEqual(out['completed_trades'], 1)
        self.assertEqual(out['skipped'][0]['reason'],
                         'missed_entry_skip_never_chase')

    def test_no_trade_day_and_exit_risk_skip(self):
        ledger = [row(0), row(7, symbol='XYZ'), row(14, symbol='PQR')]
        out = replay_shadow(
            ledger,
            gate_by_date={'2027-01-04': {'decision': 'NO_TRADE',
                                         'reasons': ['open_sev1']}},
            risk_by_symbol_date={'XYZ': {'decision': 'REJECT',
                                         'reasons': ['in_asm']}})
        self.assertEqual(out['completed_trades'], 1)
        reasons = [s['reason'] for s in out['skipped']]
        self.assertTrue(any(r.startswith('no_trade_day')
                            for r in reasons))
        self.assertTrue(any(r.startswith('exit_risk_reject')
                            for r in reasons))

    def test_stage2_after_10_clean_trades_within_fill_gap(self):
        ledger = [row(i * 7, fill_gap_pct=0.3) for i in range(12)]
        # Two overlapping candidates after trade 10: stage 2 allows
        # both, subject to Rs300 open-risk cap (175+175>300, so the
        # second is reduced to fit).
        ledger.append(row(12 * 7, symbol='XYZ', fill_gap_pct=0.3))
        ledger.append(row(12 * 7 + 1, symbol='PQR', fill_gap_pct=0.3))
        out = replay_shadow(ledger)
        self.assertEqual(out['stage'], 2)
        self.assertTrue(out['stage_transitions'])
        last_two = out['trades'][-2:]
        self.assertEqual(len(last_two), 2)
        total_open = sum(t['planned_risk_rs'] for t in last_two)
        self.assertLessEqual(total_open, 300)

    def test_stage2_blocked_by_fill_gap_over_half_percent(self):
        ledger = [row(i * 7, fill_gap_pct=0.9) for i in range(12)]
        out = replay_shadow(ledger)
        self.assertEqual(out['stage'], 1)

    def test_stage2_blocked_by_missed_stop(self):
        ledger = [row(i * 7, fill_gap_pct=0.2,
                      missed_stop=(i == 3)) for i in range(12)]
        out = replay_shadow(ledger)
        self.assertEqual(out['stage'], 1)
        self.assertEqual(out['missed_stops'], 1)


if __name__ == '__main__':
    unittest.main()
