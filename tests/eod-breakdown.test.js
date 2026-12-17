// @vitest-environment node
// EOD breakdown Part 2: read-only endpoint, exact paise reconciliation,
// archive reconstruction, Top Picks filtering, cache and read budget.
// Isolated local libSQL file only; never Turso/production.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest';
import {readDashboard,parseOptions,resetCoverageCountsCache} from '../server/data.mjs';
import {createHandler,resetDashboardCache,VIEW_TTL_MS} from '../api/dashboard.js';
import {rankStrategies,rankStocks,readEodBreakdown} from '../server/eod-breakdown.mjs';

const clients=[];
afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});vi.useRealTimers();});
beforeEach(()=>{resetCoverageCountsCache();resetDashboardCache();});
const schemaSql=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8');
const pickLines=schemaSql.split('\n').filter(l=>/CREATE (TABLE|INDEX) IF NOT EXISTS paper_top_picks/.test(l)).join('\n');
const extraLines=schemaSql.split('\n').filter(l=>/CREATE TABLE IF NOT EXISTS (paper_fill_costs|paper_eod|bhavcopy_series_archive|paper_charge_policies|paper_dp_debits|paper_entry_cohorts|paper_monitor_health|paper_outages)\(/.test(l)).join('\n');
const now=new Date('2026-12-14T10:00:00+05:30');

async function fixture({picks=true}={}){
 const dir=mkdtempSync(join(tmpdir(),'atlas-eod-breakdown-'));
 const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));
 await db.executeMultiple(extraLines);
 await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 if(picks)await db.executeMultiple(pickLines);
 return db;
}
const execOf=(db,seen)=>async(sql,args)=>{seen?.push({sql,args});return (await db.execute({sql,args})).rows;};
const read=(db,q,seen)=>readDashboard(parseOptions(q),execOf(db,seen),now);
const fill=(db,id,signal,strategy,symbol,side,qty,price,day,pnl=0)=>db.execute({sql:'INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[id,'paper_v2',signal,strategy,symbol,side,qty,price,day+'T09:20:00+05:30',day+'T09:20:00+05:30','daily_entry',pnl,side==='BUY'?-price*qty:price*qty]});
const cost=(db,fillId,strategy,symbol,side,day,total)=>db.execute({sql:'INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',fillId,day,strategy,symbol,'INE000000000',side,100000,'FIXTURE',JSON.stringify({total}),total,day+'T09:20:00+05:30',side==='BUY'?-100000:100000,(side==='BUY'?-100000:100000)-total]});
const obs=(strategy,symbol,qty,entry,mark,source='last accepted fresh FYERS_QUOTES; not official closing price')=>({strategy,symbol,mark_at:'2026-12-11T15:29:00+05:30',source,qty,entry_at:'2026-12-08T09:20:00+05:30',entry_price:entry,entry_paise:Math.round(entry*100),mark_price:mark,mark_paise:mark===null?null:Math.round(mark*100),unrealized_paise:mark===null?null:(Math.round(mark*100)-Math.round(entry*100))*qty});
const oldObs=(strategy,symbol,source='NSE_BHAVCOPY_UDIFF')=>({strategy,symbol,mark_at:'2026-12-11T15:30:00+05:30',source});
const by=(gross,costPaise,net)=>({gross_paise:gross,accrued_cost_paise:costPaise,net_accrued_paise:net});
function report({byStrategy={},observations=[],daily=null,total=null,baselineDay='2026-12-10',known=true,complete=true,missing=[],costComplete=true,official=false}={}){
 return {by_strategy:byStrategy,mark_observations:observations,daily_net_accrued_paise:daily,net_total_accrued_paise:total,
  daily_baseline_day:baselineDay,daily_baseline_known:known,closing_valuation_complete:complete,
  missing_marks:missing,cost_coverage_complete:costComplete,official_close:official,
  mark_basis:official?'official_close_revaluation':null,revaluation:official};
}
const eod=(db,day,rep)=>db.execute({sql:'INSERT INTO paper_eod(namespace,day,as_of,report_json) VALUES(?,?,?,?)',args:['paper_v2',day,day+'T16:10:00+05:30',JSON.stringify(rep)]});
const pick=(db,strategy,rank,state,symbol,sid,bar='2026-12-09')=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',bar,strategy,rank,state,rank===1?'TOP_PICK':'BACKUP',symbol,sid,80,0,'{}',3,3,0,'[]',100,150,0,15000,'top_pick_v1',bar+'T16:00:00+05:30',bar+'T16:00:00+05:30']});
const archive=(db,day,symbol,close)=>db.execute({sql:'INSERT INTO bhavcopy_series_archive(trade_date,symbol,series,open,high,low,close,volume,turnover,isin,source,data_hash,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[day,symbol,'EQ',close,close,close,close,1000,100000,'INE000000000','NSE_BHAVCOPY_UDIFF','fixture',day+'T18:00:00+05:30']});

// Standard exact fixture. Baseline 2026-12-10 total 11700p; day 2026-12-11
// total 25950p; daily 14250p. S1 daily 12400p, S2 daily 1850p.
async function seedStandard(db,over={}){
 await fill(db,1,'sig-aaa',1,'AAA-EQ','BUY',10,100,'2026-12-08');
 await fill(db,2,'sig-ccc',2,'CCC-EQ','BUY',2,200,'2026-12-08');
 await fill(db,3,'sig-bbb',1,'BBB-EQ','BUY',5,50,'2026-12-11');
 await fill(db,4,'sig-ccc-sell',2,'CCC-EQ','SELL',2,220,'2026-12-11',40);
 await cost(db,1,1,'AAA-EQ','BUY','2026-12-08',100);
 await cost(db,2,2,'CCC-EQ','BUY','2026-12-08',200);
 await cost(db,3,1,'BBB-EQ','BUY','2026-12-11',100);
 await cost(db,4,2,'CCC-EQ','SELL','2026-12-11',150);
 const baseObs=over.baseObs??[obs(1,'AAA-EQ',10,100,110),obs(2,'CCC-EQ',2,200,210)];
 const dayObs=over.dayObs??[obs(1,'AAA-EQ',10,100,120),obs(1,'BBB-EQ',5,50,55)];
 await eod(db,'2026-12-10',report({byStrategy:over.baseBy??{1:by(10000,100,9900),2:by(2000,200,1800)},observations:baseObs,total:over.baseTotal??11700,baselineDay:'2026-12-09',...(over.baseReport??{})}));
 await eod(db,'2026-12-11',report({byStrategy:over.dayBy??{1:by(22500,200,22300),2:by(4000,350,3650)},observations:dayObs,daily:over.daily===undefined?14250:over.daily,total:over.total===undefined?25950:over.total,...(over.dayReport??{})}));
 return db;
}
const strat=(r,n)=>r.strategies.find(s=>s.strategy===n);
const stock=(r,n,sym)=>strat(r,n).stocks.find(s=>s.symbol===sym);

describe('eod-breakdown option parsing',()=>{
 it('rejects_bad_day_and_params',()=>{
  const bad=[
   {view:'eod-breakdown'},
   {view:'eod-breakdown',day:'2026-2-3'},
   {view:'eod-breakdown',day:'2026-02-31'},
   {view:'eod-breakdown',day:'2026-13-01'},
   {view:'eod-breakdown',day:'2999-01-01'},
   {view:'eod-breakdown',day:'2026-10-31'},
   {view:'overview',day:'2026-12-11'},
   {view:'eod-breakdown',day:'2026-12-11',strategy:'1'},
   {view:'eod-breakdown',day:'2026-12-11',scope:'today'},
   {view:'eod-breakdown',day:'2026-12-11',page:'2'},
   {view:'eod-breakdown',day:'2026-12-11',limit:'50'},
   {view:'eod-breakdown',day:'2026-12-11',symbol:'AAA-EQ'},
   {view:'eod-breakdown',day:'2026-12-11',symbols:'AAA-EQ'},
   {view:'eod-breakdown',day:'2026-12-11',q:'AAA'},
   {view:'eod-breakdown',day:'2026-12-11',status:'filled'},
   {view:'eod-breakdown',day:'2026-12-11',kind:'scan'},
   {view:'eod-breakdown',day:'2026-12-11',accepted:'1'},
   {view:'eod-breakdown',day:'2026-12-11',bar_date:'2026-12-11'},
   {view:'eod-breakdown',day:'2026-12-11',book:'paper_v1'},
   {view:'eod-breakdown',day:'2026-12-11',book:'demo'},
   {view:'eod-breakdown',day:'2026-12-11',book:'garbage'},
   {view:'eod-breakdown',day:'2026-12-11',book:'live',extra:'1'},
  ];
  for(const q of bad)expect(()=>parseOptions(q),JSON.stringify(q)).toThrow('BAD_REQUEST');
 });
 it('accepts_live_alias_and_normalises',async()=>{
  const a=parseOptions({view:'eod-breakdown',day:'2026-12-11',book:'live'});
  const b=parseOptions({view:'eod-breakdown',day:'2026-12-11'});
  const c=parseOptions({view:'eod-breakdown',day:'2026-12-11',book:'paper_v2'});
  expect(a).toEqual(b);expect(b).toEqual(c);
  expect(a).toMatchObject({view:'eod-breakdown',book:'paper_v2',eod_day:'2026-12-11'});
  expect(a).not.toHaveProperty('day');
  // Same cache key: handler reader runs once across alias spellings.
  vi.useFakeTimers();vi.setSystemTime(new Date('2026-12-14T10:00:00+05:30'));
  let reads=0;const h=createHandler(async()=>({readAt:`r${++reads}`,available:true}));
  const res=()=>({headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}});
  const req=query=>({method:'GET',query,headers:{'x-forwarded-for':crypto.randomUUID()}});
  await h(req({view:'eod-breakdown',day:'2026-12-11',book:'live'}),res());
  await h(req({view:'eod-breakdown',day:'2026-12-11'}),res());
  const third=res();await h(req({view:'eod-breakdown',day:'2026-12-11',book:'paper_v2'}),third);
  expect(reads).toBe(1);expect(third.headers['Cache-Control']).toBe('public, s-maxage=600, stale-while-revalidate=300');
  const bad=res();await h(req({view:'eod-breakdown',day:'2026-02-31'}),bad);
  expect(bad.code).toBe(400);expect(bad.headers['Cache-Control']).toBe('no-store');
 });
 it('top_picks_without_day_is_list_mode',()=>{
  expect(parseOptions({view:'eod-breakdown',book:'top_picks'})).toMatchObject({view:'eod-breakdown',book:'top_picks'});
  expect(parseOptions({view:'eod-breakdown',book:'top_picks'})).not.toHaveProperty('eod_day');
  expect(parseOptions({view:'eod-breakdown',book:'top_picks',day:'2026-12-11'})).toMatchObject({eod_day:'2026-12-11'});
 });
 it('bad_params_rejected',()=>{
  expect(()=>parseOptions({view:'eod-breakdown',day:'2026-12-11',strategy:'2'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'eod-breakdown',book:'top_picks',limit:'100'})).toThrow('BAD_REQUEST');
 });
 it('archive_book_rejected',()=>{
  expect(()=>parseOptions({view:'eod-breakdown',day:'2026-11-12',book:'paper_v1'})).toThrow('BAD_REQUEST');
 });
});

describe('eod-breakdown live reconciliation',()=>{
 it('reconciles_daily_net_and_net_total_live',async()=>{
  const db=await seedStandard(await fixture());
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r).toMatchObject({available:true,mode:'day',day:'2026-12-11',book:'paper_v2',namespace:'paper_v2',isArchive:false});
  expect(r).not.toHaveProperty('filteredBook');
  expect(r.basis).toMatchObject({baseline_day:'2026-12-10',closing_valuation_complete:true,daily_baseline_known:true});
  expect(r.totals).toEqual({daily_net_paise:14250,net_total_paise:25950,stored_daily_net_paise:14250,stored_net_total_paise:25950,daily_reconciled:true,total_reconciled:true});
  expect(strat(r,1)).toMatchObject({daily_net_paise:12400,total_net_paise:22300,status:'reconciled',unattributed_daily_paise:null});
  expect(strat(r,2)).toMatchObject({daily_net_paise:1850,total_net_paise:3650,status:'reconciled'});
  expect(strat(r,3)).toMatchObject({daily_net_paise:0,total_net_paise:0,status:'no_activity',stocks:[]});
  expect(stock(r,1,'AAA-EQ')).toMatchObject({qty:10,entry_price:100,mark_price:120,state:'open',day_move_paise:10000,since_entry_paise:20000,status:'exact',mark_source:'stored'});
  expect(stock(r,1,'BBB-EQ')).toMatchObject({qty:5,entry_price:50,mark_price:55,state:'opened_today',day_move_paise:2400,since_entry_paise:2500,status:'exact'});
  expect(stock(r,2,'CCC-EQ')).toMatchObject({qty:2,entry_price:200,state:'closed_today',day_move_paise:1850,since_entry_paise:4000,status:'exact'});
  const stockSum=r.strategies.reduce((a,s)=>a+s.stocks.reduce((x,st)=>x+(st.day_move_paise??0),0)+(s.unattributed_daily_paise??0),0);
  expect(stockSum).toBe(14250);
  expect(r.strategies.reduce((a,s)=>a+s.daily_net_paise,0)).toBe(r.totals.stored_daily_net_paise);
  expect(r.strategies.reduce((a,s)=>a+s.total_net_paise,0)).toBe(r.totals.stored_net_total_paise);
  for(const s of r.strategies){expect(Number.isInteger(s.daily_net_paise)).toBe(true);for(const st of s.stocks)expect(Number.isInteger(st.day_move_paise)).toBe(true);}
 });
 it('ranking_order_strategies_and_stocks',async()=>{
  const ranked=rankStrategies([
   {strategy:3,daily_net_paise:null},{strategy:2,daily_net_paise:100},{strategy:1,daily_net_paise:100},
   {strategy:4,daily_net_paise:300},{strategy:5,daily_net_paise:-50}]);
  expect(ranked.map(s=>s.strategy)).toEqual([4,1,2,5,3]);
  const stocks=rankStocks([
   {symbol:'ZZZ-EQ',day_move_paise:null},{symbol:'BBB-EQ',day_move_paise:100},
   {symbol:'AAA-EQ',day_move_paise:100},{symbol:'CCC-EQ',day_move_paise:300}]);
  expect(stocks.map(s=>s.symbol)).toEqual(['CCC-EQ','AAA-EQ','BBB-EQ','ZZZ-EQ']);
  const db=await seedStandard(await fixture());
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r.strategies.map(s=>s.strategy)).toEqual([1,2,3,4,5,6,7]);
  expect(strat(r,1).stocks.map(s=>s.symbol)).toEqual(['AAA-EQ','BBB-EQ']);
 });
 it('null_mark_labelled_not_guessed',async()=>{
  const dayObs=[obs(1,'AAA-EQ',10,100,null),obs(1,'BBB-EQ',5,50,55)];
  const db=await seedStandard(await fixture(),{dayObs,dayReport:{missing:['AAA-EQ']}});
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  const aaa=stock(r,1,'AAA-EQ');
  expect(aaa.mark_price).toBeNull();expect(aaa.day_move_paise).toBeNull();expect(aaa.since_entry_paise).toBeNull();
  expect(aaa.status).toBe('marks_unavailable');expect(aaa.mark_source).toBeNull();
  expect(strat(r,1)).toMatchObject({status:'not_reconciled',unattributed_daily_paise:10000});
  expect(r.totals.daily_reconciled).toBe(true); // stored strategy sums still agree
  // Stored daily disagrees with strategy sums: book tag is false, numbers untouched.
  const db2=await seedStandard(await fixture(),{daily:14000});
  const r2=await read(db2,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r2.totals).toMatchObject({daily_net_paise:14000,stored_daily_net_paise:14000,daily_reconciled:false,total_reconciled:true});
 });
 it('no_baseline_gives_null_daily',async()=>{
  const db=await seedStandard(await fixture(),{dayReport:{baselineDay:'2026-12-09'}});
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r.totals.daily_net_paise).toBeNull();
  expect(r.totals.net_total_paise).toBe(25950);
  expect(strat(r,1).daily_net_paise).toBeNull();
  expect(strat(r,1).total_net_paise).toBe(22300);
  const db2=await seedStandard(await fixture(),{dayReport:{complete:false},daily:null});
  const r2=await read(db2,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r2.totals.daily_net_paise).toBeNull();
  expect(r2.totals.net_total_paise).toBe(25950);
  expect(strat(r2,1).daily_net_paise).toBeNull();
 });
 it('unknown_day_returns_no_eod',async()=>{
  const db=await seedStandard(await fixture());
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-12'});
  expect(r).toMatchObject({available:false,code:'NO_EOD',message:'No end-of-day snapshot for this day.'});
 });
 it('unsafe_integer_fails_closed',async()=>{
  const db=await seedStandard(await fixture(),{total:Number.MAX_SAFE_INTEGER+2});
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(r.available).toBe(false);
  expect(r.error?.code??r.code).toBe('PRECISION_UNAVAILABLE');
 });
});

