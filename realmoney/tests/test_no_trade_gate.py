import copy
import sqlite3
import unittest

from realmoney.no_trade_gate import evaluate_no_trade_gate

ALL_CLEAR = {
    'prior_session': '2027-01-01',
    'bars': {'count': 690, 'prev_count': 692,
             'latest_date': '2027-01-01'},
    'support_findings': [{'finding_id': 'f1', 'status_seq': 2,
                          'severity': 'SEV1', 'status': 'RESOLVED',
                          'recorded_at': '2027-01-02T08:00:00+05:30'}],
    'scan_runs': [{'status': 'ok',
                   'started_at': '2027-01-04T08:45:00+05:30',
                   'finished_at': '2027-01-04T08:52:00+05:30'}],
    'regime_row': {'trade_date': '2027-01-01', 'regime': 'choppy',
                   'computed_at': '2027-01-01T18:00:00+05:30'},
    'surveillance': {'live_ok': True, 'evening_snapshot': False},
}


def run(inputs):
    return evaluate_no_trade_gate(None, '2027-01-04', inputs=inputs)


class NoTradeGateTests(unittest.TestCase):
    def test_all_clear_go(self):
        out = run(copy.deepcopy(ALL_CLEAR))
        self.assertEqual(out['decision'], 'GO')
        self.assertEqual(out['reasons'], [])

    def test_bars_incomplete(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['bars'] = {'count': 300, 'prev_count': 692,
                       'latest_date': '2027-01-01'}
        out = run(inp)
        self.assertEqual(out['decision'], 'NO_TRADE')
        self.assertIn('bars_incomplete_for_prior_session',
                      out['reasons'])

    def test_bars_stale(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['bars'] = {'count': 690, 'prev_count': 692,
                       'latest_date': '2026-12-31'}
        self.assertIn('bars_stale_for_prior_session',
                      run(inp)['reasons'])

    def test_open_sev1(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['support_findings'][0]['status'] = 'OPEN'
        self.assertIn('open_sev1_support_finding', run(inp)['reasons'])

    def test_sev1_recorded_after_cutoff_ignored(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['support_findings'][0].update(
            status='OPEN', recorded_at='2027-01-04T10:00:00+05:30')
        self.assertEqual(run(inp)['decision'], 'GO')

    def test_scan_late(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['scan_runs'][0]['finished_at'] = \
            '2027-01-04T09:20:00+05:30'
        self.assertIn('morning_scan_late', run(inp)['reasons'])

    def test_scan_failed(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['scan_runs'][0]['status'] = 'error'
        self.assertIn('morning_scan_failed', run(inp)['reasons'])

    def test_scan_missing(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['scan_runs'] = []
        self.assertIn('morning_scan_missing_by_0900_ist',
                      run(inp)['reasons'])

    def test_regime_missing(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['regime_row'] = None
        self.assertIn('regime_row_missing_for_prior_session',
                      run(inp)['reasons'])

    def test_surveillance_not_live_ok_no_snapshot(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['surveillance'] = {'live_ok': False,
                               'evening_snapshot': False}
        self.assertIn(
            'asm_gsm_surveillance_not_live_ok_no_snapshot',
            run(inp)['reasons'])

    def test_surveillance_evening_snapshot_saves(self):
        inp = copy.deepcopy(ALL_CLEAR)
        inp['surveillance'] = {'live_ok': False,
                               'evening_snapshot': True}
        self.assertEqual(run(inp)['decision'], 'GO')

    def test_sqlite_fixture_all_clear(self):
        conn = sqlite3.connect(':memory:')
        conn.executescript(
            'CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT);'
            'CREATE TABLE support_findings(namespace TEXT, finding_id TEXT,'
            ' status_seq INT, severity TEXT, status TEXT,'
            ' recorded_at TEXT, session_day TEXT, detector TEXT);'
            'CREATE TABLE paper_job_runs(namespace TEXT, job TEXT, session_day TEXT,'
            ' status TEXT, started_at TEXT, finished_at TEXT);'
            'CREATE TABLE market_regime_daily(trade_date TEXT,'
            ' regime TEXT, computed_at TEXT);'
            'CREATE TABLE paper_meta(namespace TEXT, key TEXT,'
            ' value TEXT);')
        for day in ('2026-12-31', '2027-01-01'):
            conn.executemany(
                'INSERT INTO daily_ohlcv VALUES(?,?)',
                [(day, 'S%d-EQ' % i) for i in range(150)])
        conn.execute("INSERT INTO paper_job_runs VALUES('paper_v2','scan',"
                     "'2027-01-04','ok','2027-01-04T08:45:00+05:30',"
                     "'2027-01-04T08:50:00+05:30')")
        conn.execute("INSERT INTO market_regime_daily VALUES"
                     "('2027-01-01','choppy',"
                     "'2027-01-01T18:00:00+05:30')")
        conn.execute(
            'INSERT INTO paper_meta VALUES(?,?,?)',
            ('paper_v2', 'reference_feeds_status:2027-01-04',
             '{"sources":{"asm":"ok","gsm":"ok","series":"ok"},'
             '"dry_run":false,'
             '"recorded_at":"2027-01-04T08:50:00+05:30"}'))
        out = evaluate_no_trade_gate(conn, '2027-01-04')
        self.assertEqual(out['decision'], 'GO', out['reasons'])


if __name__ == '__main__':
    unittest.main()
