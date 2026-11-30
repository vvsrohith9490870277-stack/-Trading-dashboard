"""I20: one failed quotes chunk must not stop the other chunks' exits; held
positions are quoted first; the session-monitor budget reserve is enforced
for every non-monitor caller (not only the history route)."""
import sys,tempfile,unittest,uuid
from pathlib import Path
from datetime import datetime,timedelta
sys.path.insert(0,str(Path(__file__).resolve().parents[1]));sys.path.insert(0,str(Path(__file__).resolve().parent));import engine as e
import test_engine as te
T=te.T

class PaperFixture(unittest.TestCase):
 """test_engine.PaperTests' DB fixture and helpers, without re-running its tests."""
 setUpClass=te.PaperTests.__dict__['setUpClass'];tearDownClass=te.PaperTests.__dict__['tearDownClass']
 setUp=te.PaperTests.setUp;seed_adv=te.PaperTests.seed_adv;signal=te.PaperTests.signal;quote=te.PaperTests.quote

def chunked_api(fail=None,calls=None,rows=None):
 """A MarketData whose quotes route answers per chunk. `fail` maps a symbol to
 the RuntimeError text its chunk raises. Prices are fixtures, never real."""
 api=e.MarketData.__new__(e.MarketData);calls=[] if calls is None else calls
 def get(route,params):
  syms=[s.replace('NSE:','') for s in params['symbols'].split(',')];calls.append(syms)
  for s in syms:
   if fail and s in fail:raise RuntimeError(fail[s])
  ltt=int(T.timestamp())
  return {'s':'ok','d':[{'n':'NSE:'+s,'s':'ok','v':{'lp':(rows or {}).get(s,100.0),'ltt':ltt,'open_price':100.0}} for s in syms]}
 api.get=get;api.calls=calls;return api

class QuoteChunkIsolation(unittest.TestCase):
 def setUp(self):
  self.prev=dict(e.MD);e.MD['quotes_batch_first']=True;e.MD['quotes_max_symbols_per_request']=2;e.MD['depth_when']=[]
  self.prev_now=e.now;e.now=lambda:T
 def tearDown(self):e.MD.clear();e.MD.update(self.prev);e.now=self.prev_now
 def test_failed_middle_chunk_does_not_stop_later_chunks(self):
  api=chunked_api(fail={'C-EQ':'market_data_error_-50'})
  out=api.quotes(['A-EQ','B-EQ','C-EQ','D-EQ','E-EQ','F-EQ'])
  self.assertEqual(api.calls,[['A-EQ','B-EQ'],['C-EQ','D-EQ'],['E-EQ','F-EQ']])
  for s in ['A-EQ','B-EQ','E-EQ','F-EQ']:self.assertTrue(e.valid_quote(out[s],T)[0],s)
  for s in ['C-EQ','D-EQ']:
   self.assertEqual(out[s]['provider_status'],'error');self.assertIsNone(out[s]['price']);self.assertFalse(e.valid_quote(out[s],T)[0])
 def test_failed_first_chunk_does_not_stop_later_chunks(self):
  api=chunked_api(fail={'A-EQ':'market_data_transport_failed'})
  out=api.quotes(['A-EQ','B-EQ','C-EQ'])
  self.assertFalse(e.valid_quote(out['A-EQ'],T)[0]);self.assertTrue(e.valid_quote(out['C-EQ'],T)[0])
 def test_every_chunk_failed_still_raises(self):
  with self.assertRaisesRegex(RuntimeError,'market_data_transport_failed'):
   chunked_api(fail={'A-EQ':'market_data_transport_failed','C-EQ':'market_data_transport_failed'}).quotes(['A-EQ','B-EQ','C-EQ'])
 def test_systemic_error_stops_further_requests_but_keeps_earlier_chunks(self):
  for err in ['market_data_rate_limit','auth_circuit_open_30min','market_data_budget_exhausted_day']:
   api=chunked_api(fail={'C-EQ':err});out=api.quotes(['A-EQ','B-EQ','C-EQ','D-EQ','E-EQ'])
   self.assertEqual(api.calls,[['A-EQ','B-EQ'],['C-EQ','D-EQ']],err)  # no third request after a systemic error
   self.assertTrue(e.valid_quote(out['A-EQ'],T)[0]);self.assertFalse(e.valid_quote(out['E-EQ'],T)[0])
 def test_systemic_error_on_first_chunk_still_raises(self):
  with self.assertRaisesRegex(RuntimeError,'auth_circuit_open_30min'):chunked_api(fail={'A-EQ':'auth_circuit_open_30min'}).quotes(['A-EQ','B-EQ','C-EQ'])

