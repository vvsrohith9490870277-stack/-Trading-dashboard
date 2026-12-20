// JM-3 manual trade journal (feat/manual-trade-journal-w53).
//
// VVS logs real fills (symbol, fill price, qty + broker/side/date) and
// the journal reconciles them against the paper book: slippage vs the
// paper reference price and a broker delivery-charge estimate.
//
// Isolation: the ONLY write this module ever makes is an INSERT into
// manual_trade_journal. Paper tables (paper_v2 etc.) are read with
// tiny bounded SELECTs for auto-matching and the evening reminder;
// they are never mutated. The table itself is created by the additive
// DDL in automation/paper-trading/schema.sql (engine.py init); until
// it exists on the live DB this endpoint fails closed with 503, the
// same pattern as paper_manual_trigger_audit.
//
// Auth: MANUAL_JOURNAL_SECRET env var, sent as the
// x-manual-journal-secret header, compared in constant time. Unset
// secret -> 503 for everyone; wrong/missing -> 401. Reads are guarded
// too: these are real-money trades, not public dashboard data.
//
// DB: MANUAL_JOURNAL_DATABASE_URL / MANUAL_JOURNAL_AUTH_TOKEN when set
// (a write-capable Turso token scoped for the journal), else the
// dashboard's TURSO_DATABASE_URL / TURSO_AUTH_TOKEN. Note the public
// dashboard token may be read-only; if so, writes fail closed (503)
// until VVS/Grok set a write-capable token on Vercel. Secrets are
// never logged or returned.
import {createHash,timingSafeEqual} from 'node:crypto';
import {createClient} from '@libsql/client/web';

export const BROKERS=['groww','upstox','fyers'];
export const SECRET_HEADER='x-manual-journal-secret';
export const MANUAL_JOURNAL_DDL=`
CREATE TABLE IF NOT EXISTS manual_trade_journal(id INTEGER PRIMARY KEY AUTOINCREMENT,trade_date TEXT NOT NULL,symbol TEXT NOT NULL,side TEXT NOT NULL CHECK(side IN('BUY','SELL')),fill_price REAL NOT NULL CHECK(fill_price>0),qty INTEGER NOT NULL CHECK(qty>0),broker TEXT NOT NULL CHECK(broker IN('groww','upstox','fyers')),linked_paper_signal_id TEXT,paper_ref_price REAL CHECK(paper_ref_price IS NULL OR paper_ref_price>0),slippage_bps REAL,slippage_inr REAL,estimated_charges_inr REAL,notes TEXT NOT NULL DEFAULT '',created_at TEXT NOT NULL,client_request_id TEXT);
CREATE INDEX IF NOT EXISTS manual_trade_journal_date_symbol_idx ON manual_trade_journal(trade_date,symbol);
CREATE UNIQUE INDEX IF NOT EXISTS manual_trade_journal_client_request_idx ON manual_trade_journal(client_request_id) WHERE client_request_id IS NOT NULL;`;

const IST='Asia/Kolkata';
export function istToday(now=new Date()){
 return new Intl.DateTimeFormat('en-CA',{timeZone:IST,year:'numeric',month:'2-digit',day:'2-digit'}).format(now);
}
const round2=n=>Math.round(n*100)/100;

