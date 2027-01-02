import sqlite3, sys, unittest
from pathlib import Path
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE)); sys.path.insert(0, str(HERE.parent/'automation'/'paper-trading'))
import adaptive_morning_fill as mf

class DB:
    def __init__(self):
        self.c = sqlite3.connect(':memory:'); self.c.row_factory = sqlite3.Row
    def batch(self, stm):
        with self.c:
            for sql, args in stm: self.c.execute(sql, args)
    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

ENV = {'ADAPTIVE_PAPER_LIVE': '1', 'ADAPTIVE_PAPER_CAPITAL_INR': '1700000'}
SIG = [{'strategy': 101, 'symbol': 'AAA-EQ', 'side': 'BUY', 'bar_date': '2026-12-22'}]
Q = {'AAA-EQ': {'price': 100.0, 'quote_date': '2026-12-23'}}

class MorningFillTests(unittest.TestCase):
    def test_disabled_without_env(self):
        out = mf.run_morning_fill(DB(), SIG, Q, '2026-12-23', env={})
        self.assertEqual((out['status'], out['filled']), ('disabled', 0))
    def test_blocked_without_capital_decision(self):
        policy = mf.load_policy(); policy['total_paper_capital_inr'] = None
        out = mf.run_morning_fill(DB(), SIG, Q, '2026-12-23',
                                  env={'ADAPTIVE_PAPER_LIVE': '1'},
                                  policy=policy)
        self.assertEqual((out['status'], out['reason']),
                         ('blocked', 'capital_not_chosen'))
    def test_vvs_capital_15k_per_stock_x17(self):
        # VVS 2026-12-23 option A: Rs15k/stock x 17 = Rs255000, 1 slot.
        policy = mf.load_policy()
        self.assertEqual(policy['total_paper_capital_inr'], 255000)
        self.assertEqual(policy['per_stock_cap_inr'], 15000)
        self.assertEqual(policy['morning_fill_max_slots_per_sleeve'], 1)
        self.assertEqual(len(policy['strategies']), 17)
        db = DB()
        out = mf.run_morning_fill(db, SIG, Q, '2026-12-23',
                                  env={'ADAPTIVE_PAPER_LIVE': '1'})
        self.assertEqual(out['filled'], 1)
        self.assertEqual(out['total_capital_inr'], 255000)
        self.assertEqual(out['sleeve_capital_inr'], 15000)
        self.assertEqual(out['per_trade_cap_inr'], 15000)
        row = db.query('SELECT qty,entry_price FROM adaptive_candidate_trades')[0]
        self.assertEqual(row['qty'], 150)  # Rs15000 / Rs100
        # Second stock in same sleeve exceeds the 1-slot less-risk cap.
        out2 = mf.run_morning_fill(
            db, [{'strategy': 101, 'symbol': 'BBB-EQ', 'side': 'BUY'}],
            {'BBB-EQ': {'price': 100.0, 'quote_date': '2026-12-23'}},
            '2026-12-23', env={'ADAPTIVE_PAPER_LIVE': '1'})
        self.assertEqual(out2['filled'], 0)
        self.assertEqual(out2['skipped'][0]['reason'], 'sleeve_slots_full')
    def test_buy_fills_idempotent_and_sized(self):
        db = DB()
        out = mf.run_morning_fill(db, SIG, Q, '2026-12-23', env=ENV)
        self.assertEqual(out['filled'], 1)
        rows = db.query('SELECT * FROM adaptive_candidate_trades')
        self.assertEqual(len(rows), 1)
        # Rs17L/17 sleeves = Rs1L; slots from policy -> per-trade cap/qty
        self.assertEqual(rows[0]['namespace'], 'adaptive_paper_v1')
        self.assertEqual((rows[0]['mode'], rows[0]['simulated']), ('paper', 1))
        self.assertIsNone(rows[0]['exit_date'])
        out2 = mf.run_morning_fill(db, SIG, Q, '2026-12-23', env=ENV)
        self.assertEqual(out2['filled'], 0)
        self.assertEqual(out2['skipped'][0]['reason'], 'already_open')
        self.assertEqual(len(db.query('SELECT * FROM adaptive_candidate_trades')), 1)
    def test_stale_and_missing_quote_skip(self):
        db = DB()
        out = mf.run_morning_fill(db, SIG, {'AAA-EQ': {'price': 100.0,
            'quote_date': '2026-12-22'}}, '2026-12-23', env=ENV)
        self.assertEqual(out['skipped'][0]['reason'], 'quote_stale')
        out = mf.run_morning_fill(db, SIG, {}, '2026-12-23', env=ENV)
        self.assertEqual(out['skipped'][0]['reason'], 'quote_missing')
    def test_sell_closes_open(self):
        db = DB()
        mf.run_morning_fill(db, SIG, Q, '2026-12-23', env=ENV)
        out = mf.run_morning_fill(db, [{'strategy': 101, 'symbol': 'AAA-EQ',
            'side': 'SELL'}], {'AAA-EQ': {'price': 110.0,
            'quote_date': '2026-12-24'}}, '2026-12-24', env=ENV)
        self.assertEqual(out['filled'], 1)
        row = db.query('SELECT * FROM adaptive_candidate_trades')[0]
        self.assertEqual(row['exit_date'], '2026-12-24')
        self.assertGreater(row['net_pnl_paise'], 0)

    def test_201_208_fill_like_101_109(self):
        # VVS 2027-01-01: all 17 live paper from Mon 2027-01-04,
        # Rs15,000/sleeve, 1 slot each.
        policy = mf.load_policy()
        self.assertEqual(policy['eligible_strategies'],
                         list(range(101, 110)) + list(range(201, 209)))
        self.assertEqual(policy['replay_only_strategies'], [])
        for sid in range(201, 209):
            db = DB()
            out = mf.run_morning_fill(
                db, [{'strategy': sid, 'symbol': 'AAA-EQ',
                      'side': 'BUY'}],
                Q, '2026-12-23', env={'ADAPTIVE_PAPER_LIVE': '1'})
            self.assertEqual(out['filled'], 1, sid)
            row = db.query('SELECT qty FROM adaptive_candidate_trades')[0]
            self.assertEqual(row['qty'], 150)  # Rs15,000 / Rs100

    def test_replay_only_policy_guard_still_fails_closed(self):
        db = DB()
        policy = mf.load_policy()
        policy['replay_only_strategies'] = [201]
        out = mf.run_morning_fill(
            db, [{'strategy': 201, 'symbol': 'AAA-EQ', 'side': 'BUY'}],
            Q, '2026-12-23', env={'ADAPTIVE_PAPER_LIVE': '1'},
            policy=policy)
        self.assertEqual(out['filled'], 0)
        self.assertEqual(out['skipped'][0]['reason'],
                         'replay_only_not_promoted')
    def test_per_stock_cap_boundary(self):
        db = DB()
        out = mf.run_morning_fill(
            db, SIG, {'AAA-EQ': {'price': 15000.0,
                                 'quote_date': '2026-12-23'}},
            '2026-12-23', env={'ADAPTIVE_PAPER_LIVE': '1'})
        self.assertEqual(out['filled'], 1)
        self.assertEqual(db.query(
            'SELECT qty FROM adaptive_candidate_trades')[0]['qty'], 1)
        db2 = DB()
        out2 = mf.run_morning_fill(
            db2, SIG, {'AAA-EQ': {'price': 15001.0,
                                  'quote_date': '2026-12-23'}},
            '2026-12-23', env={'ADAPTIVE_PAPER_LIVE': '1'})
        self.assertEqual(out2['skipped'][0]['reason'], 'not_affordable')
    def test_invalid_per_stock_cap_blocked(self):
        policy = mf.load_policy(); policy['per_stock_cap_inr'] = 0
        out = mf.run_morning_fill(DB(), SIG, Q, '2026-12-23',
                                  env={'ADAPTIVE_PAPER_LIVE': '1'},
                                  policy=policy)
        self.assertEqual((out['status'], out['reason']),
                         ('blocked', 'per_stock_cap_invalid'))

if __name__ == '__main__':
    unittest.main()
