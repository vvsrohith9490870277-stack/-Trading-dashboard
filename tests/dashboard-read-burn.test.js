// @vitest-environment node
// Turso read budget (fix/dashboard-read-burn): routine dashboard reads must
// not rescan paper_watermarks / paper_data_audit on every overview poll,
// symbol history must be servable as one batched indexed read, and daily
// views must be absorbed by the API cache instead of rescanning Turso on
// every five-minute auto-refresh. Isolated temporary SQLite fixture built
// from the engine schema.sql; no credentials.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,beforeEach,describe,it,expect,vi} from 'vitest';
import {readDashboard,parseOptions,resetCoverageCountsCache,COVERAGE_COUNTS_TTL_MS} from '../server/data.mjs';
import {createHandler,resetDashboardCache,VIEW_TTL_MS} from '../api/dashboard.js';
import {loadExitInputs} from '../server/exit-plan.mjs';

const clients=[];afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});vi.useRealTimers();});
beforeEach(()=>{resetCoverageCountsCache();resetDashboardCache();});
async function fixture(){
 const dir=mkdtempSync(join(tmpdir(),'atlas-read-burn-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 const stmts=[];
 for(let i=0;i<30;i++)stmts.push({sql:'INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES(?,?,?,?)',args:['paper_v2',1+(i%7),`SYM${i}-EQ`,'2026-11-13']});
 for(let i=0;i<5;i++)stmts.push({sql:'INSERT INTO paper_data_audit(namespace,symbol,bar_date,reason,observed_at) VALUES(?,?,?,?,?)',args:['paper_v2',`SYM${i}-EQ`,'2026-11-13','excluded','2026-11-13T10:00:00Z']});
 for(let i=0;i<40;i++){
  stmts.push({sql:'INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason,source) VALUES(?,?,?,?,?,?,?,?)',args:['paper_v2',i%2?'ABB-EQ':'TCS-EQ',`2026-11-14T09:${String(i%60).padStart(2,'0')}:05Z`,`2026-11-14T09:${String(i%60).padStart(2,'0')}:00Z`,100+i,1,'fresh','fyers']});
 }
 await db.batch(stmts,'write');
 return db;
}
async function capture(db,options,now){
 const seen=[];const exec=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
 const out=await readDashboard(parseOptions(options),exec,now);return {seen,out};
}

describe('overview coverage counts are cached, not rescanned per poll',()=>{
 it('routine overview reads query paper_watermarks at most once per TTL',async()=>{
  const db=await fixture();const now=new Date('2026-11-14T05:00:00Z');
  const first=await capture(db,{view:'overview'},now);
  expect(first.out.coverage).toMatchObject({watermarks:30,excluded_bars:5,pending_signals:0,signals_today:0});
  expect(first.seen.filter(s=>/paper_watermarks/.test(s.sql))).toHaveLength(1);
  // A pending signal inserted between polls is still seen live, while the
  // slow coverage counts are served from cache with no table rescan.
  await db.execute({sql:"INSERT INTO paper_signals(id,namespace,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date) VALUES('s1','paper_v2',1,'ABB-EQ','2026-11-13','BUY','pending','daily_entry','2026-11-14T10:00:00+05:30','2026-11-16')",args:[]});
  const second=await capture(db,{view:'overview'},new Date(now.getTime()+5*60*1000));
  expect(second.seen.filter(s=>/paper_watermarks|paper_data_audit/.test(s.sql))).toEqual([]);
  expect(second.out.coverage).toMatchObject({watermarks:30,excluded_bars:5,pending_signals:1,signals_today:1});
  expect(second.out.totals.pendingSignals).toBe(1);
  // After the TTL the counts are read again and pick up new watermarks.
  await db.execute({sql:"INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES('paper_v2',1,'NEW-EQ','2026-11-14')",args:[]});
  const third=await capture(db,{view:'overview'},new Date(now.getTime()+COVERAGE_COUNTS_TTL_MS+1000));
  expect(third.seen.filter(s=>/paper_watermarks/.test(s.sql))).toHaveLength(1);
  expect(third.out.coverage.watermarks).toBe(31);
 });
});

describe('batched symbol history',()=>{
 it('one history-batch read returns every symbol with indexed bounded queries',async()=>{
  const db=await fixture();const now=new Date('2026-11-14T05:00:00Z');
  const {seen,out}=await capture(db,{view:'history-batch',symbols:'ABB-EQ,TCS-EQ'},now);
  expect(Object.keys(out.rowsBySymbol).sort()).toEqual(['ABB-EQ','TCS-EQ']);
  for(const symbol of ['ABB-EQ','TCS-EQ']){
   const times=out.rowsBySymbol[symbol].map(r=>r.quote_at);
   expect(times.length).toBeGreaterThan(0);expect(times).toEqual([...times].sort());
  }
  const historyQueries=seen.filter(s=>/paper_quote_audit/.test(s.sql));
  expect(historyQueries).toHaveLength(2);
  for(const q of historyQueries){
   expect(q.sql).toMatch(/LIMIT 2000/);
   const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+q.sql,args:q.args})).rows.map(r=>String(r.detail));
   expect(plan.filter(l=>/^SCAN paper_quote_audit\b(?! USING)/.test(l)),q.sql+'\n'+plan.join('\n')).toEqual([]);
  }
 });
 it('rejects unbounded or malformed symbol lists at the boundary',()=>{
  expect(()=>parseOptions({view:'history-batch'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'history-batch',symbols:''})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'history-batch',symbols:"ABB-EQ';DROP TABLE x"})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'history-batch',symbols:Array.from({length:25},(_,i)=>`S${i}-EQ`).join(',')})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'history-batch',symbols:'ABB-EQ',strategy:'1'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'overview',symbols:'ABB-EQ'})).toThrow('BAD_REQUEST');
  expect(parseOptions({view:'history-batch',symbols:'ABB-EQ,ABB-EQ,TCS-EQ'}).symbols).toEqual(['ABB-EQ','TCS-EQ']);
 });
});

