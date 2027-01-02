"""Rework regression tests (Trading Bot, 2 Jan 2027): N1-1..3,
N4-1..3, N6-2..4. Offline SQLite fixtures only."""
import json
import sqlite3
import unittest

try:
    from realmoney.evening_report import (
        build_report, build_shadow_ledger, latest_top_picks)
except ImportError:  # N1/N4 branches have no evening_report
    build_report = build_shadow_ledger = latest_top_picks = None
try:
    from realmoney.go_no_go import evaluate_go_no_go
except ImportError:
    evaluate_go_no_go = None
try:
    from realmoney.no_trade_gate import evaluate_no_trade_gate
except ImportError:
    evaluate_no_trade_gate = None

SESSION = '2027-01-04'   # Monday
PRIOR = '2027-01-01'     # Friday
PREV = '2026-12-31'      # Thursday


def gate_db():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT, close REAL);
    CREATE TABLE support_findings(namespace TEXT, finding_id TEXT,
        status_seq INT, severity TEXT, status TEXT, recorded_at TEXT,
        session_day TEXT, detector TEXT);
    CREATE TABLE paper_job_runs(namespace TEXT, job TEXT,
        session_day TEXT, status TEXT, started_at TEXT,
        finished_at TEXT);
    CREATE TABLE render_job_runs(namespace TEXT, job TEXT,
        trade_date TEXT, status TEXT, started_at TEXT,
        finished_at TEXT);
    CREATE TABLE market_regime_daily(trade_date TEXT, regime TEXT,
        computed_at TEXT);
    CREATE TABLE paper_meta(namespace TEXT, key TEXT, value TEXT);
    """)
    for day in (PREV, PRIOR):
        conn.executemany(
            'INSERT INTO daily_ohlcv VALUES(?,?,100)',
            [(day, 'SYM%03d-EQ' % i) for i in range(150)])
    conn.execute(
        'INSERT INTO market_regime_daily VALUES(?,?,?)',
        (PRIOR, 'choppy', PRIOR + 'T18:00:00+05:30'))
    conn.execute(
        'INSERT INTO paper_meta VALUES(?,?,?)',
        ('paper_v2', 'reference_feeds_status:' + SESSION,
         json.dumps({'sources': {'asm': 'ok', 'gsm': 'ok',
                                 'series': 'ok'},
                     'dry_run': False,
                     'recorded_at': SESSION + 'T08:50:00+05:30'})))
    return conn


def add_scan(conn, finished, namespace='paper_v2',
             table='paper_job_runs', started=None):
    day_col = 'session_day' if table == 'paper_job_runs' else 'trade_date'
    conn.execute(
        'INSERT INTO %s(namespace,job,%s,status,started_at,finished_at)'
        ' VALUES(?,?,?,?,?,?)' % (table, day_col),
        (namespace, 'scan', SESSION, 'ok',
         started or SESSION + 'T03:15:00', finished))


@unittest.skipIf(evaluate_no_trade_gate is None, 'no gate')
class N1ScanUtcTests(unittest.TestCase):
    def test_naive_utc_finish_times(self):
        for finished, expect_go in (
                (SESSION + 'T03:25:43', True),    # 08:55 IST
                (SESSION + 'T03:30:00', True),    # 09:00 IST on time
                (SESSION + 'T03:31:00', False),   # 09:01 IST late
                (SESSION + 'T04:00:00', False)):  # 09:30 IST late
            conn = gate_db()
            add_scan(conn, finished)
            out = evaluate_no_trade_gate(conn, SESSION)
            if expect_go:
                self.assertEqual(out['decision'], 'GO', finished)
            else:
                self.assertIn('morning_scan_late', out['reasons'],
                              finished)

    def test_render_job_runs_naive_utc_and_offset_aware(self):
        conn = gate_db()
        add_scan(conn, SESSION + 'T03:25:00',
                 table='render_job_runs')
        self.assertEqual(
            evaluate_no_trade_gate(conn, SESSION)['decision'], 'GO')
        conn = gate_db()
        add_scan(conn, SESSION + 'T08:55:00+05:30',
                 started=SESSION + 'T08:45:00+05:30')
        self.assertEqual(
            evaluate_no_trade_gate(conn, SESSION)['decision'], 'GO')


@unittest.skipIf(evaluate_no_trade_gate is None, 'no gate')
class N1BarsCalendarTests(unittest.TestCase):
    def test_only_d_minus_2_bars_is_stale(self):
        conn = gate_db()
        conn.execute('DELETE FROM daily_ohlcv WHERE trade_date=?',
                     (PRIOR,))
        add_scan(conn, SESSION + 'T03:25:00')
        out = evaluate_no_trade_gate(conn, SESSION)
        self.assertEqual(out['prior_session'], PRIOR)
        self.assertIn('bars_stale_for_prior_session', out['reasons'])

    def test_weekend_and_holiday_prior_session(self):
        # Mon 2026-12-28: prior session Thu 2026-12-24 (25th holiday).
        conn = gate_db()
        out = evaluate_no_trade_gate(conn, '2026-12-28')
        self.assertEqual(out['prior_session'], '2026-12-24')

    def test_bar_queries_use_date_equality(self):
        conn = gate_db()
        add_scan(conn, SESSION + 'T03:25:00')
        seen = []
        conn.set_trace_callback(seen.append)
        evaluate_no_trade_gate(conn, SESSION)
        bar_sql = [s for s in seen if 'daily_ohlcv' in s]
        self.assertTrue(bar_sql)
        for sql in bar_sql:
            self.assertIn('trade_date=', sql.replace(' ', ''), sql)


@unittest.skipIf(evaluate_no_trade_gate is None, 'no gate')
class N1NamespaceSurveillanceTests(unittest.TestCase):
    def test_trial_scan_does_not_give_go(self):
        conn = gate_db()
        add_scan(conn, SESSION + 'T03:25:00',
                 namespace='paper_render_trial_v1')
        out = evaluate_no_trade_gate(conn, SESSION)
        self.assertNotEqual(out['decision'], 'GO')
        self.assertIn('morning_scan_missing_by_0900_ist',
                      out['reasons'])

    def test_trial_sev1_does_not_block(self):
        conn = gate_db()
        add_scan(conn, SESSION + 'T03:25:00')
        conn.execute(
            'INSERT INTO support_findings VALUES(?,?,?,?,?,?,?,?)',
            ('paper_render_trial_v1', 'f1', 1, 'SEV1', 'OPEN',
             SESSION + 'T08:00:00+05:30', SESSION, 'x'))
        self.assertEqual(
            evaluate_no_trade_gate(conn, SESSION)['decision'], 'GO')

    def test_surveillance_after_cutoff_and_dry_run_ignored(self):
        for payload in (
                {'sources': {'asm': 'ok', 'gsm': 'ok', 'series': 'ok'},
                 'dry_run': False,
                 'recorded_at': SESSION + 'T09:30:00+05:30'},
                {'sources': {'asm': 'ok', 'gsm': 'ok', 'series': 'ok'},
                 'dry_run': True,
                 'recorded_at': SESSION + 'T08:50:00+05:30'}):
            conn = gate_db()
            add_scan(conn, SESSION + 'T03:25:00')
            conn.execute(
                'UPDATE paper_meta SET value=? WHERE namespace=?',
                (json.dumps(payload), 'paper_v2'))
            out = evaluate_no_trade_gate(conn, SESSION)
            self.assertIn(
                'asm_gsm_surveillance_not_live_ok_no_snapshot',
                out['reasons'])

    def test_snapshot_wrong_day_ignored_valid_passes(self):
        def snap(valid_day, captured):
            return json.dumps({
                'valid_for_trade_day': valid_day,
                'captured_at': captured,
                'flagged': {'asm': [], 'gsm': []},
                'counts': {'asm': 10, 'gsm': 10},
                'source': {'asm': 'x', 'gsm': 'y'}})
        for payload, ok in (
                (snap('2027-01-05', PRIOR + 'T18:45:00+05:30'), False),
                (snap(SESSION, PRIOR + 'T14:00:00+05:30'), False),
                (snap(SESSION, PRIOR + 'T18:45:00+05:30'), True)):
            conn = gate_db()
            add_scan(conn, SESSION + 'T03:25:00')
            conn.execute('DELETE FROM paper_meta')
            conn.execute(
                'INSERT INTO paper_meta VALUES(?,?,?)',
                ('paper_v2', 'surveillance_next_session:' + SESSION,
                 payload))
            out = evaluate_no_trade_gate(conn, SESSION)
            if ok:
                self.assertEqual(out['decision'], 'GO')
            else:
                self.assertIn(
                    'asm_gsm_surveillance_not_live_ok_no_snapshot',
                    out['reasons'])


def trades_db():
    conn = sqlite3.connect(':memory:')
    conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE paper_closed_trades(namespace TEXT, book TEXT,
        strategy INT, trade_id TEXT, net_pnl_paise INT,
        closed_at TEXT);
    CREATE TABLE paper_fills(namespace TEXT, id INT, signal_id TEXT,
        strategy INT, symbol TEXT, side TEXT, qty INT, price REAL,
        filled_at TEXT);
    CREATE TABLE paper_top_picks(namespace TEXT, bar_date TEXT,
        strategy INT, rank INT, state TEXT, label TEXT, symbol TEXT,
        signal_id TEXT);
    CREATE TABLE index_ohlcv(symbol TEXT, trade_date TEXT,
        close REAL);
    """)
    return conn


