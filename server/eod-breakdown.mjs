// End-of-day breakdown (Part 2): one read-only view behind a Performance
// row click. Every number is integer paise, reconciled exactly against the
// stored paper_eod figures (Live) or summed internally from FINAL rank-1
// Top Picks trades only. Missing marks stay null and are labelled
// "marks unavailable" by the UI; nothing is estimated or plugged.
// The injected select() is SELECT-only; this module imports no DB client.
import {ACTIVE_BOOK,TOP_PICKS_BOOK} from './books.mjs';
import {missingTopPicks} from './ledger-read.mjs';

const NS=ACTIVE_BOOK;
// JM-25: fills/ids are read in bounded keyset pages; the old single-shot
// 3,000-fill cap killed Top Picks breakdown permanently. A high explicit
// ceiling remains so one click stays bounded, and hitting it is reported
// as truncated, never silent.
const PAGE_ROWS=1000;
const HISTORY_FILL_CEILING=20000;
const TOP_PICK_ID_CEILING=20000;

const shiftDay=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);
// IST calendar date of a stored timestamp (mixed +05:30 and Z formats).
const istDateOf=v=>{
 if(typeof v!=='string')return null;
 const s=v.trim().replace(' ','T');
 const t=Date.parse(/([zZ]|[+-]\d\d:?\d\d)$/.test(s)?s:s+'+05:30');
 return Number.isFinite(t)?new Date(t+19800000).toISOString().slice(0,10):null;
};
const num=v=>{if(v===null||v===undefined||v==='')return null;const n=Number(v);return Number.isFinite(n)?n:null;};
// Safe-integer paise or fail closed (same rule as automation-read.mjs).
const safeInt=v=>{
 if(v===null||v===undefined)return null;
 const n=Number(v);
 if(!Number.isSafeInteger(n))throw new Error('PRECISION_UNAVAILABLE');
 return n;
};
const safeAdd=(a,b)=>{const n=a+b;if(!Number.isSafeInteger(n))throw new Error('PRECISION_UNAVAILABLE');return n;};
const sumSafe=values=>values.reduce((a,v)=>safeAdd(a,v),0);
// Decimal rupees -> integer paise, half-up away from zero (Python cents()).
export function decimalPaise(value){
 const n=num(value);if(n===null)return null;
 const s=String(n);
 const m=/^(-?)(\d+)(?:\.(\d+))?(?:[eE]([+-]?\d+))?$/.exec(s);
 if(!m)return null;
 const sign=m[1]==='-'?-1:1;
 let digits=m[2]+(m[3]??'');
 let scale=(m[3]??'').length-(m[4]?Number(m[4]):0); // value = digits * 10^-scale
 // paise = value * 100 = digits * 10^(2-scale)
 let paise;
 if(scale<=2){paise=BigInt(digits)*10n**BigInt(2-scale);}
 else{
  const drop=scale-2;
  const keep=digits.length>drop?digits.slice(0,digits.length-drop):'0';
  const dropped=digits.length>drop?digits.slice(digits.length-drop):digits.padStart(drop,'0');
  paise=BigInt(keep)+(dropped[0]>='5'?1n:0n);
 }
 const out=sign*Number(paise);
 if(!Number.isSafeInteger(out))throw new Error('PRECISION_UNAVAILABLE');
 return out;
}
const byDailyDesc=(a,b)=>{
 if(a.daily_net_paise===null&&b.daily_net_paise===null)return a.strategy-b.strategy;
 if(a.daily_net_paise===null)return 1;
 if(b.daily_net_paise===null)return -1;
 return b.daily_net_paise-a.daily_net_paise||a.strategy-b.strategy;
};
const byMoveDesc=(a,b)=>{
 if(a.day_move_paise===null&&b.day_move_paise===null)return a.symbol.localeCompare(b.symbol);
 if(a.day_move_paise===null)return 1;
 if(b.day_move_paise===null)return -1;
 return b.day_move_paise-a.day_move_paise||a.symbol.localeCompare(b.symbol);
};
export const rankStrategies=strategies=>[...strategies].sort(byDailyDesc);
export const rankStocks=stocks=>[...stocks].sort(byMoveDesc);