describe('eod-breakdown archive reconstruction',()=>{
 async function seedArchive(db,{closeD=120,source='NSE_BHAVCOPY_UDIFF'}={}){
  await fill(db,1,'sig-aaa',1,'AAA-EQ','BUY',10,100,'2026-12-08');
  await cost(db,1,1,'AAA-EQ','BUY','2026-12-08',100);
  await archive(db,'2026-12-10','AAA-EQ',110);
  await archive(db,'2026-12-11','AAA-EQ',closeD);
  await eod(db,'2026-12-10',report({byStrategy:{1:by(10000,100,9900)},observations:[oldObs(1,'AAA-EQ',source)],total:9900,baselineDay:'2026-12-09',official:true}));
  await eod(db,'2026-12-11',report({byStrategy:{1:by(20000,100,19900)},observations:[oldObs(1,'AAA-EQ',source)],daily:10000,total:19900,official:true}));
  return db;
 }
 it('archive_reconstruction_exact',async()=>{
  const db=await seedArchive(await fixture());
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(strat(r,1)).toMatchObject({daily_net_paise:10000,total_net_paise:19900,status:'reconciled',unattributed_daily_paise:null});
  expect(stock(r,1,'AAA-EQ')).toMatchObject({qty:10,entry_price:100,mark_price:120,day_move_paise:10000,since_entry_paise:20000,status:'exact',mark_source:'bhavcopy_archive'});
  expect(r.totals).toMatchObject({daily_reconciled:true,total_reconciled:true});
 });
 it('archive_reconstruction_mismatch_labelled',async()=>{
  const db=await seedArchive(await fixture(),{closeD:120.01});
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(strat(r,1).status).toBe('not_reconciled');
  expect(strat(r,1).unattributed_daily_paise).toBe(10000);
  const aaa=stock(r,1,'AAA-EQ');
  expect(aaa.status).toBe('marks_unavailable');
  expect(aaa.day_move_paise).toBeNull();expect(aaa.mark_price).toBeNull();expect(aaa.since_entry_paise).toBeNull();
 });
 it('fyers_sourced_old_mark_unavailable',async()=>{
  const db=await seedArchive(await fixture(),{source:'last accepted fresh FYERS_QUOTES; not official closing price'});
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(strat(r,1)).toMatchObject({status:'not_reconciled',unattributed_daily_paise:10000});
  expect(stock(r,1,'AAA-EQ')).toMatchObject({status:'marks_unavailable',day_move_paise:null,mark_price:null,mark_source:null});
 });
});