// Delivery-charge ESTIMATES per broker. Brokerage/DP differ by broker;
// statutory parts follow the repo's dated Fyers/NSE delivery policy
// (charge_policy.json, read-only reference; frozen files untouched).
// These are estimates for reconciliation, not contract-note figures:
// verify against the broker contract note. STT here is rounded to the
// nearest rupee per order; brokers round cumulatively per day, and DP
// is charged once per ISIN per sell day, so same-day repeat sells of
// one symbol will overstate DP slightly.
// Source: brokers' published delivery tariffs at build time
// (Groww/Upstox/Fyers pricing pages) — estimates only, re-verify
// against the contract note when a broker revises its tariff.
// brokeragePct is a fraction of turnover (0.001 = 0.1%).
export const BROKER_RATES=Object.freeze({
 groww:Object.freeze({brokeragePct:0.001,brokerageCapInr:20,dpInr:13.5}),
 upstox:Object.freeze({brokeragePct:0.025,brokerageCapInr:20,dpInr:18.5}),
 fyers:Object.freeze({brokeragePct:0.003,brokerageCapInr:20,dpInr:12.5}),
});
// Statutory delivery rates (fractions of turnover), source: repo
// charge_policy.json dated Fyers/NSE delivery policy (frozen,
// read-only reference) + GST on brokerage/exchange/SEBI/IPFT/DP.
export const STATUTORY_RATES=Object.freeze({
 stt:0.001,          // 0.1% delivery, both sides
 exchange:0.000030699, // NSE txn 0.0030699%
 sebi:0.000001,      // 0.0001%
 ipft:0.000000001,   // investor protection fund
 stampDutyBuy:0.00015, // 0.015% buy side only
 gst:0.18,           // 18% GST
});
// Input bounds for one journal entry (sanity, not trading rules).
export const RATE_LIMIT=Object.freeze({windowMs:60000,maxPerWindow:60,maxTrackedIps:2000});
export const READ_LIMITS=Object.freeze({defaultEntries:50,maxEntries:100,expectedSymbols:20,positions:50});
export const ENTRY_LIMITS=Object.freeze({
 maxFillPrice:1e7,maxQty:100000,maxNotesChars:500,
 maxLinkedIdChars:100,earliestTradeDate:'2020-01-01',
});
export function estimateCharges({broker,side,fillPrice,qty}){
 const rates=BROKER_RATES[broker];
 if(!rates||!['BUY','SELL'].includes(side)||!(fillPrice>0)||!(qty>0))throw new Error('BAD_REQUEST');
 const turnoverInr=fillPrice*qty;
 const brokerageInr=Math.min(rates.brokerageCapInr,turnoverInr*rates.brokeragePct);
 const sttInr=Math.round(turnoverInr*STATUTORY_RATES.stt);
 const exchangeInr=turnoverInr*STATUTORY_RATES.exchange;
 const sebiInr=turnoverInr*STATUTORY_RATES.sebi;
 const ipftInr=turnoverInr*STATUTORY_RATES.ipft;
 const stampInr=side==='BUY'?turnoverInr*STATUTORY_RATES.stampDutyBuy:0;
 const gstInr=STATUTORY_RATES.gst*(brokerageInr+exchangeInr+sebiInr+ipftInr);
 const dpInr=side==='SELL'?rates.dpInr*(1+STATUTORY_RATES.gst):0;
 const totalInr=brokerageInr+sttInr+exchangeInr+sebiInr+ipftInr+stampInr+gstInr+dpInr;
 return {estimate:true,broker,side,turnoverInr:round2(turnoverInr),
  brokerageInr:round2(brokerageInr),sttInr:round2(sttInr),exchangeInr:round2(exchangeInr),
  sebiInr:round2(sebiInr),stampInr:round2(stampInr),gstInr:round2(gstInr),dpInr:round2(dpInr),
  totalInr:round2(totalInr)};
}

// Raw slippage follows the brief: (real - paper) / paper * 10000 bps.
// Adverse slippage is signed so positive always means "worse than
// paper" (paid more on a BUY, received less on a SELL).
export function computeSlippage({side,fillPrice,qty,paperRefPrice}){
 if(!(paperRefPrice>0))return {bps:null,inr:null,adverseBps:null,adverseInr:null};
 const bps=(fillPrice-paperRefPrice)/paperRefPrice*10000;
 const inr=(fillPrice-paperRefPrice)*qty;
 const sign=side==='SELL'?-1:1;
 return {bps,inr,adverseBps:sign*bps,adverseInr:sign*inr};
}

