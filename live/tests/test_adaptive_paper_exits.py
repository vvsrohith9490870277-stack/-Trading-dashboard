"""Adaptive paper exits: each strategy's own exit rule on stored daily_ohlcv.

Owner decision 1 Jan 2027: close an adaptive_paper_v1 position when that
strategy's existing exit rule fires (candidate_signals exit_condition),
evaluated on stored daily bars, SELL emitted before BUYs at 09:16.
"""
import sqlite3, sys, unittest
from datetime import date, timedelta
from pathlib import Path
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))
import adaptive_paper_wiring as w
import adaptive_paper_exits as ape
import adaptive_candidates as ac
import candidate_shadow as cs

ENV = {'ADAPTIVE_PAPER_LIVE': '1'}


class DB:
    def __init__(self):
        self.c = sqlite3.connect(':memory:'); self.c.row_factory = sqlite3.Row
        self.batch([
            ('CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL, symbol TEXT NOT NULL, open REAL, high REAL, low REAL, close REAL, volume INTEGER, PRIMARY KEY(trade_date, symbol))', ()),
            ('CREATE TABLE adaptive_top_picks(namespace TEXT,bar_date TEXT,strategy INT,rank INT,symbol TEXT,fillable INT)', ()),
        ])
        cs.init(self)

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


def sessions(n, end='2026-12-31'):
    d = date.fromisoformat(end); out = []
    while len(out) < n:
        if d.weekday() < 5:
            out.append(d.isoformat())
        d -= timedelta(days=1)
    return list(reversed(out))


def put_bars(db, symbol, closes, end='2026-12-31'):
    days = sessions(len(closes), end)
    db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?)',
               (d, symbol, c, c * 1.01, c * 0.99, c, 100000)) for d, c in zip(days, closes)])
    return days


def open_pos(db, sid, symbol, entry_date, qty=10, price=100.0):
    db.batch([('INSERT INTO adaptive_candidate_trades(namespace,strategy,symbol,entry_date,exit_date,qty,entry_price,exit_price,net_pnl_paise,mode,simulated,recorded_at) VALUES(?,?,?,?,NULL,?,?,NULL,0,?,1,?)',
               (cs.PAPER_NAMESPACE, sid, symbol, entry_date, qty, price, cs.PAPER_MODE, '2026-12-23T00:00:00Z'))])


def quotes_for(day):
    def q(symbols):
        return {s: {'price': 110.0, 'quote_at': day + 'T09:16:00+05:30'} for s in symbols}
    return q


