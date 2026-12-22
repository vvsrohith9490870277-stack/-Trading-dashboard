import json, sqlite3, sys, unittest
from pathlib import Path
HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
import adaptive_paper_wiring as w
from tests.test_adaptive_morning_fill import DB

class WiringTests(unittest.TestCase):
    def setUp(self):
        self.db = DB()
        self.db.batch([('CREATE TABLE adaptive_top_picks(namespace TEXT,bar_date TEXT,strategy INT,rank INT,symbol TEXT,fillable INT)',()),
         ("INSERT INTO adaptive_top_picks VALUES('adaptive_v1','2026-12-22',101,1,'AAA-EQ',1)",()),
         ("INSERT INTO adaptive_top_picks VALUES('adaptive_v1','2026-12-22',102,1,'BBB-EQ',0)",()),
         ("INSERT INTO adaptive_top_picks VALUES('adaptive_v1','2026-12-21',103,1,'OLD-EQ',1)",())])
    def test_pending_rank1_fillable_latest(self):
        s = w.pending_signals(self.db, '2026-12-23')
        self.assertEqual([(x['strategy'],x['symbol']) for x in s], [(101,'AAA-EQ')])
    def test_wired_fill_15k_and_disabled(self):
        q = lambda syms: {'AAA-EQ': {'price':100.0,'quote_at':'2026-12-23T09:16:00+05:30'}}
        self.assertEqual(w.run_wired_fill(self.db,'2026-12-23',q,env={})['status'],'disabled')
        out = w.run_wired_fill(self.db,'2026-12-23',q,env={'ADAPTIVE_PAPER_LIVE':'1'})
        self.assertEqual((out['filled'],out['per_trade_cap_inr']),(1,15000))
    def test_schedule_disabled(self):
        d=json.loads((HERE.parent/'automation/paper-trading/render_schedule.json').read_text())
        j=[x for x in d['jobs'] if x['name']=='adaptive_paper_morning_fill'][0]
        self.assertEqual((j['time'],j['enabled']),('09:16',False))
if __name__=='__main__': unittest.main()