const bad=field=>{const e=new Error('BAD_REQUEST');e.field=field;return e;};
export function validateEntry(input,today=istToday()){
 if(!input||typeof input!=='object')throw bad('body');
 const symbol=String(input.symbol??'').trim().toUpperCase();
 if(!/^[A-Z0-9&._-]{1,30}$/.test(symbol))throw bad('symbol');
 const fillPrice=Number(input.fill_price??input.fillPrice);
 if(!Number.isFinite(fillPrice)||fillPrice<=0||fillPrice>ENTRY_LIMITS.maxFillPrice)throw bad('fill_price');
 const qty=Number(input.qty);
 if(!Number.isInteger(qty)||qty<1||qty>ENTRY_LIMITS.maxQty)throw bad('qty');
 const broker=String(input.broker??'').trim().toLowerCase();
 if(!BROKERS.includes(broker))throw bad('broker');
 const side=String(input.side??'BUY').trim().toUpperCase();
 if(!['BUY','SELL'].includes(side))throw bad('side');
 const tradeDate=String(input.trade_date??input.tradeDate??today).trim();
 if(!/^\d{4}-\d{2}-\d{2}$/.test(tradeDate))throw bad('trade_date');
 const parsed=new Date(tradeDate+'T00:00:00Z');
 if(Number.isNaN(parsed.getTime())||parsed.toISOString().slice(0,10)!==tradeDate)throw bad('trade_date');
 if(tradeDate>today||tradeDate<ENTRY_LIMITS.earliestTradeDate)throw bad('trade_date');
 let paperRefPrice=null;
 if(input.paper_ref_price!==undefined&&input.paper_ref_price!==null&&input.paper_ref_price!==''){
  paperRefPrice=Number(input.paper_ref_price);
  if(!Number.isFinite(paperRefPrice)||paperRefPrice<=0)throw bad('paper_ref_price');
 }
 const linkedRaw=input.linked_paper_signal_id==null?'':String(input.linked_paper_signal_id).trim().slice(0,ENTRY_LIMITS.maxLinkedIdChars);
 const linked=linkedRaw===''?null:linkedRaw;
 const clientRequestId=input.client_request_id==null?null:String(input.client_request_id).trim();
 if(clientRequestId!==null&&!/^[A-Za-z0-9-]{8,64}$/.test(clientRequestId))throw bad('client_request_id');
 const notes=String(input.notes??'').slice(0,ENTRY_LIMITS.maxNotesChars);
 return {symbol,fillPrice,qty,broker,side,tradeDate,paperRefPrice,linkedPaperSignalId:linked,notes,clientRequestId};
}

const baseSymbol=s=>String(s??'').trim().toUpperCase().replace(/-EQ$/,'');
// "Missing evening journal entry?" — expected = today's actionable
// picks / paper exits; logged = symbols already in the journal today.
export function missingEntryReminder({expectedSymbols=[],loggedSymbols=[]}={}){
 const logged=new Set(loggedSymbols.map(baseSymbol));
 const expected=[...new Map(expectedSymbols.filter(Boolean).map(s=>[baseSymbol(s),String(s).trim().toUpperCase()])).values()];
 const missingSymbols=expected.filter(s=>!logged.has(baseSymbol(s))).sort();
 return {needed:missingSymbols.length>0,missingSymbols,
  expectedCount:expected.length,loggedCount:expected.length-missingSymbols.length};
}

function secretOk(given,expected){
 if(!expected||typeof given!=='string'||!given)return false;
 const a=createHash('sha256').update(given).digest();
 const b=createHash('sha256').update(expected).digest();
 return timingSafeEqual(a,b);
}

let client;
function defaultExecute(env){
 return async(sql,args=[])=>{
  if(!client){
   const url=String(env.MANUAL_JOURNAL_DATABASE_URL??env.TURSO_DATABASE_URL??'').trim();
   const authToken=String(env.MANUAL_JOURNAL_AUTH_TOKEN??env.TURSO_AUTH_TOKEN??'').trim();
   if(!url||!authToken)throw new Error('JOURNAL_DB_NOT_CONFIGURED');
   client=createClient({url,authToken});
  }
  const r=await client.execute({sql,args});
  return {rows:r.rows,lastInsertRowid:r.lastInsertRowid};
 };
}