class ExitRuleTests(unittest.TestCase):
    def test_c101_close_below_sma50_sells_and_books_pnl(self):
        db = DB()
        closes = [100.0] * 70 + [90.0] * 5  # close < SMA50 at the end
        days = put_bars(db, 'ENGINERSIN-EQ', closes)
        open_pos(db, 101, 'ENGINERSIN-EQ', days[-10], qty=45, price=100.0)
        out = w.run_wired_fill(db, '2027-01-01', quotes_for('2027-01-01'), env=ENV)
        self.assertEqual(out['exit_signals'], 1, out)
        row = db.query('SELECT exit_date,exit_price,net_pnl_paise FROM adaptive_candidate_trades WHERE strategy=101')[0]
        self.assertEqual(row['exit_date'], '2027-01-01')
        self.assertEqual(row['exit_price'], 110.0)
        self.assertEqual(row['net_pnl_paise'], int(round((110.0 - 100.0) * 45 * 100)))

    def test_c101_above_sma50_holds(self):
        db = DB()
        days = put_bars(db, 'AAA-EQ', [100.0 + i for i in range(75)])
        open_pos(db, 101, 'AAA-EQ', days[-10])
        out = w.run_wired_fill(db, '2027-01-01', quotes_for('2027-01-01'), env=ENV)
        self.assertEqual(out['exit_signals'], 0, out)
        self.assertIsNone(db.query('SELECT exit_date FROM adaptive_candidate_trades')[0]['exit_date'])

    def test_exit_matches_candidate_signals_rule(self):
        # Revert-proof of "same rule": the decision equals the registry's
        # own exit_condition on the stored bars, for 101-104.
        import pandas as pd
        for sid in (101, 102, 103, 104):
            db = DB()
            closes = [100.0 + (i % 7) - (i / 10.0) for i in range(80)]
            days = put_bars(db, 'BBB-EQ', closes)
            open_pos(db, sid, 'BBB-EQ', days[-15])
            sells, checks = ape.exit_signals(db, '2027-01-01')
            df = pd.DataFrame(db.query('SELECT symbol,trade_date,open,high,low,close,volume FROM daily_ohlcv ORDER BY trade_date'))
            rule = ac.candidate_signals(sid, df)
            held = rule[rule['trade_date'] >= days[-15]]
            expected = bool(held['exit_condition'].astype(bool).any())
            self.assertEqual(bool(sells), expected, (sid, checks))

    def test_one_day_exit_event_on_missed_day_is_not_lost(self):
        # C102 exits when close > SMA5. Fire it mid-window, then fall back
        # below SMA5 on the latest bar: still a SELL.
        db = DB()
        closes = [100.0] * 60 + [120.0] + [80.0] * 4
        days = put_bars(db, 'PAISALO-EQ', closes)
        open_pos(db, 102, 'PAISALO-EQ', days[-10])
        sells, checks = ape.exit_signals(db, '2027-01-01')
        self.assertEqual(len(sells), 1, checks)

    def test_missing_latest_bar_holds_and_reports(self):
        db = DB()
        put_bars(db, 'MKT-EQ', [100.0] * 70)  # market latest = 31 Dec
        days = put_bars(db, 'CCC-EQ', [100.0] * 65 + [50.0] * 4, end='2026-12-30')
        open_pos(db, 101, 'CCC-EQ', days[-10])
        sells, checks = ape.exit_signals(db, '2027-01-01')
        self.assertEqual(sells, [])
        self.assertEqual(checks[0]['reason'], 'exit_data_unavailable_symbol_bar_missing')

    def test_freed_slot_refilled_same_run(self):
        db = DB()
        closes = [100.0] * 70 + [90.0] * 5
        days = put_bars(db, 'OLD-EQ', closes)
        open_pos(db, 101, 'OLD-EQ', days[-10])
        db.batch([("INSERT INTO adaptive_top_picks VALUES('adaptive_v1','2026-12-31',101,1,'NEW-EQ',1)", ())])
        out = w.run_wired_fill(db, '2027-01-01', quotes_for('2027-01-01'), env=ENV)
        rows = {r['symbol']: r for r in db.query('SELECT symbol,entry_date,exit_date FROM adaptive_candidate_trades')}
        self.assertEqual(rows['OLD-EQ']['exit_date'], '2027-01-01', out)
        self.assertEqual(rows['NEW-EQ']['entry_date'], '2027-01-01', out)
        self.assertEqual(out['filled'], 2, out)

    def test_no_exit_keeps_slot_full(self):
        db = DB()
        days = put_bars(db, 'OLD-EQ', [100.0 + i for i in range(75)])
        open_pos(db, 101, 'OLD-EQ', days[-10])
        db.batch([("INSERT INTO adaptive_top_picks VALUES('adaptive_v1','2026-12-31',101,1,'NEW-EQ',1)", ())])
        out = w.run_wired_fill(db, '2027-01-01', quotes_for('2027-01-01'), env=ENV)
        self.assertEqual(out['skipped'][0]['reason'], 'sleeve_slots_full')

    def test_bars_after_session_day_ignored(self):
        # Today's bar (session_day) is not a completed previous-session bar.
        db = DB()
        days = put_bars(db, 'DDD-EQ', [100.0 + i for i in range(75)])
        open_pos(db, 101, 'DDD-EQ', days[-10])
        db.batch([("INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume) VALUES('2027-01-01','DDD-EQ',1,1,1,1,1)", ())])
        sells, checks = ape.exit_signals(db, '2027-01-01')
        self.assertEqual(sells, [], checks)
        self.assertEqual(checks[0]['checked_through'], '2026-12-31')


if __name__ == '__main__':
    unittest.main()