def add_trade(conn, tid, strategy=1, entry=100.0, exit_=110.0, symbol='AAA-EQ',
              qty=100, buy_signal=None, namespace='paper_v2',
              book='capped', entry_day='2026-12-01',
              exit_day='2026-12-10', net_paise=90000):
    conn.execute('INSERT INTO paper_closed_trades VALUES(?,?,?,?,?,?)',
                 (namespace, book, strategy, tid, net_paise,
                  exit_day + 'T15:30:00+05:30'))
    conn.execute('INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?)',
                 (namespace, hash(tid) % 100000, tid, strategy,
                  symbol, 'SELL', qty, exit_,
                  exit_day + 'T10:00:00+05:30'))
    conn.execute('INSERT INTO paper_fills VALUES(?,?,?,?,?,?,?,?,?)',
                 (namespace, hash(tid + 'b') % 100000,
                  buy_signal or (tid + '-buy'), strategy, symbol,
                  'BUY', qty, entry, entry_day + 'T10:00:00+05:30'))


GO_INPUTS = {
    'backtest_range': {'low': -1000, 'high': 100000,
                       'regime': 'choppy'},
    'current_regime': 'choppy',
}


@unittest.skipIf(evaluate_go_no_go is None, 'no go_no_go on branch')
class N4Tests(unittest.TestCase):
    def test_capped_shadow_counted_once_trial_ignored(self):
        conn = trades_db()
        for i in range(3):
            add_trade(conn, 't%d' % i, buy_signal='buy%d' % i, symbol='S%d-EQ' % i,
                      entry_day='2026-12-0%d' % (i + 1),
                      exit_day='2026-12-1%d' % i)
            conn.execute(
                'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?)',
                ('paper_v2', '2026-11-30', 1, 1, 'FINAL', 'TOP_PICK',
                 'AAA-EQ', 'buy%d' % i))
            # Same trade in shadow book + trial namespace copy.
            conn.execute(
                'INSERT INTO paper_closed_trades VALUES(?,?,?,?,?,?)',
                ('paper_v2', 'shadow', 1, 't%d' % i, 90000,
                 '2026-12-10T15:30:00+05:30'))
            conn.execute(
                'INSERT INTO paper_closed_trades VALUES(?,?,?,?,?,?)',
                ('paper_render_trial_v1', 'capped', 1, 'x%d' % i,
                 90000, '2026-12-10T15:30:00+05:30'))
        conn.executemany(
            'INSERT INTO index_ohlcv VALUES(?,?,?)',
            [('NIFTY50-INDEX', '2026-12-01', 100.0),
             ('NIFTY50-INDEX', '2026-12-12', 101.0),
             ('NIFTY500', '2026-12-01', 100.0),
             ('NIFTY500', '2026-12-12', 200.0)])
        out = evaluate_go_no_go(conn, inputs=dict(GO_INPUTS))
        self.assertEqual(out['trades'], 3)
        self.assertAlmostEqual(out['nifty50_return_pct'], 1.0, places=2)

    def test_unmatched_and_non_primary_unverified_no_go(self):
        conn = trades_db()
        conn.execute(
            'INSERT INTO paper_closed_trades VALUES(?,?,?,?,?,?)',
            ('paper_v2', 'capped', 1, 'orphan', 90000,
             '2026-12-10T15:30:00+05:30'))
        out = evaluate_go_no_go(conn, inputs=dict(GO_INPUTS))
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertTrue(out['unverified'])

    def test_rescale_two_sizes(self):
        # Same % move, different paper sizes -> same rescaled net.
        conn = trades_db()
        add_trade(conn, 'small', qty=10, buy_signal='b1')
        add_trade(conn, 'big', qty=1000, buy_signal='b2',
                  entry_day='2026-12-02', exit_day='2026-12-11')
        for sig in ('b1', 'b2'):
            conn.execute(
                'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?)',
                ('paper_v2', '2026-11-30', 1, 1, 'FINAL', 'TOP_PICK',
                 'AAA-EQ', sig))
        conn.executemany(
            'INSERT INTO index_ohlcv VALUES(?,?,?)',
            [('NIFTY50-INDEX', '2026-12-01', 100.0),
             ('NIFTY50-INDEX', '2026-12-11', 100.0)])
        out = evaluate_go_no_go(conn, inputs=dict(GO_INPUTS))
        self.assertEqual(out['trades'], 2)
        # 10% move on ~Rs12.5k ticket minus costs, both trades.
        self.assertGreater(out['expectancy_after_costs_rs'], 1000)
        self.assertLess(out['expectancy_after_costs_rs'], 1250)

    def test_one_trade_insufficient_and_missing_regime(self):
        out = evaluate_go_no_go(inputs={
            'trades': [{'entry_price': 100, 'exit_price': 120,
                        'qty': 100, 'entry_date': '2026-12-01',
                        'exit_date': '2026-12-10'}],
            'nifty_closes': [('2026-12-01', 100), ('2026-12-10', 101)],
            **GO_INPUTS})
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('insufficient_trades', out['failing_items'])
        out2 = evaluate_go_no_go(inputs={
            'trades': [
                {'entry_price': 100, 'exit_price': 120, 'qty': 100,
                 'entry_date': '2026-12-01', 'exit_date': '2026-12-10'},
                {'entry_price': 100, 'exit_price': 120, 'qty': 100,
                 'entry_date': '2026-12-02', 'exit_date': '2026-12-11'}],
            'nifty_closes': [('2026-12-01', 100), ('2026-12-11', 101)],
            'backtest_range': {'low': -1000, 'high': 100000}})
        self.assertEqual(out2['decision'], 'NO_GO')

    def test_trade_without_pnl_fails(self):
        out = evaluate_go_no_go(inputs={
            'trades': [{'entry_date': '2026-12-01'},
                       {'entry_price': 100, 'exit_price': 120,
                        'qty': 100, 'entry_date': '2026-12-01',
                        'exit_date': '2026-12-10'},
                       {'entry_price': 100, 'exit_price': 120,
                        'qty': 100, 'entry_date': '2026-12-02',
                        'exit_date': '2026-12-11'}],
            'nifty_closes': [('2026-12-01', 100), ('2026-12-11', 101)],
            **GO_INPUTS})
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('trade_without_pnl_fields', out['failing_items'])


