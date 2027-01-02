import unittest
from datetime import date, timedelta

from realmoney.exit_risk_filter import evaluate_exit_risk


def bars(n=25, turnover=50_000_000, close=500.0, hits=()):
    out, day = [], date(2026, 12, 1)
    while len(out) < n:
        if day.weekday() < 5:
            i = len(out)
            high = 550.0 if i in hits else close * 1.01
            out.append({'trade_date': day.isoformat(),
                        'open': close, 'high': high,
                        'low': close * 0.99, 'close': close,
                        'volume': 100000, 'turnover': turnover})
        day += timedelta(days=1)
    return out


def band_history(bar_rows, pct=10.0):
    return {b['trade_date']: (None, None, pct) for b in bar_rows}


def clean_inputs(**over):
    rows = bars()
    inp = {'band_row': {'symbol': 'ABC', 'trade_date': '2027-01-01',
                        'series': 'EQ', 'surveillance': None},
           'bars': rows, 'band_history': band_history(rows),
           'events': {'results_dates': [], 'ex_dates': []}}
    inp.update(over)
    return inp


class ExitRiskTests(unittest.TestCase):
    def run_filter(self, inp, on='2027-01-04', symbol='ABC'):
        return evaluate_exit_risk(None, symbol, on, inputs=inp)

    def test_clean_pass(self):
        out = self.run_filter(clean_inputs())
        self.assertEqual(out['decision'], 'PASS', out)

    def test_asm_reject(self):
        inp = clean_inputs()
        inp['band_row']['surveillance'] = 'ASM'
        out = self.run_filter(inp)
        self.assertEqual(out['decision'], 'REJECT')
        self.assertIn('in_asm', out['reasons'])

    def test_gsm_and_be_reject(self):
        inp = clean_inputs()
        inp['band_row'].update(surveillance='GSM', series='BE')
        out = self.run_filter(inp)
        self.assertIn('in_gsm', out['reasons'])
        self.assertIn('t2t_be_series', out['reasons'])

    def test_circuit_prone_two_hits(self):
        rows = bars(hits=(20, 23))
        inp = clean_inputs(bars=rows,
                           band_history=band_history(rows))
        out = self.run_filter(inp)
        self.assertIn('circuit_prone', out['reasons'])

    def test_circuit_unverified_without_band_data(self):
        out = self.run_filter(clean_inputs(band_history={}))
        self.assertEqual(out['decision'], 'PASS_WITH_FLAGS')
        self.assertIn('circuit_history_unverified', out['flags'])

    def test_illiquid_below_2crore(self):
        rows = bars(turnover=10_000_000)
        inp = clean_inputs(bars=rows,
                           band_history=band_history(rows))
        self.assertIn('illiquid', self.run_filter(inp)['reasons'])

    def test_results_within_5_sessions(self):
        inp = clean_inputs(events={'results_dates': ['2027-01-08'],
                                   'ex_dates': []})
        self.assertIn('results_within_5_sessions',
                      self.run_filter(inp)['reasons'])

    def test_ex_date_within_5_sessions(self):
        inp = clean_inputs(events={'results_dates': [],
                                   'ex_dates': ['2027-01-06']})
        self.assertIn('ex_date_within_5_sessions',
                      self.run_filter(inp)['reasons'])

    def test_events_unknown_never_silent_pass(self):
        out = self.run_filter(clean_inputs(events=None))
        self.assertEqual(out['decision'], 'PASS_WITH_FLAGS')
        self.assertIn('events_unknown', out['flags'])

    def test_budget_day_warning_not_block(self):
        out = self.run_filter(clean_inputs(), on='2027-01-27')
        self.assertEqual(out['decision'], 'PASS')
        self.assertTrue(any('budget_day' in w
                            for w in out['warnings']))


if __name__ == '__main__':
    unittest.main()