const parseReport=row=>{
 try{const r=JSON.parse(row.report_json);return r&&typeof r==='object'&&!Array.isArray(r)?r:null;}catch{return null;}
};
const obsMap=report=>{
 const map=new Map();
 for(const o of Array.isArray(report?.mark_observations)?report.mark_observations:[]){
  const strategy=Number(o?.strategy),symbol=typeof o?.symbol==='string'?o.symbol:null;
  if(Number.isInteger(strategy)&&strategy>=1&&strategy<=7&&symbol)map.set(strategy+'|'+symbol,o);
 }
 return map;
};
const isNewObs=o=>o&&'qty'in o&&'entry_price'in o&&'mark_price'in o&&'unrealized_paise'in o;
const archiveVariant=symbol=>{
 if(/-EQ$/.test(symbol))return symbol;
 if(/-(BE|BZ|BL|BT|SM|ST)$/.test(symbol))return symbol.replace(/-[A-Z]{2}$/,'-EQ');
 return symbol+'-EQ';
};
const keyOf=(strategy,symbol)=>strategy+'|'+symbol;

function normalizeFill(r){
 return {id:safeInt(r.id),signal_id:r.signal_id??null,strategy:Number(r.strategy),symbol:r.symbol??null,
  side:r.side,qty:safeInt(r.qty),price:num(r.price),filled_at:r.filled_at??null,
  date:istDateOf(r.filled_at),realized_paise:r.side==='SELL'?decimalPaise(r.realized_pnl):null};
}
// Latest BUY at or before a day, and the position qty it implies at that day
// (mirrors automation.py _positions_as_of: a BUY replaces, a SELL reduces).
function positionFromFills(fills,strategy,symbol,day){
 let current=null;
 for(const f of fills){
  if(f.strategy!==strategy||f.symbol!==symbol||!f.date||f.date>day)continue;
  if(f.side==='BUY')current={qty:f.qty,entry_price:f.price,buy:f};
  else if(current){current={...current,qty:current.qty-f.qty};if(current.qty<=0)current=null;}
 }
 return current;
}