@unittest.skipIf(build_report is None, 'no evening_report on branch')
class N6EveningTests(unittest.TestCase):
    def test_evening_preliminary_go_scan_pending(self):
        conn = gate_db()
        # Evening of PRIOR: no scan yet for SESSION, surveillance
        # snapshot valid; live status row is for SESSION morning so
        # replace with snapshot.
        conn.execute('DELETE FROM paper_meta')
        conn.execute(
            'INSERT INTO paper_meta VALUES(?,?,?)',
            ('paper_v2', 'surveillance_next_session:' + SESSION,
             json.dumps({'valid_for_trade_day': SESSION,
                         'captured_at': PRIOR + 'T18:45:00+05:30',
                         'flagged': {'asm': [], 'gsm': []},
                         'counts': {'asm': 10, 'gsm': 10},
                         'source': {'asm': 'x', 'gsm': 'y'}})))
        out = evaluate_no_trade_gate(conn, SESSION, mode='evening')
        self.assertEqual(out['decision'], 'PRELIMINARY_GO')
        self.assertEqual(
            out['checks']['morning_scan']['status'], 'PENDING')
        # Default morning mode still fail-closed.
        out2 = evaluate_no_trade_gate(conn, SESSION)
        self.assertEqual(out2['decision'], 'NO_TRADE')

    def test_evening_other_failure_no_trade(self):
        conn = gate_db()
        conn.execute('DELETE FROM daily_ohlcv WHERE trade_date=?',
                     (PRIOR,))
        out = evaluate_no_trade_gate(conn, SESSION, mode='evening')
        self.assertEqual(out['decision'], 'NO_TRADE')

    def test_next_session_skips_holiday(self):
        # Thu 2026-12-24 evening -> next session Mon 2026-12-28
        # (Fri 25th holiday, weekend).
        report = build_report(None, session_date='2026-12-24',
                              inputs={'gate_inputs': {},
                                      'top_picks': [],
                                      'ledger': [], 'fills': []})
        self.assertEqual(report['next_session'], '2026-12-28')

    def test_top_picks_primary_paper_final_only(self):
        conn = trades_db()
        conn.execute(
            'CREATE TABLE adaptive_top_picks(namespace TEXT,'
            ' bar_date TEXT, strategy INT, rank INT, symbol TEXT)')
        conn.execute('INSERT INTO adaptive_top_picks VALUES(?,?,?,?,?)',
                     ('adaptive_v1', PRIOR, 101, 1, 'ADAPT-EQ'))
        for row in (
                ('paper_v2', PRIOR, 1, 1, 'FINAL', 'TOP_PICK',
                 'AAA-EQ', 's1'),
                ('paper_v2', PRIOR, 2, 1, 'FINAL', 'TOP_PICK',
                 'BBB-EQ', 's2'),
                ('paper_v2', PRIOR, 3, 1, 'PROVISIONAL', 'TOP_PICK',
                 'CCC-EQ', 's3'),
                ('paper_render_trial_v1', PRIOR, 1, 1, 'FINAL',
                 'TOP_PICK', 'DDD-EQ', 's4')):
            conn.execute(
                'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?)',
                row)
        picks = latest_top_picks(conn, session_date=PRIOR)
        symbols = [p['symbol'] for p in picks['picks']]
        self.assertEqual(symbols, ['AAA-EQ', 'BBB-EQ'])
        self.assertFalse(picks['stale'])
        stale = latest_top_picks(conn, session_date=SESSION)
        self.assertTrue(stale['stale'])


