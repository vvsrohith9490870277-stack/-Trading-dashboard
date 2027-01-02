"""Rework 2 regression tests (tasks 1-4). Offline fixtures."""
import json, sqlite3, subprocess, sys, tempfile, unittest
from datetime import date
from pathlib import Path
ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))
try:
    from realmoney.evening_report import build_shadow_ledger
except ImportError:
    build_shadow_ledger = None
try:
    from realmoney.go_no_go import evaluate_go_no_go
except ImportError:
    evaluate_go_no_go = None
try:
    from realmoney.no_trade_gate import evaluate_no_trade_gate
except ImportError:
    evaluate_no_trade_gate = None
from realmoney.tests.test_rework_n1_n4_n6 import gate_db, trades_db, add_trade, SESSION


def ledger_db():
    conn = sqlite3.connect(':memory:'); conn.row_factory = sqlite3.Row
    conn.executescript("""
    CREATE TABLE paper_closed_trades(namespace TEXT,book TEXT,
      strategy INTEGER,trade_id TEXT,net_pnl_paise INTEGER,
      closed_at TEXT);
    CREATE TABLE paper_fills(namespace TEXT,signal_id TEXT,
      strategy INTEGER,symbol TEXT,side TEXT,qty INTEGER,
      price REAL,filled_at TEXT);
    CREATE TABLE paper_shadow_signals(namespace TEXT,strategy INTEGER,
      symbol TEXT,stop_level REAL,entry_price REAL,entry_at TEXT);
    """)
    return conn


def add_ledger_trade(conn, tid, entry_at, entry, exit_at, exit_,
                     stop, stop_entry_at=None):
    conn.execute("INSERT INTO paper_closed_trades VALUES"
                 "('paper_v2','capped',1,?,1000,?)", (tid, exit_at))
    conn.execute("INSERT INTO paper_fills VALUES('paper_v2',?,1,"
                 "'ABC-EQ','BUY',10,?,?)", ('b'+tid, entry, entry_at))
    conn.execute("INSERT INTO paper_fills VALUES('paper_v2',?,1,"
                 "'ABC-EQ','SELL',10,?,?)", (tid, exit_, exit_at))
    if stop is not None:
        conn.execute("INSERT INTO paper_shadow_signals VALUES"
                     "('paper_v2',1,'ABC-EQ',?,?,?)",
                     (stop, entry, stop_entry_at or entry_at))
    conn.commit()


@unittest.skipIf(build_shadow_ledger is None,'no evening')
class Task1LauncherTests(unittest.TestCase):
    def test_exact_render_argv_builds_shadow_ledger(self):
        import render_jobs as rj
        with tempfile.TemporaryDirectory() as td:
            db_path = Path(td) / 'fixture.sqlite'
            conn = sqlite3.connect(db_path)
            conn.executescript(open('/dev/stdin').read() if False else """
            CREATE TABLE paper_closed_trades(namespace TEXT,book TEXT,strategy INTEGER,trade_id TEXT,net_pnl_paise INTEGER,closed_at TEXT);
            CREATE TABLE paper_fills(namespace TEXT,signal_id TEXT,strategy INTEGER,symbol TEXT,side TEXT,qty INTEGER,price REAL,filled_at TEXT);
            CREATE TABLE paper_shadow_signals(namespace TEXT,strategy INTEGER,symbol TEXT,stop_level REAL,entry_price REAL,entry_at TEXT);
            INSERT INTO paper_closed_trades VALUES('paper_v2','capped',1,'s1',1000,'2026-12-22T10:00:00+05:30');
            INSERT INTO paper_fills VALUES('paper_v2','b1',1,'ABC-EQ','BUY',10,100,'2026-12-21T10:00:00+05:30');
            INSERT INTO paper_fills VALUES('paper_v2','s1',1,'ABC-EQ','SELL',10,110,'2026-12-22T10:00:00+05:30');
            INSERT INTO paper_shadow_signals VALUES('paper_v2',1,'ABC-EQ',95,100,'2026-12-21T10:00:00+05:30');
            """)
            conn.commit(); conn.close()
            out_path = Path(td) / 'out.json'
            argv = rj.realmoney_argv(sys.executable, ROOT,
                                     date(2026, 12, 22))
            argv += ['--db', str(db_path), '--out', str(out_path)]
            proc = subprocess.run(argv, capture_output=True,
                                  text=True, timeout=120,
                                  cwd=str(ROOT / 'automation'
                                          / 'paper-trading'))
            self.assertEqual(proc.returncode, 0,
                             proc.stdout + proc.stderr)
            report = json.loads(out_path.read_text())
            shadow = report['sections']['shadow_tracker']
            self.assertEqual(shadow['status'], 'ok', shadow)
            self.assertGreater(
                shadow['result']['ledger_trades'], 0)


