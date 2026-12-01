"""Entry guards (audit M6, I32, M4). Fixture prices only; nothing invented, no broker.

M6: a quote whose bid AND ask are both zero is an empty book: no fill, either side.
I32: post-fill notional cap: executed BUY notional (qty x slipped fill price) must not
     exceed target_notional_inr x (1 + the policy's own maximum slippage); a breach is
     blocked and audited, never filled.
M4: a new entry is blocked when total open invested notional (all 7 sleeves) plus the
     order would exceed master_capital_inr (read from capital_policy.json, unchanged)."""
import json,sys,unittest
from pathlib import Path
sys.path.insert(0,str(Path(__file__).resolve().parents[1]));sys.path.insert(0,str(Path(__file__).resolve().parent));import engine as e
import test_engine as te
T=te.T

class PaperFixture(unittest.TestCase):
 setUpClass=te.PaperTests.__dict__['setUpClass'];tearDownClass=te.PaperTests.__dict__['tearDownClass']
 setUp=te.PaperTests.setUp;seed_adv=te.PaperTests.seed_adv;signal=te.PaperTests.signal;quote=te.PaperTests.quote
 def causes(self,sid):return [r['cause'] for r in self.db.query('SELECT cause FROM paper_decisions WHERE namespace=? AND correlation_id=?',(e.NS,sid))]

class EmptyBookM6(PaperFixture):
 def test_buy_rejected_when_bid_and_ask_are_both_zero(self):
  s=self.signal();r=e.fill(self.db,s,{**self.quote(),'bid':0,'ask':0},T)
  self.assertFalse(r['filled']);self.assertEqual(r['reason'],'EMPTY_ORDER_BOOK')
  self.assertFalse(self.db.positions());self.assertIn('EMPTY_ORDER_BOOK',self.causes(s['id']))
  self.assertEqual(self.db.query('SELECT status FROM paper_signals WHERE namespace=? AND id=?',(e.NS,s['id']))[0]['status'],'pending')
 def test_sell_rejected_when_bid_and_ask_are_both_zero_and_retried_later(self):
  self.assertTrue(e.fill(self.db,self.signal(),self.quote(),T)['filled'])
  sell=self.signal('SELL');r=e.fill(self.db,sell,{**self.quote(110),'bid':0,'ask':0},T)
  self.assertFalse(r['filled']);self.assertEqual(r['reason'],'EMPTY_ORDER_BOOK');self.assertEqual(len(self.db.positions()),1)
  self.assertFalse(self.db.query("SELECT 1 FROM paper_fills WHERE namespace=? AND side='SELL'",(e.NS,)))
  self.assertTrue(e.fill(self.db,sell,self.quote(110),T)['filled'])  # same pending exit fills on a normal quote
 def test_one_sided_or_missing_book_is_unchanged(self):
  self.assertTrue(e.fill(self.db,self.signal(symbol='TCS-EQ'),{**self.quote(),'symbol':'TCS-EQ'},T)['filled'])  # no bid/ask fields
  self.assertTrue(e.fill(self.db,self.signal(symbol='INFY-EQ'),{**self.quote(),'symbol':'INFY-EQ','bid':99.9,'ask':100.1},T)['filled'])

class PostFillNotionalI32(PaperFixture):
 def direct_fill(self,s,qty,price=100.0):
  return self.db.call({'action':'fill','namespace':e.NS,'signal':s,'quantity':qty,'price':price,'isin':e.ISINS.get(s['symbol']),'quote_at':T.isoformat(),'at':T.isoformat(),'audit_run_id':e.al.run_id(),'execution_path':'LTP_LEGACY','strategy_version':e.RULE_HASH.get(str(s['strategy'])),'circuit':'NONE','circuit_source':'test','series':'EQ','surveillance':None,'lock_unknown':False})
 def test_normal_sized_buy_still_fills_with_slippage(self):
  r=e.fill(self.db,self.signal(),self.quote(),T);self.assertTrue(r['filled']);self.assertEqual(r['qty'],500)
  self.assertLessEqual(r['qty']*r['price'],e.cap.POLICY['target_notional_inr']*(1+e.cap.max_slippage_fraction()))
 def test_oversized_buy_is_blocked_and_audited(self):
  s=self.signal();r=self.direct_fill(s,600)  # 600 x ~100 = ~60,000 > the 50,000 cap
  self.assertFalse(r['filled']);self.assertEqual(r['reason'],'POST_FILL_NOTIONAL_CAP')
  self.assertFalse(self.db.positions());self.assertFalse(self.db.query('SELECT 1 FROM paper_fills WHERE namespace=?',(e.NS,)))
  self.assertIn('POST_FILL_NOTIONAL_CAP',self.causes(s['id']))
  ev=self.db.query("SELECT outcome FROM paper_events WHERE namespace=? AND event_type='paper_order_blocked'",(e.NS,))
  self.assertIn('POST_FILL_NOTIONAL_CAP',[x['outcome'] for x in ev])
 def test_tolerance_comes_from_capital_policy(self):
  p=e.cap.POLICY;base=max(p['slippage_base_bps_through_20cr'],p['slippage_base_bps_above_20cr'])
  self.assertAlmostEqual(e.cap.max_slippage_fraction(),(base+p['slippage_participation_multiplier_bps'])*p['slippage_stress_multiplier']/10000)
 def test_exits_are_never_capped(self):
  self.assertTrue(e.fill(self.db,self.signal(),self.quote(),T)['filled'])
  self.assertTrue(e.fill(self.db,self.signal('SELL'),self.quote(150),T)['filled'])  # position worth 75,000 still exits

class MasterCapitalM4(PaperFixture):
 def seed_invested(self,strategy,symbol,qty,price):
  self.db.batch([('INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',(e.NS,strategy,symbol,qty,price,T.isoformat(),price,price,T.isoformat(),T.isoformat()))])
 def test_entry_blocked_when_total_invested_would_exceed_master_capital(self):
  # fixture book: 34,80,000 already invested in other sleeves; a 50,000 entry would breach 35,00,000
  self.seed_invested(2,'TCS-EQ',1000,1740.0);self.seed_invested(3,'INFY-EQ',1000,1740.0)
  s=self.signal(strategy=1);r=e.fill(self.db,s,self.quote(),T)
  self.assertFalse(r['filled']);self.assertEqual(r['reason'],'MASTER_CAPITAL_CAP')
  self.assertIn('MASTER_CAPITAL_CAP',self.causes(s['id']))
  self.assertEqual(self.db.query('SELECT status FROM paper_signals WHERE namespace=? AND id=?',(e.NS,s['id']))[0]['status'],'pending')
 def test_entry_allowed_below_master_capital(self):
  self.seed_invested(2,'TCS-EQ',1000,1500.0)
  self.assertTrue(e.fill(self.db,self.signal(strategy=1),self.quote(),T)['filled'])
 def test_exit_never_blocked_by_master_capital(self):
  self.seed_invested(2,'TCS-EQ',1000,1740.0);self.seed_invested(3,'INFY-EQ',1000,1740.0)
  self.seed_invested(1,'RELIANCE-EQ',500,100.0)
  self.assertTrue(e.fill(self.db,self.signal('SELL'),self.quote(110),T)['filled'])
 def test_cap_is_read_from_capital_policy(self):
  self.assertEqual(e.cap.POLICY['master_capital_inr'],3500000)

if __name__=='__main__':unittest.main()
