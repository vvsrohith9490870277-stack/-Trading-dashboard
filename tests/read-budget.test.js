// @vitest-environment node
// Turso read budget (fix/turso-read-budget): every dashboard read of the two
// big append-only tables (paper_quote_audit, paper_runs) must be bounded and
// served by an index. Turso bills rows scanned, so a SCAN of either table
// reads the whole table even when the statement ends in LIMIT. Isolated
// temporary SQLite fixture built from the engine schema.sql; no credentials.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions,ROW_COUNT_CAP} from '../server/data.mjs';
import {createHandler} from '../api/dashboard.js';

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
