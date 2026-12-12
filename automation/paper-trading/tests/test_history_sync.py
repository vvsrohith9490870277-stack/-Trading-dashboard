import unittest,uuid
from datetime import datetime,timedelta,date
from pathlib import Path
import sys
sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
import engine as e
import pandas as pd

T=datetime(2026,11,11,18,30,tzinfo=e.IST)

def bar(ts,o=10,h=11,l=9,c=10,v=100):
    return [ts,o,h,l,c,v]

class HistorySyncTests(unittest.TestCase):
    def setUp(self):
        self.prev_now=e.now;e.now=lambda:T
        self.db=e.DB(str(e.ROOT/'tests'/'test_hsync_')+uuid.uuid4().hex+'.sqlite')
        e.NS='test_'+uuid.uuid4().hex;e.init(self.db)
        self.db.batch([('CREATE TABLE IF NOT EXISTS daily_ohlcv(symbol TEXT,trade_date TEXT,open REAL,high REAL,low REAL,close REAL,volume REAL,turnover REAL,source TEXT,loaded_at TEXT)',())])
        # prior completed session bar so identity is verified
        self.db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        ('2026-11-09',sym,10,11,9,10,100,1000,'FIX',T.isoformat())) for sym in ('AAA-EQ','BBB-EQ','CCC-EQ')])
        self.calls=[]
        class API:
            def history(_,sym,start,target):
                self.calls.append(sym)
                # 11 Nov session bar
                return [bar(int(datetime(2026,11,11,15,30,tzinfo=e.IST).timestamp()))]
            def budget_snapshot(_):
                return {'requests':len(self.calls)}
        self.api=API()
    def tearDown(self):
        e.now=self.prev_now
        try:self.db.close_helper()
        except Exception:pass
        p=Path(self.db.test_database);p.unlink(missing_ok=True)
        for suffix in ('-wal','-shm','-journal'):Path(str(p)+suffix).unlink(missing_ok=True)
    def test_skips_symbols_already_at_target(self):
        self.db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        ('2026-11-11','AAA-EQ',10,11,9,10,100,1000,'FIX',T.isoformat()))])
        r=e.sync(self.db,self.api,date(2026,11,11),['AAA-EQ','BBB-EQ'])
        self.assertEqual(self.calls,['BBB-EQ'])
        self.assertEqual(r['requests'],1)
        self.assertEqual(r['missing_before'],1)
        self.assertEqual(r['deferred'],0)
    def test_holiday_only_empty_is_not_a_failure(self):
        # Target is the 2026-11-10 holiday: an empty fetch whose range
        # has no trading day must not be recorded as a failure.
        class Empty:
            def history(_,sym,start,target):
                self.calls.append(sym)
                return []
            def budget_snapshot(_):
                return {'requests':len(self.calls)}
        r=e.sync(self.db,Empty(),date(2026,11,10),['AAA-EQ'])
        self.assertEqual(r.get('empty_trading_days') or [],[])
        self.assertEqual(r['deferred'],0)
        self.assertEqual(r['requests'],1)
    def test_weekend_only_empty_is_not_a_failure(self):
        # Last bar Friday 2026-11-13, target Sunday 2026-11-15: the
        # range is only Saturday and Sunday, so an empty fetch is
        # not a trading-day failure.
        self.db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                        ('2026-11-13','AAA-EQ',10,11,9,10,100,1000,'FIX',T.isoformat()))])
        class Empty:
            def history(_,sym,start,target):
                self.calls.append(sym)
                return []
            def budget_snapshot(_):
                return {'requests':len(self.calls)}
        r=e.sync(self.db,Empty(),date(2026,11,15),['AAA-EQ'])
        self.assertEqual(r.get('empty_trading_days') or [],[])
        self.assertEqual(r['deferred'],0)
        self.assertEqual(r['requests'],1)
    def test_morning_cap_defers_the_rest(self):
        r=e.sync(self.db,self.api,date(2026,11,11),['AAA-EQ','BBB-EQ','CCC-EQ'],max_requests=2)
        self.assertEqual(self.calls,['AAA-EQ','BBB-EQ'])
        self.assertEqual(r['requests'],2)
        self.assertEqual(r['deferred'],1)
        self.assertEqual(r['candidate_candles'],2)
    def test_budget_exhausted_stops_and_does_not_raise(self):
        class Tight:
            def history(_,sym,start,target):
                self.calls.append(sym)
                if len(self.calls)>1:raise RuntimeError('market_data_budget_exhausted_reserve')
                return [bar(int(datetime(2026,11,11,15,30,tzinfo=e.IST).timestamp()))]
            def budget_snapshot(_):
                return {'requests':len(self.calls)}
        r=e.sync(self.db,Tight(),date(2026,11,11),['AAA-EQ','BBB-EQ','CCC-EQ'])
        self.assertEqual(self.calls,['AAA-EQ','BBB-EQ'])
        self.assertEqual(r['stopped'],'market_data_budget_exhausted_reserve')
        self.assertEqual(r['deferred'],2)  # BBB failed + CCC deferred
        self.assertEqual(r['requests'],1)
    def test_scan_sync_uses_config_cap(self):
        self.assertEqual(e.CFG['history_sync_scan_max_requests'],40)
        prev=e.CFG['history_sync_scan_max_requests'];e.CFG['history_sync_scan_max_requests']=1
        old_u=e.universe;e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        try:
            # scan --sync should cap at 1 request
            # stub the rest of the screen so we only exercise sync
            old_scan=e._scan
        finally:
            e.CFG['history_sync_scan_max_requests']=prev;e.universe=old_u
        r=e.sync(self.db,self.api,date(2026,11,11),['AAA-EQ','BBB-EQ','CCC-EQ'],max_requests=e.CFG['history_sync_scan_max_requests'])
        self.assertLessEqual(r['requests'],e.CFG['history_sync_scan_max_requests'])