describe('eod-breakdown top picks',()=>{
 async function seedTop(db){
  await seedStandard(db);
  // Extra non-pick / rank-2 / provisional activity on the day.
  await fill(db,5,'sig-ddd',3,'DDD-EQ','BUY',4,25,'2026-12-11');
  await cost(db,5,3,'DDD-EQ','BUY','2026-12-11',40);
  await pick(db,1,1,'FINAL','AAA-EQ','sig-aaa');
  await pick(db,1,2,'FINAL','BBB-EQ','sig-bbb');
  await pick(db,2,1,'FINAL','CCC-EQ','sig-ccc');
  await pick(db,3,1,'PROVISIONAL','DDD-EQ','sig-ddd');
  return db;
 }
 it('top_picks_filters_final_rank1_only',async()=>{
  const db=await seedTop(await fixture());
  const r=await read(db,{view:'eod-breakdown',day:'2026-12-11',book:'top_picks'});
  expect(r).toMatchObject({available:true,mode:'day',book:'top_picks',filteredBook:'top_picks',namespace:'paper_v2'});
  expect(r.totals).toMatchObject({daily_net_paise:11850,net_total_paise:23550,stored_daily_net_paise:null,stored_net_total_paise:null,daily_reconciled:null,total_reconciled:null});
  expect(strat(r,1)).toMatchObject({daily_net_paise:10000,total_net_paise:19900,status:'reconciled'});
  expect(strat(r,1).stocks.map(s=>s.symbol)).toEqual(['AAA-EQ']);
  expect(strat(r,2)).toMatchObject({daily_net_paise:1850,total_net_paise:3650,status:'reconciled'});
  expect(strat(r,3)).toMatchObject({daily_net_paise:0,total_net_paise:0,status:'no_activity',stocks:[]});
  const allSymbols=r.strategies.flatMap(s=>s.stocks.map(st=>st.symbol));
  expect(allSymbols).not.toContain('BBB-EQ');expect(allSymbols).not.toContain('DDD-EQ');
  // Internal sums hold exactly.
  expect(r.strategies.reduce((a,s)=>a+s.daily_net_paise,0)).toBe(r.totals.daily_net_paise);
  expect(r.strategies.reduce((a,s)=>a+s.total_net_paise,0)).toBe(r.totals.net_total_paise);
  // Live for the same day still contains every stock.
  const live=await read(db,{view:'eod-breakdown',day:'2026-12-11'});
  expect(live.strategies.flatMap(s=>s.stocks.map(st=>st.symbol))).toContain('BBB-EQ');
 });
 it('top_picks_days_list_mode',async()=>{
  const db=await seedTop(await fixture());
  await eod(db,'2026-12-08',report({total:0,baselineDay:null,known:true}));
  const r=await read(db,{view:'eod-breakdown',book:'top_picks'});
  expect(r).toMatchObject({available:true,mode:'days',book:'top_picks',filteredBook:'top_picks'});
  expect(r.days.map(d=>d.day)).toEqual(['2026-12-11','2026-12-10']);
  expect(r.rows_read).toBeLessThanOrEqual(62);
 });
 it('top_picks_missing_table_is_empty_not_500',async()=>{
  const db=await seedStandard(await fixture({picks:false}));
  const day=await read(db,{view:'eod-breakdown',day:'2026-12-11',book:'top_picks'});
  expect(day.available).toBe(true);expect(day.strategies).toEqual([]);
  const days=await read(db,{view:'eod-breakdown',book:'top_picks'});
  expect(days).toMatchObject({available:true,mode:'days',days:[]});
 });
});

