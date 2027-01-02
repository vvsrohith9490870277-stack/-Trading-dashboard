"""B02: adaptive all-17 live paper (VVS 2027-01-01, from Mon 2027-01-04).

201-208 picks reach the 09:16 fill like 101-109 (Rs15,000/sleeve,
1 slot), exit on their own existing rule via adaptive_paper_wiring,
book realized P&L and free the slot. Stale picks (blocked
adaptive_eod) are withheld; exits still run from stored daily_ohlcv.
"""
import sqlite3, sys, unittest
from datetime import date, timedelta
from pathlib import Path
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import adaptive_paper_wiring as w
import candidate_shadow as cs

ENV = {'ADAPTIVE_PAPER_LIVE': '1'}
ALL17 = list(range(101, 110)) + list(range(201, 209))


class DB:
    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row
        self.batch([
            ('CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL, '
             'symbol TEXT NOT NULL, open REAL, high REAL, low REAL, '
             'close REAL, volume INTEGER, '
             'PRIMARY KEY(trade_date, symbol))', ()),
            ('CREATE TABLE adaptive_top_picks(namespace TEXT,'
             'bar_date TEXT,strategy INT,rank INT,symbol TEXT,'
             'fillable INT)', ()),
        ])
        cs.init(self)

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


def sessions(n, end):
    d = date.fromisoformat(end)
    out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return list(reversed(out))


def put_bars(db, symbol, closes, end):
    days = sessions(len(closes), end)
    db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,'
               'low,close,volume) VALUES(?,?,?,?,?,?,?)',
               (d, symbol, c, c * 1.01, c * 0.99, c, 100000))
              for d, c in zip(days, closes)])
    return days


def pick(db, sid, symbol, bar_date):
    db.batch([('INSERT INTO adaptive_top_picks VALUES'
               "('adaptive_v1',?,?,1,?,1)", (bar_date, sid, symbol))])


def quotes(day, price=110.0):
    return lambda symbols: {
        s: {'price': price, 'quote_at': day + 'T09:16:00+05:30'}
        for s in symbols}


class All17PendingTests(unittest.TestCase):
    def test_pending_signals_all_17(self):
        db = DB()
        for sid in ALL17:
            pick(db, sid, 'S%d-EQ' % sid, '2026-12-31')
        signals = w.pending_signals(db, '2027-01-01')
        self.assertEqual([s['strategy'] for s in signals], ALL17)

    def test_stale_picks_withheld_exits_still_run(self):
        db = DB()
        # Open 101 position whose exit rule fired (close < SMA50).
        days = put_bars(db, 'OLD-EQ', [100.0] * 70 + [90.0] * 5,
                        '2026-12-31')
        db.batch([('INSERT INTO adaptive_candidate_trades(namespace,'
                   'strategy,symbol,entry_date,exit_date,qty,'
                   'entry_price,exit_price,net_pnl_paise,mode,'
                   'simulated,recorded_at) VALUES(?,?,?,?,NULL,10,'
                   '100.0,NULL,0,?,1,?)',
                   (cs.PAPER_NAMESPACE, 101, 'OLD-EQ', days[-10],
                    cs.PAPER_MODE, '2026-12-23T00:00:00Z'))])
        # Picks are from 29 Dec; expected previous session is 31 Dec
        # (adaptive_eod blocked): BUY withheld, SELL still emitted.
        pick(db, 205, 'NEW-EQ', '2026-12-29')
        out = w.run_wired_fill(db, '2027-01-01',
                               quotes('2027-01-01'), env=ENV)
        self.assertTrue(out['picks_stale'], out)
        self.assertEqual(out['picks_bar_date'], '2026-12-29')
        self.assertEqual(out['exit_signals'], 1, out)
        rows = db.query('SELECT strategy,symbol,exit_date FROM '
                        'adaptive_candidate_trades')
        self.assertEqual(len(rows), 1)  # no stale BUY fill
        self.assertEqual(rows[0]['exit_date'], '2027-01-01')


class A205EndToEndTests(unittest.TestCase):
    def test_205_pick_fill_exit_pnl_slot_freed(self):
        db = DB()
        # A5 entry bar 31 Dec: NR7 contraction then close above the
        # prior 10-session high and SMA50 (flat 100s, then 110).
        put_bars(db, 'AAA-EQ', [100.0] * 60 + [110.0], '2026-12-31')
        pick(db, 205, 'AAA-EQ', '2026-12-31')
        out = w.run_wired_fill(db, '2027-01-01',
                               quotes('2027-01-01', 110.0), env=ENV)
        self.assertEqual(out['filled'], 1, out)
        row = db.query('SELECT qty,entry_price,exit_date FROM '
                       'adaptive_candidate_trades WHERE strategy=205')[0]
        self.assertEqual(row['qty'], 136)  # floor(15000/110)
        self.assertIsNone(row['exit_date'])
        # Price falls below SMA10 (and the ATR stop): own rule exits.
        put_bars(db, 'AAA-EQ', [90.0] * 3, '2027-01-05')
        # Fresh pick for the same sleeve on the exit morning: the
        # freed slot refills in the same run (SELL before BUY).
        pick(db, 205, 'BBB-EQ', '2027-01-05')
        out = w.run_wired_fill(db, '2027-01-06',
                               quotes('2027-01-06', 92.0), env=ENV)
        self.assertEqual(out['exit_signals'], 1, out)
        self.assertEqual(out['filled'], 2, out)  # SELL + BUY
        rows = {r['symbol']: r for r in db.query(
            'SELECT symbol,entry_date,exit_date,exit_price,'
            'net_pnl_paise FROM adaptive_candidate_trades '
            'WHERE strategy=205')}
        self.assertEqual(rows['AAA-EQ']['exit_date'], '2027-01-06')
        self.assertEqual(rows['AAA-EQ']['exit_price'], 92.0)
        self.assertEqual(rows['AAA-EQ']['net_pnl_paise'],
                         int(round((92.0 - 110.0) * 136 * 100)))
        self.assertEqual(rows['BBB-EQ']['entry_date'], '2027-01-06')
        self.assertIsNone(rows['BBB-EQ']['exit_date'])


if __name__ == '__main__':
    unittest.main()
