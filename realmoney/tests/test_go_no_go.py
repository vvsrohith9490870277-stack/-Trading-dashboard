import unittest

from realmoney.go_no_go import (bootstrap_ci, cost_hurdle_table,
                                evaluate_go_no_go, round_trip_costs)


def winning_trades(n=40):
    return [{'entry_date': '2026-10-01', 'exit_date': '2026-12-31',
             'entry_price': 500, 'exit_price': 560, 'qty': 25}
            for _ in range(n)]


class GoNoGoTests(unittest.TestCase):
    def test_costs_include_all_parts(self):
        costs = round_trip_costs(12500)
        for part in ('brokerage', 'stt', 'exchange', 'sebi', 'stamp',
                     'gst', 'dp', 'slippage'):
            self.assertIn(part, costs['parts'])
            self.assertGreater(costs['parts'][part], 0, part)
        self.assertEqual(costs['parts']['dp'], 14.75)

    def test_cost_hurdle_table_tickets(self):
        rows = cost_hurdle_table()
        self.assertEqual([r['ticket_inr'] for r in rows],
                         [10000, 12500, 15000])
        for row in rows:
            self.assertGreater(row['min_move_pct_to_break_even'], 0)
            # Fixed DP charge hurts smaller tickets more.
        self.assertGreater(rows[0]['min_move_pct_to_break_even'],
                           rows[2]['min_move_pct_to_break_even'])

    def test_bootstrap_fixed_seed_reproducible(self):
        a = bootstrap_ci([100, 200, -50, 300] * 10)
        b = bootstrap_ci([100, 200, -50, 300] * 10)
        self.assertEqual(a, b)
        self.assertLess(a[0], a[1])

    def test_go_when_all_items_pass(self):
        out = evaluate_go_no_go(inputs={
            'trades': winning_trades(),
            'nifty_closes': [('2026-10-01', 25000),
                             ('2026-12-31', 25500)],
            'current_regime': 'choppy',
            'backtest_range': {'regime': 'choppy', 'low': 0,
                               'high': 10000},
            'capital_base_rs': 12500})
        self.assertEqual(out['decision'], 'GO', out['failing_items'])
        self.assertGreater(out['expectancy_ci95_rs'][0], 0)

    def test_no_go_losing_trades(self):
        trades = [{'entry_date': '2026-10-01',
                   'exit_date': '2026-12-31', 'entry_price': 500,
                   'exit_price': 480, 'qty': 25} for _ in range(20)]
        out = evaluate_go_no_go(inputs={
            'trades': trades,
            'nifty_closes': [('2026-10-01', 25000),
                             ('2026-12-31', 25500)],
            'backtest_range': {'low': -10000, 'high': 10000}})
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('expectancy_after_costs_not_above_zero',
                      out['failing_items'])

    def test_no_go_missing_evidence_unverified(self):
        out = evaluate_go_no_go(inputs={'trades': []})
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('no_paper_trades', out['failing_items'])
        self.assertTrue(out['unverified'])

    def test_no_go_outside_backtest_range(self):
        out = evaluate_go_no_go(inputs={
            'trades': winning_trades(),
            'nifty_closes': [('2026-10-01', 25000),
                             ('2026-12-31', 25100)],
            'current_regime': 'choppy',
            'backtest_range': {'regime': 'choppy', 'low': 5000,
                               'high': 9000}})
        self.assertIn('live_outside_backtest_range_for_regime',
                      out['failing_items'])


if __name__ == '__main__':
    unittest.main()