describe('eod-breakdown cache and read budget',()=>{
 it('cache_hit_costs_zero_reads',async()=>{
  const db=await seedStandard(await fixture());
  vi.useFakeTimers();vi.setSystemTime(new Date('2026-12-14T10:00:00+05:30'));
  let execCalls=0;
  const reader=options=>readDashboard(options,async(sql,args)=>{execCalls++;return (await db.execute({sql,args})).rows;},new Date());
  const h=createHandler(reader);
  const res=()=>({headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}});
  const req=query=>({method:'GET',query,headers:{'x-forwarded-for':crypto.randomUUID()}});
  expect(VIEW_TTL_MS['eod-breakdown']).toBe(600000);
  const first=res();await h(req({view:'eod-breakdown',day:'2026-12-11'}),first);
  expect(first.code).toBe(200);expect(first.body.available).toBe(true);
  expect(first.headers['Cache-Control']).toBe('public, s-maxage=600, stale-while-revalidate=300');
  const afterFirst=execCalls;expect(afterFirst).toBeGreaterThan(0);
  const second=res();await h(req({view:'eod-breakdown',day:'2026-12-11'}),second);
  expect(execCalls).toBe(afterFirst); // cache hit: zero executor calls
  vi.setSystemTime(new Date('2026-12-14T10:00:00+05:30').getTime()+VIEW_TTL_MS['eod-breakdown']+1000);
  await h(req({view:'eod-breakdown',day:'2026-12-11'}),res());
  expect(execCalls).toBeGreaterThan(afterFirst);
  const afterExpiry=execCalls;
  await h(req({view:'eod-breakdown',day:'2026-12-11',refresh:'1'}),res());
  expect(execCalls).toBeGreaterThan(afterExpiry); // refresh bypasses
  // NO_EOD unavailable is not cached and answers no-store.
  const noEod1=res();await h(req({view:'eod-breakdown',day:'2026-12-12'}),noEod1);
  expect(noEod1.body).toMatchObject({available:false,code:'NO_EOD'});
  expect(noEod1.headers['Cache-Control']).toBe('no-store');
  const afterNoEod=execCalls;
  await h(req({view:'eod-breakdown',day:'2026-12-12'}),res());
  expect(execCalls).toBeGreaterThan(afterNoEod);
  // A thrown read error is not cached either.
  resetDashboardCache();let throws=0;
  const flaky=createHandler(async()=>{throws++;if(throws===1)throw new Error('boom');return {available:true,readAt:'ok'};});
  const errRes=res();await flaky(req({view:'eod-breakdown',day:'2026-12-11'}),errRes);
  expect(errRes.code).toBe(503);expect(errRes.headers['Cache-Control']).toBe('no-store');
  const okRes=res();await flaky(req({view:'eod-breakdown',day:'2026-12-11'}),okRes);
  expect(throws).toBe(2);expect(okRes.code).toBe(200);
 });
 it('per_click_read_budget',async()=>{
  const db=await seedStandard(await fixture());
  const seen=[];const r=await read(db,{view:'eod-breakdown',day:'2026-12-11'},seen);
  expect(r.rows_read).toBeLessThanOrEqual(250);
  expect(r.rows_read).toBe(6); // 2 EOD + 2 window fills + 2 cost rows
  for(const q of seen){
   expect(q.sql).toMatch(/^SELECT\s/i);
   expect(q.sql).toMatch(/namespace|trade_date/);
  }
  // History day (old-format marks) stays under the 4000 ceiling.
  const db2=await fixture();
  await fill(db2,1,'sig-aaa',1,'AAA-EQ','BUY',10,100,'2026-12-08');
  await cost(db2,1,1,'AAA-EQ','BUY','2026-12-08',100);
  await archive(db2,'2026-12-10','AAA-EQ',110);await archive(db2,'2026-12-11','AAA-EQ',120);
  await eod(db2,'2026-12-10',report({byStrategy:{1:by(10000,100,9900)},observations:[oldObs(1,'AAA-EQ')],total:9900,baselineDay:'2026-12-09',official:true}));
  await eod(db2,'2026-12-11',report({byStrategy:{1:by(20000,100,19900)},observations:[oldObs(1,'AAA-EQ')],daily:10000,total:19900,official:true}));
  const seen2=[];const r2=await read(db2,{view:'eod-breakdown',day:'2026-12-11'},seen2);
  expect(r2.rows_read).toBeLessThanOrEqual(4000);
  for(const q of seen2){expect(q.sql).toMatch(/^SELECT\s/i);expect(q.sql).toMatch(/namespace|trade_date/);}
 });
 it('other_views_unchanged_zero_reads',async()=>{
  const db=await seedStandard(await fixture());
  const seenA=[];await read(db,{view:'analytics'},seenA);
  const seenO=[];await read(db,{view:'overview'},seenO);
  const seenT=[];const top=await read(db,{view:'analytics',book:'top_picks'},seenT);
  expect(top.available).toBe(false);expect(seenT).toEqual([]);
  for(const seen of [seenA,seenO]){
   expect(seen.some(q=>/bhavcopy_series_archive|mark_observations|eod-breakdown/.test(q.sql))).toBe(false);
  }
 });
});

