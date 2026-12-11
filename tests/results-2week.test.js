// @vitest-environment node
// Results — last 14 days view (fix/journal-light-theme-2week-analytics).
// Isolated temporary SQLite fixture. No credentials, no production database.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions} from '../server/data.mjs';
import {LEDGER_VIEWS,RESULTS2WEEK_MAX_ROWS} from '../server/ledger-read.mjs';

const clients=[];afterEach(()=>clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});}));
const ohlcvSchema="CREATE TABLE daily_ohlcv(trade_date TEXT NOT NULL,symbol TEXT NOT NULL,open REAL,high REAL,low REAL,close REAL,volume INTEGER,turnover REAL,source TEXT,loaded_at TEXT,PRIMARY KEY(trade_date,symbol));";
async function fixture(){
 const dir=mkdtempSync(join(tmpdir(),'atlas-results2week-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 await db.executeMultiple(ohlcvSchema);
 return db;
}
const run=db=>async(sql,args)=>(await db.execute({sql,args})).rows;
const read=(db,q)=>readDashboard(parseOptions(q),run(db),new Date('2026-12-10T10:00:00Z'));
async function bar(db,date,symbol){await db.execute({sql:'INSERT INTO daily_ohlcv(trade_date,symbol,open,high,low,close,volume,turnover,source,loaded_at) VALUES(?,?,?,?,?,?,?,?,?,?)',args:[date,symbol,100,101,99,100,1000,100000,'test','2026-12-10T10:00:00Z']});}
async function fill(db,id,signal,strategy,symbol,side,qty,price,at,pnl){await db.execute({sql:'INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[id,'paper_v2',signal,strategy,symbol,side,qty,price,at,at,'daily_entry',pnl,side==='BUY'?-price*qty:price*qty]});}
async function position(db,strategy,symbol,qty,entry,entryAt,mark,markAt){await db.execute({sql:'INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',strategy,symbol,qty,entry,entryAt,entry,mark,markAt,'2026-12-10T10:00:00+05:30']});}
// Latest bar date 2026-12-10, so the 14-day window is 2026-11-27 to 2026-12-10.
async function seed(db){
 for(const d of ['2026-11-27','2026-12-01','2026-12-05','2026-12-08','2026-12-09','2026-12-10'])await bar(db,d,'ABB-EQ');
 // Open trade filled inside the window: (110-100)*10 = +100.
 await fill(db,1,'b1',1,'ABB-EQ','BUY',10,100,'2026-12-08T09:15:00+05:30',0);
 await position(db,1,'ABB-EQ',10,100,'2026-12-08T09:15:00+05:30',110,'2026-12-10T15:00:00+05:30');
 // Closed trade filled inside the window: realised +100.
 await fill(db,2,'b2',1,'ACC-EQ','BUY',5,200,'2026-12-01T09:15:00+05:30',0);
 await fill(db,3,'s2',1,'ACC-EQ','SELL',5,220,'2026-12-05T09:15:00+05:30',100);
 // Opened before the window, closed inside it: realised -200. Included.
 await fill(db,4,'b3',2,'TCS-EQ','BUY',2,1000,'2026-11-20T09:15:00+05:30',0);
 await fill(db,5,'s3',2,'TCS-EQ','SELL',2,900,'2026-12-02T09:15:00+05:30',-200);
 // Open trade opened before the window, still open: excluded.
 await fill(db,6,'b4',3,'INFY-EQ','BUY',4,500,'2026-11-20T09:15:00+05:30',0);
 await position(db,3,'INFY-EQ',4,500,'2026-11-20T09:15:00+05:30',550,'2026-12-10T15:00:00+05:30');
 // Filled after the window end: excluded.
 await fill(db,7,'b5',1,'WIPRO-EQ','BUY',1,300,'2026-12-11T09:15:00+05:30',0);
 // Open trade inside the window with no recorded mark: row present, pnl null.
 await fill(db,8,'b6',1,'HCL-EQ','BUY',3,300,'2026-12-09T09:15:00+05:30',0);
 await position(db,1,'HCL-EQ',3,300,'2026-12-09T09:15:00+05:30',null,null);
}

describe('results-2week view (isolated fixture)',()=>{
 it('is a registered ledger view with a 14-day window ending at the latest bar date',async()=>{
  expect(LEDGER_VIEWS).toContain('results-2week');
  const db=await fixture();await seed(db);
  const r=await read(db,{view:'results-2week'});
  expect(r.available).toBe(true);
  expect(r.window).toEqual({start:'2026-11-27',end:'2026-12-10',title:'27 Nov – 10 Dec'});
  expect(r.max_rows_per_call).toBe(RESULTS2WEEK_MAX_ROWS);
  expect(r.rows_read).toBeLessThanOrEqual(RESULTS2WEEK_MAX_ROWS);
  expect(r.truncated).toBe(false);
 });
 it('applies the window rule and labels each row open or closed',async()=>{
  const db=await fixture();await seed(db);
  const r=await read(db,{view:'results-2week'});
  const bySymbol=new Map(r.rows.map(x=>[x.symbol,x]));
  expect([...bySymbol.keys()].sort()).toEqual(['ABB-EQ','ACC-EQ','HCL-EQ','TCS-EQ']);
  expect(bySymbol.get('ABB-EQ')).toMatchObject({status:'open',pnl:100,pnl_kind:'unrealised',mark_price:110});
  expect(bySymbol.get('ACC-EQ')).toMatchObject({status:'closed',pnl:100,pnl_kind:'realised',realized_pnl:100,exit_price:220});
  expect(bySymbol.get('TCS-EQ')).toMatchObject({status:'closed',pnl:-200,realized_pnl:-200});
  expect(bySymbol.get('HCL-EQ')).toMatchObject({status:'open',pnl:null,mark_price:null});
  // Best first; the row without a price goes last.
  expect(r.rows.map(x=>x.symbol)).toEqual(['ABB-EQ','ACC-EQ','TCS-EQ','HCL-EQ']);
  expect(r.summary).toMatchObject({fills:4,closed:2,open:2,wins:1,losses:1,win_rate:0.5,total_pnl:0,closed_pnl:-100,open_pnl:100,missing_price_rows:1});
  expect(r.summary.best).toMatchObject({symbol:'ABB-EQ',pnl:100});
  expect(r.summary.worst).toMatchObject({symbol:'TCS-EQ',pnl:-200});
 });
 it('14-day total equals the sum of the same trades in the existing trades + positions views',async()=>{
  const db=await fixture();await seed(db);
  const r=await read(db,{view:'results-2week'});
  const trades=await read(db,{view:'trades'});
  const positions=await read(db,{view:'positions'});
  const closedTotal=r.rows.filter(x=>x.status==='closed').reduce((a,x)=>{
   const t=trades.rows.find(y=>y.strategy===x.strategy&&y.symbol===x.symbol);
   expect(t).toBeDefined();
   expect(t.realized_pnl).toBeCloseTo(x.pnl);
   return a+(t?.realized_pnl??0);
  },0);
  const openTotal=r.rows.filter(x=>x.status==='open').reduce((a,x)=>{
   const p=positions.rows.find(y=>y.strategy===x.strategy&&y.symbol===x.symbol);
   expect(p).toBeDefined();
   if(x.pnl===null){expect(p.unrealized_pnl).toBeNull();return a;}
   expect(p.unrealized_pnl).toBeCloseTo(x.pnl);
   return a+p.unrealized_pnl;
  },0);
  expect(r.summary.total_pnl).toBeCloseTo(closedTotal+openTotal);
  expect(r.summary.closed_pnl).toBeCloseTo(closedTotal);
  expect(r.summary.open_pnl).toBeCloseTo(openTotal);
 });
 it('uses a few bounded, index-friendly queries and no per-symbol queries',async()=>{
  const db=await fixture();await seed(db);
  const seen=[];const exec=async(sql,args)=>{seen.push(sql);return (await db.execute({sql,args})).rows;};
  const out=await readDashboard(parseOptions({view:'results-2week'}),exec,new Date('2026-12-10T10:00:00Z'));
  expect(out.available).toBe(true);
  // latest-bar lookup, window fills, older fills for the one orphan sell (TCS), open-position marks
  expect(seen.length).toBe(4);
  expect(seen[0]).toMatch(/MAX\(trade_date\)/);
  for(const q of seen.slice(1)){expect(q).toMatch(/LIMIT/i);expect(q).not.toMatch(/date\(/i);expect(q).not.toMatch(/\(\s*SELECT/i);}
  expect(seen[1]).toMatch(/FROM paper_fills WHERE namespace=\? AND filled_at>=\? AND filled_at<\?/);
  expect(out.rows_read).toBeLessThanOrEqual(RESULTS2WEEK_MAX_ROWS);
 });
 it('the window query uses the (namespace, filled_at) index',async()=>{
  const db=await fixture();await seed(db);
  const seen=[];const exec=async(sql,args)=>{seen.push({sql,args});return (await db.execute({sql,args})).rows;};
  await readDashboard(parseOptions({view:'results-2week'}),exec,new Date('2026-12-10T10:00:00Z'));
  const q=seen[1];
  const plan=(await db.execute({sql:'EXPLAIN QUERY PLAN '+q.sql,args:q.args})).rows.map(r=>r.detail).join(' | ');
  expect(plan).toMatch(/paper_fills_day_idx/);
  expect(plan).not.toMatch(/SCAN/);
 });
 it('pairs one SELL with only one BUY: a second BUY before any SELL is not double counted',async()=>{
  const db=await fixture();
  await bar(db,'2026-12-10','ABB-EQ');
  await fill(db,1,'d1',1,'ABB-EQ','BUY',5,100,'2026-12-03T09:15:00+05:30',0);
  await fill(db,2,'d2',1,'ABB-EQ','BUY',5,102,'2026-12-04T09:15:00+05:30',0);
  await fill(db,3,'d3',1,'ABB-EQ','SELL',10,110,'2026-12-08T09:15:00+05:30',80);
  const r=await read(db,{view:'results-2week'});
  expect(r.rows.length).toBe(1);
  expect(r.rows[0]).toMatchObject({status:'closed',entry_fill_id:2,pnl:80});
  expect(r.summary.total_pnl).toBe(80);
 });
 it('an old open BUY does not hide a later trade on the same stock',async()=>{
  const db=await fixture();
  await bar(db,'2026-12-10','ABB-EQ');
  await fill(db,1,'e1',1,'ABB-EQ','BUY',5,100,'2026-12-02T09:15:00+05:30',0);
  await fill(db,2,'e2',1,'ABB-EQ','SELL',5,90,'2026-12-03T09:15:00+05:30',-50);
  await fill(db,3,'e3',1,'ABB-EQ','BUY',5,95,'2026-12-05T09:15:00+05:30',0);
  await position(db,1,'ABB-EQ',5,95,'2026-12-05T09:15:00+05:30',100,'2026-12-10T15:00:00+05:30');
  const r=await read(db,{view:'results-2week'});
  expect(r.rows.map(x=>[x.entry_fill_id,x.status,x.pnl]).sort()).toEqual([[1,'closed',-50],[3,'open',25]]);
 });
 it('is unavailable when there is no bar date to end the window on',async()=>{
  const db=await fixture();
  const r=await read(db,{view:'results-2week'});
  expect(r.available).toBe(false);
  expect(r.rows).toEqual([]);
 });
});