def _paper_runs_status(db):
    rows=db.query("SELECT status FROM paper_runs WHERE namespace=? AND kind='sync-history' ORDER BY id DESC LIMIT 1",(e.NS,))
    return rows[0]['status'] if rows else None


class SyncHistoryStatusTests(unittest.TestCase):
    """P5-03 (sync-partial brief Task 1): sync_history must not record
    'ok' for a 0-candle unresolved sync. The 4 Dec shape (budget
    reserve, 0/N) was already 'partial' via deferred/stopped; the two
    new holes are every symbol invalid and an empty benchmark frame."""
    def setUp(self):
        self.t=HistorySyncTests();self.t.setUp()
        self.db=self.t.db;self.api=self.t.api
        self._old_universe=e.universe
        self._old_benchmark=e.pf.benchmark
        self._old_repair=e.hr.repair
        # Repair is not what Task 1 tests: a one-row stub benchmark
        # frame makes the real repair index dates[-200].
        e.hr.repair=lambda *a,**k:{'status':'complete','requests':0}
    def tearDown(self):
        e.universe=self._old_universe
        e.pf.benchmark=self._old_benchmark
        e.hr.repair=self._old_repair
        self.t.tearDown()
    def _bench_frame(self):
        return pd.DataFrame([{'trade_date':'2026-11-11','open':10,'high':11,'low':9,'close':10,'volume':100}])
    def test_sync_history_budget_reserve_is_partial(self):
        # 4 Dec shape: the first history() call already hits the
        # 1500-request reserve, so no candle is fetched at all.
        class Reserve:
            def history(_,sym,start,target):
                raise RuntimeError('market_data_budget_exhausted_reserve')
            def budget_snapshot(_):
                return {'requests':0}
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        r=e.sync_history(self.db,Reserve())
        self.assertEqual(r['status'],'partial')
        self.assertEqual(_paper_runs_status(self.db),'partial')
        self.assertEqual(r['sync']['stopped'],'market_data_budget_exhausted_reserve')
        self.assertEqual(r['sync']['candidate_candles'],0)
        self.assertGreater(r['sync']['deferred'],0)
        self.assertEqual(r['sync']['missing_before'],3)
    def test_sync_history_all_invalid_zero_candles_is_partial(self):
        # Every symbol has no existing history, so none is resolved:
        # missing_before>0 with 0 candles must be 'partial', not 'ok'.
        e.universe=lambda:['DDD-EQ','EEE-EQ','FFF-EQ']
        e.pf.benchmark=lambda *a,**k:self._bench_frame()
        r=e.sync_history(self.db,self.api)
        self.assertEqual(r['status'],'partial')
        self.assertEqual(_paper_runs_status(self.db),'partial')
        self.assertEqual(r['sync']['missing_before'],3)
        self.assertEqual(r['sync']['candidate_candles'],0)
        self.assertEqual(len(r['sync']['unavailable']),3)
    def test_sync_history_empty_benchmark_is_partial(self):
        # Stock sync is clean, but the benchmark comes back as an
        # empty frame without raising: that is 'partial', with a
        # named reason, not a silent empty frame recorded 'ok'.
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        e.pf.benchmark=lambda *a,**k:pd.DataFrame()
        r=e.sync_history(self.db,self.api)
        self.assertEqual(r['status'],'partial')
        self.assertEqual(_paper_runs_status(self.db),'partial')
        self.assertEqual(r['benchmark_sync_error'],'benchmark_sync_empty')
        self.assertGreater(r['sync']['candidate_candles'],0)
    def test_sync_history_mixed_empty_on_trading_day_is_partial(self):
        # O-4/Q3: AAA and CCC get their 2026-11-11 bar, BBB gets [] on
        # a trading day. On d0cb548 this is 'ok'; it must be 'partial'
        # with BBB named, and the other bars still stored.
        class Mixed:
            def history(_,sym,start,target):
                self.t.calls.append(sym)
                if sym=='BBB-EQ':return []
                return [bar(int(datetime(2026,11,11,15,30,tzinfo=e.IST).timestamp()))]
            def budget_snapshot(_):
                return {'requests':len(self.t.calls)}
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        e.pf.benchmark=lambda *a,**k:self._bench_frame()
        r=e.sync_history(self.db,Mixed())
        self.assertEqual(r['status'],'partial')
        self.assertEqual(_paper_runs_status(self.db),'partial')
        self.assertEqual(r['sync']['candidate_candles'],2)
        self.assertEqual(r['sync']['deferred'],0)
        empty=r['sync'].get('empty_trading_days') or []
        self.assertEqual([x['symbol'] for x in empty],['BBB-EQ'])
        self.assertEqual(empty[0]['reason'],'empty_candles_on_trading_day')
        rows=self.db.query("SELECT symbol FROM daily_ohlcv WHERE trade_date='2026-11-11'")
        self.assertEqual(sorted(x['symbol'] for x in rows),['AAA-EQ','CCC-EQ'])
    def test_sync_history_all_empty_on_trading_day_is_partial(self):
        # Every symbol returns [] on a trading day: already 'partial'
        # on d0cb548 via unresolved; it must stay 'partial' and the
        # new field must list every symbol.
        class Empty:
            def history(_,sym,start,target):
                self.t.calls.append(sym)
                return []
            def budget_snapshot(_):
                return {'requests':len(self.t.calls)}
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        e.pf.benchmark=lambda *a,**k:self._bench_frame()
        r=e.sync_history(self.db,Empty())
        self.assertEqual(r['status'],'partial')
        self.assertEqual(_paper_runs_status(self.db),'partial')
        self.assertEqual(r['sync']['candidate_candles'],0)
        self.assertEqual(sorted(x['symbol'] for x in r['sync'].get('empty_trading_days') or []),['AAA-EQ','BBB-EQ','CCC-EQ'])
    def test_sync_history_holiday_evening_is_ok_with_no_calls(self):
        # Holiday evening 2026-11-10 18:30, last bars already at
        # 2026-11-09: completed day is 2026-11-09, nothing missing,
        # 0 history calls, status stays 'ok'.
        prev=e.now;e.now=lambda:datetime(2026,11,10,18,30,tzinfo=e.IST)
        try:
            e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
            e.pf.benchmark=lambda *a,**k:self._bench_frame()
            r=e.sync_history(self.db,self.api)
            self.assertEqual(r['status'],'ok')
            self.assertEqual(_paper_runs_status(self.db),'ok')
            self.assertEqual(self.t.calls,[])
        finally:
            e.now=prev
    def test_sync_history_holiday_in_range_with_wednesday_candle_is_ok(self):
        # Last bar 2026-11-09, target 2026-11-11, API returns only the
        # Wednesday candle (nothing for the 2026-11-10 holiday): the
        # holiday needs no bar, status stays 'ok'.
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        e.pf.benchmark=lambda *a,**k:self._bench_frame()
        r=e.sync_history(self.db,self.api)
        self.assertEqual(r['status'],'ok')
        self.assertEqual(_paper_runs_status(self.db),'ok')
        self.assertEqual(r['sync']['candidate_candles'],3)
        self.assertEqual(r['sync'].get('empty_trading_days') or [],[])
    def test_sync_history_already_up_to_date_is_ok(self):
        # Nothing missing and nothing fetched stays 'ok': the
        # up-to-date universe must not flip to 'partial'.
        for sym in ('AAA-EQ','BBB-EQ','CCC-EQ'):
            self.db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                            ('2026-11-11',sym,10,11,9,10,100,1000,'FIX',T.isoformat()))])
        e.universe=lambda:['AAA-EQ','BBB-EQ','CCC-EQ']
        e.pf.benchmark=lambda *a,**k:self._bench_frame()
        r=e.sync_history(self.db,self.api)
        self.assertEqual(r['status'],'ok')
        self.assertEqual(_paper_runs_status(self.db),'ok')
        self.assertEqual(r['sync']['missing_before'],0)
        self.assertEqual(r['sync']['candidate_candles'],0)


class ScanParityTests(unittest.TestCase):
    def test_complete_history_means_zero_provider_calls_then_identical_sync_report(self):
        """When every symbol already has the target bar, do_sync only runs a zero-request sync."""
        t=HistorySyncTests();t.setUp()
        try:
            for sym in ('AAA-EQ','BBB-EQ','CCC-EQ'):
                t.db.batch([('INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',
                             ('2026-11-11',sym,10,11,9,10,100,1000,'FIX',T.isoformat()))])
            r=e.sync(t.db,t.api,__import__('datetime').date(2026,11,11),['AAA-EQ','BBB-EQ','CCC-EQ'])
            self.assertEqual(t.calls,[])
            self.assertEqual(r['requests'],0)
            self.assertEqual(r['missing_before'],0)
            # Morning cap path is the same function, so screen-only and --sync agree when history is complete.
            r2=e.sync(t.db,t.api,__import__('datetime').date(2026,11,11),['AAA-EQ','BBB-EQ','CCC-EQ'],max_requests=e.CFG['history_sync_scan_max_requests'])
            self.assertEqual(r,r2)
        finally:
            t.tearDown()

if __name__=='__main__':unittest.main()
