// @vitest-environment node
// Top Picks filtered book (book=top_picks): paper_v2 rows kept only when
// they came from a FINAL rank-1 paper_top_picks signal. Isolated local
// libSQL only. Never connects to Turso or writes any production database.
import {readFileSync,mkdtempSync,rmSync} from 'node:fs';import {tmpdir} from 'node:os';import {join} from 'node:path';
import {createClient} from '@libsql/client';import {afterEach,describe,it,expect} from 'vitest';
import {readDashboard,parseOptions,resetCoverageCountsCache} from '../server/data.mjs';
import {BOOKS,TOP_PICKS_BOOK,ARCHIVE_BOOK,ACTIVE_BOOK,isBook} from '../server/books.mjs';

const clients=[];afterEach(()=>{resetCoverageCountsCache();clients.splice(0).forEach(({db,dir})=>{db.close();rmSync(dir,{recursive:true,force:true});});});
const picksSchema=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8').split('\n').filter(l=>/CREATE (TABLE|INDEX) IF NOT EXISTS paper_top_picks/.test(l)).join('\n');
const costsSchema=readFileSync(process.cwd()+'/automation/paper-trading/schema.sql','utf8').split('\n').filter(l=>/CREATE TABLE IF NOT EXISTS paper_fill_costs\(/.test(l)).join('\n');
const now=new Date('2026-12-11T10:00:00+05:30');
const run=db=>async(sql,args)=>(await db.execute({sql,args})).rows;
const read=(db,q)=>readDashboard(parseOptions(q),run(db),now);
const comp=JSON.stringify({strength:1.5});

async function fixture({picks=true,seed=true}={}){
 const dir=mkdtempSync(join(tmpdir(),'atlas-top-picks-book-'));const db=createClient({url:'file:'+join(dir,'isolated.db')});clients.push({db,dir});
 await db.executeMultiple(readFileSync(process.cwd()+'/tests/paper-schema.sql','utf8'));
 await db.executeMultiple(readFileSync(process.cwd()+'/server/demo-schema.sql','utf8'));
 await db.executeMultiple(costsSchema);
 if(picks)await db.executeMultiple(picksSchema);
 if(seed){
  const sig=(id,strategy,symbol,status='filled',side='BUY')=>db.execute({sql:'INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,strategy,symbol,'2026-12-09',side,status,side==='SELL'?'daily_exit':'daily_entry','2026-12-09T16:00:00+05:30','2026-12-10']});
  await sig('sig-top1',1,'AAA-EQ');await sig('sig-rank2',1,'BBB-EQ');await sig('sig-prov',3,'CCC-EQ','pending');
  await sig('sig-plain',1,'DDD-EQ');await sig('sig-top-open',2,'EEE-EQ');
  await sig('sig-sell-top',1,'AAA-EQ','filled','SELL');await sig('sig-sell-plain',1,'DDD-EQ','filled','SELL');
  await sig('sig-sell-top-pending',2,'EEE-EQ','pending','SELL');await sig('sig-sell-rank2-pending',1,'BBB-EQ','pending','SELL');await sig('sig-sell-plain-pending',1,'DDD-EQ','pending','SELL');
  const fill=(id,signal,strategy,symbol,side,qty,price,at,pnl)=>db.execute({sql:'INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[id,'paper_v2',signal,strategy,symbol,side,qty,price,at,at,'daily_entry',pnl,side==='BUY'?-price*qty:price*qty]});
  await fill(1,'sig-top1',1,'AAA-EQ','BUY',10,100,'2026-12-10T09:20:00+05:30',0);
  await fill(2,'sig-sell-top',1,'AAA-EQ','SELL',10,110,'2026-12-11T09:20:00+05:30',100);
  await fill(3,'sig-rank2',1,'BBB-EQ','BUY',5,50,'2026-12-10T09:21:00+05:30',0);
  await fill(4,'sig-plain',1,'DDD-EQ','BUY',5,20,'2026-12-10T09:22:00+05:30',0);
  await fill(5,'sig-sell-plain',1,'DDD-EQ','SELL',5,18,'2026-12-11T09:21:00+05:30',-10);
  await fill(6,'sig-top-open',2,'EEE-EQ','BUY',4,200,'2026-12-10T09:23:00+05:30',0);
  const pos=(strategy,symbol,qty,entry,mark)=>db.execute({sql:'INSERT INTO paper_positions VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',strategy,symbol,qty,entry,'2026-12-10T09:20:00+05:30',Math.max(entry,mark),mark,'2026-12-11T09:59:40+05:30','2026-12-11T09:59:40+05:30']});
  await pos(1,'BBB-EQ',5,50,55);await pos(2,'EEE-EQ',4,200,210);
  const cost=(fillId,strategy,symbol,side,turnover,total)=>db.execute({sql:'INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',fillId,'2026-12-10',strategy,symbol,'INE000000000',side,turnover,'FIXTURE_POLICY_v1',JSON.stringify({total}),total,'2026-12-10T09:20:00+05:30',side==='BUY'?-turnover:turnover,(side==='BUY'?-turnover:turnover)-total]});
  await cost(1,1,'AAA-EQ','BUY',100000,50);await cost(2,1,'AAA-EQ','SELL',110000,55);await cost(3,1,'BBB-EQ','BUY',25000,20);
  if(picks){
   const pick=(strategy,rank,state,label,symbol,sid)=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-12-09',strategy,rank,state,label,symbol,sid,80,0,comp,3,3,0,'[]',100,150,0,15000,'top_pick_v1','2026-12-09T16:00:00+05:30','2026-12-09T16:00:00+05:30']});
   await pick(1,1,'FINAL','TOP_PICK','AAA-EQ','sig-top1');
   await pick(1,2,'FINAL','BACKUP','BBB-EQ','sig-rank2');
   await pick(3,1,'PROVISIONAL','TOP_PICK','CCC-EQ','sig-prov');
   await pick(2,1,'FINAL','TOP_PICK','EEE-EQ','sig-top-open');
  }
 }
 return db;
}

describe('top picks filtered book',()=>{
 it('book allowlist includes top_picks; unknown books still reject',()=>{
  expect(TOP_PICKS_BOOK).toBe('top_picks');
  expect(BOOKS).toEqual(['paper_v2','top_picks','paper_v1']);
  expect(ACTIVE_BOOK).toBe('paper_v2');expect(ARCHIVE_BOOK).toBe('paper_v1');
  expect(isBook('top_picks')).toBe(true);
  expect(parseOptions({book:'top_picks'}).book).toBe('top_picks');
  expect(()=>parseOptions({book:'top-picks'})).toThrow('BAD_REQUEST');
  expect(()=>parseOptions({book:'paper_demo_v1'})).toThrow('BAD_REQUEST');
 });

 it('signals, fills, positions and trades keep only FINAL rank-1 trades incl. closing SELLs',async()=>{
  const db=await fixture();
  const signals=await read(db,{view:'signals',book:'top_picks'});
  expect(signals).toMatchObject({book:'top_picks',namespace:'paper_v2',isArchive:false,filteredBook:'top_picks',available:true,total:4});
  expect(signals.rows.map(r=>r.id).sort()).toEqual(['sig-sell-top','sig-sell-top-pending','sig-top-open','sig-top1']);
  const fills=await read(db,{view:'fills',book:'top_picks'});
  expect(fills.total).toBe(3);
  expect(fills.rows.map(r=>r.id)).toEqual([2,6,1]); // open BUY, closing SELL, opening BUY
  const positions=await read(db,{view:'positions',book:'top_picks'});
  expect(positions.total).toBe(1);
  expect(positions.rows[0]).toMatchObject({strategy:2,symbol:'EEE-EQ',unrealized_pnl:40});
  const trades=await read(db,{view:'trades',book:'top_picks'});
  expect(trades).toMatchObject({filteredBook:'top_picks',available:true,total:1});
  expect(trades.rows[0]).toMatchObject({symbol:'AAA-EQ',entry_fill_id:1,exit_price:110,realized_pnl:100});
  const costs=await read(db,{view:'costs',book:'top_picks'});
  expect(costs.total).toBe(2);
  expect(costs.rows.map(r=>r.fill_id).sort()).toEqual([1,2]);
 });

 it('overview recomputes totals and per-strategy P&L from the filtered subset only',async()=>{
  const db=await fixture();
  const o=await read(db,{view:'overview',book:'top_picks'});
  expect(o).toMatchObject({book:'top_picks',namespace:'paper_v2',isArchive:false,filteredBook:'top_picks',available:true,cappedLedger:null,dailyHistory:[],latestSnapshot:null});
  expect(o.totals).toMatchObject({filledOrders:3,closedTrades:1,openPositions:1,realized:100,unrealized:40,total:140,daily:null,pendingSignals:1});
  expect(o.closedStats).toMatchObject({count:1,winRate:100,matchedClosures:1});
  expect(o.performance.find(r=>r.strategy===1)).toMatchObject({closedTrades:1,realized:100,openPositions:0,unrealized:0});
  expect(o.performance.find(r=>r.strategy===2)).toMatchObject({closedTrades:0,realized:0,openPositions:1,unrealized:40});
  expect(o.positions.map(r=>r.symbol)).toEqual(['EEE-EQ']);
  expect(o.recentFills.map(r=>r.id)).toEqual([2,6,1]);
  expect(o.recentSignals.map(r=>r.symbol+'/'+r.side+'/'+r.status).sort()).toEqual(['AAA-EQ/BUY/filled','AAA-EQ/SELL/filled','EEE-EQ/BUY/filled','EEE-EQ/SELL/pending']);
 });

 it('empty and missing paper_top_picks return clean empty responses, never a crash',async()=>{
  const empty=await fixture({seed:false});
  for(const view of ['signals','fills','positions','trades','costs']){
   const r=await read(empty,{view,book:'top_picks'});
   expect(r).toMatchObject({filteredBook:'top_picks',available:true,total:0,rows:[]});
  }
  const eo=await read(empty,{view:'overview',book:'top_picks'});
  expect(eo.totals).toMatchObject({filledOrders:0,closedTrades:0,openPositions:0,realized:0,unrealized:0,total:0});
  expect(eo.cappedLedger).toBeNull();
  const missing=await fixture({picks:false});
  for(const view of ['signals','fills','positions','trades','costs']){
   const r=await read(missing,{view,book:'top_picks'});
   expect(r).toMatchObject({filteredBook:'top_picks',available:true,total:0,rows:[]});
  }
  const mo=await read(missing,{view:'overview',book:'top_picks'});
  expect(mo).toMatchObject({filteredBook:'top_picks',available:true,cappedLedger:null,dailyHistory:[],latestSnapshot:null});
  expect(mo.totals).toMatchObject({filledOrders:0,realized:0,total:0});
 });

 it('paper_v2 and paper_v1 responses are unchanged and carry no filteredBook flag',async()=>{
  const db=await fixture();
  const fills=await read(db,{view:'fills',book:'paper_v2'});
  expect(fills.total).toBe(6);expect(fills).not.toHaveProperty('filteredBook');expect(fills).not.toHaveProperty('available');
  const o=await read(db,{view:'overview',book:'paper_v2'});
  expect(o).not.toHaveProperty('filteredBook');
  expect(o.totals).toMatchObject({filledOrders:6,closedTrades:2,openPositions:2,realized:90});
  expect(o.cappedLedger).not.toBeNull();
  expect(o.performance[0]).not.toHaveProperty('unrealized');
  const archive=await read(db,{view:'fills',book:'paper_v1'});
  expect(archive).toMatchObject({book:'paper_v1',namespace:'paper_v1',isArchive:true,total:0,rows:[]});
  expect(archive).not.toHaveProperty('filteredBook');
 });

 it('analytics in top_picks mode returns unavailable with zero reads, never full-book numbers',async()=>{
  let reads=0;const counting=async()=>{reads++;throw new Error('must not read');};
  const r=await readDashboard(parseOptions({view:'analytics',book:'top_picks'}),counting,now);
  expect(reads).toBe(0);
  expect(r).toEqual({ok:true,available:false,book:'top_picks',namespace:'paper_v2',filteredBook:'top_picks',isArchive:false,reason:'not_applicable_filtered_book',message:'Net-of-cost book and EOD snapshots apply to the full paper_v2 ledger only, not the Top Picks filtered subset.'});
  expect(r).not.toHaveProperty('totals');expect(r).not.toHaveProperty('eods');expect(r).not.toHaveProperty('capped_master_ledger');
  const db=await fixture();
  const full=await read(db,{view:'analytics',book:'paper_v2'});
  expect(full.book).toBe('paper_v2');expect(full).not.toHaveProperty('filteredBook');expect(full.reason).not.toBe('not_applicable_filtered_book');
 });

 it('exit SELL signals of Top Pick positions show in signals and overview, others stay out',async()=>{
  const db=await fixture();
  const signals=await read(db,{view:'signals',book:'top_picks'});
  const sells=signals.rows.filter(r=>r.side==='SELL');
  expect(sells.map(r=>r.id).sort()).toEqual(['sig-sell-top','sig-sell-top-pending']);
  expect(sells.find(r=>r.id==='sig-sell-top')).toMatchObject({status:'filled',fill_qty:10,fill_price:110});
  expect(sells.find(r=>r.id==='sig-sell-top-pending')).toMatchObject({status:'pending',symbol:'EEE-EQ'});
  expect(signals.rows.map(r=>r.id)).not.toContain('sig-sell-rank2-pending');
  expect(signals.rows.map(r=>r.id)).not.toContain('sig-sell-plain');
  expect(signals.rows.map(r=>r.id)).not.toContain('sig-sell-plain-pending');
  const o=await read(db,{view:'overview',book:'top_picks'});
  expect(o.totals.pendingSignals).toBe(1);
  expect(o.recentSignals.filter(r=>r.side==='SELL').map(r=>r.symbol+'/'+r.status).sort()).toEqual(['AAA-EQ/filled','EEE-EQ/pending']);
 });

 it('stale unfilled SELLs match the BUY open at their creation, both directions',async()=>{
  const db=await fixture({seed:false});
  const sig=(id,strategy,symbol,status,side,created)=>db.execute({sql:'INSERT INTO paper_signals VALUES(?,?,?,?,?,?,?,?,?,?)',args:['paper_v2',id,strategy,symbol,'2026-12-10',side,status,side==='SELL'?'daily_exit':'daily_entry',created,'2026-12-11']});
  const fill=(id,signal,strategy,symbol,side,at)=>db.execute({sql:'INSERT INTO paper_fills(id,namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[id,'paper_v2',signal,strategy,symbol,side,5,100,at,at,'daily_entry',0,side==='BUY'?-500:500]});
  const pick=(strategy,symbol,sid)=>db.execute({sql:'INSERT INTO paper_top_picks VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:['paper_v2','2026-12-10',strategy,1,'FINAL','TOP_PICK',symbol,sid,80,0,comp,3,3,0,'[]',100,150,0,15000,'top_pick_v1','2026-12-10T16:00:00+05:30','2026-12-10T16:00:00+05:30']});
  // Direction 1 (leak): non-Top-Pick BUY, stale SELL today, later Top Pick re-buy.
  await sig('sig-fff-plain',1,'FFF-EQ','filled','BUY','2026-12-09T16:00:00+05:30');
  await fill(1,'sig-fff-plain',1,'FFF-EQ','BUY','2026-12-10T09:20:00+05:30');
  await sig('sig-fff-stale',1,'FFF-EQ','ignored_stale_position','SELL','2026-12-11T09:00:00+05:30');
  await sig('sig-fff-top',1,'FFF-EQ','filled','BUY','2026-12-10T16:00:00+05:30');
  await fill(2,'sig-fff-top',1,'FFF-EQ','BUY','2026-12-11T09:30:00+05:30');
  await pick(1,'FFF-EQ','sig-fff-top');
  await sig('sig-fff-pending',1,'FFF-EQ','pending','SELL','2026-12-10T16:30:00+05:30');
  // Direction 2 (drop-out): Top Pick BUY, stale SELL today (Z offset), close, later plain re-buy.
  await sig('sig-ggg-top',2,'GGG-EQ','filled','BUY','2026-12-10T16:00:00+05:30');
  await fill(3,'sig-ggg-top',2,'GGG-EQ','BUY','2026-12-11T08:00:00+05:30');
  await pick(2,'GGG-EQ','sig-ggg-top');
  await sig('sig-ggg-stale',2,'GGG-EQ','ignored_stale_position','SELL','2026-12-11T03:30:00Z');
  await sig('sig-ggg-sell',2,'GGG-EQ','filled','SELL','2026-12-10T16:30:00+05:30');
  await fill(4,'sig-ggg-sell',2,'GGG-EQ','SELL','2026-12-11T09:10:00+05:30');
  await sig('sig-ggg-plain',2,'GGG-EQ','filled','BUY','2026-12-10T16:00:00+05:30');
  await fill(5,'sig-ggg-plain',2,'GGG-EQ','BUY','2026-12-11T09:40:00+05:30');
  const signals=await read(db,{view:'signals',book:'top_picks'});
  const ids=signals.rows.map(r=>r.id);
  expect(ids).not.toContain('sig-fff-stale');
  expect(ids).toContain('sig-ggg-stale');
  expect(ids).toContain('sig-fff-pending'); // pending still matches latest BUY overall (Top Pick)
  expect(ids).toContain('sig-ggg-sell'); // filled still matches BUY before its own fill
  const o=await read(db,{view:'overview',book:'top_picks'});
  const recent=o.recentSignals.map(r=>r.symbol+'/'+r.side+'/'+r.status);
  expect(recent).not.toContain('FFF-EQ/SELL/ignored_stale_position');
  expect(recent).toContain('GGG-EQ/SELL/ignored_stale_position');
  expect(o.signalsToday).toBe(1); // only the GGG stale SELL was created today and kept
  expect(o.totals.pendingSignals).toBe(1); // the FFF pending SELL; stale SELLs are not pending
 });
});