export async function readEodBreakdown(options,select,now=new Date()){
 const book=options.book??ACTIVE_BOOK;
 const top=book===TOP_PICKS_BOOK;
 const readAt=now.toISOString();
 let rowsRead=0;
 const q=async(sql,args=[])=>{const rows=await select(sql,args);rowsRead+=rows.length;return rows;};
 const base={readAt,namespace:NS,book,isArchive:false,...(top?{filteredBook:TOP_PICKS_BOOK}:{}),view:'eod-breakdown'};
 const ceiling=Number.isSafeInteger(options.maxHistoryFills)&&options.maxHistoryFills>0?options.maxHistoryFills:HISTORY_FILL_CEILING;
 const tooLong=()=>({...base,available:false,mode:'day',day:options.eod_day,code:'HISTORY_TOO_LONG',truncated:true,ceiling,
  message:`Fill history exceeds the ${ceiling}-fill ceiling for one breakdown read; nothing was truncated silently.`,rows_read:rowsRead});
 // Keyset-paged fills (id cursor, page size PAGE_ROWS). Returns null when
 // the ceiling is hit (more rows exist beyond it).
 const pagedFills=async(where,args)=>{
  const out=[];let cursor=null;
  for(;;){
   const rows=cursor===null
    ? await q(`SELECT id,signal_id,strategy,symbol,side,qty,price,filled_at,realized_pnl FROM paper_fills WHERE namespace=? AND ${where} ORDER BY id LIMIT ${PAGE_ROWS}`,args)
    : await q(`SELECT id,signal_id,strategy,symbol,side,qty,price,filled_at,realized_pnl FROM paper_fills WHERE namespace=? AND ${where} AND id>? ORDER BY id LIMIT ${PAGE_ROWS}`,[...args,cursor]);
   out.push(...rows);
   if(out.length>ceiling)return null;
   if(rows.length<PAGE_ROWS)return out;
   cursor=rows.at(-1).id;
  }
 };

 // Top Picks day list: opening the section is the click that pays for this.
 if(top&&!options.eod_day){
  let first;
  try{
   const rows=await q("SELECT MIN(bar_date) AS first FROM paper_top_picks WHERE namespace=? AND state='FINAL' AND rank=1 AND signal_id IS NOT NULL",[NS]);
   first=rows[0]?.first??null;
  }catch(e){if(missingTopPicks(e))return {...base,available:true,mode:'days',days:[],rows_read:0};throw e;}
  if(!first)return {...base,available:true,mode:'days',days:[],rows_read:rowsRead};
  const days=await q('SELECT day,as_of FROM paper_eod WHERE namespace=? AND day>=? ORDER BY day DESC LIMIT 60',[NS,first]);
  return {...base,available:true,mode:'days',days:days.map(r=>({day:r.day,as_of:r.as_of})),rows_read:rowsRead};
 }

 const day=options.eod_day;
 const eodRows=await q('SELECT day,as_of,report_json FROM paper_eod WHERE namespace=? AND day<=? ORDER BY day DESC LIMIT 2',[NS,day]);
 if(!eodRows.length||eodRows[0].day!==day)
  return {...base,available:false,mode:'day',day,code:'NO_EOD',message:'No end-of-day snapshot for this day.',rows_read:rowsRead};
 const report=parseReport(eodRows[0]);
 if(!report)return {...base,available:false,mode:'day',day,code:'EOD_REPORT_UNAVAILABLE',message:'The stored end-of-day snapshot could not be read.',rows_read:rowsRead};
 const claimedBaseline=typeof report.daily_baseline_day==='string'?report.daily_baseline_day:null;
 const baselineRow=eodRows[1]&&claimedBaseline&&eodRows[1].day===claimedBaseline?eodRows[1]:null;
 const baselineReport=baselineRow?parseReport(baselineRow):null;
 const zeroBaseline=!baselineRow&&!claimedBaseline&&report.daily_baseline_known===true&&eodRows.length===1;
 const usableBaseline=Boolean(baselineRow&&baselineReport)||zeroBaseline;
 const baselineDay=baselineRow?baselineRow.day:zeroBaseline?null:claimedBaseline;
 const dailyAvailable=top
  ? usableBaseline
  : usableBaseline&&report.closing_valuation_complete===true&&report.daily_baseline_known===true;
 const obsD=obsMap(report),obsBase=baselineReport?obsMap(baselineReport):new Map();
 const anyOldObs=[...obsD.values(),...obsBase.values()].some(o=>!isNewObs(o));
 const historyNeeded=top||anyOldObs||zeroBaseline;

 // Fills: window-only for a new-format Live day; bounded all-fills history
 // when marks must be reconstructed or Top Picks pairing/cumulative is due.
 let allFills,windowFills;
 const windowStart=usableBaseline?baselineDay:shiftDay(day,-1);
 const inWindow=f=>f.date&&(zeroBaseline?f.date<=day:windowStart?f.date>windowStart&&f.date<=day:f.date===day);
 if(historyNeeded){
  const raw=await pagedFills('filled_at<?',[NS,shiftDay(day,2)]);
  if(raw===null)return tooLong();
  allFills=raw.map(normalizeFill).filter(f=>f.date&&f.date<=day);
 }else{
  const raw=await pagedFills('filled_at>=? AND filled_at<?',[NS,shiftDay(windowStart,-1),shiftDay(day,2)]);
  if(raw===null)return tooLong();
  allFills=raw.map(normalizeFill);
 }
 windowFills=allFills.filter(inWindow);

 // Top Picks membership: FINAL rank-1 BUY, and a SELL paired to the latest
 // preceding BUY for the same strategy+symbol (ledger-read pairing, in JS).
 let topIds=null;
 if(top){
  try{
   topIds=new Set();
   for(let offset=0;;offset+=PAGE_ROWS){
    const rows=await q(`SELECT signal_id FROM paper_top_picks WHERE namespace=? AND state='FINAL' AND rank=1 AND signal_id IS NOT NULL AND bar_date<=? ORDER BY bar_date,signal_id LIMIT ${PAGE_ROWS} OFFSET ${offset}`,[NS,day]);
    for(const r of rows)topIds.add(String(r.signal_id));
    if(topIds.size>TOP_PICK_ID_CEILING)return tooLong();
    if(rows.length<PAGE_ROWS)break;
   }
  }catch(e){
   if(missingTopPicks(e))return {...base,available:true,mode:'day',day,
    basis:basisOf(eodRows[0],report,baselineDay,top),totals:{daily_net_paise:0,net_total_paise:0,stored_daily_net_paise:null,stored_net_total_paise:null,daily_reconciled:null,total_reconciled:null},
    strategies:[],rows_read:rowsRead};
   throw e;
  }
  const latestBuy=new Map();
  for(const f of allFills){
   const k=keyOf(f.strategy,f.symbol);
   if(f.side==='BUY'){f.top=topIds.has(String(f.signal_id));latestBuy.set(k,f);}
   else{f.pairedBuy=latestBuy.get(k)??null;f.top=Boolean(f.pairedBuy?.top);}
  }
 }
 const isTopObs=(obs,obsDay)=>{
  if(!top)return true;
  const buys=allFills.filter(f=>f.side==='BUY'&&f.strategy===Number(obs.strategy)&&f.symbol===obs.symbol&&f.date&&f.date<=obsDay);
  return Boolean(buys.at(-1)?.top);
 };

 // Charges: window fills (Live) or every Top Picks fill to date (cumulative).
 const costFillIds=(top?allFills.filter(f=>f.top):windowFills).map(f=>f.id);
 // Cost rows are read in bounded 100-id chunks below; total rows_read is
 // reported on every response so the click cost stays visible.
 const costs=new Map();
 for(let i=0;i<costFillIds.length;i+=100){
  const chunk=costFillIds.slice(i,i+100);
  const rows=await q(`SELECT fill_id,total_paise FROM paper_fill_costs WHERE namespace=? AND fill_id IN (${chunk.map(()=>'?').join(',')}) LIMIT 100`,[NS,...chunk]);
  for(const r of rows)costs.set(safeInt(r.fill_id),safeInt(r.total_paise));
 }

 // Archive closes for old-format observations whose source was the official
 // Bhavcopy close. Exact symbol first, canonical BASE-EQ variant second.
 const archiveCloses=new Map();
 const reconstructObs=[];
 for(const [obs,obsDay] of [...obsD.values()].map(o=>[o,day]).concat([...obsBase.values()].map(o=>[o,baselineDay]))){
  if(obsDay&&!isNewObs(obs)&&String(obs.source??'').startsWith('NSE_BHAVCOPY')&&isTopObs(obs,obsDay))reconstructObs.push(obs);
 }
 if(historyNeeded&&reconstructObs.length){
  const symbols=[...new Set(reconstructObs.flatMap(o=>[o.symbol,archiveVariant(o.symbol)]))];
  const dates=[...new Set([day,baselineDay].filter(Boolean))];
  try{
   const rows=await q(`SELECT trade_date,symbol,close FROM bhavcopy_series_archive WHERE trade_date IN (${dates.map(()=>'?').join(',')}) AND symbol IN (${symbols.map(()=>'?').join(',')}) LIMIT 300`,[...dates,...symbols]);
   for(const r of rows)archiveCloses.set(r.trade_date+'|'+r.symbol,num(r.close));
  }catch(e){if(!/no such table/i.test(String(e?.message??'')))throw e;}
 }

 // Resolve one observation to an exact unrealized value, or unavailable.
 const resolveObs=(obs,obsDay)=>{
  if(!obs)return {present:false,known:true,unreal:0,qty:null,entry_price:null,mark_price:null,mark_source:null,reconstructed:false};
  const strategy=Number(obs.strategy),symbol=obs.symbol;
  if(isNewObs(obs)){
   const unreal=safeInt(obs.unrealized_paise),mark=num(obs.mark_price);
   const known=unreal!==null&&mark!==null&&mark>0;
   return {present:true,known,unreal:known?unreal:null,qty:safeInt(obs.qty),entry_price:num(obs.entry_price),
    mark_price:known?mark:null,mark_source:known?'stored':null,reconstructed:false};
  }
  const pos=positionFromFills(allFills,strategy,symbol,obsDay);
  const qty=pos?.qty??null,entry=pos?.entry_price??null;
  const close=archiveCloses.get(obsDay+'|'+symbol)??archiveCloses.get(obsDay+'|'+archiveVariant(symbol))??null;
  if(String(obs.source??'').startsWith('NSE_BHAVCOPY')&&close!==null&&close>0&&pos&&qty>0&&entry!==null){
   const unreal=safeAdd(0,(decimalPaise(close)-decimalPaise(entry))*qty);
   return {present:true,known:true,unreal,qty,entry_price:entry,mark_price:close,mark_source:'bhavcopy_archive',reconstructed:true};
  }
  return {present:true,known:false,unreal:null,qty,entry_price:entry,mark_price:null,mark_source:null,reconstructed:false};
 };

 // Stock lines.
 const stockKeys=new Map();
 const addKey=(strategy,symbol)=>stockKeys.set(keyOf(strategy,symbol),{strategy,symbol});
 for(const o of obsD.values())if(isTopObs(o,day))addKey(Number(o.strategy),o.symbol);
 if(baselineDay)for(const o of obsBase.values())if(isTopObs(o,baselineDay))addKey(Number(o.strategy),o.symbol);
 for(const f of windowFills)if(!top||f.top)addKey(f.strategy,f.symbol);

 const stocksByStrategy=new Map();
 for(const {strategy,symbol} of stockKeys.values()){
  const k=keyOf(strategy,symbol);
  const oD=obsD.get(k),oB=baselineDay?obsBase.get(k):undefined;
  const rD=resolveObs(oD,day),rB=baselineDay?resolveObs(oB,baselineDay):{present:false,known:true,unreal:0};
  const fills=windowFills.filter(f=>f.strategy===strategy&&f.symbol===symbol&&(!top||f.top));
  const sells=fills.filter(f=>f.side==='SELL'),buys=fills.filter(f=>f.side==='BUY');
  let exact=rD.known&&rB.known;
  if(!rD.present&&rB.present&&!sells.length)exact=false; // vanished without a SELL
  if(!rD.present&&buys.length&&!sells.length)exact=false; // bought, should be open
  if(sells.length&&!rB.present&&!buys.length){
   // Closed in the window with no baseline observation: exact only when
   // history proves it was not open at the baseline (paired buy in window
   // is handled above; a pre-baseline buy means a missing observation).
   const priorBuy=allFills.filter(f=>f.side==='BUY'&&f.strategy===strategy&&f.symbol===symbol&&f.date&&baselineDay&&f.date<=baselineDay).at(-1);
   if(priorBuy||!historyNeeded)exact=false;
  }
  const chargesKnown=fills.every(f=>costs.has(f.id));
  const realizedKnown=sells.every(f=>f.realized_paise!==null);
  if(!chargesKnown||!realizedKnown)exact=false;
  const realized=sumSafe(sells.map(f=>f.realized_paise??0));
  const charges=sumSafe(fills.map(f=>costs.get(f.id)??0));
  const dayMove=dailyAvailable&&exact
   ? safeAdd(safeAdd(realized,-charges),safeAdd(rD.unreal,-rB.unreal)) : null;
  const state=rD.present?(rB.present?'open':'opened_today'):'closed_today';
  const lastSell=sells.at(-1);
  const pairedEntry=lastSell?.pairedBuy?.price
   ?? allFills.filter(f=>f.side==='BUY'&&f.strategy===strategy&&f.symbol===symbol&&lastSell&&f.id<lastSell.id).at(-1)?.price
   ?? rB.entry_price??null;
  const stock={
   symbol,
   qty:rD.present?rD.qty:(lastSell?sumSafe(sells.map(f=>f.qty??0)):rB.qty??null),
   entry_price:rD.present?rD.entry_price:pairedEntry,
   mark_price:rD.present?rD.mark_price:(lastSell?lastSell.price:null),
   state,
   day_move_paise:dayMove,
   since_entry_paise:rD.present?(rD.known?rD.unreal:null):(sells.length&&realizedKnown?realized:null),
   status:exact?'exact':'marks_unavailable',
   mark_source:rD.present?rD.mark_source:null,
   _reconstructed:Boolean(rD.reconstructed||rB.reconstructed),
  };
  if(!stocksByStrategy.has(strategy))stocksByStrategy.set(strategy,[]);
  stocksByStrategy.get(strategy).push(stock);
 }

 const byD=report.by_strategy??{},byB=baselineReport?.by_strategy??{};
 const baselineComplete=zeroBaseline||(baselineReport?.cost_coverage_complete===true&&
  (!baselineReport.missing_marks||(Array.isArray(baselineReport.missing_marks)&&baselineReport.missing_marks.length===0)));
 const strategies=[];
 for(let strategy=1;strategy<=7;strategy++){
  const stocks=stocksByStrategy.get(strategy)??[];
  let daily=null,total=null,status,unattributed=null;
  if(top){
   const topAll=allFills.filter(f=>f.top&&f.strategy===strategy);
   const topSells=topAll.filter(f=>f.side==='SELL');
   const openTop=[...obsD.values()].filter(o=>Number(o.strategy)===strategy&&isTopObs(o,day));
   const openUnreal=openTop.map(o=>resolveObs(o,day));
   const costsKnown=topAll.every(f=>costs.has(f.id));
   const realizedKnown=topSells.every(f=>f.realized_paise!==null);
   if(!topAll.length&&!openTop.length){daily=0;total=0;status='no_activity';}
   else{
    total=costsKnown&&realizedKnown&&openUnreal.every(r=>r.known)
     ? safeAdd(safeAdd(sumSafe(topSells.map(f=>f.realized_paise)),sumSafe(openUnreal.map(r=>r.unreal))),
        -sumSafe(topAll.map(f=>costs.get(f.id))))
     : null;
    daily=dailyAvailable&&stocks.every(s=>s.status==='exact')
     ? sumSafe(stocks.map(s=>s.day_move_paise??0)) : null;
    status=daily!==null&&total!==null?'reconciled':'not_reconciled';
   }
  }else{
   const keyD=byD[String(strategy)],keyB=byB[String(strategy)];
   const activity=Boolean(keyD||keyB||stocks.length||windowFills.some(f=>f.strategy===strategy));
   if(!activity){daily=0;total=0;status='no_activity';}
   else{
    total=keyD?safeInt(keyD.net_accrued_paise):null;
    if(dailyAvailable&&keyD&&safeInt(keyD.net_accrued_paise)!==null){
     if(zeroBaseline)daily=safeInt(keyD.net_accrued_paise);
     else if(keyB&&safeInt(keyB.net_accrued_paise)!==null)daily=safeAdd(safeInt(keyD.net_accrued_paise),-safeInt(keyB.net_accrued_paise));
     else if(!keyB&&baselineComplete)daily=safeInt(keyD.net_accrued_paise);
    }
    // Reconstruction is proof, not trust: if reconstructed stocks do not
    // tie to the stored strategy move exactly, they become unavailable.
    const exactSum=()=>sumSafe(stocks.filter(s=>s.status==='exact').map(s=>s.day_move_paise??0));
    if(stocks.some(s=>s._reconstructed)&&(daily===null||exactSum()!==daily)){
     for(const s of stocks)if(s._reconstructed){
      s.status='marks_unavailable';s.day_move_paise=null;s.since_entry_paise=null;s.mark_price=null;s.mark_source=null;
     }
    }
    const allExact=stocks.every(s=>s.status==='exact');
    status=daily!==null&&allExact&&exactSum()===daily?'reconciled':'not_reconciled';
    unattributed=daily!==null&&status==='not_reconciled'?safeAdd(daily,-exactSum()):null;
   }
  }
  for(const s of stocks)delete s._reconstructed;
  strategies.push({strategy,daily_net_paise:daily,total_net_paise:total,status,
   unattributed_daily_paise:unattributed,stocks:rankStocks(stocks)});
 }
 const ranked=rankStrategies(strategies);

 let totals;
 if(top){
  totals={
   daily_net_paise:strategies.every(s=>s.daily_net_paise!==null)?sumSafe(strategies.map(s=>s.daily_net_paise)):null,
   net_total_paise:strategies.every(s=>s.total_net_paise!==null)?sumSafe(strategies.map(s=>s.total_net_paise)):null,
   stored_daily_net_paise:null,stored_net_total_paise:null,daily_reconciled:null,total_reconciled:null,
  };
 }else{
  const storedDaily=dailyAvailable?safeInt(report.daily_net_accrued_paise):null;
  const storedTotal=safeInt(report.net_total_accrued_paise);
  const sumOrNull=key=>strategies.every(s=>s[key]!==null)?sumSafe(strategies.map(s=>s[key])):null;
  const dailySum=sumOrNull('daily_net_paise'),totalSum=sumOrNull('total_net_paise');
  totals={
   daily_net_paise:storedDaily,net_total_paise:storedTotal,
   stored_daily_net_paise:storedDaily,stored_net_total_paise:storedTotal,
   daily_reconciled:storedDaily===null?null:dailySum===storedDaily,
   total_reconciled:storedTotal===null?null:totalSum===storedTotal,
  };
 }
 return {...base,available:true,mode:'day',day,
  basis:basisOf(eodRows[0],report,baselineDay,top,usableBaseline,anyOldObs),
  totals,strategies:ranked,rows_read:rowsRead};
}

function basisOf(row,report,baselineDay,top,usableBaseline=true,anyOldObs=false){
 return {
  as_of:row.as_of,
  baseline_day:baselineDay??null,
  closing_valuation_complete:report.closing_valuation_complete===true,
  daily_baseline_known:report.daily_baseline_known===true,
  official_close:report.official_close===true||report.mark_basis==='official_close_revaluation',
  mark_basis_note:top
   ? 'Top Picks only, computed from its own fills and marks; no stored daily figure exists for this subset.'
   : !usableBaseline
    ? 'No usable baseline end-of-day snapshot; daily figures unavailable, cumulative totals still shown.'
    : anyOldObs
     ? 'Older per-stock marks are reconstructed only from official Bhavcopy archive closes where the strategy total ties exactly; otherwise marks unavailable.'
     : 'Stored end-of-day marks.',
 };
}