const ENTRY_COLUMNS='id,trade_date,symbol,side,fill_price,qty,broker,linked_paper_signal_id,paper_ref_price,slippage_bps,slippage_inr,estimated_charges_inr,notes,created_at,client_request_id';
const num=v=>v===null||v===undefined?null:Number(v);
function publicEntry(row){
 return {id:num(row.id),trade_date:row.trade_date,symbol:row.symbol,side:row.side,
  fill_price:num(row.fill_price),qty:num(row.qty),broker:row.broker,
  linked_paper_signal_id:row.linked_paper_signal_id??null,paper_ref_price:num(row.paper_ref_price),
  slippage_bps:num(row.slippage_bps),slippage_inr:num(row.slippage_inr),
  estimated_charges_inr:num(row.estimated_charges_inr),notes:row.notes??'',created_at:row.created_at,client_request_id:row.client_request_id??null};
}

// Auto-match the paper reference (tiny bounded reads, paper_v2 only):
// 1) same-day paper fill for the symbol+side (the real paper price),
// 2) else the latest FINAL top-pick ref_close on/before the trade date.
async function matchPaperRef(execute,entry){
 const variants=[...new Set([entry.symbol,entry.symbol+'-EQ',baseSymbol(entry.symbol)])];
 const marks=variants.map(()=>'?').join(',');
 try{
  const fills=await execute(
   `SELECT signal_id,price FROM paper_fills WHERE namespace='paper_v2' AND side=? AND substr(filled_at,1,10)=? AND symbol IN (${marks}) ORDER BY filled_at DESC LIMIT 1`,
   [entry.side,entry.tradeDate,...variants]);
  if(fills.rows[0])return {paperRefPrice:num(fills.rows[0].price),linkedPaperSignalId:fills.rows[0].signal_id};
 }catch{console.error(JSON.stringify({event:'manual_journal_paper_fill_match_failed'}));}
 try{
  const picks=await execute(
   `SELECT signal_id,ref_close FROM paper_top_picks WHERE namespace='paper_v2' AND state='FINAL' AND label='TOP_PICK' AND bar_date<=? AND symbol IN (${marks}) ORDER BY bar_date DESC LIMIT 1`,
   [entry.tradeDate,...variants]);
  if(picks.rows[0]&&num(picks.rows[0].ref_close)>0)
   return {paperRefPrice:num(picks.rows[0].ref_close),linkedPaperSignalId:picks.rows[0].signal_id??null};
 }catch{console.error(JSON.stringify({event:'manual_journal_paper_pick_match_failed'}));}
 return {paperRefPrice:null,linkedPaperSignalId:null};
}

async function expectedSymbolsFor(execute,date){
 const expected=[];
 try{
  const picks=await execute(
   `SELECT symbol FROM paper_top_picks WHERE namespace='paper_v2' AND state='FINAL' AND label='TOP_PICK' AND bar_date=(SELECT MAX(bar_date) FROM paper_top_picks WHERE namespace='paper_v2' AND state='FINAL' AND bar_date<=?) LIMIT ${READ_LIMITS.expectedSymbols}`,
   [date]);
  expected.push(...picks.rows.map(r=>r.symbol));
 }catch{console.error(JSON.stringify({event:'manual_journal_expected_picks_failed'}));}
 try{
  const exits=await execute(
   `SELECT DISTINCT symbol FROM paper_fills WHERE namespace='paper_v2' AND side='SELL' AND substr(filled_at,1,10)=? LIMIT ${READ_LIMITS.expectedSymbols}`,
   [date]);
  expected.push(...exits.rows.map(r=>r.symbol));
 }catch{console.error(JSON.stringify({event:'manual_journal_expected_exits_failed'}));}
 return expected.filter(Boolean);
}