@unittest.skipIf(build_shadow_ledger is None,'no evening')
class Task2StopMatchingTests(unittest.TestCase):
    def test_each_trade_gets_its_own_stop(self):
        conn = ledger_db()
        add_ledger_trade(conn, 's1', '2026-12-21T10:00:00+05:30',
                         100, '2026-12-22T10:00:00+05:30', 110, 95)
        add_ledger_trade(conn, 's2', '2026-12-29T10:00:00+05:30',
                         110, '2026-12-30T10:00:00+05:30', 120, 80)
        ledger, unverified = build_shadow_ledger(conn)
        stops = {r['entry_date']: r['stop'] for r in ledger}
        self.assertEqual(stops, {'2026-12-21': 95.0,
                                 '2026-12-29': 80.0})

    def test_other_positions_stop_is_unverified(self):
        conn = ledger_db()
        add_ledger_trade(conn, 's1', '2026-12-21T10:00:00+05:30',
                         100, '2026-12-22T10:00:00+05:30', 110, None)
        add_ledger_trade(conn, 's2', '2026-12-29T10:00:00+05:30',
                         110, '2026-12-30T10:00:00+05:30', 120, 80)
        ledger, unverified = build_shadow_ledger(conn)
        self.assertEqual(len(ledger), 1)
        self.assertEqual(ledger[0]['entry_date'], '2026-12-29')
        self.assertTrue(any('stop' in u for u in unverified))


@unittest.skipIf(evaluate_go_no_go is None,'no go_no_go')
class Task3GoNoGoTests(unittest.TestCase):
    def _db(self, nifty_rows, null_net=False):
        from realmoney.tests.test_rework_n1_n4_n6 import GO_INPUTS
        self.inputs = dict(GO_INPUTS)
        conn = trades_db()
        for i in range(3):
            add_trade(conn, 't%d' % i, buy_signal='buy%d' % i,
                      symbol='S%d-EQ' % i,
                      entry_day='2026-12-0%d' % (i + 1),
                      exit_day='2026-12-1%d' % i)
            conn.execute(
                'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?)',
                ('paper_v2', '2026-11-30', 1, 1, 'FINAL',
                 'TOP_PICK', 'AAA-EQ', 'buy%d' % i))
        if null_net:
            conn.execute("UPDATE paper_closed_trades SET"
                         " net_pnl_paise=NULL WHERE trade_id='t0'")
        for d, c in nifty_rows:
            conn.execute("INSERT INTO index_ohlcv VALUES"
                         "('NIFTY50-INDEX',?,?)", (d, c))
        conn.commit()
        return conn

    def test_missing_nifty_start_no_go(self):
        conn = self._db([('2026-12-12', 101.0)])
        out = evaluate_go_no_go(conn, inputs=self.inputs)
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('nifty_return_unverified', out['unverified'])

    def test_missing_nifty_end_no_go(self):
        conn = self._db([('2026-12-01', 100.0)])
        out = evaluate_go_no_go(conn, inputs=self.inputs)
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertIn('nifty_return_unverified', out['unverified'])

    def test_null_net_pnl_no_go(self):
        conn = self._db([('2026-12-01', 100.0),
                         ('2026-12-12', 101.0)], null_net=True)
        out = evaluate_go_no_go(conn, inputs=self.inputs)
        self.assertEqual(out['decision'], 'NO_GO')
        self.assertTrue(any('net_pnl' in u
                            for u in out['unverified']))


@unittest.skipIf(evaluate_no_trade_gate is None,'no gate')
class Task4SurveillanceTests(unittest.TestCase):
    def _gate(self, payload):
        conn = gate_db()
        conn.execute("UPDATE paper_meta SET value=? WHERE key="
                     "'reference_status:2027-01-04'",
                     (json.dumps(payload),))
        conn.commit()
        return evaluate_no_trade_gate(conn, SESSION)

    def test_legacy_ready_dry_run_no_go(self):
        out = self._gate({'ready': True, 'dry_run': True,
                          'recorded_at':
                          '2027-01-04T08:00:00+05:30'})
        self.assertEqual(out['decision'], 'NO_TRADE')

    def test_legacy_ready_missing_recorded_at_no_go(self):
        out = self._gate({'ready': True})
        self.assertEqual(out['decision'], 'NO_TRADE')

    def test_legacy_ready_late_recorded_at_no_go(self):
        out = self._gate({'ready': True,
                          'recorded_at':
                          '2027-01-04T10:00:00+05:30'})
        self.assertEqual(out['decision'], 'NO_TRADE')


if __name__ == '__main__':
    unittest.main()