describe('API cache absorbs routine reads of daily views',()=>{
 const res=()=>({headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}});
 const req=query=>({method:'GET',query,headers:{'x-forwarded-for':crypto.randomUUID()}});
 it('daily views are served from cache beyond the live-view TTL; refresh=1 still bypasses',async()=>{
  vi.useFakeTimers();vi.setSystemTime(new Date('2026-11-14T05:00:00Z'));
  let reads=0;const reader=vi.fn(async()=>({readAt:`read-${++reads}`}));
  const h=createHandler(reader);
  const first=res();await h(req({view:'scan'}),first);expect(reader).toHaveBeenCalledTimes(1);
  expect(first.headers['Cache-Control']).toMatch(/s-maxage=600/);
  vi.setSystemTime(new Date('2026-11-14T05:05:00Z')); // one auto-refresh later
  const cached=res();await h(req({view:'scan'}),cached);
  expect(reader).toHaveBeenCalledTimes(1);expect(cached.body.readAt).toBe('read-1');
  const fresh=res();await h(req({view:'scan',refresh:'1'}),fresh);
  expect(reader).toHaveBeenCalledTimes(2);expect(fresh.body.cacheAgeSeconds).toBe(0);
  vi.setSystemTime(new Date('2026-11-14T05:05:00Z').getTime()+VIEW_TTL_MS.scan+1000);
  const expired=res();await h(req({view:'scan'}),expired);
  expect(reader).toHaveBeenCalledTimes(3);
 });
 it('available:false / error 200 responses are not cached and carry no-store; normal responses still cache',async()=>{
  vi.useFakeTimers();vi.setSystemTime(new Date('2026-11-14T05:00:00Z'));
  const payloads=[{available:false,message:'blip'},{error:{code:'READ_FAILED'}},{readAt:'read-ok'}];
  let reads=0;const reader=vi.fn(async()=>payloads[Math.min(reads++,payloads.length-1)]);
  const h=createHandler(reader);
  const unavailable=res();await h(req({view:'scan'}),unavailable);
  expect(unavailable.code).toBe(200);expect(unavailable.headers['Cache-Control']).toBe('no-store');
  const errored=res();await h(req({view:'scan'}),errored);
  expect(reader).toHaveBeenCalledTimes(2); // unavailable response was not cached
  expect(errored.headers['Cache-Control']).toBe('no-store');
  const normal=res();await h(req({view:'scan'}),normal);
  expect(reader).toHaveBeenCalledTimes(3); // error response was not cached either
  expect(normal.headers['Cache-Control']).toMatch(/s-maxage=600/);
  const cached=res();await h(req({view:'scan'}),cached);
  expect(reader).toHaveBeenCalledTimes(3);expect(cached.body.readAt).toBe('read-ok');
 });
 it('live views keep the 20-second TTL and 60-second CDN header',async()=>{
  vi.useFakeTimers();vi.setSystemTime(new Date('2026-11-14T05:00:00Z'));
  let reads=0;const reader=vi.fn(async()=>({readAt:`read-${++reads}`}));
  const h=createHandler(reader);
  const first=res();await h(req({view:'quotes',page:'991'}),first);expect(reader).toHaveBeenCalledTimes(1);
  expect(first.headers['Cache-Control']).toMatch(/s-maxage=60/);
  vi.setSystemTime(new Date('2026-11-14T05:00:21Z'));
  const second=res();await h(req({view:'quotes',page:'991'}),second);
  expect(reader).toHaveBeenCalledTimes(2);
 });
});

