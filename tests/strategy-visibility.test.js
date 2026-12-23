// @vitest-environment node
// 2026-12-23 "18 strategy are not working" visibility fixes:
// (1) Strategy Tester prefilter ready check derived from config/universe
//     after D12 exclusions (no hard-coded 751/749 in production code);
// (2) adaptive paper fills (adaptive_paper_v1 / mode paper) readable as
//     evidence=live_paper, never summed with shadow/replay, paper_v2
//     untouched. Local SQLite only, no Turso, no live writes.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions} from '../server/data.mjs';
import {expectedPrefilterTotal} from '../server/automation-read.mjs';
import instruments from '../server/instruments.json' with {type:'json'};
import auditExclusions from '../automation/paper-trading/prefilter_exclusions.json' with {type:'json'};
import d12 from '../automation/paper-trading/symbol_series_overrides.json' with {type:'json'};
import inputPolicy from '../automation/paper-trading/session_input_policy.json' with {type:'json'};

const clients=[];afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});});
const baseSymbol=s=>s.replace(/-(EQ|BE|BZ|SM|ST)$/,'');
function expectedSymbols(asOf,held=new Set()){
 const d12Bases=new Set([
  ...d12.excluded.filter(e=>e.effective_from<=asOf).map(e=>e.symbol),
  ...d12.quote_symbol_overrides.filter(e=>e.effective_from<=asOf&&e.block_new_entries).map(e=>e.symbol),
 ]);
 return [...new Set([...Object.keys(instruments),...auditExclusions.map(r=>r.symbol)])]
  .filter(s=>!(d12Bases.has(baseSymbol(s))&&!held.has(s)));
}

describe('prefilter expected total is derived, not hard-coded',()=>{
 it('after D12 effective date: universe + audit exclusions - D12 expected-excluded',()=>{
  const r=expectedPrefilterTotal({asOf:'2026-12-23',heldSymbols:[]});
  expect(r.original_universe).toBe(Object.keys(instruments).length+auditExclusions.length);
  expect(r.excluded_audit).toBe(auditExclusions.length);
  expect(r.d12_expected_excluded.sort()).toEqual(['HINDWAREAP-EQ','RAYMOND-EQ']);
  expect(r.expected_total).toBe(r.original_universe-2);
  expect(r.expected_total).toBe(expectedSymbols('2026-12-23').length);
 });
 it('before D12 effective date nothing is subtracted (boundary)',()=>{
  const r=expectedPrefilterTotal({asOf:'2026-12-10',heldSymbols:[]});
  expect(r.d12_expected_excluded).toEqual([]);
  expect(r.expected_total).toBe(r.original_universe);
 });
 it('a held D12 symbol stays expected (exit evaluation), the other does not',()=>{
  const r=expectedPrefilterTotal({asOf:'2026-12-23',heldSymbols:['RAYMOND-EQ']});
  expect(r.d12_expected_excluded).toEqual(['HINDWAREAP-EQ']);
  expect(r.expected_total).toBe(r.original_universe-1);
 });
 it('malformed asOf fails closed instead of guessing a total',()=>{
  expect(()=>expectedPrefilterTotal({asOf:'23-12-2026',heldSymbols:[]})).toThrow();
  expect(()=>expectedPrefilterTotal({asOf:null,heldSymbols:[]})).toThrow();
 });
 it('production read path contains no hard-coded 749/751',()=>{
  const src=readFileSync(process.cwd()+'/server/automation-read.mjs','utf8');
  expect(src).not.toMatch(/\b749\b|\b751\b/);
 });
});

