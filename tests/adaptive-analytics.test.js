// @vitest-environment node
// WP-52.7a Adaptive analytics API (contracts C3/C4): book=adaptive returns
// the paper_v2 shape for Performance / Strategy Compare / Paper desk views,
// evidence=replay|live_shadow is never summed, order views are explicit
// N/A, and every query is a bounded namespace/PK seek (<=3 statements,
// <=5000 rows per view on this fixture). Local SQLite only, no Turso.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,beforeEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions} from '../server/data.mjs';
import {ADAPTIVE_BOOK,ADAPTIVE_STRATEGY_IDS,isBook} from '../server/books.mjs';
import {ADAPTIVE_VIEWS,ADAPTIVE_NA_VIEWS,ADAPTIVE_SQL,NOT_APPLICABLE_REASON} from '../server/adaptive-analytics.mjs';
import {REGIME_SQL,REGIME_TTL_MS,resetRegimeCache} from '../server/regime-read.mjs';

const clients=[];afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});});
beforeEach(()=>resetRegimeCache());
const fx=name=>JSON.parse(readFileSync(process.cwd()+`/tests/fixtures/adaptive-api/${name}.json`,'utf8'));
const keysOf=o=>Object.keys(o).sort();
async function fixture(){
 const dir=mkdtempSync(join(tmpdir(),'atlas-adaptive-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(`
 CREATE TABLE adaptive_candidate_daily(namespace TEXT NOT NULL,strategy INTEGER NOT NULL,trade_date TEXT NOT NULL,equity_paise INTEGER NOT NULL,mode TEXT NOT NULL,simulated INTEGER NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,strategy,trade_date));
 CREATE TABLE adaptive_candidate_trades(namespace TEXT NOT NULL,strategy INTEGER NOT NULL,symbol TEXT NOT NULL,entry_date TEXT NOT NULL,exit_date TEXT,qty INTEGER NOT NULL,entry_price REAL NOT NULL,exit_price REAL,net_pnl_paise INTEGER,mode TEXT NOT NULL,simulated INTEGER NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,strategy,symbol,entry_date));
 CREATE TABLE market_regime_daily(trade_date TEXT PRIMARY KEY,regime_raw TEXT,regime TEXT,inputs_json TEXT,policy_version TEXT,computed_at TEXT);
 CREATE TABLE dashboard_daily_summary(book TEXT NOT NULL,view TEXT NOT NULL,trade_date TEXT NOT NULL,payload_json TEXT NOT NULL,computed_at TEXT NOT NULL,PRIMARY KEY(book,view,trade_date));
 CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL,symbol TEXT NOT NULL,open REAL,high REAL,low REAL,close REAL,volume REAL,PRIMARY KEY(trade_date,symbol));
 CREATE INDEX daily_ohlcv_symbol_trade_date_idx ON daily_ohlcv(symbol,trade_date);`);
 const t=(strategy,symbol,entry,exit,qty,ep,xp,pnl,mode)=>({sql:'INSERT INTO adaptive_candidate_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:['adaptive_v1',strategy,symbol,entry,exit,qty,ep,xp,pnl,mode,1,'2026-12-17T12:00:00Z']});
 await db.batch([
  t(101,'ABB-EQ','2026-12-01','2026-12-08',10,100,120,20000,'shadow'),
  t(102,'TCS-EQ','2026-12-02','2026-12-09',10,3000,2950,-5000,'shadow'),
  t(205,'TCS-EQ','2026-12-10',null,10,3000,null,null,'shadow'),
  // Replay evidence is a separate source: never summed into live_shadow.
  t(101,'ABB-EQ','2025-01-06','2025-01-13',10,100,150,50000,'replay'),
  t(201,'INFY-EQ','2025-02-03',null,5,1500,null,null,'replay'),
  // Another namespace must never leak into the adaptive book.
  {sql:'INSERT INTO adaptive_candidate_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',101,'ABB-EQ','2026-12-01','2026-12-08',99,1,999,999999,'shadow',1,'2026-12-17T12:00:00Z']},
  {sql:'INSERT INTO adaptive_candidate_daily VALUES(?,?,?,?,?,?,?)',args:['adaptive_v1',101,'2026-12-17',52000000,'shadow',1,'2026-12-17T12:00:00Z']},
  {sql:'INSERT INTO adaptive_candidate_daily VALUES(?,?,?,?,?,?,?)',args:['adaptive_v1',205,'2026-12-17',50000000,'shadow',1,'2026-12-17T12:00:00Z']},
  {sql:'INSERT INTO market_regime_daily VALUES(?,?,?,?,?,?)',args:['2026-12-16','choppy','bull','{}','regime_v1','2026-12-16T12:00:00Z']},
  {sql:'INSERT INTO market_regime_daily VALUES(?,?,?,?,?,?)',args:['2026-12-17','bull','bull','{"close":25000}','regime_v1','2026-12-17T12:00:00Z']},
 ],'write');
 return db;
}
async function capture(db,query,now=new Date('2026-12-17T10:00:00Z')){
 const seen=[];let rowsRead=0;
 const exec=async(sql,args)=>{const rows=(await db.execute({sql,args})).rows;seen.push({sql,args});rowsRead+=rows.length;return rows;};
 const out=await readDashboard(parseOptions(query),exec,now);
 return {seen,rowsRead,out};
}

describe('adaptive book registration (C4)',()=>{
 it('virtual book + registry ids 101-109,201-208 (A1-A8 replay_only)',()=>{
  expect(ADAPTIVE_BOOK).toBe('adaptive');expect(isBook('adaptive')).toBe(true);
  expect([...ADAPTIVE_STRATEGY_IDS]).toEqual([101,102,103,104,105,106,107,108,109,201,202,203,204,205,206,207,208]);
 });
 it('strategy 205 accepted for adaptive, rejected for paper_v2/top_picks/paper_v1',()=>{
  expect(parseOptions({view:'trades',book:'adaptive',strategy:'205'}).strategy).toBe(205);
  expect(parseOptions({view:'positions',book:'adaptive',strategy:'101'}).strategy).toBe(101);
  for(const book of ['paper_v2','top_picks','paper_v1'])expect(()=>parseOptions({view:'trades',book,strategy:'205'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'trades',book:'adaptive',strategy:'7'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'trades',book:'adaptive',strategy:'210'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'overview',book:'adaptive',evidence:'mixed'})).toThrow('BAD_REQUEST');
  expect(parseOptions({view:'overview',book:'adaptive'}).evidence).toBe('live_shadow');
  expect(parseOptions({view:'overview',book:'adaptive',evidence:'replay'}).evidence).toBe('replay');
  expect(()=>parseOptions({view:'overview',book:'paper_v2',evidence:'replay'})).toThrow('BAD_REQUEST');
 });
});

describe('adaptive views return the paper_v2 shape',()=>{
 it('overview: fixture keys, live_shadow only, replay never summed',async()=>{
  const db=await fixture();const {out,seen,rowsRead}=await capture(db,{view:'overview',book:'adaptive'});
  for(const k of keysOf(fx('overview')))expect(out).toHaveProperty(k);
  expect(out).toMatchObject({book:'adaptive',namespace:'adaptive_v1',evidence:'live_shadow',isArchive:false});
  expect(out.totals).toMatchObject({closedTrades:2,openPositions:1,realized:150,pendingSignals:0});
  expect(out.closedStats).toMatchObject({count:2,winRate:50,matchedClosures:2});
  expect(out.performance).toHaveLength(17);
  expect(out.performance.find(p=>p.strategy===101)).toMatchObject({closedTrades:1,winRate:100,realized:200,openPositions:0});
  expect(out.performance.find(p=>p.strategy===205)).toMatchObject({closedTrades:0,openPositions:1});
  expect(out.positions[0]).toMatchObject({strategy:205,symbol:'TCS-EQ',mark_price:null,unrealized_pnl:null});
  // Real shadow equity from adaptive_candidate_daily (101+205 latest),
  // per-strategy equity, factual available status — no capped ledger.
  expect(out.cappedLedger).toBeNull();
  expect(out.shadow).toMatchObject({shadowStatus:'available',emptyReason:null,equity_paise:102000000,equity:1020000,open_positions:1,closed_trades:2,latest_trade_date:'2026-12-17'});
  expect(out.shadowStatus).toBe('available');expect(out.emptyReason).toBeNull();
  expect(out.totals.equity).toBe(1020000);
  expect(out.performance.find(p=>p.strategy===101)).toMatchObject({equityPaise:52000000,netPnlPaise:20000,tradeDate:'2026-12-17'});
  expect(out.performance.find(p=>p.strategy===102).equityPaise).toBeNull();
  expect(seen.length).toBeLessThanOrEqual(3);expect(rowsRead).toBeLessThanOrEqual(5000);
  const replay=await capture(db,{view:'overview',book:'adaptive',evidence:'replay'});
  expect(replay.out.evidence).toBe('replay');
  expect(replay.out.totals).toMatchObject({closedTrades:1,openPositions:1,realized:500});
 });
 it('analytics: fixture keys, 17 strategy rows, honest nulls',async()=>{
  const db=await fixture();const {out,seen,rowsRead}=await capture(db,{view:'analytics',book:'adaptive'});
  for(const k of keysOf(fx('analytics')))expect(out).toHaveProperty(k);
  expect(out.strategies).toHaveLength(17);
  expect(out.totals).toMatchObject({closed_trades:2,wins:1,open_positions:1,gross_paise:15000,win_rate:50,missing_marks:1});
  expect(out.gross_realized_paise).toBe(15000);expect(out.net_unrealized_accrued_paise).toBeNull();
  expect(out.eods).toHaveLength(1);expect(out.eods[0]).toMatchObject({day:'2026-12-17',equity_paise:102000000,daily_gross_paise:null});expect(out.funded_capital).toBeNull();
  expect(seen.length).toBeLessThanOrEqual(3);expect(rowsRead).toBeLessThanOrEqual(5000);
 });
 it('positions + trades: page shape, strategy filter, evidence split',async()=>{
  const db=await fixture();
  const pos=await capture(db,{view:'positions',book:'adaptive',strategy:'205'});
  for(const k of keysOf(fx('positions')))expect(pos.out).toHaveProperty(k);
  expect(pos.out.total).toBe(1);expect(pos.out.rows[0]).toMatchObject({strategy:205,symbol:'TCS-EQ',qty:10,entry_price:3000,mark_price:null,mark_state:'missing',exit_plan:null});
  expect(pos.seen.length).toBeLessThanOrEqual(3);
  const tr=await capture(db,{view:'trades',book:'adaptive'});
  for(const k of keysOf(fx('trades')))expect(tr.out).toHaveProperty(k);
  expect(tr.out.total).toBe(2);expect(tr.out.rows.map(r=>r.strategy).sort()).toEqual([101,102]);
  expect(tr.out.rows.find(r=>r.strategy===101)).toMatchObject({entry_price:100,exit_price:120,realized_pnl:200,net_pnl_paise:20000,charges_paise:null,entry_matched:true});
  expect(tr.seen.length).toBeLessThanOrEqual(3);expect(tr.rowsRead).toBeLessThanOrEqual(5000);
  const replay=await capture(db,{view:'trades',book:'adaptive',evidence:'replay'});
  expect(replay.out.total).toBe(1);expect(replay.out.rows[0].net_pnl_paise).toBe(50000);
 });
 it('every other dashboard view is explicit N/A with zero statements',async()=>{
  const db=await fixture();
  expect(ADAPTIVE_VIEWS).toEqual(expect.arrayContaining(['overview','analytics','positions','trades']));
  for(const view of ADAPTIVE_NA_VIEWS){
   const {out,seen}=await capture(db,{view,book:'adaptive',...(view==='qualifiers'?{strategy:'101'}:{}),...(view==='history'?{symbol:'TCS-EQ'}:{}),...(view==='history-batch'?{symbols:'TCS-EQ'}:{})});
   expect(out,view).toMatchObject({not_applicable:true,reason:NOT_APPLICABLE_REASON,book:'adaptive',evidence:'live_shadow',view});
   expect(NOT_APPLICABLE_REASON).toBe(fx('not-applicable').reason);
   expect(seen,view).toHaveLength(0);
  }
 });
 it('missing adaptive tables read as empty, never an error or invented rows',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'atlas-adaptive-empty-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
  const {out}=await capture(db,{view:'overview',book:'adaptive'});
  expect(out.totals).toMatchObject({closedTrades:0,openPositions:0,realized:0});
  expect(out.performance).toHaveLength(17);
  // Factual empty state, never a bare capped-ledger N/A.
  expect(out.shadowStatus).toBe('empty');
  expect(out.emptyReason).toMatch(/No adaptive shadow rows yet/);
  expect(out.shadow).toMatchObject({shadowStatus:'empty',equity_paise:null,equity:null,latest_trade_date:null});
 });
});

describe('regime view (C3)',()=>{
 it('last 60 rows newest first, exact shape, 10-min TTL cache',async()=>{
  const db=await fixture();
  const first=await capture(db,{view:'regime'});
  expect(first.out).toEqual(fx('regime'));
  expect(first.seen).toHaveLength(1);expect(first.seen[0].sql).toMatch(/LIMIT 60/);
  expect(REGIME_TTL_MS).toBe(600000);
  const second=await capture(db,{view:'regime'},new Date('2026-12-17T10:05:00Z'));
  expect(second.seen).toHaveLength(0);expect(second.out).toEqual(fx('regime'));
  const third=await capture(db,{view:'regime'},new Date('2026-12-17T10:11:00Z'));
  expect(third.seen).toHaveLength(1);
 });
 it('missing regime table is an honest empty rows list',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'atlas-regime-empty-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
  const {out}=await capture(db,{view:'regime'});
  expect(out).toEqual({rows:[]});
 });
});

describe('read budget: LIMITs, namespace, EXPLAIN SEARCH not SCAN',()=>{
 it('every adaptive/regime statement is SELECT-only, LIMITed, adaptive_v1 only',()=>{
  for(const [name,sql] of Object.entries({...ADAPTIVE_SQL,regime:REGIME_SQL})){
   expect(sql,name).toMatch(/^SELECT\s/i);expect(sql,name).toMatch(/LIMIT/i);
   expect(sql,name).not.toMatch(/paper_v2|paper_fills|paper_positions|paper_signals|INSERT|UPDATE|DELETE|CREATE/i);
  }
  for(const sql of Object.values(ADAPTIVE_SQL))expect(sql).toMatch(/namespace=\?/);
 });
 it('EXPLAIN shows SEARCH (PK seek), never SCAN, on the fixture',async()=>{
  const db=await fixture();
  const args={positionsRowsMarked:['adaptive_v1','shadow',null,null,null,null,25,0,25],overviewTrades:['adaptive_v1','shadow','adaptive_v1','shadow'],overviewPositions:['adaptive_v1','shadow',null,null,null,null,20,0],analyticsTrades:['adaptive_v1','shadow'],analyticsDaily:['adaptive_v1','shadow'],positionsCount:['adaptive_v1','shadow',null,null,null,null],positionsRows:['adaptive_v1','shadow',null,null,null,null,25,0],tradesCount:['adaptive_v1','shadow',null,null,null,null],tradesRows:['adaptive_v1','shadow',null,null,null,null,25,0]};
  for(const [name,sql] of Object.entries(ADAPTIVE_SQL)){
   const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+sql,args:args[name]})).rows.map(r=>String(r.detail)).join(' | ');
   expect(plan,name).toMatch(/SEARCH adaptive_candidate/);expect(plan,name).not.toMatch(/SCAN adaptive_candidate/);
  }
  const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+REGIME_SQL,args:['2026-12-17']})).rows.map(r=>String(r.detail)).join(' | ');
  expect(plan).toMatch(/SEARCH market_regime_daily/);expect(plan).not.toMatch(/SCAN market_regime_daily/);
 });
 it('automation adaptive summary LIMIT is registry-sized (max 32), not 9',()=>{
  const src=readFileSync(process.cwd()+'/server/automation-read.mjs','utf8');
  expect(src).not.toMatch(/LIMIT 9\b/);expect(src).toMatch(/ADAPTIVE_REGISTRY_LIMIT/);
 });
});

describe('dashboard_daily_summary dispatch (S4 reader wiring)',()=>{
 it('summary hit serves the stored payload; evidence mismatch falls back live',async()=>{
  const db=await fixture();
  const payload={...fx('overview'),totals:{...fx('overview').totals,closedTrades:99}};
  await db.execute({sql:'INSERT INTO dashboard_daily_summary VALUES(?,?,?,?,?)',args:['adaptive','overview','2026-12-17',JSON.stringify(payload),'2026-12-17T12:30:00Z']});
  const hit=await capture(db,{view:'overview',book:'adaptive'});
  expect(hit.out.totals.closedTrades).toBe(99);expect(hit.out.source).toBe('summary');
  expect(hit.seen).toHaveLength(1);
  const miss=await capture(db,{view:'overview',book:'adaptive',evidence:'replay'});
  expect(miss.out.totals.closedTrades).toBe(1);expect(miss.out.source).toBe('live');
  expect(miss.seen.length).toBeLessThanOrEqual(3);
 });
});

// Owner decision 1 Jan 2027: unrealized P&L from the latest stored daily close.
describe('adaptive marks from the latest stored daily close',()=>{
 const withBars=async db=>{
  for(const [d,c] of [['2026-12-15',2900],['2026-12-16',3100],['2026-12-17',3300]])await db.execute({sql:'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close) VALUES(?,?,?,?,?,?)',args:[d,'TCS-EQ',c,c,c,c]});};
 it('overview: marks open positions at the latest daily close and labels it',async()=>{
  const db=await fixture();await withBars(db);
  const {out,seen}=await capture(db,{view:'overview',book:'adaptive'});
  expect(out.positions[0]).toMatchObject({symbol:'TCS-EQ',mark_price:3300,mark_date:'2026-12-17',mark_basis:'daily_close',mark_state:'daily_close',unrealized_pnl:3000});
  expect(out.positions[0].mark_basis_label).toMatch(/daily close/i);
  expect(out.totals).toMatchObject({unrealized:3000,total:3150,missingMarks:0});
  expect(seen.filter(s=>/FROM daily_ohlcv/.test(s.sql)).length).toBe(1);
  expect(seen.length).toBeLessThanOrEqual(3);
 });
 it('positions: same daily-close mark',async()=>{
  const db=await fixture();await withBars(db);
  const pos=await capture(db,{view:'positions',book:'adaptive',strategy:'205'});
  expect(pos.out.rows[0]).toMatchObject({mark_price:3300,mark_date:'2026-12-17',unrealized_pnl:3000});
  expect(pos.seen.length).toBeLessThanOrEqual(3);
 });
 it('no stored close: mark stays missing and unrealized stays null',async()=>{
  const db=await fixture();await withBars(db);
  await db.execute("DELETE FROM daily_ohlcv");
  const {out}=await capture(db,{view:'overview',book:'adaptive'});
  expect(out.positions[0]).toMatchObject({mark_price:null,mark_state:'missing',unrealized_pnl:null});
  expect(out.totals.unrealized).toBeNull();
 });
});