export function createManualJournalHandler({env=process.env,execute=null,now=()=>new Date()}={}){
 const exec=execute??defaultExecute(env);
 const clients=new Map();
 return async function handler(req,res){
  res.setHeader('Content-Type','application/json; charset=utf-8');
  res.setHeader('Cache-Control','no-store');
  res.setHeader('X-Content-Type-Options','nosniff');
  const fail=(status,code,message)=>res.status(status).json({error:{code,message}});
  if(!['GET','POST'].includes(req.method)){
   res.setHeader('Allow','GET, POST');
   return fail(405,'METHOD_NOT_ALLOWED','Use GET or POST.');
  }
  const secret=String(env.MANUAL_JOURNAL_SECRET??'');
  if(!secret)return fail(503,'JOURNAL_NOT_CONFIGURED','Manual journal is not set up yet: MANUAL_JOURNAL_SECRET is missing on the server.');
  if(!secretOk(req.headers?.[SECRET_HEADER],secret))
   return fail(401,'UNAUTHORIZED','Wrong journal secret.');
  const ip=String(req.headers?.['x-forwarded-for']??req.socket?.remoteAddress??'unknown').split(',')[0].trim().slice(0,100);
  const t=Date.now();const bucket=clients.get(ip);
  if(bucket&&t-bucket.at<RATE_LIMIT.windowMs){bucket.count++;if(bucket.count>RATE_LIMIT.maxPerWindow){res.setHeader('Retry-After',String(RATE_LIMIT.windowMs/1000));return fail(429,'RATE_LIMITED','Please wait a minute.');}}
  else clients.set(ip,{at:t,count:1});
  if(clients.size>RATE_LIMIT.maxTrackedIps)for(const[k,v]of clients)if(t-v.at>RATE_LIMIT.windowMs)clients.delete(k);
  const today=istToday(now());
  try{
   if(req.method==='POST'){
    let body=req.body;
    if(typeof body==='string'){try{body=JSON.parse(body);}catch{return fail(400,'BAD_REQUEST','Invalid entry. Check symbol, fill price, qty, broker, side and date.');}}
    let entry;
    try{entry=validateEntry(body,today);}
    catch(e){return fail(400,'BAD_REQUEST',`Invalid ${e.field??'entry'}. Check symbol, fill price, qty, broker, side and date.`);}
    if(entry.clientRequestId!==null){
     const existing=(await exec(
      `SELECT ${ENTRY_COLUMNS} FROM manual_trade_journal WHERE client_request_id=? LIMIT 1`,
      [entry.clientRequestId])).rows[0];
     if(existing)return res.status(200).json({entry:publicEntry(existing),duplicate:true});
    }
    if(entry.paperRefPrice===null){
     const matched=await matchPaperRef(exec,entry);
     entry.paperRefPrice=matched.paperRefPrice;
     entry.linkedPaperSignalId=entry.linkedPaperSignalId??matched.linkedPaperSignalId;
    }
    const slippage=computeSlippage(entry);
    const charges=estimateCharges(entry);
    const createdAt=now().toISOString();
    let inserted;
    try{
     inserted=await exec(
      `INSERT INTO manual_trade_journal(trade_date,symbol,side,fill_price,qty,broker,linked_paper_signal_id,paper_ref_price,slippage_bps,slippage_inr,estimated_charges_inr,notes,created_at,client_request_id) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)`,
      [entry.tradeDate,entry.symbol,entry.side,entry.fillPrice,entry.qty,entry.broker,
       entry.linkedPaperSignalId,entry.paperRefPrice,slippage.bps,slippage.inr,charges.totalInr,entry.notes,createdAt,entry.clientRequestId]);
    }catch(error){
     if(entry.clientRequestId!==null&&/unique|constraint/i.test(String(error?.message??''))){
      const existing=(await exec(
       `SELECT ${ENTRY_COLUMNS} FROM manual_trade_journal WHERE client_request_id=? LIMIT 1`,
       [entry.clientRequestId])).rows[0];
      if(existing)return res.status(200).json({entry:publicEntry(existing),duplicate:true});
     }
     throw error;
    }
    const id=inserted.lastInsertRowid==null?null:Number(inserted.lastInsertRowid);
    const rows=id===null?[]:(await exec(`SELECT ${ENTRY_COLUMNS} FROM manual_trade_journal WHERE id=? LIMIT 1`,[id])).rows;
    const saved=rows[0]?publicEntry(rows[0]):{id,trade_date:entry.tradeDate,symbol:entry.symbol,side:entry.side,
     fill_price:entry.fillPrice,qty:entry.qty,broker:entry.broker,linked_paper_signal_id:entry.linkedPaperSignalId,
     paper_ref_price:entry.paperRefPrice,slippage_bps:slippage.bps,slippage_inr:slippage.inr,
     estimated_charges_inr:charges.totalInr,notes:entry.notes,created_at:createdAt,client_request_id:entry.clientRequestId};
    return res.status(201).json({entry:saved,slippage,charges});
   }
   // GET: one day's entries + reminder + open manual positions. Tiny:
   // three bounded reads, no paper-book scans.
   const date=String(req.query?.date??today);
   if(!/^\d{4}-\d{2}-\d{2}$/.test(date)||date>today)
    return fail(400,'BAD_REQUEST','Invalid date.');
   const limitRaw=Number(req.query?.limit??READ_LIMITS.defaultEntries);
   const limit=Number.isInteger(limitRaw)?Math.min(READ_LIMITS.maxEntries,Math.max(1,limitRaw)):READ_LIMITS.defaultEntries;
   const entries=(await exec(
    `SELECT ${ENTRY_COLUMNS} FROM manual_trade_journal WHERE trade_date=? ORDER BY id DESC LIMIT ?`,
    [date,limit])).rows.map(publicEntry);
   const positions=(await exec(
    `SELECT symbol,SUM(CASE WHEN side='BUY' THEN qty ELSE -qty END) AS net_qty,
      SUM(CASE WHEN side='BUY' THEN qty*fill_price ELSE 0 END) AS buy_value,
      SUM(CASE WHEN side='BUY' THEN qty ELSE 0 END) AS buy_qty
     FROM manual_trade_journal GROUP BY symbol HAVING net_qty<>0 ORDER BY symbol LIMIT ${READ_LIMITS.positions}`,[])).rows
    .map(r=>({symbol:r.symbol,net_qty:num(r.net_qty),
     avg_buy_price:num(r.buy_qty)>0?round2(num(r.buy_value)/num(r.buy_qty)):null}));
   const expected=await expectedSymbolsFor(exec,date);
   const reminder=missingEntryReminder({expectedSymbols:expected,loggedSymbols:entries.map(e=>e.symbol)});
   const totals={entries:entries.length,
    estimatedChargesInr:round2(entries.reduce((a,e)=>a+(e.estimated_charges_inr??0),0)),
    slippageInr:entries.some(e=>e.slippage_inr!==null)?round2(entries.reduce((a,e)=>a+(e.slippage_inr??0),0)):null};
   return res.status(200).json({date,entries,positions,reminder,totals});
  }catch(error){
   const message=String(error?.message??'');
   if(error?.message==='JOURNAL_DB_NOT_CONFIGURED')
    return fail(503,'JOURNAL_NOT_CONFIGURED','Manual journal database is not set up on the server yet.');
   if(/no such table.*manual_trade_journal/i.test(message))
    return fail(503,'JOURNAL_SCHEMA_MISSING','Manual journal table is not created yet. Run engine init for schema.sql first.');
   console.error(JSON.stringify({event:'manual_journal_failed',at:new Date().toISOString()}));
   return fail(503,'JOURNAL_UNAVAILABLE','Manual journal could not be reached. Try again shortly.');
  }
 };
}
