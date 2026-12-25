// @vitest-environment node
// Good Support Agent, Phase 2: the insights endpoint
// (/api/dashboard?view=insights). Isolated temporary fixture database
// only. No environment credentials or production writes.
import {mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';import {createClient} from '@libsql/client';import {afterEach,describe,it,expect,vi} from 'vitest';import {readDashboard,parseOptions,redactInsightText} from '../server/data.mjs';import {createHandler} from '../api/dashboard.js';
const clients=[];afterEach(()=>clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});}));
const FINDINGS_DDL=`CREATE TABLE IF NOT EXISTS support_findings(namespace TEXT NOT NULL,finding_id TEXT NOT NULL,status_seq INTEGER NOT NULL,detector TEXT NOT NULL,correlation_id TEXT NOT NULL,first_event_at TEXT NOT NULL,session_day TEXT NOT NULL,severity TEXT NOT NULL CHECK(severity IN('SEV1','SEV2','SEV3','SEV4','INFO','WARN','ERROR','CRITICAL')),status TEXT NOT NULL CHECK(status IN('OPEN','ACKNOWLEDGED','RESOLVED','WONT_FIX')),observation_only INTEGER NOT NULL DEFAULT 1,notified INTEGER NOT NULL DEFAULT 0,details_json TEXT NOT NULL,recorded_at TEXT NOT NULL,PRIMARY KEY(namespace,finding_id,status_seq));
CREATE INDEX IF NOT EXISTS support_findings_session_idx ON support_findings(namespace,session_day,finding_id,status_seq);
CREATE INDEX IF NOT EXISTS support_findings_recorded_idx ON support_findings(namespace,recorded_at);`;
async function fixture(){const dir=mkdtempSync(join(tmpdir(),'atlas-insights-test-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});await db.executeMultiple(FINDINGS_DDL);return db;}
async function insertFinding(db,{finding_id,detector,correlation_id,session_day,severity,status,details,recorded_at,seq=1}){await db.execute({sql:'INSERT INTO support_findings(namespace,finding_id,status_seq,detector,correlation_id,first_event_at,session_day,severity,status,details_json,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',finding_id,seq,detector,correlation_id,recorded_at,session_day,severity,status,JSON.stringify(details),recorded_at]});}
const now=new Date('2026-11-23T12:00:00+05:30');
const run=db=>async(sql,args)=>(await db.execute({sql,args})).rows;
describe('insights endpoint',()=>{
 it('returns newest first, one line per finding, daily summary at top',async()=>{
  const db=await fixture();
  await insertFinding(db,{finding_id:'f-1',detector:'render_health',correlation_id:'render_health:memory:2026-11-23',session_day:'2026-11-23',severity:'SEV1',status:'OPEN',details:{reason:'memory_over_cap',rss_mb:500},recorded_at:'2026-11-23T10:30:00+05:30'});
  await insertFinding(db,{finding_id:'f-2',detector:'job_slots',correlation_id:'job_slots:2026-11-22:eod',session_day:'2026-11-22',severity:'SEV2',status:'OPEN',details:{reason:'job_slot_missed',job:'eod'},recorded_at:'2026-11-22T16:45:00+05:30'});
  // Same finding, later transition: only the latest row is one line.
  await insertFinding(db,{finding_id:'f-3',detector:'fyers_budget_alert',correlation_id:'fyers_budget_alert:2026-11-23',session_day:'2026-11-23',severity:'SEV2',status:'OPEN',details:{reason:'fyers_budget_high'},recorded_at:'2026-11-23T09:00:00+05:30',seq:1});
  await insertFinding(db,{finding_id:'f-3',detector:'fyers_budget_alert',correlation_id:'fyers_budget_alert:2026-11-23',session_day:'2026-11-23',severity:'SEV2',status:'RESOLVED',details:{reason:'fyers_budget_high'},recorded_at:'2026-11-23T11:00:00+05:30',seq:2});
  const d=await readDashboard(parseOptions({view:'insights'}),run(db),now);
  expect(d.view).toBe('insights');expect(d.namespace).toBe('paper_v2');
  // Newest recorded first: fyers resolved 11:00, render 10:30, job 22nd.
  expect(d.rows.map(r=>r.detector)).toEqual(['fyers_budget_alert','render_health','job_slots']);
  expect(d.rows.find(r=>r.detector==='fyers_budget_alert').status).toBe('RESOLVED');
  expect(d.rows.every(r=>!('details_json' in r))).toBe(true);
  expect(d.summary.total).toBe(3);expect(d.summary.open_sev1).toBe(1);expect(d.summary.open_sev2).toBe(1);
  expect(d.summary.days).toEqual([{day:'2026-11-23',findings:2,open_sev1:1,open_sev2:0,resolved:1},{day:'2026-11-22',findings:1,open_sev1:0,open_sev2:1,resolved:0}]);
  expect(d.summary.open_sev1_current).toBe(1);expect(d.summary.open_sev1_stale).toBe(0);
 });
 it('splits open SEV1 current vs stale; late-recorded older session is current',async()=>{
  const db=await fixture();
  // Ended-session row, recorded yesterday: stale.
  await insertFinding(db,{finding_id:'s-1',detector:'monitor_staleness',correlation_id:'ms:2026-11-21',session_day:'2026-11-21',severity:'SEV1',status:'OPEN',details:{reason:'gap'},recorded_at:'2026-11-22T13:34:00+05:30'});
  // Older session but recorded today (late detector): current, must alarm.
  await insertFinding(db,{finding_id:'s-2',detector:'archive_coverage',correlation_id:'ac:2026-11-22',session_day:'2026-11-22',severity:'SEV1',status:'OPEN',details:{reason:'missing'},recorded_at:'2026-11-23T09:20:00+05:30'});
  // Today's session: current.
  await insertFinding(db,{finding_id:'s-3',detector:'scan_missed',correlation_id:'sm:2026-11-23',session_day:'2026-11-23',severity:'SEV1',status:'OPEN',details:{reason:'missed'},recorded_at:'2026-11-23T09:25:00+05:30'});
  const d=await readDashboard(parseOptions({view:'insights'}),run(db),now);
  expect(d.summary.open_sev1).toBe(3);
  expect(d.summary.open_sev1_current).toBe(2);
  expect(d.summary.open_sev1_stale).toBe(1);
 });
 it('shows at most 200 rows from the last 3 days only',async()=>{
  const db=await fixture();
  for(let i=0;i<5;i++)await insertFinding(db,{finding_id:`old-${i}`,detector:'render_health',correlation_id:`c-old-${i}`,session_day:'2026-11-19',severity:'SEV2',status:'OPEN',details:{reason:'x'},recorded_at:`2026-11-19T1${i}:00:00+05:30`});
  for(let i=0;i<3;i++)await insertFinding(db,{finding_id:`new-${i}`,detector:'render_health',correlation_id:`c-new-${i}`,session_day:'2026-11-21',severity:'SEV2',status:'OPEN',details:{reason:'x'},recorded_at:`2026-11-21T1${i}:00:00+05:30`});
  const d=await readDashboard(parseOptions({view:'insights'}),run(db),now);
  expect(d.rows).toHaveLength(3);expect(d.rows.every(r=>r.session_day>='2026-11-20')).toBe(true);
  expect(()=>parseOptions({view:'insights',limit:'201'})).toThrow('BAD_REQUEST');
  expect(parseOptions({view:'insights'}).limit).toBe(200);
 });
 it('redacts a fake token in the finding detail',async()=>{
  const db=await fixture();
  await insertFinding(db,{finding_id:'f-9',detector:'render_health',correlation_id:'c-9',session_day:'2026-11-23',severity:'SEV1',status:'OPEN',details:{reason:'read failed',error:'read libsql://db-abc.turso.io with fake-token-12345 and token=fake-token-12345'},recorded_at:'2026-11-23T10:30:00+05:30'});
  // The fake token is the Turso auth token here, as in the Python
  // redaction test: the endpoint scrubs exact env values.
  const prev=process.env.TURSO_AUTH_TOKEN;process.env.TURSO_AUTH_TOKEN='fake-token-12345';
  let d;try{d=await readDashboard(parseOptions({view:'insights'}),run(db),now);}finally{if(prev===undefined)delete process.env.TURSO_AUTH_TOKEN;else process.env.TURSO_AUTH_TOKEN=prev;}
  expect(d.rows).toHaveLength(1);
  expect(JSON.stringify(d.rows[0])).not.toContain('fake-token-12345');
  expect(JSON.stringify(d.rows[0])).not.toContain('libsql://');
  expect(d.rows[0].detail).toContain('[redacted]');
 });
 it('rejects strategy and symbol for insights',async()=>{
  const db=await fixture();
  await expect(readDashboard(parseOptions({view:'insights',strategy:'1'}),run(db),now)).rejects.toThrow('BAD_REQUEST');
  expect(()=>parseOptions({view:'insights',symbol:'RELIANCE-EQ'})).toThrow('BAD_REQUEST');
 });
 it('issues one bounded index-seek SELECT, never a scan',async()=>{
  const db=await fixture();
  const seen=[];
  const recording=async(sql,args)=>{seen.push({sql,args});return run(db)(sql,args);};
  await readDashboard(parseOptions({view:'insights'}),recording,now);
  expect(seen).toHaveLength(1);
  expect(seen[0].sql).toMatch(/^SELECT /);
  expect(seen[0].sql).toContain('LIMIT ?');
  const plan=await db.execute({sql:'EXPLAIN QUERY PLAN '+seen[0].sql,args:seen[0].args});
  const details=plan.rows.map(r=>String(r.detail));
  expect(details.some(d=>d.includes('SEARCH support_findings USING INDEX support_findings_recorded_idx'))).toBe(true);
  expect(details.some(d=>d.includes('SCAN support_findings'))).toBe(false);
 });
});
describe('insights redaction',()=>{
 it('scrubs libsql URLs, key=value pairs, Bearer tokens and JWTs',()=>{
  const jwt='eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxIn0.signature';
  const text=`read libsql://db-abc.turso.io failed token=abc123 Bearer secret-value ${jwt}`;
  const out=redactInsightText(text,{});
  expect(out).not.toContain('libsql://');expect(out).not.toContain('abc123');expect(out).not.toContain('secret-value');expect(out).not.toContain(jwt);
  expect(out).toContain('[redacted-db-url]');expect(out).toContain('Bearer [redacted]');expect(out).toContain('[redacted-jwt]');
 });
 it('scrubs exact env values',()=>{
  const out=redactInsightText('db is fake-db-url-xyz',{TURSO_DATABASE_URL:'fake-db-url-xyz'});
  expect(out).not.toContain('fake-db-url-xyz');expect(out).toContain('[redacted]');
 });
});
describe('insights HTTP boundary',()=>{
 it('never refresh=1: a forced refresh still serves the cache',async()=>{
  let reads=0;const reader=vi.fn(async()=>({readAt:`fixture-read-${++reads}`,view:'insights',rows:[],summary:{days:[],total:0,open_sev1:0,open_sev2:0}}));
  const h=createHandler(reader);
  const request=query=>({query,method:'GET',headers:{'x-forwarded-for':crypto.randomUUID()}});
  const response=()=>{return {headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}};};
  const first=response();await h(request({view:'insights'}),first);expect(reader).toHaveBeenCalledTimes(1);
  const forced=response();await h(request({view:'insights',refresh:'1'}),forced);expect(reader).toHaveBeenCalledTimes(1);expect(forced.body.readAt).toBe(first.body.readAt);
 });
 it('returns 503 when Turso is blocked, like every other view',async()=>{
  const spy=vi.spyOn(console,'error').mockImplementation(()=>{});
  const h=createHandler(async()=>{throw new Error('TURSO_OPERATION_FAILED: read blocked by quota');});
  const res={headers:{},setHeader(k,v){this.headers[k]=v;},status(n){this.code=n;return this;},json(v){this.body=v;return this;}};
  // A distinct limit, so this request does not hit the module cache
  // warmed by the earlier insights test in this file.
  await h({query:{view:'insights',limit:'50'},method:'GET',headers:{'x-forwarded-for':crypto.randomUUID()}},res);
  expect(res.code).toBe(503);expect(res.body.error.code).toBe('DATA_UNAVAILABLE');
  spy.mockRestore();
 });
});