describe('eod-breakdown JM-25 pagination',()=>{
 it('test_eod_breakdown_reconciles_5000_fills_with_bounded_reads',async()=>{
  const db=await fixture();
  // 2500 closed Top Picks round trips = 5000 fills, all before baseline.
  const fills=[],costs=[],picks=[];
  for(let i=0;i<2500;i++){
   const buy=2*i+1,sell=2*i+2,sid='sig-'+i;
   fills.push(`(${buy},'paper_v2','${sid}',1,'AAA-EQ','BUY',1,100,'2026-12-08T09:20:00+05:30','2026-12-08T09:20:00+05:30','daily_entry',0,-100)`);
   fills.push(`(${sell},'paper_v2','${sid}-sell',1,'AAA-EQ','SELL',1,110,'2026-12-09T09:20:00+05:30','2026-12-09T09:20:00+05:30','daily_exit',10,110)`);
   for(const id of [buy,sell])costs.push(`('paper_v2',${id},'2026-12-09',1,'AAA-EQ','INE000000000','BUY',10000,'FIXTURE','{}',10,'2026-12-08T09:20:00+05:30',-10000,-10010)`);
   const bar=new Date(Date.UTC(2026,11,7)-i*86400000).toISOString().slice(0,10);
   picks.push(`('paper_v2','${bar}',1,1,'FINAL','TOP_PICK','AAA-EQ','${sid}',80,0,'{}',3,3,0,'[]',100,150,0,15000,'top_pick_v1','2026-12-07T16:00:00+05:30','2026-12-07T16:00:00+05:30')`);
  }
  const chunk=async(sql,rows)=>{for(let i=0;i<rows.length;i+=500)await db.executeMultiple(sql+rows.slice(i,i+500).join(',')+';');};
  await chunk('INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES',fills);
  await chunk('INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES',costs);
  await chunk('INSERT INTO paper_top_picks VALUES',picks);
  await eod(db,'2026-12-10',report({observations:[],total:0,baselineDay:'2026-12-09'}));
  await eod(db,'2026-12-11',report({observations:[],total:0}));
  const seen=[];const r=await read(db,{view:'eod-breakdown',day:'2026-12-11',book:'top_picks'},seen);
  expect(r.available).toBe(true);
  // gross 2500*1000p - costs 5000*10p = 2450000p
  expect(r.totals.net_total_paise).toBe(2450000);
  expect(r.truncated).toBeFalsy();
  expect(r.rows_read).toBeGreaterThan(5000);
  expect(r.rows_read).toBeLessThanOrEqual(13000);
  for(const q of seen)expect(q.sql).toMatch(/LIMIT \d+/i);
 });
 it('test_eod_breakdown_reports_cap_explicitly_if_hard_ceiling_hit',async()=>{
  const db=await seedStandard(await fixture());
  const select=execOf(db);
  const r=await readEodBreakdown({book:'top_picks',eod_day:'2026-12-11',maxHistoryFills:2},select,now);
  expect(r.available).toBe(false);
  expect(r.code).toBe('HISTORY_TOO_LONG');
  expect(r.truncated).toBe(true);
  expect(r.ceiling).toBe(2);
 });
});