describe('WP-52.5 H1 exit-plan qualifier latest-per-pair seeks',()=>{
 const qual=(db,ns,bar,strategy,symbol,checklist)=>db.execute({sql:'INSERT INTO paper_qualifier_states(namespace,bar_date,strategy,symbol,qualified,checklist_json,plan_json,scanned_at) VALUES(?,?,?,?,1,?,\'{}\',?)',args:[ns,bar,strategy,symbol,JSON.stringify(checklist),bar+'T16:00:00+05:30']});
 it('latest qualifier state per (strategy,symbol) is unchanged, without the correlated MAX',async()=>{
  const db=await fixture();
  await qual(db,'paper_v2','2026-11-10',2,'ACC-EQ',{observed_values:{supertrend:90,direction:-1}});
  await qual(db,'paper_v2','2026-11-13',2,'ACC-EQ',{observed_values:{supertrend:95,direction:-1}});
  await qual(db,'paper_v2','2026-11-14',3,'ACC-EQ',{observed_values:{rsi14:61,sma5:100,sma200:90}});
  await qual(db,'paper_v2','2026-11-14',2,'OTHER-EQ',{observed_values:{supertrend:1,direction:-1}});
  await qual(db,'paper_v1','2026-12-01',2,'ACC-EQ',{observed_values:{supertrend:999,direction:-1}});
  await db.execute({sql:"INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES('paper_v2',2,'ACC-EQ','2026-11-13'),('paper_v2',3,'ACC-EQ','2026-11-14')",args:[]});
  const seen=[];const select=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
  const inputs=await loadExitInputs(select,'paper_v2',[{strategy:2,symbol:'ACC-EQ'}]);
  expect(inputs.snapshots.size).toBe(1);
  expect(inputs.snapshots.get('2|ACC-EQ')).toMatchObject({bar_date:'2026-11-13',values:{supertrend:95,direction:-1}});
  expect(inputs.watermarks.size).toBe(1);
  expect(inputs.watermarks.get('2|ACC-EQ')).toBe('2026-11-13');
  const q=seen.filter(s=>/paper_qualifier_states/.test(s.sql));
  expect(q).toHaveLength(1);
  expect(q[0].sql).not.toMatch(/MAX\s*\(/i);
  expect(q[0].sql).toMatch(/ORDER BY [a-z]\.bar_date DESC LIMIT 1/);
 });
 it('statement count per positions call is independent of qualifier rows',async()=>{
  const counts=[];
  for(const n of [10,5000]){
   const db=await fixture();
   await db.execute({sql:"INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at) VALUES('paper_v2',2,'ACC-EQ',10,100,'2026-11-06T09:15:00+05:30',110,105,'2026-11-14T10:00:00+05:30','2026-11-14T10:00:00+05:30')",args:[]});
   await db.execute({sql:"INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES('paper_v2',2,'ACC-EQ','2026-11-13')",args:[]});
   await db.execute({sql:`WITH RECURSIVE seq(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM seq WHERE i+1<${n}) INSERT INTO paper_qualifier_states(namespace,bar_date,strategy,symbol,qualified,checklist_json,plan_json,scanned_at) SELECT 'paper_v2',date('2020-01-01','+'||i||' days'),2,'ACC-EQ',1,'{"observed_values":{"supertrend":95,"direction":-1}}','{}','2026-11-13T16:00:00+05:30' FROM seq`,args:[]});
   const {seen,out}=await capture(db,{view:'positions'},new Date('2026-11-14T05:00:00Z'));
   expect(out.rows).toHaveLength(1);
   expect(out.rows[0].exit_plan.indicators.values.supertrend).toBe(95);
   const q=seen.filter(s=>/paper_qualifier_states/.test(s.sql));
   expect(q).toHaveLength(1);
   expect(q[0].sql).not.toMatch(/MAX\s*\(/i);
   counts.push(seen.length);
  }
  expect(counts[1]).toBe(counts[0]);
 });
 it('EXPLAIN uses the qualifier index on a 79k-row fixture; B27: index is boot-ensured, not Gate-G3 deferred',async()=>{
  const py=readFileSync(process.cwd()+'/automation/paper-trading/read_budget_indexes.py','utf8');
  const m=py.match(/CREATE INDEX IF NOT EXISTS (paper_qualifier_states\w+) ON paper_qualifier_states\(namespace,strategy,symbol,bar_date\)/);
  expect(m,'qualifier index DDL defined in read_budget_indexes.py').toBeTruthy();
  const indexName=m[1];
  // B27 read burn: Gate G3 opened. The index must be in the ensured
  // READ_BUDGET_INDEXES list (before the empty deferred tuple), DDL
  // must run with the 60s ceiling, and a skipped index must be logged.
  const ensuredAt=py.indexOf('READ_BUDGET_INDEXES = (');
  const deferredAt=py.indexOf('GATE_G3_DEFERRED_INDEXES = ()');
  expect(ensuredAt).toBeGreaterThan(0);
  expect(deferredAt).toBeGreaterThan(ensuredAt);
  expect(py.slice(ensuredAt,deferredAt)).toContain(indexName);
  expect(py).toContain('DDL_TIMEOUT_SECONDS = 60');
  expect(py).toContain('read_index_skipped name=');
  const db=await fixture();
  await db.execute({sql:`WITH RECURSIVE seq(i) AS (SELECT 0 UNION ALL SELECT i+1 FROM seq WHERE i+1<79000) INSERT INTO paper_qualifier_states(namespace,bar_date,strategy,symbol,qualified,checklist_json,plan_json,scanned_at) SELECT 'paper_v2',date('2020-01-01','+'||(i/3500)||' days'),1+((i/500)%7),'S'||(i%500)||'-EQ',1,'{}','{}','2026-11-13T16:00:00+05:30' FROM seq`,args:[]});
  const n=(await db.execute({sql:'SELECT COUNT(*) AS n FROM paper_qualifier_states',args:[]})).rows[0].n;
  expect(Number(n)).toBe(79000);
  await db.execute({sql:m[0],args:[]}); // B27: schema.sql already created it; IF NOT EXISTS is a no-op
  await db.execute({sql:"INSERT INTO paper_watermarks(namespace,strategy,symbol,bar_date) VALUES('paper_v2',2,'S0-EQ','2026-11-13'),('paper_v2',3,'S1-EQ','2026-11-13')",args:[]});
  const seen=[];const select=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
  const inputs=await loadExitInputs(select,'paper_v2',[{strategy:2,symbol:'S0-EQ'},{strategy:3,symbol:'S1-EQ'}]);
  expect(inputs.snapshots.size).toBe(2);
  for(const s of seen.filter(x=>/paper_qualifier_states|paper_watermarks/.test(x.sql))){
   const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+s.sql,args:s.args})).rows.map(r=>String(r.detail));
   // Per-pair correlated seek is expected; a scan of the qualifier table is not.
   expect(plan.filter(l=>/^SCAN (paper_qualifier_states|paper_watermarks|q|m|w)\b(?! USING)/.test(l)),s.sql+'\n'+plan.join('\n')).toEqual([]);
   if(/paper_qualifier_states/.test(s.sql))expect(plan.join('\n')).toContain(`SEARCH m USING COVERING INDEX ${indexName} (namespace=? AND strategy=? AND symbol=?)`);
   if(/paper_watermarks/.test(s.sql))expect(plan.join('\n')).toMatch(/SEARCH w USING INDEX \S+ \(namespace=\? AND strategy=\? AND symbol=\?\)/);
  }
 });
});