async function scanFixture({dropOne=false}={}){
 const dir=mkdtempSync(join(tmpdir(),'atlas-scan-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(`
 CREATE TABLE paper_scan_batches(namespace TEXT,bar_date TEXT,scanned_at TEXT,status TEXT,report_json TEXT);
 CREATE TABLE paper_qualifier_states(namespace TEXT,bar_date TEXT,strategy INTEGER,symbol TEXT,qualified INTEGER,checklist_json TEXT,plan_json TEXT,scanned_at TEXT);
 CREATE TABLE paper_prefilter_states(namespace TEXT,bar_date TEXT,symbol TEXT,policy_version TEXT,status TEXT,metrics_json TEXT,observed_at TEXT);
 CREATE TABLE paper_positions(namespace TEXT,strategy INTEGER,symbol TEXT,qty INTEGER);`);
 const scannedAt='2026-12-23T08:45:00+05:30';
 await db.execute({sql:'INSERT INTO paper_scan_batches VALUES(?,?,?,?,?)',args:['paper_v2','2026-12-22',scannedAt,'ok',JSON.stringify({input_validation:{policy:{version:inputPolicy.version}}})]});
 let symbols=expectedSymbols('2026-12-23');
 if(dropOne)symbols=symbols.filter(s=>s!=='TCS-EQ');
 await db.batch(symbols.map(s=>({sql:'INSERT INTO paper_prefilter_states VALUES(?,?,?,?,?,?,?)',args:['paper_v2','2026-12-22',s,'beta_momentum_v1',s==='RELIANCE-EQ'?'PASS':'FAIL','{}',scannedAt]})),'write');
 await db.execute({sql:'INSERT INTO paper_qualifier_states VALUES(?,?,?,?,?,?,?,?)',args:['paper_v2','2026-12-22',1,'RELIANCE-EQ',1,JSON.stringify({input_policy:{version:inputPolicy.version}}),'{}',scannedAt]});
 const seen=[];const exec=async(sql,args)=>{const rows=(await db.execute({sql,args})).rows;seen.push({sql,args});return rows;};
 const out=await readDashboard(parseOptions({view:'scan'}),exec,new Date('2026-12-23T05:00:00Z'));
 return {out,seen};
}

describe('scan view ready check (Strategy Tester qualified counts)',()=>{
 it('complete D12-adjusted prefilter is ready and exposes qualified counts',async()=>{
  const {out,seen}=await scanFixture();
  expect(out.prefilter.ready).toBe(true);
  expect(out.prefilter.total).toBe(out.prefilter.expected_total);
  expect(out.prefilter.d12_expected_excluded.sort()).toEqual(['HINDWAREAP-EQ','RAYMOND-EQ']);
  expect(out.counts.find(c=>Number(c.strategy)===1).qualified).toBe(1);
  expect(out.stocks.map(s=>s.symbol)).toEqual(['RELIANCE-EQ']);
  expect(out.originalUniverse).toBe(Object.keys(instruments).length+auditExclusions.length);
  expect(out.excludedAudit).toBe(auditExclusions.length);
  for(const {sql} of seen)expect(sql).toMatch(/^SELECT\s/i);
 });
 it('one missing prefilter row stays not-ready and holds counts at zero (error path)',async()=>{
  const {out}=await scanFixture({dropOne:true});
  expect(out.prefilter.ready).toBe(false);
  expect(out.prefilter.total).toBe(out.prefilter.expected_total-1);
  expect(out.counts.every(c=>Number(c.qualified)===0)).toBe(true);
  expect(out.stocks).toEqual([]);
 });
});

async function adaptiveFixture(){
 const dir=mkdtempSync(join(tmpdir(),'atlas-paper-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(`
 CREATE TABLE adaptive_candidate_daily(namespace TEXT NOT NULL,strategy INTEGER NOT NULL,trade_date TEXT NOT NULL,equity_paise INTEGER NOT NULL,mode TEXT NOT NULL,simulated INTEGER NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,strategy,trade_date));
 CREATE TABLE adaptive_candidate_trades(namespace TEXT NOT NULL,strategy INTEGER NOT NULL,symbol TEXT NOT NULL,entry_date TEXT NOT NULL,exit_date TEXT,qty INTEGER NOT NULL,entry_price REAL NOT NULL,exit_price REAL,net_pnl_paise INTEGER,mode TEXT NOT NULL,simulated INTEGER NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,strategy,symbol,entry_date));
 CREATE TABLE dashboard_daily_summary(book TEXT NOT NULL,view TEXT NOT NULL,trade_date TEXT NOT NULL,payload_json TEXT NOT NULL,computed_at TEXT NOT NULL,PRIMARY KEY(book,view,trade_date));`);
 const t=(ns,strategy,symbol,entry,exit,qty,ep,xp,pnl,mode)=>({sql:'INSERT INTO adaptive_candidate_trades VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',args:[ns,strategy,symbol,entry,exit,qty,ep,xp,pnl,mode,1,'2026-12-23T03:46:00Z']});
 await db.batch([
  // Today's simulated adaptive paper fills (the invisible ones).
  t('adaptive_paper_v1',101,'ENGINERSIN-EQ','2026-12-23',null,45,328.70,null,0,'paper'),
  t('adaptive_paper_v1',102,'PAISALO-EQ','2026-12-23',null,212,70.67,null,0,'paper'),
  t('adaptive_paper_v1',103,'ENGINERSIN-EQ','2026-12-23',null,45,328.70,null,0,'paper'),
  // Shadow + replay evidence must never be summed into live_paper.
  t('adaptive_v1',101,'ABB-EQ','2026-12-01','2026-12-08',10,100,120,20000,'shadow'),
  t('adaptive_v1',201,'INFY-EQ','2025-02-03',null,5,1500,null,null,'replay'),
  // Wrong mode / wrong namespace decoys must not leak in.
  t('adaptive_paper_v1',104,'TCS-EQ','2026-12-23',null,1,3000,null,0,'shadow'),
  t('paper_v2',105,'TCS-EQ','2026-12-23',null,1,3000,null,0,'paper'),
 ],'write');
 return db;
}
async function capture(db,query,now=new Date('2026-12-23T05:00:00Z')){
 const seen=[];let rowsRead=0;
 const exec=async(sql,args)=>{const rows=(await db.execute({sql,args})).rows;seen.push({sql,args});rowsRead+=rows.length;return rows;};
 const out=await readDashboard(parseOptions(query),exec,now);
 return {seen,rowsRead,out};
}

describe('adaptive live_paper evidence (adaptive_paper_v1 / paper)',()=>{
 it('parseOptions accepts live_paper only for the adaptive book',()=>{
  expect(parseOptions({view:'overview',book:'adaptive',evidence:'live_paper'}).evidence).toBe('live_paper');
  expect(()=>parseOptions({view:'overview',book:'paper_v2',evidence:'live_paper'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'overview',book:'adaptive',evidence:'paper'})).toThrow('BAD_REQUEST');
 });
 it('overview shows today\'s 3 paper fills, shadow/replay/decoys excluded',async()=>{
  const db=await adaptiveFixture();
  const {out,seen,rowsRead}=await capture(db,{view:'overview',book:'adaptive',evidence:'live_paper'});
  expect(out).toMatchObject({book:'adaptive',namespace:'adaptive_paper_v1',evidence:'live_paper'});
  expect(out.totals).toMatchObject({openPositions:3,closedTrades:0});
  expect(out.positions.map(p=>[p.strategy,p.symbol,p.qty,p.entry_price])).toEqual([
   [101,'ENGINERSIN-EQ',45,328.7],[102,'PAISALO-EQ',212,70.67],[103,'ENGINERSIN-EQ',45,328.7]]);
  expect(out.performance).toHaveLength(17);
  expect(out.performance.find(p=>p.strategy===101).openPositions).toBe(1);
  expect(out.performance.find(p=>p.strategy===104).openPositions).toBe(0);
  expect(out.performance.find(p=>p.strategy===201).openPositions).toBe(0);
  expect(out.recentFills.map(f=>[f.strategy,f.symbol,f.qty,f.price])).toEqual([
   [101,'ENGINERSIN-EQ',45,328.7],[102,'PAISALO-EQ',212,70.67],[103,'ENGINERSIN-EQ',45,328.7]]);
  // Bounded reads: summary probe + 2 statements, small row count.
  expect(seen.length).toBeLessThanOrEqual(3);expect(rowsRead).toBeLessThanOrEqual(100);
  for(const {sql} of seen){expect(sql).toMatch(/^SELECT\s/i);expect(sql).toMatch(/LIMIT/i);}
 });
 it('shadow and replay reads are unchanged by the paper rows',async()=>{
  const db=await adaptiveFixture();
  const shadow=await capture(db,{view:'overview',book:'adaptive',evidence:'live_shadow'});
  expect(shadow.out).toMatchObject({namespace:'adaptive_v1',evidence:'live_shadow'});
  expect(shadow.out.totals).toMatchObject({closedTrades:1,openPositions:0});
  const replay=await capture(db,{view:'overview',book:'adaptive',evidence:'replay'});
  expect(replay.out.totals).toMatchObject({closedTrades:0,openPositions:1});
 });
 it('positions + analytics views read the paper book bounded',async()=>{
  const db=await adaptiveFixture();
  const pos=await capture(db,{view:'positions',book:'adaptive',evidence:'live_paper'});
  expect(pos.out.total).toBe(3);
  expect(pos.out.rows.map(r=>r.strategy)).toEqual([101,102,103]);
  const ana=await capture(db,{view:'analytics',book:'adaptive',evidence:'live_paper'});
  expect(ana.out.strategies).toHaveLength(17);
  expect(ana.out.totals.open_positions).toBe(3);
  expect(ana.seen.length).toBeLessThanOrEqual(3);
 });
 it('empty paper book is an honest empty state, not shadow data',async()=>{
  const dir=mkdtempSync(join(tmpdir(),'atlas-paper-empty-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
  const {out}=await capture(db,{view:'overview',book:'adaptive',evidence:'live_paper'});
  expect(out.totals).toMatchObject({openPositions:0,closedTrades:0});
  expect(out.positions).toEqual([]);
  expect(out.emptyReason).toMatch(/paper/i);
 });
});