if __name__ == '__main__':
    unittest.main()


@unittest.skipIf(build_shadow_ledger is None, 'no evening_report')
class N6ShadowLedgerTests(unittest.TestCase):
    def test_ledger_from_db_with_recorded_stop(self):
        conn = trades_db()
        conn.execute(
            'CREATE TABLE paper_shadow_signals(namespace TEXT,'
            ' strategy INT, symbol TEXT, stop_level REAL,'
            ' entry_price REAL, entry_at TEXT)')
        conn.execute(
            'CREATE TABLE paper_signals(namespace TEXT, id TEXT)')
        add_trade(conn, 't1', buy_signal='b1', symbol='AAA-EQ')
        add_trade(conn, 't2', buy_signal='b2', symbol='BBB-EQ',
                  entry_day='2026-12-02', exit_day='2026-12-11')
        # Only AAA has a recorded stop.
        conn.execute('INSERT INTO paper_shadow_signals VALUES(?,?,?,?,?,?)',
                     ('paper_v2', 1, 'AAA-EQ', 90.0, 100.0,
                      '2026-12-01T10:00:00+05:30'))
        ledger, unverified = build_shadow_ledger(conn)
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]['stop'], 90.0)
        self.assertEqual(ledger[0]['stop_source'],
                         'paper_shadow_signals.stop_level')
        self.assertGreater(ledger[0]['charges_rs'], 0)
        self.assertTrue(any('stop' in u for u in unverified))
