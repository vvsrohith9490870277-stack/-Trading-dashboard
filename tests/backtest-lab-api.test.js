// @vitest-environment node
import {mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,it,expect} from 'vitest';
import {readBacktestView,BACKTEST_LIMITS} from '../server/backtest-lab.mjs';
import {parseOptions} from '../server/data.mjs';
import {ttlForView} from '../api/dashboard.js';
const clients=[];afterEach(()=>clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});}));
async function fixture(withTables=true){const dir=mkdtempSync(join(tmpdir(),'backtest-lab-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 if(withTables)await db.executeMultiple(`
 CREATE TABLE backtest_runs(run_id TEXT,strategy_id TEXT NOT NULL,config_hash TEXT,code_sha TEXT,data_snapshot_date TEXT,universe TEXT,start_date TEXT,end_date TEXT,initial_capital REAL,charges_model TEXT,slippage_bps REAL,created_at TEXT,host_role TEXT,summary_hash TEXT,pit_confidence_note TEXT);
 CREATE TABLE backtest_windows(run_id TEXT,window TEXT,net_pnl REAL,gross_profit REAL,gross_loss REAL,profit_factor REAL,closed_trades INTEGER,win_pct REAL,expectancy REAL,avg_win REAL,avg_loss REAL,largest_win REAL,largest_loss REAL,max_dd_close REAL,max_dd_intra REAL,max_dd_peak_date TEXT,max_dd_trough_date TEXT,cagr REAL,sharpe REAL,sharpe_rf0 REAL,sortino REAL,calmar REAL,exposure_pct REAL,avg_bars_held REAL,charges_total REAL,benchmark_return REAL,alpha REAL,regime_json TEXT,yearly_json TEXT);
 CREATE TABLE backtest_equity_monthly(run_id TEXT,month TEXT,equity REAL,drawdown REAL,benchmark REAL);
 CREATE TABLE signal_backtest_snapshots(trade_date TEXT,symbol TEXT,isin TEXT,strategy_id INTEGER,scan_hash TEXT,runner_id TEXT,strategy_run_id TEXT,stock_trades_n INTEGER,stock_win_pct REAL,stock_avg_r REAL,stock_net_pnl_inr REAL,stock_max_dd_inr REAL,stock_listing_year INTEGER,low_sample_flag INTEGER,computed_at TEXT);`);
 return db;}
const tracked=db=>{const sqls=[];const select=async(sql,args)=>(sqls.push(sql),(await db.execute({sql,args})).rows);return {select,sqls};};
it('missing tables return awaiting_first_run 200-shape, never throw',async()=>{
 const db=await fixture(false);const {select}=tracked(db);
 const a=await readBacktestView({view:'backtest_overview',strategy:1,broker:'groww'},select);
 expect(a).toMatchObject({ok:true,status:'awaiting_first_run',run:null,windows:[],equity:[]});
 const b=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-21'},select);
 expect(b).toMatchObject({ok:true,status:'awaiting_first_run',snapshots:[],latest_trade_date:null,strategy_edges:[]});
});
it('B22: empty date with older snapshots is stale, never awaiting_first_run, and serves no stale rows',async()=>{
 const db=await fixture();
 await db.execute({sql:"INSERT INTO signal_backtest_snapshots VALUES('2026-12-22','ABC','INE1',1,'scan','junior-muse','r1',3,NULL,NULL,NULL,NULL,2015,1,'2026-12-22T08:52:00+05:30')",args:[]});
 const {select,sqls}=tracked(db);
 const a=await readBacktestView({view:'signal_backtest',trade_date:'2027-01-02'},select);
 expect(a).toMatchObject({ok:true,status:'stale',trade_date:'2027-01-02',latest_trade_date:'2026-12-22',snapshots:[],strategy_edges:[]});
 for(const sql of sqls)expect(sql).toMatch(/LIMIT \d+/);
 // A date before the first snapshot is still awaiting, not stale.
 const b=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-21'},select);
 expect(b).toMatchObject({status:'awaiting_first_run',latest_trade_date:null,snapshots:[]});
 // The published date itself is ready and reports its own date.
 const c=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-22'},select);
 expect(c).toMatchObject({status:'ready',latest_trade_date:'2026-12-22'});
 expect(c.snapshots).toHaveLength(1);
});
it('populated overview: bounded LIMITs, explicit columns, zero trade-table queries, <=52 rows',async()=>{
 const db=await fixture();
 await db.execute({sql:"INSERT INTO backtest_runs VALUES('r1','1','c','sha','2026-12-19','NSE','2010-01-01','2026-12-19',500000,'groww',5,'2026-12-20T08:52:00+05:30','primary','h','PIT partial')",args:[]});
 for(const w of ['ALL','1Y','3Y','5Y','8Y','15Y'])await db.execute({sql:"INSERT INTO backtest_windows VALUES('r1',?,1000,2000,-1000,2,50,60,20,40,-20,500,-300,-8,-9,'2020-01-01','2020-03-01',12,1.1,1.2,1.5,1.5,40,20,300,10,2,'{\"BULL\":{}}','{\"2025\":10}')",args:[w]});
 for(let i=0;i<180;i++)await db.execute({sql:'INSERT INTO backtest_equity_monthly VALUES(?,?,?,?,?)',args:['r1',`20${10+Math.floor(i/12)}-${String(i%12+1).padStart(2,'0')}`,500000+i*1000,-i/10,500000+i*500]});
 const {select,sqls}=tracked(db);
 const a=await readBacktestView({view:'backtest_overview',strategy:1,broker:'groww'},select);
 expect(a.status).toBe('ready');expect(a.windows).toHaveLength(6);expect(a.windows[0].regime).toEqual({BULL:{}});
 expect(a.equity.length).toBeLessThanOrEqual(BACKTEST_LIMITS.equityPoints);
 expect(1+1+a.windows.length+a.equity.length).toBeLessThanOrEqual(BACKTEST_LIMITS.overviewRows);
 for(const sql of sqls){expect(sql).toMatch(/LIMIT \d+/);expect(sql).not.toMatch(/SELECT \*/);expect(sql).not.toMatch(/backtest_trades/);}
});
it('signal snapshots bounded and parseOptions validates backtest params',async()=>{
 const db=await fixture();
 await db.execute({sql:"INSERT INTO signal_backtest_snapshots VALUES('2026-12-21','ABC','INE1',1,'scan','junior-muse','r1',3,NULL,NULL,NULL,NULL,2015,1,'2026-12-21T08:52:00+05:30')",args:[]});
 const {select,sqls}=tracked(db);
 const a=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-21'},select);
 expect(a.snapshots).toHaveLength(1);expect(sqls[0]).toMatch(/LIMIT 50/);
 expect(parseOptions({view:'backtest_overview',strategy:'1',broker:'groww'})).toMatchObject({view:'backtest_overview',strategy:1,broker:'groww'});
 expect(parseOptions({view:'signal_backtest',trade_date:'2026-12-21'})).toMatchObject({trade_date:'2026-12-21'});
 expect(()=>parseOptions({view:'backtest_overview',broker:'groww'})).toThrow('BAD_REQUEST');
 expect(()=>parseOptions({view:'signal_backtest',trade_date:'21-12-2026'})).toThrow('BAD_REQUEST');
 expect(()=>parseOptions({view:'overview',broker:'groww'})).toThrow('BAD_REQUEST');
 expect(ttlForView('backtest_overview')).toBe(600000);
});
it('signal view returns live 5Y strategy_edges keyed by snapshot run, bounded',async()=>{
 const db=await fixture();
 await db.execute({sql:"INSERT INTO backtest_runs VALUES('r1','1','c','sha','2026-12-19','NSE','2010-01-01','2026-12-19',500000,'groww',5,'2026-12-20T08:52:00+05:30','primary','h','PIT partial')",args:[]});
 await db.execute({sql:"INSERT INTO backtest_windows VALUES('r1','5Y',1000,2000,-1000,1.8,120,55,20,40,-20,500,-300,-8,-9,'2020-01-01','2020-03-01',12,1.1,1.2,1.5,1.5,40,20,300,10,2,'{}','{}')",args:[]});
 await db.execute({sql:"INSERT INTO backtest_windows VALUES('r1','1Y',100,200,-100,9.9,5,80,20,40,-20,500,-300,-8,-9,'2020-01-01','2020-03-01',12,1.1,1.2,1.5,1.5,40,20,300,10,2,'{}','{}')",args:[]});
 await db.execute({sql:"INSERT INTO signal_backtest_snapshots VALUES('2026-12-21','ABC','INE1',1,'scan','junior-muse','r1',3,NULL,NULL,NULL,NULL,2015,1,'2026-12-21T08:52:00+05:30')",args:[]});
 const {select,sqls}=tracked(db);
 const a=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-21'},select);
 expect(a.strategy_edges).toEqual([{strategy_id:'1',window:'5Y',profit_factor:1.8,win_pct:55,closed_trades:120}]);
 for(const sql of sqls){expect(sql).toMatch(/LIMIT \d+/);expect(sql).not.toMatch(/backtest_trades/);}
});
it('signal view degrades to snapshots-only when windows table missing',async()=>{
 const db=await fixture(false);
 await db.execute({sql:"CREATE TABLE signal_backtest_snapshots(trade_date TEXT,symbol TEXT,isin TEXT,strategy_id INTEGER,scan_hash TEXT,runner_id TEXT,strategy_run_id TEXT,stock_trades_n INTEGER,stock_win_pct REAL,stock_avg_r REAL,stock_net_pnl_inr REAL,stock_max_dd_inr REAL,stock_listing_year INTEGER,low_sample_flag INTEGER,computed_at TEXT)",args:[]});
 await db.execute({sql:"INSERT INTO signal_backtest_snapshots VALUES('2026-12-21','ABC','INE1',1,'scan','junior-muse','r1',3,NULL,NULL,NULL,NULL,2015,1,'2026-12-21T08:52:00+05:30')",args:[]});
 const {select}=tracked(db);
 const a=await readBacktestView({view:'signal_backtest',trade_date:'2026-12-21'},select);
 expect(a.status).toBe('ready');expect(a.snapshots).toHaveLength(1);expect(a.strategy_edges).toEqual([]);
});
