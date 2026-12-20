// @vitest-environment node
// JM-3 manual trade journal: auth fail-closed, isolated writes (only
// manual_trade_journal is ever INSERTed), slippage + broker charge math,
// missing-evening-entry reminder. Local SQLite fixture only, no Turso,
// no real secret (test-only value below).
import {mkdtempSync,rmSync,readFileSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {computeSlippage,estimateCharges,missingEntryReminder,validateEntry,createManualJournalHandler,MANUAL_JOURNAL_DDL} from '../server/manual-journal.mjs';

const TEST_SECRET='test-only-journal-secret';
const clients=[];afterEach(()=>{clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});});

async function fixture({withJournal=true}={}){
 const dir=mkdtempSync(join(tmpdir(),'atlas-journal-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(`
 CREATE TABLE paper_fills(id INTEGER PRIMARY KEY AUTOINCREMENT,namespace TEXT NOT NULL,signal_id TEXT NOT NULL,strategy INTEGER NOT NULL,symbol TEXT NOT NULL,side TEXT NOT NULL,qty INTEGER NOT NULL,price REAL NOT NULL,quote_at TEXT NOT NULL,filled_at TEXT NOT NULL,reason TEXT NOT NULL,realized_pnl REAL NOT NULL,cashflow REAL NOT NULL);
 CREATE TABLE paper_top_picks(namespace TEXT NOT NULL,bar_date TEXT NOT NULL,strategy INTEGER NOT NULL,rank INTEGER NOT NULL,state TEXT NOT NULL,label TEXT NOT NULL,symbol TEXT,signal_id TEXT,ref_close REAL,PRIMARY KEY(namespace,bar_date,strategy,rank));
 INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow)
  VALUES('paper_v2','sig-1',1,'TCS-EQ','BUY',100,1000,'2026-12-18T04:00:00Z','2026-12-18T04:00:00Z','daily_entry',0,-100000);
 INSERT INTO paper_top_picks VALUES('paper_v2','2026-12-17',1,1,'FINAL','TOP_PICK','TCS-EQ','sig-1',990);
 INSERT INTO paper_top_picks VALUES('paper_v2','2026-12-17',2,1,'FINAL','TOP_PICK','INFY-EQ','sig-2',1500);`);
 if(withJournal)await db.executeMultiple(MANUAL_JOURNAL_DDL);
 const seen=[];
 const execute=async(sql,args=[])=>{seen.push(sql);const r=await db.execute({sql,args});return {rows:r.rows,lastInsertRowid:r.lastInsertRowid};};
 return {db,execute,seen};
}
function mockRes(){const res={statusCode:null,body:null,headers:{},setHeader(k,v){res.headers[k]=v;},status(c){res.statusCode=c;return res;},json(b){res.body=b;return res;}};return res;}
const NOW=new Date('2026-12-18T13:00:00Z'); // 18:30 IST 2026-12-18
function handlerFor(execute,env={MANUAL_JOURNAL_SECRET:TEST_SECRET}){
 return createManualJournalHandler({env,execute,now:()=>NOW});
}
const post=(body,secret=TEST_SECRET)=>({method:'POST',headers:secret?{'x-manual-journal-secret':secret}:{},query:{},body,socket:{remoteAddress:'127.0.0.1'}});
const get=(query={},secret=TEST_SECRET)=>({method:'GET',headers:secret?{'x-manual-journal-secret':secret}:{},query,socket:{remoteAddress:'127.0.0.1'}});
const ENTRY={symbol:'tcs',fill_price:1010,qty:4,broker:'groww',side:'BUY',trade_date:'2026-12-18'};

describe('slippage math',()=>{
 it('BUY above paper ref: raw + adverse bps and INR',()=>{
  const s=computeSlippage({side:'BUY',fillPrice:1010,qty:4,paperRefPrice:1000});
  expect(s.bps).toBeCloseTo(100,6);expect(s.inr).toBeCloseTo(40,6);
  expect(s.adverseBps).toBeCloseTo(100,6);expect(s.adverseInr).toBeCloseTo(40,6);
 });
 it('SELL below paper ref is adverse even though raw bps is negative',()=>{
  const s=computeSlippage({side:'SELL',fillPrice:990,qty:4,paperRefPrice:1000});
  expect(s.bps).toBeCloseTo(-100,6);expect(s.adverseBps).toBeCloseTo(100,6);expect(s.adverseInr).toBeCloseTo(40,6);
 });
 it('no paper ref means null slippage, never invented',()=>{
  expect(computeSlippage({side:'BUY',fillPrice:1010,qty:4,paperRefPrice:null})).toEqual({bps:null,inr:null,adverseBps:null,adverseInr:null});
 });
});

describe('broker charge estimates (delivery, estimate only)',()=>{
 it('fyers brokerage is min(20, 0.3%) and statutory parts are present',()=>{
  const c=estimateCharges({broker:'fyers',side:'BUY',fillPrice:1000,qty:4}); // turnover 4000
  expect(c.turnoverInr).toBe(4000);expect(c.brokerageInr).toBeCloseTo(12,2); // 0.3% of 4000
  expect(c.sttInr).toBe(4); // 0.1% rounded to nearest rupee
  expect(c.stampInr).toBeCloseTo(0.6,2); // 0.015% buy only
  expect(c.dpInr).toBe(0);
  expect(c.totalInr).toBeGreaterThan(c.brokerageInr+c.sttInr);
  expect(c.estimate).toBe(true);
 });
 it('groww and upstox brokerage differ; caps apply on big orders',()=>{
  const g=estimateCharges({broker:'groww',side:'BUY',fillPrice:1000,qty:4});
  const u=estimateCharges({broker:'upstox',side:'BUY',fillPrice:1000,qty:4});
  expect(g.brokerageInr).toBeCloseTo(4,2); // 0.1% of 4000
  expect(u.brokerageInr).toBe(20); // min(20, 2.5%)
  expect(estimateCharges({broker:'groww',side:'BUY',fillPrice:1000,qty:100}).brokerageInr).toBe(20);
  expect(estimateCharges({broker:'fyers',side:'BUY',fillPrice:1000,qty:100}).brokerageInr).toBe(20);
 });
 it('SELL has no stamp duty and carries a DP estimate',()=>{
  const c=estimateCharges({broker:'fyers',side:'SELL',fillPrice:1000,qty:4});
  expect(c.stampInr).toBe(0);expect(c.dpInr).toBeCloseTo(14.75,2); // 12.50 + 18% GST
 });
 it('unknown broker is rejected',()=>{
  expect(()=>estimateCharges({broker:'zerodha',side:'BUY',fillPrice:100,qty:1})).toThrow('BAD_REQUEST');
 });
});

describe('validation',()=>{
 it('normalises symbol/side/broker and defaults date to today IST',()=>{
  const v=validateEntry({symbol:' tcs ',fill_price:'1010.5',qty:'4',broker:'Groww',side:'buy'},'2026-12-18');
  expect(v).toMatchObject({symbol:'TCS',fillPrice:1010.5,qty:4,broker:'groww',side:'BUY',tradeDate:'2026-12-18'});
 });
 it.each([
  [{symbol:'',fill_price:10,qty:1,broker:'groww'},'symbol'],
  [{symbol:'TCS',fill_price:0,qty:1,broker:'groww'},'fill_price'],
  [{symbol:'TCS',fill_price:10,qty:0,broker:'groww'},'qty'],
  [{symbol:'TCS',fill_price:10,qty:1.5,broker:'groww'},'qty'],
  [{symbol:'TCS',fill_price:10,qty:1,broker:'nope'},'broker'],
  [{symbol:'TCS',fill_price:10,qty:1,broker:'groww',side:'HOLD'},'side'],
  [{symbol:'TCS',fill_price:10,qty:1,broker:'groww',trade_date:'2026-12-19'},'trade_date'], // future vs today
  [{symbol:'TCS',fill_price:10,qty:1,broker:'groww',trade_date:'18-12-2026'},'trade_date'],
 ])('rejects bad %s', (input)=>{
  expect(()=>validateEntry(input,'2026-12-18')).toThrow('BAD_REQUEST');
 });
});

describe('missing evening entry reminder',()=>{
 it('reminds when picks/exits exist but nothing logged',()=>{
  const r=missingEntryReminder({expectedSymbols:['TCS-EQ','INFY-EQ'],loggedSymbols:[]});
  expect(r.needed).toBe(true);expect(r.missingSymbols).toEqual(['INFY-EQ','TCS-EQ']);
 });
 it('no reminder when every expected symbol is logged (EQ suffix ignored)',()=>{
  const r=missingEntryReminder({expectedSymbols:['TCS-EQ'],loggedSymbols:['TCS']});
  expect(r.needed).toBe(false);expect(r.missingSymbols).toEqual([]);
 });
 it('no reminder on a day with nothing actionable',()=>{
  expect(missingEntryReminder({expectedSymbols:[],loggedSymbols:[]}).needed).toBe(false);
 });
});

describe('handler auth (fail closed)',()=>{
 it('503 when MANUAL_JOURNAL_SECRET is unset, for POST and GET',async()=>{
  const {execute}=await fixture();
  for(const req of [post(ENTRY),get()]){
   const res=mockRes();await handlerFor(execute,{}) (req,res);
   expect(res.statusCode).toBe(503);expect(res.body.error.code).toBe('JOURNAL_NOT_CONFIGURED');
  }
 });
 it('401 on wrong or missing secret, and nothing is written',async()=>{
  const {db,execute}=await fixture();
  for(const secret of ['wrong-secret',null]){
   const res=mockRes();await handlerFor(execute)(post(ENTRY,secret),res);
   expect(res.statusCode).toBe(401);
  }
  const rows=(await db.execute('SELECT COUNT(*) AS n FROM manual_trade_journal')).rows;
  expect(Number(rows[0].n)).toBe(0);
 });
 it('405 on other methods even with the secret',async()=>{
  const {execute}=await fixture();const res=mockRes();
  await handlerFor(execute)({method:'DELETE',headers:{'x-manual-journal-secret':TEST_SECRET},query:{},socket:{}},res);
  expect(res.statusCode).toBe(405);
 });
});

describe('handler writes are isolated to manual_trade_journal',()=>{
 it('POST auto-matches the paper fill, stores slippage + charges, touches no paper table',async()=>{
  const {db,execute,seen}=await fixture();
  const res=mockRes();await handlerFor(execute)(post(ENTRY),res);
  expect(res.statusCode).toBe(201);
  expect(res.body.entry).toMatchObject({symbol:'TCS',side:'BUY',broker:'groww',qty:4,linked_paper_signal_id:'sig-1'});
  expect(res.body.entry.paper_ref_price).toBe(1000);
  expect(res.body.entry.slippage_bps).toBeCloseTo(100,6);
  expect(res.body.entry.slippage_inr).toBeCloseTo(40,6);
  expect(res.body.entry.estimated_charges_inr).toBeGreaterThan(0);
  const writes=seen.filter(s=>/^\s*(INSERT|UPDATE|DELETE)/i.test(s));
  expect(writes).toHaveLength(1);expect(writes[0]).toMatch(/INSERT INTO manual_trade_journal/i);
  const fills=(await db.execute('SELECT COUNT(*) AS n FROM paper_fills')).rows;
  expect(Number(fills[0].n)).toBe(1); // paper book untouched
 });
 it('explicit paper_ref_price wins over auto-match; unmatched symbol stores null slippage',async()=>{
  const {execute}=await fixture();
  const res=mockRes();await handlerFor(execute)(post({symbol:'RELIANCE',fill_price:2500,qty:2,broker:'upstox',side:'BUY',trade_date:'2026-12-18'}),res);
  expect(res.statusCode).toBe(201);expect(res.body.entry.paper_ref_price).toBeNull();expect(res.body.entry.slippage_bps).toBeNull();
  const res2=mockRes();await handlerFor(execute)(post({...ENTRY,paper_ref_price:990}),res2);
  expect(res2.body.entry.paper_ref_price).toBe(990);
 });
 it('400 on invalid entry, nothing written',async()=>{
  const {db,execute}=await fixture();const res=mockRes();
  await handlerFor(execute)(post({...ENTRY,qty:0}),res);
  expect(res.statusCode).toBe(400);
  expect(Number((await db.execute('SELECT COUNT(*) AS n FROM manual_trade_journal')).rows[0].n)).toBe(0);
 });
 it('duplicate submit with same client_request_id writes once (idempotent)',async()=>{
  const {db,execute}=await fixture();
  const body={...ENTRY,client_request_id:'test-request-0001'};
  const first=mockRes();await handlerFor(execute)(post(body),first);
  expect(first.statusCode).toBe(201);
  const second=mockRes();await handlerFor(execute)(post(body),second);
  expect(second.statusCode).toBe(200);expect(second.body.duplicate).toBe(true);
  expect(second.body.entry.id).toBe(first.body.entry.id);
  expect(Number((await db.execute('SELECT COUNT(*) AS n FROM manual_trade_journal')).rows[0].n)).toBe(1);
  const third=mockRes();await handlerFor(execute)(post({...ENTRY,client_request_id:'test-request-0002'}),third);
  expect(third.statusCode).toBe(201);
  expect(Number((await db.execute('SELECT COUNT(*) AS n FROM manual_trade_journal')).rows[0].n)).toBe(2);
 });
 it('503 (fail closed) when the journal table does not exist yet',async()=>{
  const {execute}=await fixture({withJournal:false});const res=mockRes();
  await handlerFor(execute)(post(ENTRY),res);
  expect(res.statusCode).toBe(503);expect(res.body.error.code).toBe('JOURNAL_SCHEMA_MISSING');
 });
});

describe('handler GET (tiny reads + reminder)',()=>{
 it('reminder lists unlogged pick symbols; clears once logged; positions aggregate',async()=>{
  const {execute,seen}=await fixture();
  const before=mockRes();await handlerFor(execute)(get({date:'2026-12-18'}),before);
  expect(before.statusCode).toBe(200);
  expect(before.body.reminder.needed).toBe(true);
  expect(before.body.reminder.missingSymbols).toEqual(['INFY-EQ','TCS-EQ']);
  await handlerFor(execute)(post(ENTRY),mockRes());
  await handlerFor(execute)(post({symbol:'INFY',fill_price:1510,qty:2,broker:'fyers',side:'BUY',trade_date:'2026-12-18'}),mockRes());
  const after=mockRes();await handlerFor(execute)(get({date:'2026-12-18'}),after);
  expect(after.body.reminder.needed).toBe(false);
  expect(after.body.entries).toHaveLength(2);
  expect(after.body.positions).toEqual(expect.arrayContaining([
   expect.objectContaining({symbol:'TCS',net_qty:4}),expect.objectContaining({symbol:'INFY',net_qty:2})]));
  expect(seen.filter(s=>/SELECT/i.test(s)).every(s=>/LIMIT/i.test(s)||/GROUP BY/i.test(s))).toBe(true);
 });
 it('schema.sql carries the additive journal table + date/symbol index',()=>{
  const sql=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8');
  expect(sql).toMatch(/CREATE TABLE IF NOT EXISTS manual_trade_journal\(/);
  expect(sql).toMatch(/CREATE INDEX IF NOT EXISTS manual_trade_journal_date_symbol_idx ON manual_trade_journal\(trade_date,symbol\)/);
 });
});