class MonitorChunkExits(PaperFixture):
 def setUp(self):
  super().setUp();self.prev=dict(e.MD);e.MD['quotes_batch_first']=True;e.MD['quotes_max_symbols_per_request']=1;e.MD['depth_when']=[]
 def tearDown(self):e.MD.clear();e.MD.update(self.prev)
 def hold(self,sym,strategy=1):self.assertTrue(e.fill(self.db,self.signal(symbol=sym,strategy=strategy),self.quote(),T)['filled'])
 def test_one_failed_chunk_does_not_stop_other_exits(self):
  self.hold('ACC-EQ');self.hold('TCS-EQ')
  self.signal('SELL',symbol='ACC-EQ');self.signal('SELL',symbol='TCS-EQ')
  api=chunked_api(fail={'ACC-EQ':'market_data_error_-50'})
  r=e.monitor(self.db,api)
  self.assertEqual(r['fills'],1)
  held={p['symbol'] for p in self.db.positions()}
  self.assertIn('ACC-EQ',held)       # its chunk failed: no quote, no exit, no invented price
  self.assertNotIn('TCS-EQ',held)    # its own chunk succeeded: the exit filled
  self.assertFalse(self.db.query("SELECT 1 FROM paper_fills WHERE namespace=? AND symbol='ACC-EQ' AND side='SELL'",(e.NS,)))
 def test_held_positions_are_quoted_first(self):
  self.hold('ZYDUSLIFE-EQ');self.signal(symbol='ACC-EQ',strategy=2);self.signal(symbol='ABB-EQ',strategy=3)
  calls=[];api=chunked_api(calls=calls)
  e.monitor(self.db,api)
  self.assertEqual(calls[0],['ZYDUSLIFE-EQ'])
  self.assertEqual(sorted(c[0] for c in calls[1:]),['ABB-EQ','ACC-EQ'])
 def test_monitor_marks_its_requests_as_monitor(self):
  self.hold('ACC-EQ');seen=[]
  api=chunked_api()
  orig=api.get
  def get(route,params):seen.append(getattr(api,'budget_purpose',None));return orig(route,params)
  api.get=get;e.monitor(self.db,api)
  self.assertTrue(seen);self.assertEqual(set(seen),{'monitor'})

class MonitorReserve(unittest.TestCase):
 def setUp(self):
  self.tmp=tempfile.NamedTemporaryFile(delete=False);self.tmp.close();self.prev=dict(e.MD)
  e.MD.update({'budget_state_path':self.tmp.name,'budget_requests_per_second':100,'budget_requests_per_minute':100,'budget_requests_per_day':5,'budget_reserve_for_session_monitor':2})
  self.b=e.RequestBudget(self.tmp.name,clock=lambda:T)
  for i in range(3):self.b.record('quotes')  # 3 used: only the 2-request monitor reserve is left
 def tearDown(self):e.MD.clear();e.MD.update(self.prev);Path(self.tmp.name).unlink(missing_ok=True)
 def test_non_monitor_callers_cannot_spend_the_reserve(self):
  for route in ['quotes','depth','history']:
   with self.assertRaisesRegex(RuntimeError,'market_data_budget_exhausted_reserve'):self.b.check(route)
 def test_monitor_may_spend_the_reserve_but_not_the_day_cap(self):
  self.b.check('quotes',purpose='monitor');self.b.check('depth',purpose='monitor')
  self.b.record('quotes');self.b.record('quotes')
  with self.assertRaisesRegex(RuntimeError,'market_data_budget_exhausted_day'):self.b.check('quotes',purpose='monitor')
 def test_marketdata_get_passes_its_purpose_to_the_budget(self):
  api=e.MarketData.__new__(e.MarketData);api.budget=self.b;api.env={'FYERS_APP_ID':'fixture','FYERS_ACCESS_TOKEN':'fixture'};api.last=0;api.refreshed=False
  with self.assertRaisesRegex(RuntimeError,'market_data_budget_exhausted_reserve'):api.get('quotes',{'symbols':'NSE:A-EQ'})
  api.budget_purpose='monitor'
  class R:
   status_code=200
   def json(self):return {'s':'ok','d':[]}
  from unittest.mock import patch
  with patch.object(e.requests,'get',return_value=R()) as g:self.assertEqual(api.get('quotes',{'symbols':'NSE:A-EQ'}),{'s':'ok','d':[]});self.assertEqual(g.call_count,1)

if __name__=='__main__':unittest.main()
