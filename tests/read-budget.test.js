// @vitest-environment node
// Turso read budget (fix/turso-read-budget): every dashboard read of the two
// big append-only tables (paper_quote_audit, paper_runs) must be bounded and
// served by an index. Turso bills rows scanned, so a SCAN of either table
// reads the whole table even when the statement ends in LIMIT. Isolated
// temporary SQLite fixture built from the engine schema.sql; no credentials.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions,ROW_COUNT_CAP} from '../server/data.mjs';
import {createHandler,VIEW_TTL_MS,ttlForView} from '../api/dashboard.js';
import {LEDGER_COUNT_CAP,ALERTS_DEFAULT_WINDOW_DAYS,EVENTS_DEFAULT_WINDOW_DAYS,DASHBOARD_DAILY_SUMMARY_DDL,SUMMARY_BACKED_VIEWS,readDailySummary,readSummaryOrLive} from '../server/ledger-read.mjs';

const clients=[];afterEach(()=>clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});}));
async function fixture(){
 const dir=mkdtempSync(join(tmpdir(),'atlas-read-budget-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 const stmts=[];
 for(let i=0;i<40;i++){
  stmts.push({sql:'INSERT INTO paper_runs(namespace,kind,at,status,details_json) VALUES(?,?,?,?,?)',args:['paper_v2',i%4?'monitor':'scan',`2026-11-${String(10+(i%5)).padStart(2,'0')}T0${i%10}:00:00Z`,'ok','{}']});
  stmts.push({sql:'INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason,source) VALUES(?,?,?,?,?,?,?,?)',args:['paper_v2',i%2?'ABB-EQ':'TCS-EQ',`2026-11-${String(10+(i%5)).padStart(2,'0')}T0${i%10}:00:05Z`,`2026-11-${String(10+(i%5)).padStart(2,'0')}T0${i%10}:00:00Z`,100+i,i%7?1:0,i%7?'fresh':'stale_or_future_quote','fyers']});
 }
 stmts.push({sql:"INSERT INTO paper_signals(id,namespace,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date) VALUES('s1','paper_v2',1,'ABB-EQ','2026-11-13','BUY','pending','daily_entry','2026-11-13T10:00:00+05:30','2026-11-14')",args:[]});
 await db.batch(stmts,'write');
 return db;
}
const BIG=/paper_quote_audit|paper_runs/;
async function capture(db,options,now=new Date('2026-11-14T05:00:00Z')){
 const seen=[];const exec=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
 const out=await readDashboard(parseOptions(options),exec,now);return {seen,out};
}
async function plan(db,{sql,args}){return (await db.execute({sql:'EXPLAIN QUERY PLAN '+sql,args})).rows.map(r=>String(r.detail));}
// A plan line that walks a whole big table (or one of its aliases) without an index.
const FULL_SCAN=/^SCAN (paper_quote_audit|paper_runs|q|m|r|c|k|x)\b(?! USING (COVERING )?INDEX)|^SCAN (paper_quote_audit|paper_runs)\b/;

describe('dashboard reads of paper_quote_audit / paper_runs are indexed and bounded',()=>{
 const views=[
  {view:'overview'},{view:'runs'},{view:'runs',kind:'monitor'},{view:'runs',scope:'today'},{view:'runs',kind:'scan',scope:'today'},
  {view:'quotes'},{view:'quotes',accepted:'0'},{view:'quotes',scope:'today'},{view:'quotes',accepted:'1',scope:'today'},
  {view:'signals'},{view:'history',symbol:'ABB-EQ'},
 ];
 for(const options of views)it(`no full-table SCAN for ${JSON.stringify(options)}`,async()=>{
  const db=await fixture();const {seen}=await capture(db,options);
  const big=seen.filter(s=>BIG.test(s.sql));expect(big.length).toBeGreaterThan(0);
  for(const s of big){const lines=await plan(db,s);
   expect(lines.filter(l=>FULL_SCAN.test(l)),s.sql+'\n'+lines.join('\n')).toEqual([]);
   // "USING INDEX" with no equality/range is still a full index walk: reject it too.
   expect(lines.filter(l=>/^SCAN (paper_quote_audit|paper_runs|q|m|r|c|k|x) USING/.test(l)),s.sql+'\n'+lines.join('\n')).toEqual([]);
   expect(/\bLIMIT\b/i.test(s.sql),'unbounded: '+s.sql).toBe(true);
  }
 });
 it('runs and quotes totals are capped counts with an explicit capped flag',async()=>{
  const db=await fixture();
  for(const view of ['runs','quotes']){const {seen,out}=await capture(db,{view});
   const count=seen.find(s=>/COUNT\(\*\)/.test(s.sql)&&new RegExp(view==='runs'?'paper_runs':'paper_quote_audit').test(s.sql)&&!/kind=\?/.test(s.sql.split('FROM')[1]??'')&&/LIMIT/.test(s.sql));
   expect(count,view).toBeTruthy();expect(count.sql).toContain(`LIMIT ${ROW_COUNT_CAP}`);
   expect(out.total).toBe(40);expect(out.totalCapped).toBe(false);
  }
 });
 it('runs health keeps latest-per-kind and the last accepted quote',async()=>{
  const db=await fixture();const {out}=await capture(db,{view:'runs'});
  expect(out.health.latestByKind.map(x=>[x.kind,Number(x.runs)]).sort()).toEqual([['monitor',30],['scan',10]]);
  expect(out.health.lastAcceptedQuoteAt).toBe('2026-11-14T09:00:00Z');
 });
 it('signals carry the latest accepted recorded quote per symbol',async()=>{
  const db=await fixture();const {out}=await capture(db,{view:'signals'});
  // ABB-EQ rows are odd i; the newest accepted odd i with price>0 is i=39 (39%7!==0).
  expect(out.rows[0]).toMatchObject({symbol:'ABB-EQ',current_price:139});
 });
 it('symbol history stays the newest 60 accepted quotes in time order',async()=>{
  const db=await fixture();const {out}=await capture(db,{view:'history',symbol:'ABB-EQ'});
  const times=out.rows.map(r=>r.quote_at);expect(times).toEqual([...times].sort());expect(times.length).toBeGreaterThan(0);
 });
});

describe('dashboard API lets the CDN absorb repeat reads',()=>{
 const res=()=>({headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}});
 it('successful reads are CDN-cacheable for 60 s with stale-while-revalidate',async()=>{
  const r=res();await createHandler(async()=>({ok:true}))({method:'GET',query:{refresh:'1'},headers:{'x-forwarded-for':'10.0.0.1'}},r);
  expect(r.code).toBe(200);expect(r.headers['Cache-Control']).toMatch(/s-maxage=60/);expect(r.headers['Cache-Control']).toMatch(/stale-while-revalidate=\d+/);expect(r.headers['Cache-Control']).not.toMatch(/no-store/);
 });
 it('errors and bad requests are never cached',async()=>{
  const bad=res();await createHandler(async()=>({}))({method:'GET',query:{view:'nope'},headers:{'x-forwarded-for':'10.0.0.2'}},bad);
  expect(bad.code).toBe(400);expect(bad.headers['Cache-Control']).toBe('no-store');
  const down=res();await createHandler(async()=>{throw new Error('boom');})({method:'GET',query:{view:'fills',page:'7'},headers:{'x-forwarded-for':'10.0.0.3'}},down);
  expect(down.code).toBe(503);expect(down.headers['Cache-Control']).toBe('no-store');
 });
});

describe('WP-52.5 ledger capped counts',()=>{
 async function seeded(){
  const db=await fixture();
  await db.execute({sql:"INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES('paper_v2','buy1',1,'ABB-EQ','BUY',10,100,'2026-11-12T09:15:00Z','2026-11-12T09:15:00Z','daily_entry',0,-1000),('paper_v2','sell1',1,'ABB-EQ','SELL',10,110,'2026-11-13T09:15:00Z','2026-11-13T09:15:00Z','daily_exit',100,1100)",args:[]});
  const fillId=(await db.execute({sql:"SELECT id FROM paper_fills WHERE signal_id='sell1'",args:[]})).rows[0].id;
  await db.execute({sql:"INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES('paper_v2',?,'2026-11-13',1,'ABB-EQ','INE000A01001','SELL',110000,'v1','{}',500,'2026-11-12T09:15:00Z',110000,109500)",args:[fillId]});
  await db.execute({sql:"INSERT INTO paper_cash_credits(namespace,strategy,symbol,ex_date,kind,amount_paise,recorded_at) VALUES('paper_v2',1,'ABB-EQ','2026-11-13','dividend',250,'2026-11-13T10:00:00Z')",args:[]});
  await db.execute({sql:"INSERT INTO paper_data_audit(namespace,symbol,bar_date,reason,observed_at) VALUES('paper_v2','ABB-EQ','2026-11-13','excluded','2026-11-13T10:00:00Z')",args:[]});
  await db.execute({sql:"INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,strategy,symbol,data_json) VALUES('paper_v2','e1','r1','2026-11-13','2026-11-13T10:00:00Z','2026-11-13T10:00:00Z','risk_hit','WARN','recorded',1,'ABB-EQ','{}')",args:[]});
  return db;
 }
 it('trades/costs/credits/dataaudit/events totals are capped counts with totalCapped',async()=>{
  expect(LEDGER_COUNT_CAP).toBe(5000);
  const db=await seeded();
  for(const view of ['trades','costs','credits','dataaudit','events']){
   const {seen,out}=await capture(db,{view});
   const count=seen.find(s=>/COUNT\(\*\) AS total/.test(s.sql));
   expect(count,view).toBeTruthy();
   expect(count.sql,view).toContain(`LIMIT ${LEDGER_COUNT_CAP}`);
   expect(out.total,view).toBe(1);
   expect(out.totalCapped,view).toBe(false);
   expect(out.rows,view).toHaveLength(1);
  }
 });
 it('a count past the cap reports the cap and totalCapped, never a full scan total',async()=>{
  const db=await seeded();
  await db.execute({sql:`WITH RECURSIVE seq(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM seq WHERE i+1<${LEDGER_COUNT_CAP+5}) INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,strategy,symbol,data_json) SELECT 'paper_v2','bulk'||i,'r1','2026-11-13','2026-11-13T10:00:00Z','2026-11-13T10:00:00Z','risk_hit','WARN','recorded',1,'ABB-EQ','{}' FROM seq`,args:[]});
  const {out}=await capture(db,{view:'events'});
  expect(out.total).toBe(LEDGER_COUNT_CAP);
  expect(out.totalCapped).toBe(true);
  expect(out.rows).toHaveLength(25);
 });
 it('B27 rework alerts default 30 calendar days; scope=all unbounded; today is IST date(source_at); shape unchanged',async()=>{
  expect(ALERTS_DEFAULT_WINDOW_DAYS).toBe(30);
  expect(EVENTS_DEFAULT_WINDOW_DAYS).toBe(30);
  expect(parseOptions({view:'events'}).scope).toBe('recent');
  expect(parseOptions({view:'events',scope:'all'}).scope).toBe('all');
  expect(parseOptions({view:'fills'}).scope).toBe('all');
  expect(()=>parseOptions({view:'fills',scope:'recent'})).toThrow('BAD_REQUEST');
  const db=await seeded(); // e1 on session 2026-11-13; capture now = 2026-11-14 IST
  const ev=(id,session,source)=>db.execute({sql:"INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,strategy,symbol,data_json) VALUES('paper_v2',?,'r1',?,?,?,'risk_hit','WARN','recorded',1,'ABB-EQ','{}')",args:[id,session,source,source]});
  await ev('edge-in','2026-10-16','2026-10-16T10:00:00Z');   // today-29 calendar days: inside 30
  await ev('edge-out','2026-10-15','2026-10-15T10:00:00Z');  // today-30: outside
  await ev('old','2026-10-01','2026-10-01T10:00:00Z');
  await ev('future','2026-11-15','2026-11-15T10:00:00Z');
  await ev('today-ist','2026-11-14','2026-11-13T20:00:00Z'); // 2026-11-14 01:30 IST
  await ev('session-today-source-yesterday','2026-11-14','2026-11-13T10:00:00Z'); // IST 2026-11-13
  const def=await capture(db,{view:'events'});
  expect(def.out.total).toBe(4); // edge-in, e1, both session-today rows
  expect(def.out.rows.map(r=>r.source_at)).toEqual(['2026-11-13T20:00:00Z','2026-11-13T10:00:00Z','2026-11-13T10:00:00Z','2026-10-16T10:00:00Z']);
  expect(Object.keys(def.out).sort()).toEqual(['available','book','isArchive','limit','market','namespace','page','readAt','rows','total','totalCapped','view']);
  const evSql=def.seen.filter(x=>/paper_events/.test(x.sql));
  expect(evSql).toHaveLength(2); // capped count + page, both bounded
  for(const q of evSql){
   expect(q.sql).toContain('session_day>=? AND session_day<=?');
   expect(q.args).toContain('2026-10-16');
   expect(q.args).toContain('2026-11-14');
   const lines=await plan(db,q);
   expect(lines.some(l=>l.includes('SEARCH paper_events USING INDEX paper_events_session')),q.sql+'\n'+lines.join('\n')).toBe(true);
   expect(lines.filter(l=>/^SCAN paper_events\b/.test(l)),lines.join('\n')).toEqual([]);
  }
  const all=await capture(db,{view:'events',scope:'all'});
  expect(all.out.total).toBe(7); // unbounded on explicit demand, incl. old + future
  for(const q of all.seen.filter(x=>/paper_events/.test(x.sql))){
   expect(q.sql).not.toContain('session_day>=');
   expect(q.sql).not.toContain('session_day=?');
   expect(q.args).not.toContain('2026-10-16');
  }
  const today=await capture(db,{view:'events',scope:'today'});
  expect(today.out.total).toBe(1); // IST date(source_at)=today only
  expect(today.out.rows[0].source_at).toBe('2026-11-13T20:00:00Z');
  for(const q of today.seen.filter(x=>/paper_events/.test(x.sql))){
   expect(q.sql).toContain('session_day=?');
   expect(q.sql).toContain("date(source_at,'+5 hours','+30 minutes')=?");
   const lines=await plan(db,q);
   expect(lines.some(l=>l.includes('SEARCH paper_events USING INDEX paper_events_session')),lines.join('\n')).toBe(true);
   expect(lines.filter(l=>/^SCAN paper_events\b/.test(l))).toEqual([]);
  }
 });
});

describe('WP-52.5 dashboard_daily_summary reader (Gate G1 DDL, code only)',()=>{
 const selectOf=db=>async(sql,args)=>(await db.execute({sql,args})).rows;
 it('DDL is IF NOT EXISTS with PK(book,view,trade_date) and is never executed by the reader',async()=>{
  expect(DASHBOARD_DAILY_SUMMARY_DDL).toMatch(/^CREATE TABLE IF NOT EXISTS dashboard_daily_summary\(/);
  for(const col of ['book','view','trade_date','payload_json','computed_at'])expect(DASHBOARD_DAILY_SUMMARY_DDL).toContain(col);
  expect(DASHBOARD_DAILY_SUMMARY_DDL).toContain('PRIMARY KEY(book,view,trade_date)');
  const db=await fixture(); // no summary table: reader must fall back, not create it
  const seen=[];const select=async(sql,args)=>{seen.push(sql);return (await db.execute({sql,args})).rows;};
  const out=await readSummaryOrLive(select,{book:'paper_v2',view:'analytics',tradeDate:'2026-12-16'},async()=>({live:1}));
  expect(out).toMatchObject({source:'live',data:{live:1}});
  expect(seen.every(sql=>/^SELECT\s/i.test(sql))).toBe(true);
  const tables=(await db.execute({sql:"SELECT name FROM sqlite_master WHERE type='table' AND name='dashboard_daily_summary'",args:[]})).rows;
  expect(tables).toEqual([]);
 });
 it('serves the stored payload by PK seek; missing or corrupt rows fall back to live',async()=>{
  const db=await fixture();
  await db.execute({sql:DASHBOARD_DAILY_SUMMARY_DDL,args:[]}); // fixture only, Gate G1 for real DB
  await db.execute({sql:"INSERT INTO dashboard_daily_summary(book,view,trade_date,payload_json,computed_at) VALUES('paper_v2','analytics','2026-12-16','{\"total\":42}','2026-12-16T18:00:00+05:30'),('paper_v2','scan','2026-12-16','not-json','2026-12-16T18:00:00+05:30')",args:[]});
  const seen=[];const select=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
  let liveCalls=0;const live=async()=>{liveCalls++;return {live:liveCalls};};
  const hit=await readSummaryOrLive(select,{book:'paper_v2',view:'analytics',tradeDate:'2026-12-16'},live);
  expect(hit).toMatchObject({source:'summary',book:'paper_v2',view:'analytics',trade_date:'2026-12-16',computed_at:'2026-12-16T18:00:00+05:30',data:{total:42}});
  expect(liveCalls).toBe(0);
  expect(seen).toHaveLength(1);
  const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+seen[0].sql,args:seen[0].args})).rows.map(r=>String(r.detail));
  expect(plan.join('\n')).toMatch(/SEARCH dashboard_daily_summary USING (COVERING )?INDEX/);
  expect(await readDailySummary(selectOf(db),{book:'paper_v2',view:'analytics',tradeDate:'2026-12-15'})).toBeNull();
  const miss=await readSummaryOrLive(selectOf(db),{book:'paper_v2',view:'analytics',tradeDate:'2026-12-15'},live);
  expect(miss).toMatchObject({source:'live',data:{live:1}});
  const corrupt=await readSummaryOrLive(selectOf(db),{book:'paper_v2',view:'scan',tradeDate:'2026-12-16'},live);
  expect(corrupt).toMatchObject({source:'live',data:{live:2}});
  await expect(readDailySummary(selectOf(db),{book:'paper_v2;DROP',view:'analytics',tradeDate:'2026-12-16'})).rejects.toThrow('BAD_REQUEST');
  await expect(readDailySummary(selectOf(db),{book:'paper_v2',view:'analytics',tradeDate:'16-12-2026'})).rejects.toThrow('BAD_REQUEST');
 });
 it('summary-backed views carry 10-minute TTL entries; live paper views keep 20 s',()=>{
  for(const view of ['analytics','scan','toppicks-performance','results-2week','eod-breakdown','regime','adaptive-toppicks']){
   expect(SUMMARY_BACKED_VIEWS,view).toContain(view);
   expect(ttlForView(view,'paper_v2'),view).toBe(600000);
  }
  expect(VIEW_TTL_MS.regime).toBe(600000);
  expect(VIEW_TTL_MS['adaptive-toppicks']).toBe(600000);
  // Adaptive book is EOD/summary written: its daily views may use the
  // summary TTL, while the live paper book positions stay on 20 s.
  expect(ttlForView('positions','adaptive')).toBe(600000);
  expect(ttlForView('trades','adaptive')).toBe(600000);
  expect(ttlForView('positions','paper_v2')).toBe(20000);
  expect(ttlForView('overview','paper_v2')).toBe(20000);
 });
});
