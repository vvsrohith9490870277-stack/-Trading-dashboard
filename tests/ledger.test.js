// @vitest-environment node
// Ledger tab adapters against an isolated temporary SQLite fixture. No credentials, no production database.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions} from '../server/data.mjs';
import {feeBreakdown,runSummary,eventSummary} from '../server/ledger-read.mjs';

const clients=[];afterEach(()=>clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});}));
const engineSchema=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8').split('\n').filter(l=>/CREATE TABLE IF NOT EXISTS paper_(fill_costs|cash_credits)\(/.test(l)).join('\n');
const eventsSchema="CREATE TABLE IF NOT EXISTS paper_events(namespace TEXT NOT NULL,event_id TEXT NOT NULL,run_id TEXT NOT NULL,session_day TEXT NOT NULL,source_at TEXT NOT NULL,recorded_at TEXT NOT NULL,event_type TEXT NOT NULL,severity TEXT NOT NULL,outcome TEXT NOT NULL,strategy INTEGER,symbol TEXT,bar_date TEXT,signal_id TEXT,policy_version TEXT,input_policy_version TEXT,data_json TEXT NOT NULL,PRIMARY KEY(namespace,event_id));";
const picksSchema=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8').split('\n').filter(l=>/CREATE (TABLE|INDEX) IF NOT EXISTS paper_top_picks/.test(l)).join('\n');
const decisionsSchema="CREATE TABLE IF NOT EXISTS paper_decisions(namespace TEXT NOT NULL,seq INTEGER NOT NULL,log_id TEXT NOT NULL,correlation_id TEXT NOT NULL,spawn_id TEXT,strategy INTEGER,decision_type TEXT NOT NULL,cause TEXT,rule TEXT,execution_path TEXT,symbol TEXT,signal_id TEXT,source_at TEXT NOT NULL,recorded_at TEXT NOT NULL,prev_hash TEXT NOT NULL,entry_hash TEXT NOT NULL,payload_json TEXT NOT NULL,PRIMARY KEY(namespace,seq));";
const capSkipsSchema="CREATE TABLE IF NOT EXISTS paper_sector_cap_skips(namespace TEXT NOT NULL,signal_id TEXT NOT NULL,strategy INTEGER NOT NULL,symbol TEXT NOT NULL,sector TEXT NOT NULL,bar_date TEXT NOT NULL,reason TEXT NOT NULL,sector_positions INTEGER NOT NULL,sector_deployed_paise INTEGER NOT NULL,total_deployed_paise INTEGER NOT NULL,new_notional_paise INTEGER NOT NULL,cap_detail TEXT NOT NULL,created_at TEXT NOT NULL,PRIMARY KEY(namespace,signal_id));";
async function fixture({costs=true,events=true,picks=false}={}){
 const dir=mkdtempSync(join(tmpdir(),'atlas-ledger-test-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 if(costs)await db.executeMultiple(engineSchema);if(events)await db.executeMultiple(eventsSchema);
 if(picks){await db.executeMultiple(picksSchema);await db.executeMultiple(decisionsSchema);await db.executeMultiple(capSkipsSchema);}
 return db;
}
const now=new Date('2026-11-09T10:00:00Z');const run=db=>async(sql,args)=>(await db.execute({sql,args})).rows;
const read=(db,q)=>readDashboard(parseOptions(q),run(db),now);
async function fill(db,id,signal,strategy,symbol,side,qty,price,at,reason,pnl){await db.execute({sql:'INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[id,'paper_v2',signal,strategy,symbol,side,qty,price,at,at,reason,pnl,side==='BUY'?-price*qty:price*qty]});}
async function cost(db,fillId,strategy,symbol,side,turnover,total,day='2026-11-09'){const fees={brokerage:Math.floor(total/2),stt:total-Math.floor(total/2),exchange:0,sebi:0,ipft:0,clearing:0,stamp:0,gst:0,dp:0,dp_gst:0,total};await db.execute({sql:'INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',fillId,day,strategy,symbol,'INE000000000',side,turnover,'FIXTURE_POLICY_v1',JSON.stringify(fees),total,'2026-11-06T10:00:00+05:30',side==='BUY'?-turnover:turnover,(side==='BUY'?-turnover:turnover)-total]});}

describe('ledger tab adapters (isolated fixture)',()=>{
 it('history pairs each exit with its latest earlier entry and nets recorded charges of both fills',async()=>{
  const db=await fixture();
  await fill(db,1,'b1',1,'ABB-EQ','BUY',2,100,'2026-11-06T10:00:00+05:30','daily_entry:beta_momentum_v1',0);
  await fill(db,2,'s1',1,'ABB-EQ','SELL',2,110,'2026-11-09T10:00:00+05:30','observed_LTP_below_close_highwater_stop',20);
  await fill(db,3,'s2',2,'ACC-EQ','SELL',1,50,'2026-11-09T11:00:00+05:30','daily_exit:2026-11-01T10:00:00+05:30',-5);
  await cost(db,1,1,'ABB-EQ','BUY',20000,30);await cost(db,2,1,'ABB-EQ','SELL',22000,45);
  const r=await read(db,{view:'trades'});expect(r.total).toBe(2);
  const abb=r.rows.find(x=>x.symbol==='ABB-EQ'),acc=r.rows.find(x=>x.symbol==='ACC-EQ');
  expect(abb).toMatchObject({entry_fill_id:1,entry_price:100,exit_price:110,realized_pnl:20,charges_paise:75,net_pnl_paise:2000-75,entry_matched:true,industry:'Capital Goods',exit_reason:'observed_LTP_below_close_highwater_stop'});
  expect(abb.pnl_pct).toBeCloseTo(10);expect(abb.hold_hours).toBeCloseTo(72);expect(abb.exit_costs.fees).toMatchObject({brokerage:22,stt:23,total:45});
  // Unmatched exit: no invented entry, no net P&L, no charges without both fee rows.
  expect(acc).toMatchObject({entry_price:null,entry_matched:false,pnl_pct:null,hold_hours:null,charges_paise:null,net_pnl_paise:null});
  expect((await read(db,{view:'trades',strategy:'2'})).total).toBe(1);
 });
 it('fills carry their fee row; fills without one show null costs, never zero',async()=>{
  const db=await fixture();await fill(db,1,'b1',1,'ABB-EQ','BUY',1,100,'2026-11-09T10:00:00+05:30','daily_entry',0);await fill(db,2,'b2',1,'ACC-EQ','BUY',1,50,'2026-11-09T10:01:00+05:30','daily_entry',0);await cost(db,1,1,'ABB-EQ','BUY',10000,20);
  const r=await read(db,{view:'fills'});expect(r.costsAvailable).toBe(true);
  expect(r.rows.find(x=>x.id===1).costs).toMatchObject({turnover_paise:10000,charges_paise:20,net_cashflow_paise:-10020,policy_version:'FIXTURE_POLICY_v1'});
  expect(r.rows.find(x=>x.id===2).costs).toBeNull();
  const legacy=await fixture({costs:false});await fill(legacy,1,'b1',1,'ABB-EQ','BUY',1,100,'2026-11-09T10:00:00+05:30','daily_entry',0);
  const l=await read(legacy,{view:'fills'});expect(l.costsAvailable).toBe(false);expect(l.rows[0].costs).toBeNull();
 });
 it('transaction log keeps a running per-sleeve cash balance computed over the whole ledger, even when filtered',async()=>{
  const db=await fixture();await cost(db,1,1,'ABB-EQ','BUY',10000,20,'2026-11-06');await cost(db,2,1,'ABB-EQ','SELL',12000,30,'2026-11-09');await cost(db,3,2,'ACC-EQ','BUY',5000,10,'2026-11-09');
  const r=await read(db,{view:'costs'});expect(r.total).toBe(3);const sleeve=500000*100;
  expect(r.rows.map(x=>[x.fill_id,x.sleeve_cash_after_paise])).toEqual([[3,sleeve-5010],[2,sleeve-10020+11970],[1,sleeve-10020]]);
  const today=await read(db,{view:'costs',scope:'today',strategy:'1'});expect(today.rows.map(x=>[x.fill_id,x.sleeve_cash_after_paise])).toEqual([[2,sleeve-10020+11970]]);
  const missing=await fixture({costs:false});expect(await read(missing,{view:'costs'})).toMatchObject({available:false,rows:[],total:0});
 });
 it('orders/signals filter by status and attach the executing fill',async()=>{
  const db=await fixture();
  for(const[id,status]of [['p1','pending'],['f1','filled'],['x1','expired']])await db.execute({sql:'INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,3,'ABB-EQ','2026-11-06','BUY',status,'daily_entry:beta_momentum_v1','2026-11-06T16:00:00+05:30','2026-11-09']});
  await fill(db,1,'f1',3,'ABB-EQ','BUY',4,99.5,'2026-11-09T09:20:00+05:30','daily_entry',0);
  const pending=await read(db,{view:'signals',status:'pending'});expect(pending.total).toBe(1);expect(pending.rows[0]).toMatchObject({id:'p1',status:'pending',fill_qty:null,reason:'daily_entry:beta_momentum_v1'});
  const filled=await read(db,{view:'signals',status:'filled'});expect(filled.rows[0]).toMatchObject({fill_qty:4,fill_price:99.5,filled_at:'2026-11-09T09:20:00+05:30'});
  expect((await read(db,{view:'signals'})).total).toBe(3);
 });
 it('engine runs filter by kind, expose a whitelisted summary and a latest-per-kind health strip',async()=>{
  const db=await fixture();
  await db.execute({sql:'INSERT INTO paper_runs(namespace,kind,at,status,details_json) VALUES(?,?,?,?,?)',args:['paper_v2','scan','2026-11-09T06:57:00Z','partial',JSON.stringify({signals_queued:17,latest_qualifiers:40,universe_symbols:750,unavailable_current_symbols:['A','B'],target_completed_bar:'2026-11-06',prefilter_counts:{PASS:300,FAIL:440,UNAVAILABLE:10},token:'secret-token'})]});
  for(let i=0;i<3;i++)await db.execute({sql:'INSERT INTO paper_runs(namespace,kind,at,status,details_json) VALUES(?,?,?,?,?)',args:['paper_v2','monitor',`2026-11-09T0${7+i}:00:00Z`,'ok',JSON.stringify({fills:0,quotes:17,fresh_quotes:17})]});
  await db.execute("INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason) VALUES('paper_v2','ABB-EQ','2026-11-09T09:00:05Z','2026-11-09T09:00:00Z',100,1,'fresh')");
  const r=await read(db,{view:'runs',kind:'scan'});expect(r.total).toBe(1);
  expect(r.rows[0]).toMatchObject({kind:'scan',status:'partial',summary:{signals_queued:17,latest_qualifiers:40,universe_symbols:750,unavailable_symbols:2,target_bar:'2026-11-06',prefilter:{pass:300,fail:440,unavailable:10}}});
  expect(JSON.stringify(r)).not.toContain('secret');expect(r.rows[0]).not.toHaveProperty('details_json');
  expect(r.health.latestByKind.map(x=>[x.kind,Number(x.runs)])).toEqual([['monitor',3],['scan',1]]);expect(r.health.lastAcceptedQuoteAt).toBe('2026-11-09T09:00:00Z');
 });
 it('quote audit filters accepted/rejected and reports exchange lag',async()=>{
  const db=await fixture();for(const[acc,reason]of [[1,'fresh'],[0,'stale_or_future_quote']])await db.execute({sql:'INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason) VALUES(?,?,?,?,?,?,?)',args:['paper_v2','ABB-EQ','2026-11-09T09:01:00Z','2026-11-09T09:00:00Z',100,acc,reason]});
  const r=await read(db,{view:'quotes',accepted:'0'});expect(r.total).toBe(1);expect(r.rows[0]).toMatchObject({accepted:0,reason:'stale_or_future_quote',lag_seconds:60});
 });
 it('alerts read risk hits and blocked orders from the audit log without exposing raw payloads; a missing table is unavailable',async()=>{
  const db=await fixture();
  const ev=(id,type,sev,outcome,data)=>db.execute({sql:'INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,strategy,symbol,bar_date,data_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,'r','2026-11-09','2026-11-09T05:00:0'+id+'Z','2026-11-09T05:00:00Z',type,sev,outcome,7,'ABB-EQ','2026-11-06',JSON.stringify(data)]});
  await ev('1','risk_hit','INFO','ok',{price:95.5,threshold:96,rule:'observed_stop_crossing',quote_at:'2026-11-09T05:00:00Z',note:'free text /home/x'});
  await ev('2','paper_order_result','INFO','blocked',{reason:'SLEEVE_SLOT_FULL'});await ev('3','paper_order_result','INFO','filled',{});await ev('4','monitor_tick','INFO','ok',{});
  const r=await read(db,{view:'events'});expect(r.total).toBe(2);
  expect(r.rows.find(x=>x.event_type==='risk_hit')).toEqual({event_type:'risk_hit',severity:'INFO',outcome:'ok',strategy:7,symbol:'ABB-EQ',bar_date:'2026-11-06',source_at:'2026-11-09T05:00:01Z',price:95.5,threshold:96,rule:'observed_stop_crossing',quote_at:'2026-11-09T05:00:00Z'});
  expect(r.rows.find(x=>x.outcome==='blocked').reason).toBe('SLEEVE_SLOT_FULL');expect(JSON.stringify(r)).not.toContain('/home');
  expect(await read(await fixture({events:false}),{view:'events'})).toMatchObject({available:false,total:0,rows:[]});
 });
 it('data audit lists excluded bars and positions report fresh / stale / missing marks distinctly',async()=>{
  const db=await fixture();await db.execute("INSERT INTO paper_data_audit VALUES('paper_v2','ABB-EQ','2026-11-06','invalid_Fyers_OHLC','2026-11-09T03:00:00Z')");
  const a=await read(db,{view:'dataaudit'});expect(a.rows).toEqual([{symbol:'ABB-EQ',bar_date:'2026-11-06',reason:'invalid_Fyers_OHLC',observed_at:'2026-11-09T03:00:00Z'}]);
  for(const[s,mark,markAt]of [['ABB-EQ',110,'2026-11-09T09:59:40Z'],['ACC-EQ',55,'2026-11-09T08:00:00Z'],['AGI-EQ',null,null]])await db.execute({sql:'INSERT INTO paper_positions VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',1,s,2,100,'2026-11-09T04:00:00Z',100,mark,markAt,'2026-11-09T09:59:40Z']});
  const p=await read(db,{view:'positions'});const by=Object.fromEntries(p.rows.map(r=>[r.symbol,r]));
  expect(by['ABB-EQ']).toMatchObject({mark_state:'fresh',unrealized_pnl:20,unrealized_pct:10,cost_basis:200,market_value:220,high_water:100});
  expect(by['ACC-EQ'].mark_state).toBe('stale');expect(by['AGI-EQ']).toMatchObject({mark_state:'missing',unrealized_pnl:null,market_value:null});
  expect(p.market).toHaveProperty('open');
 });
 it('toppicks returns the latest bar date rows for paper_v2 only, ordered by strategy and rank',async()=>{
  const db=await fixture({picks:true});
  const comp=JSON.stringify({strength:1.75,relative63:0.15,volume_ratio:1.6,prefilter_volume_ratio:1.3,pct_strength:80,pct_relative63:70,pct_volume:60,measure_name:'donchian_breakout_atr',missing_inputs:[]});
  const pick=(ns,bar,strategy,rank,label,symbol,sid,score,excluded='[]')=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[ns,bar,strategy,rank,'FINAL',label,symbol,sid,score,0,comp,2,2,0,excluded,100,150,0,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
  await pick('paper_v2','2026-11-06',1,1,'TOP_PICK','OLD-EQ','sig-old',90);
  await pick('paper_v2','2026-11-09',1,1,'TOP_PICK','ABB-EQ','sig-aaa',80,'[{"symbol":"BBB-EQ","reason":"adv_below_floor"}]');
  await pick('paper_v2','2026-11-09',1,2,'BACKUP','ACC-EQ','sig-bbb',60);
  await pick('paper_v2','2026-11-09',2,1,'TOP_PICK','AIAENG-EQ','sig-ccc',70);
  await pick('paper_v1','2026-11-09',1,1,'TOP_PICK','ABB-EQ','sig-v1',99);
  const r=await read(db,{view:'toppicks'});
  expect(r.available).toBe(true);expect(r.bar_date).toBe('2026-11-09');expect(r.total).toBe(3);
  expect(r.rows.map(x=>[x.strategy,x.rank,x.symbol])).toEqual([[1,1,'ABB-EQ'],[1,2,'ACC-EQ'],[2,1,'AIAENG-EQ']]);
  const top=r.rows[0];
  expect(top).toMatchObject({state:'FINAL',label:'TOP_PICK',score:80,ref_close:100,shares_at_limit:150,not_affordable:0,limit_inr_used:15000,ranking_version:'top_pick_v1',name:'ABB India Ltd.'});
  expect(top).toMatchObject({strength:1.75,relative63:0.15,volume_ratio:1.6,prefilter_volume_ratio:1.3,pct_strength:80,pct_relative63:70,pct_volume:60,measure_name:'donchian_breakout_atr',missing_inputs:[]});
  expect(top.excluded).toEqual([{symbol:'BBB-EQ',reason:'adv_below_floor'}]);
  expect(JSON.stringify(r)).not.toContain('sig-v1');
  const older=await read(db,{view:'toppicks',bar_date:'2026-11-06'});
  expect(older.bar_date).toBe('2026-11-06');expect(older.rows.map(x=>x.symbol)).toEqual(['OLD-EQ']);
 });
 it('toppicks outcome join gives FILLED, PENDING, NOT FILLED with the SKIP reason, and EXPIRED',async()=>{
  const db=await fixture({picks:true});
  const comp=JSON.stringify({strength:1,relative63:0.1,volume_ratio:1,prefilter_volume_ratio:1,pct_strength:100,pct_relative63:100,pct_volume:100,measure_name:'donchian_breakout_atr',missing_inputs:[]});
  const pick=(strategy,symbol,sid)=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-11-09',strategy,1,'FINAL','TOP_PICK',symbol,sid,80,0,comp,1,1,0,'[]',100,150,0,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
  const signal=(id,status)=>db.execute({sql:'INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,1,'ABB-EQ','2026-11-09','BUY',status,'daily_entry','2026-11-09T08:45:00+05:30','2026-11-10']});
  await pick(1,'ABB-EQ','sig-fill');await pick(2,'ACC-EQ','sig-pend');await pick(3,'AIAENG-EQ','sig-skip');await pick(4,'APLAPOLLO-EQ','sig-exp');
  await signal('sig-fill','filled');await signal('sig-pend','pending');await signal('sig-skip','pending');await signal('sig-exp','expired');
  await fill(db,1,'sig-fill',1,'ABB-EQ','BUY',5,101,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await db.execute({sql:'INSERT INTO paper_decisions(namespace,seq,log_id,correlation_id,strategy,decision_type,cause,rule,execution_path,symbol,signal_id,source_at,recorded_at,prev_hash,entry_hash,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',1,'l1','sig-skip',3,'SKIP','SLEEVE_SLOT_FULL','fill_blocked','LTP_LEGACY','AIAENG-EQ','sig-skip','2026-11-10T09:20:00+05:30','2026-11-10T09:20:00+05:30','0'.repeat(64),'0'.repeat(64),'{}']});
  await db.execute({sql:'INSERT INTO paper_sector_cap_skips VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','sig-skip',3,'AIAENG-EQ','Capital Goods','2026-11-09','sector_cap',3,100000,400000,50000,'sector_position_count','2026-11-09T08:45:00+05:30']});
  const r=await read(db,{view:'toppicks'});
  const by=Object.fromEntries(r.rows.map(x=>[x.signal_id,x]));
  expect(by['sig-fill']).toMatchObject({outcome:'FILLED',fill_price:101,fill_qty:5,filled_at:'2026-11-10T09:20:00+05:30'});
  expect(by['sig-pend']).toMatchObject({outcome:'PENDING',outcome_reason:null});
  expect(by['sig-skip']).toMatchObject({outcome:'NOT FILLED',outcome_reason:'SLEEVE_SLOT_FULL',sector_cap_sector:'Capital Goods'});
  expect(by['sig-exp']).toMatchObject({outcome:'EXPIRED'});
 });
 it('toppicks missing table is unavailable and a bar_date outside the last 10 is rejected',async()=>{
  const missing=await fixture();
  expect(await read(missing,{view:'toppicks'})).toMatchObject({available:false,reason:'top_picks_unavailable',rows:[],total:0});
  const db=await fixture({picks:true});
  const comp='{}';
  for(let i=0;i<11;i++){
   const bar=`2026-10-${String(20+i).padStart(2,'0')}`;
   await db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',bar,1,1,'FINAL','NO_SIGNAL',null,null,null,0,comp,0,0,0,'[]',null,null,null,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
  }
  expect(await read(db,{view:'toppicks',bar_date:'2026-10-20'})).toMatchObject({available:false,reason:'bar_date_out_of_range'});
  const tenth=await read(db,{view:'toppicks',bar_date:'2026-10-21'});
  expect(tenth.available).toBe(true);expect(tenth.bar_date).toBe('2026-10-21');
  expect(()=>parseOptions({view:'toppicks',bar_date:"2026-11-09' OR '1'='1"})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'fills',bar_date:'2026-11-09'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'toppicks',strategy:'1'})).toThrow('BAD_REQUEST');
 });
});

describe('toppicks-performance view',()=>{
 const OHLCV_DDL="CREATE TABLE IF NOT EXISTS daily_ohlcv(trade_date TEXT NOT NULL,symbol TEXT NOT NULL,open REAL,high REAL,low REAL,close REAL,volume REAL,PRIMARY KEY(trade_date,symbol));";
 const signalsBarIndex=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8').split('\n').filter(l=>/CREATE INDEX IF NOT EXISTS paper_signals_ns_bar_idx/.test(l)).join('\n');
 const perfComp=JSON.stringify({strength:1,relative63:0.1,volume_ratio:1,prefilter_volume_ratio:1,pct_strength:100,pct_relative63:100,pct_volume:100,measure_name:'donchian_breakout_atr',missing_inputs:[]});
 async function perfFixture(){const db=await fixture({picks:true});await db.executeMultiple(OHLCV_DDL);if(signalsBarIndex)await db.executeMultiple(signalsBarIndex);return db;}
 const perfPick=(db,bar,strategy,symbol,sid,candidates_n)=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',bar,strategy,1,'FINAL','TOP_PICK',symbol,sid,80,0,perfComp,candidates_n,candidates_n,0,'[]',100,150,0,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
 const perfSignal=(db,id,strategy,symbol,bar,status='filled')=>db.execute({sql:'INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,strategy,symbol,bar,'BUY',status,'daily_entry','2026-11-09T08:45:00+05:30','2026-11-10']});
 const perfBar=(db,symbol,date,close)=>db.execute({sql:'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume) VALUES(?,?,?,?,?,?,?)',args:[date,symbol,close,close,close,close,1000]});
 async function perfBars(db,symbol,closes){for(const[date,close]of closes)await perfBar(db,symbol,date,close);}
 const NOTE='Information only. Very few days, so differences can be luck.';
 it('rank-1 pick above the strategy average on every horizon, below on another strategy',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-09',1,'AAA-EQ','sig-a1',5);
  await perfSignal(db,'sig-a1',1,'AAA-EQ','2026-11-09');await perfSignal(db,'sig-b1',1,'BBB-EQ','2026-11-09');await perfSignal(db,'sig-c1',1,'CCC-EQ','2026-11-09');
  await fill(db,1,'sig-a1',1,'AAA-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await fill(db,2,'sig-b1',1,'BBB-EQ','BUY',10,50,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await fill(db,3,'sig-c1',1,'CCC-EQ','BUY',10,200,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'AAA-EQ',[['2026-11-10',110],['2026-11-11',115],['2026-11-12',120],['2026-11-13',125],['2026-11-16',130]]);
  await perfBars(db,'BBB-EQ',[['2026-11-10',50],['2026-11-11',52],['2026-11-12',48],['2026-11-13',55],['2026-11-16',60]]);
  await perfBars(db,'CCC-EQ',[['2026-11-10',200],['2026-11-11',190],['2026-11-12',210],['2026-11-13',205],['2026-11-16',220]]);
  await perfPick(db,'2026-11-09',2,'DDD-EQ','sig-d1',4);
  await perfSignal(db,'sig-d1',2,'DDD-EQ','2026-11-09');await perfSignal(db,'sig-e1',2,'EEE-EQ','2026-11-09');
  await fill(db,4,'sig-d1',2,'DDD-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await fill(db,5,'sig-e1',2,'EEE-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'DDD-EQ',[['2026-11-10',90],['2026-11-11',95],['2026-11-12',85],['2026-11-13',92],['2026-11-16',88]]);
  await perfBars(db,'EEE-EQ',[['2026-11-10',110],['2026-11-11',120],['2026-11-12',115],['2026-11-13',130],['2026-11-16',140]]);
  const r=await read(db,{view:'toppicks-performance'});
  expect(r.available).toBe(true);expect(r.note).toBe(NOTE);expect(r.returns_label).toBe('gross, price move only');
  expect(r.dates).toEqual(['2026-11-09']);expect(r.max_rows_per_call).toBe(7780);expect(r.truncated).toBe(false);
  expect(JSON.stringify(r)).not.toMatch(/go\/no-go|pass\/fail|only start if/i);expect(JSON.stringify(r)).not.toMatch(/\bgate\b/i);
  const s1=r.days.find(d=>d.strategy===1);
  expect(s1).toMatchObject({bar_date:'2026-11-09',pick_symbol:'AAA-EQ',score:80,candidates_n:5,too_few:false,miss:false,fill_price:100,filled_at:'2026-11-10T09:20:00+05:30'});
  expect(s1.pick.h1).toBeCloseTo(0.1,6);expect(s1.pick.h3).toBeCloseTo(0.2,6);expect(s1.pick.h5).toBeCloseTo(0.3,6);
  expect(s1.average.h1).toBeCloseTo(0.1/3,6);expect(s1.average.h3).toBeCloseTo(0.07,6);expect(s1.average.h5).toBeCloseTo(0.2,6);
  expect(s1.closed).toEqual({status:'open',realized_pnl:null,closed_at:null});
  const s2=r.days.find(d=>d.strategy===2);
  expect(s2.pick.h1).toBeCloseTo(-0.1,6);expect(s2.pick.h3).toBeCloseTo(-0.15,6);expect(s2.pick.h5).toBeCloseTo(-0.12,6);
  expect(s2.average.h1).toBeCloseTo(0,6);expect(s2.average.h3).toBeCloseTo(0,6);expect(s2.average.h5).toBeCloseTo(0.14,6);
  const sum1=r.summary.find(s=>s.strategy===1);
  expect(sum1.compared).toEqual({h1:1,h3:1,h5:1});expect(sum1.above).toEqual({h1:1,h3:1,h5:1});
  expect(sum1.avg_diff.h1).toBeCloseTo(0.1-0.1/3,6);expect(sum1.avg_diff.h3).toBeCloseTo(0.13,6);expect(sum1.avg_diff.h5).toBeCloseTo(0.1,6);
  const sum2=r.summary.find(s=>s.strategy===2);
  expect(sum2.compared).toEqual({h1:1,h3:1,h5:1});expect(sum2.above).toEqual({h1:0,h3:0,h5:0});
  expect(sum2.avg_diff.h1).toBeCloseTo(-0.1,6);expect(sum2.avg_diff.h3).toBeCloseTo(-0.15,6);expect(sum2.avg_diff.h5).toBeCloseTo(-0.26,6);
 });
 it('an unfilled pick is a miss, not a zero, and is not counted as below',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-06',1,'GGG-EQ','sig-g1',3);
  await perfSignal(db,'sig-g1',1,'GGG-EQ','2026-11-06','pending');await perfSignal(db,'sig-h1',1,'HHH-EQ','2026-11-06');
  await fill(db,1,'sig-h1',1,'HHH-EQ','BUY',10,100,'2026-11-09T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'HHH-EQ',[['2026-11-09',110],['2026-11-10',105],['2026-11-11',120],['2026-11-12',115],['2026-11-13',125]]);
  const r=await read(db,{view:'toppicks-performance'});
  const day=r.days.find(d=>d.strategy===1);
  expect(day).toMatchObject({miss:true,too_few:false,fill_price:null,filled_at:null});
  expect(day.pick_state).toBe('pending');
  expect(day.pick).toEqual({h1:null,h3:null,h5:null});
  expect(day.average.h1).toBeCloseTo(0.1,6); // only HHH; the pick is not a zero in the average
  expect(day.closed).toEqual({status:'no_fill',realized_pnl:null,closed_at:null});
  const sum=r.summary.find(s=>s.strategy===1);
  expect(sum.compared).toEqual({h1:0,h3:0,h5:0});expect(sum.above).toEqual({h1:0,h3:0,h5:0});
  expect(sum.avg_diff).toEqual({h1:null,h3:null,h5:null});
 });
 it('a NO_SIGNAL day shows no signal, a pending pick shows pending, an expired pick is a miss',async()=>{
  const db=await perfFixture();
  await db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-11-09',1,1,'FINAL','NO_SIGNAL',null,null,null,0,perfComp,0,0,0,'[]',null,null,null,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
  await perfPick(db,'2026-11-09',2,'BBB-EQ','sig-b1',4);
  await perfSignal(db,'sig-b1',2,'BBB-EQ','2026-11-09','pending');
  await perfPick(db,'2026-11-09',3,'CCC-EQ','sig-c1',4);
  await perfSignal(db,'sig-c1',3,'CCC-EQ','2026-11-09','expired');
  const r=await read(db,{view:'toppicks-performance'});
  expect(r.days.find(d=>d.strategy===1)).toMatchObject({pick_state:'no_signal',miss:true,fill_price:null,filled_at:null});
  expect(r.days.find(d=>d.strategy===2)).toMatchObject({pick_state:'pending',miss:true,fill_price:null,filled_at:null});
  expect(r.days.find(d=>d.strategy===3)).toMatchObject({pick_state:'miss',miss:true,fill_price:null,filled_at:null});
  for(const s of r.summary)expect(s.compared).toEqual({h1:0,h3:0,h5:0});
 });
 it('fewer than 3 candidates is shown, marked too few, and left out of the counts',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-06',1,'FFF-EQ','sig-f1',2);
  await perfSignal(db,'sig-f1',1,'FFF-EQ','2026-11-06');
  await fill(db,1,'sig-f1',1,'FFF-EQ','BUY',10,100,'2026-11-09T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'FFF-EQ',[['2026-11-09',105],['2026-11-10',110],['2026-11-11',115],['2026-11-12',120],['2026-11-13',125]]);
  const r=await read(db,{view:'toppicks-performance'});
  const day=r.days.find(d=>d.strategy===1);
  expect(day.too_few).toBe(true);expect(day.pick.h1).toBeCloseTo(0.05,6);
  const sum=r.summary.find(s=>s.strategy===1);
  expect(sum.compared).toEqual({h1:0,h3:0,h5:0});
 });
 it('a horizon not yet reached shows "not yet"',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-09',3,'III-EQ','sig-i1',3);
  await perfSignal(db,'sig-i1',3,'III-EQ','2026-11-09');
  await fill(db,1,'sig-i1',3,'III-EQ','BUY',10,100,'2026-11-13T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'III-EQ',[['2026-11-13',100],['2026-11-16',105]]);
  const r=await read(db,{view:'toppicks-performance'});
  const day=r.days.find(d=>d.strategy===3);
  expect(day.pick).toEqual({h1:0,h3:'not yet',h5:'not yet'});
  expect(day.average).toEqual({h1:0,h3:null,h5:null});
  const sum=r.summary.find(s=>s.strategy===3);
  expect(sum.compared).toEqual({h1:1,h3:0,h5:0});
 });
 it('a closed pick shows the recorded paper result, an open pick does not',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-09',1,'AAA-EQ','sig-a1',3);
  await perfSignal(db,'sig-a1',1,'AAA-EQ','2026-11-09');
  await fill(db,1,'sig-a1',1,'AAA-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await fill(db,2,'sig-a1x',1,'AAA-EQ','SELL',10,120,'2026-11-12T15:15:00+05:30','daily_exit',200);
  await perfBars(db,'AAA-EQ',[['2026-11-10',110],['2026-11-11',115],['2026-11-12',120],['2026-11-13',125],['2026-11-16',130]]);
  const r=await read(db,{view:'toppicks-performance'});
  expect(r.days.find(d=>d.strategy===1).closed).toEqual({status:'closed',realized_pnl:200,closed_at:'2026-11-12T15:15:00+05:30'});
 });
 it('only the last 10 FINAL dates are included',async()=>{
  const db=await perfFixture();
  const dates=['2026-10-20','2026-10-21','2026-10-22','2026-10-23','2026-10-26','2026-10-27','2026-10-28','2026-10-29','2026-10-30','2026-11-02','2026-11-03'];
  for(const d of dates)await perfPick(db,d,1,'AAA-EQ','sig-'+d,1);
  const r=await read(db,{view:'toppicks-performance'});
  expect(r.available).toBe(true);expect(r.dates).toHaveLength(10);expect(r.dates).not.toContain('2026-10-20');
  expect(r.dates[0]).toBe('2026-11-03');expect(r.days.every(d=>d.bar_date!=='2026-10-20')).toBe(true);
 });
 it('missing top picks or missing price history does not 500, and an empty table is an empty payload',async()=>{
  const missing=await fixture();
  expect(await read(missing,{view:'toppicks-performance'})).toMatchObject({available:false,reason:'tracking_unavailable'});
  const noBars=await fixture({picks:true});
  await perfPick(noBars,'2026-11-09',1,'AAA-EQ','sig-a1',3);
  await perfSignal(noBars,'sig-a1',1,'AAA-EQ','2026-11-09');
  await fill(noBars,1,'sig-a1',1,'AAA-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  expect(await read(noBars,{view:'toppicks-performance'})).toMatchObject({available:false,reason:'tracking_unavailable'});
  const empty=await perfFixture();
  const r=await read(empty,{view:'toppicks-performance'});
  expect(r).toMatchObject({available:true,note:NOTE,dates:[],days:[],summary:[]});
  expect(()=>parseOptions({view:'toppicks-performance',strategy:'1'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'toppicks-performance',bar_date:'2026-11-09'})).toThrow('BAD_REQUEST');
 });
 it('the same symbol on two strategies is two rows and two summaries',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-09',1,'AAA-EQ','sig-a1',3);await perfPick(db,'2026-11-09',2,'AAA-EQ','sig-a2',3);
  await perfSignal(db,'sig-a1',1,'AAA-EQ','2026-11-09');await perfSignal(db,'sig-a2',2,'AAA-EQ','2026-11-09');
  await fill(db,1,'sig-a1',1,'AAA-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await fill(db,2,'sig-a2',2,'AAA-EQ','BUY',10,100,'2026-11-11T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'AAA-EQ',[['2026-11-10',110],['2026-11-11',115],['2026-11-12',120],['2026-11-13',125],['2026-11-16',130],['2026-11-17',135],['2026-11-18',140]]);
  const r=await read(db,{view:'toppicks-performance'});
  const rows=r.days.filter(d=>d.pick_symbol==='AAA-EQ');
  expect(rows).toHaveLength(2);
  expect(r.summary.filter(s=>s.strategy===1)).toHaveLength(1);expect(r.summary.filter(s=>s.strategy===2)).toHaveLength(1);
  expect(r.summary.every(s=>typeof s.strategy==='number')).toBe(true);
  const r1=rows.find(d=>d.strategy===1).pick,r2=rows.find(d=>d.strategy===2).pick;
  expect(r1.h1).toBeCloseTo(0.1,6);expect(r1.h3).toBeCloseTo(0.2,6);expect(r1.h5).toBeCloseTo(0.3,6);
  expect(r2.h1).toBeCloseTo(0.15,6);expect(r2.h3).toBeCloseTo(0.25,6);expect(r2.h5).toBeCloseTo(0.35,6);
 });
 it('the toppicks view never returns the stored full candidate list',async()=>{
  const db=await fixture({picks:true});
  await db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-11-09',1,1,'FINAL','TOP_PICK','AAA-EQ','sig-a1',80,0,JSON.stringify({candidates:[{symbol:'AAA-EQ',strength:1.75},{symbol:'BBB-EQ',strength:1.5}]}),5,5,0,'[]',100,150,0,15000,'top_pick_v1','2026-11-09T16:00:00+05:30','2026-11-09T16:00:00+05:30']});
  const r=await read(db,{view:'toppicks'});
  expect(r.available).toBe(true);expect(JSON.stringify(r)).not.toContain('"candidates"');expect(JSON.stringify(r)).not.toContain('all_candidates');
 });
 it('the signals read uses the bar-date index and the read budget is stated',async()=>{
  const schemaText=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8');
  expect(schemaText).toContain('CREATE INDEX IF NOT EXISTS paper_signals_ns_bar_idx ON paper_signals(namespace,bar_date,strategy)');
  const budgetText=readFileSync(process.cwd()+'/automation/paper-trading/read_budget_indexes.py','utf8');
  expect(budgetText).toContain('paper_signals_ns_bar_idx');
  const db=await perfFixture();
  const plan=await db.execute({sql:`EXPLAIN QUERY PLAN SELECT s.strategy,s.bar_date,s.symbol,s.id,f.price FROM paper_signals s JOIN paper_fills f ON f.namespace=s.namespace AND f.signal_id=s.id WHERE s.namespace=? AND s.bar_date IN (?) AND s.side='BUY'`,args:['paper_v2','2026-11-09']});
  const lines=plan.rows.map(x=>x.detail);
  expect(lines.some(l=>/paper_signals_ns_bar_idx/.test(l))).toBe(true);
  expect(lines.some(l=>/SCAN paper_signals/.test(l))).toBe(false);
  const r=await read(db,{view:'toppicks-performance'});
  expect(r.max_rows_per_call).toBe(7780);
 });
 it('the closes query seeks explicit trade dates and symbols, never a date-range scan',async()=>{
  const db=await perfFixture();
  await perfPick(db,'2026-11-09',1,'AAA-EQ','sig-a1',5);
  await perfSignal(db,'sig-a1',1,'AAA-EQ','2026-11-09');
  await fill(db,1,'sig-a1',1,'AAA-EQ','BUY',10,100,'2026-11-10T09:20:00+05:30','daily_entry',0);
  await perfBars(db,'AAA-EQ',[['2026-11-10',110],['2026-11-11',115],['2026-11-12',120],['2026-11-13',125],['2026-11-16',130]]);
  const seen=[];
  const spy=async(sql,args)=>{seen.push({sql,args});return run(db)(sql,args);};
  const r=await readDashboard(parseOptions({view:'toppicks-performance'}),spy,now);
  expect(r.available).toBe(true);
  const closes=seen.find(s=>/FROM daily_ohlcv/.test(s.sql));
  expect(closes).toBeDefined();
  expect(closes.sql).toMatch(/trade_date IN \(/);
  expect(closes.sql).toMatch(/symbol IN \(/);
  expect(closes.sql).not.toMatch(/trade_date\s*>=/);
  expect(closes.sql).not.toMatch(/trade_date\s*<=/);
  expect(closes.args).toContain('2026-11-11');
  expect(closes.args).toContain('AAA-EQ');
  const plan=await db.execute({sql:'EXPLAIN QUERY PLAN '+closes.sql,args:closes.args});
  const lines=plan.rows.map(x=>x.detail);
  expect(lines.some(l=>/SCAN daily_ohlcv/.test(l))).toBe(false);
  expect(lines.some(l=>/SEARCH daily_ohlcv USING (INDEX|PRIMARY KEY)/.test(l))).toBe(true);
  const day=r.days.find(d=>d.strategy===1);
  expect(day.pick.h1).toBeCloseTo(0.1,6);expect(day.pick.h5).toBeCloseTo(0.3,6);
 });
});

describe('ledger parameter boundary',()=>{
 it.each([{view:'fills',status:'pending'},{view:'signals',status:'DROP'},{view:'signals',kind:'scan'},{view:'runs',kind:'x'},{view:'quotes',accepted:'yes'},{view:'fills',accepted:'1'},{view:'signals',status:['pending','filled']}])('rejects %j',q=>expect(()=>parseOptions(q)).toThrow('BAD_REQUEST'));
 it.each([{view:'dataaudit',strategy:'1'},{view:'runs',strategy:'2'},{view:'quotes',strategy:'3'}])('rejects a strategy filter the table cannot honour %j',async q=>{await expect((async()=>readDashboard(parseOptions(q),async()=>[{total:0}],now))()).rejects.toThrow('BAD_REQUEST');});
 it('accepts the new enums',()=>{expect(parseOptions({view:'signals',status:'pending'}).status).toBe('pending');expect(parseOptions({view:'runs',kind:'scan'}).kind).toBe('scan');expect(parseOptions({view:'quotes',accepted:'0'}).accepted).toBe(0);for(const view of ['trades','costs','credits','dataaudit','events'])expect(parseOptions({view}).view).toBe(view);});
 it('whitelists payload fields',()=>{
  expect(feeBreakdown('{"brokerage":5,"stt":1,"total":6,"note":"x"}')).toEqual({brokerage:5,exchange:null,sebi:null,ipft:null,clearing:null,stt:1,stamp:null,gst:null,dp:null,dp_gst:null,total:6});expect(feeBreakdown('not json')).toBeNull();
  expect(runSummary('{"fills":1,"error":"Bearer abc","status":"market_closed_or_calendar_unverified"}')).toEqual({fills:1,detail_status:'market_closed_or_calendar_unverified'});
  expect(eventSummary('{"price":"1","reason":"has space","rule":"trail_gap"}')).toEqual({price:1,rule:'trail_gap'});
 });
});
