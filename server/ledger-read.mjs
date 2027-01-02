// Read-only ledger tab adapters for the Atlas Desk "Browse the paper ledger" section.
// Fixed SELECT statements only (the caller's select() refuses anything else). Values are
// bound, never interpolated. Raw JSON payloads (details_json, data_json, components_json)
// are parsed server-side and only whitelisted numeric/enum fields are returned.
import capital from '../automation/paper-trading/capital_policy.json' with {type:'json'};
import calendar from '../automation/paper-trading/config.json' with {type:'json'};
import instruments from './instruments.json' with {type:'json'};
import {engineExitRule,exitRule,NO_TARGET,RR_UNAVAILABLE,STOP_STRATEGIES} from '../src/exitRules.js';
import {closedBreakEven} from './exit-plan.mjs';

export const SIGNAL_STATUSES=['pending','filled','expired','blocked_prefilter','ignored_state','ignored_stale_position','ignored_same_bar','shadow_closed'];
export const RUN_KINDS=['monitor','scan','bootstrap','probe','init','pnl','status'];
export const FEE_KEYS=['brokerage','exchange','sebi','ipft','clearing','stt','stamp','gst','dp','dp_gst'];
export const EXECUTION_PATHS=['LTP_LEGACY','FEED_OPEN','AUCTION_CAPTURE','FALLBACK_OPEN'];
export const STOP_EXIT_REASONS=['trail_gap','trail_touch','observed_LTP_below_close_highwater_stop'];
export const LEDGER_VIEWS=['trades','costs','credits','dataaudit','events','toppicks','toppicks-performance','results-2week'];
export const STRATEGY_VIEWS=['fills','positions','signals','trades','costs','credits','events'];

const num=v=>{if(v===null||v===undefined||v==='')return null;const n=Number(v);return Number.isFinite(n)?n:null;};
const int=v=>{const n=num(v);return n!==null&&Number.isSafeInteger(n)?n:null;};
const word=(v,re=/^[A-Za-z0-9_:.-]{1,80}$/)=>typeof v==='string'&&re.test(v)?v:null;
const iso=v=>typeof v==='string'&&/^\d{4}-\d{2}-\d{2}T[0-9:.]{8,15}(Z|[+-]\d{2}:\d{2})?$/.test(v)?v:null;
const missingTable=e=>/no such (table|column)/i.test(String(e?.message??''));
const todayClause=col=>` AND date(${col},'+5 hours','+30 minutes')=?`;
// B27 rework: alerts (events view) default window is the last 30
// calendar days including today (calendar days, not session days:
// session_day is a date, so the bound is day-29..day). scope=all is
// unbounded, on explicit demand only; scope=today keeps the pre-B27
// IST-date(source_at) semantics (see the events view below).
export const ALERTS_DEFAULT_WINDOW_DAYS=30;
export const EVENTS_DEFAULT_WINDOW_DAYS=ALERTS_DEFAULT_WINDOW_DAYS;
const shiftDay=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);
export const industryOf=symbol=>instruments[symbol]?.industry??null;

// Top Picks filtered book (book=top_picks): the same paper_v2 rows, kept
// only when they came from a FINAL rank-1 top pick. paper_fills.signal_id
// is the exact key for opening BUY fills (UNIQUE(namespace,signal_id));
// paper_positions has no signal_id, so an open position is matched by its
// latest BUY fill for the same strategy+symbol (the fill that opened it);
// a closing SELL is matched by the latest BUY before it, the same pairing
// the trades view already uses. Each fragment's ? placeholders bind the
// paper_v2 namespace (top_picks is never a stored namespace). The
// paper_top_picks subquery is a namespace range on its
// (namespace,bar_date,strategy,rank) PK: 21 rows per bar date.
export const TOP_PICK_SIGNAL_IDS="SELECT signal_id FROM paper_top_picks WHERE namespace=? AND state='FINAL' AND rank=1 AND signal_id IS NOT NULL";
// Signals: a BUY is kept when its own id is a FINAL rank-1 pick; an exit
// SELL has its own id, so it is kept when the position it exits came from
// a FINAL rank-1 pick, paired three ways: filled exit — the latest BUY
// fill before the SELL's own fill (same pairing as topPickFillClause);
// pending exit — the latest BUY fill overall (the open position's entry);
// unfilled non-pending exit (ignored_stale_position, expired, ...) — the
// latest BUY fill at or before the SELL's created_at, so a later re-buy
// cannot pull a stale SELL into (or push it out of) the filtered book.
// julianday() keeps the time comparison offset-safe (+05:30 vs Z).
// Two ? placeholders: both bind the paper_v2 namespace.
export const topPickSignalClause=alias=>`(( ${alias}.side='BUY' AND ${alias}.id IN (${TOP_PICK_SIGNAL_IDS})) OR (${alias}.side='SELL' AND (SELECT b.signal_id FROM paper_fills b WHERE b.namespace=${alias}.namespace AND b.strategy=${alias}.strategy AND b.symbol=${alias}.symbol AND b.side='BUY' AND CASE WHEN (SELECT f.id FROM paper_fills f WHERE f.namespace=${alias}.namespace AND f.signal_id=${alias}.id) IS NOT NULL THEN b.id<(SELECT f.id FROM paper_fills f WHERE f.namespace=${alias}.namespace AND f.signal_id=${alias}.id) WHEN ${alias}.status='pending' THEN 1 ELSE julianday(b.filled_at)<=julianday(${alias}.created_at) END ORDER BY b.id DESC LIMIT 1) IN (${TOP_PICK_SIGNAL_IDS})))`;
export const topPickFillClause=alias=>`(( ${alias}.side='BUY' AND ${alias}.signal_id IN (${TOP_PICK_SIGNAL_IDS})) OR (${alias}.side='SELL' AND (SELECT b.signal_id FROM paper_fills b WHERE b.namespace=${alias}.namespace AND b.strategy=${alias}.strategy AND b.symbol=${alias}.symbol AND b.side='BUY' AND b.id<${alias}.id ORDER BY b.id DESC LIMIT 1) IN (${TOP_PICK_SIGNAL_IDS})))`;
export const topPickPositionClause=alias=>`(SELECT b.signal_id FROM paper_fills b WHERE b.namespace=${alias}.namespace AND b.strategy=${alias}.strategy AND b.symbol=${alias}.symbol AND b.side='BUY' ORDER BY b.id DESC LIMIT 1) IN (${TOP_PICK_SIGNAL_IDS})`;
export const topPickTradeClause=alias=>`(SELECT b2.signal_id FROM paper_fills b2 WHERE b2.namespace=${alias}.namespace AND b2.strategy=${alias}.strategy AND b2.symbol=${alias}.symbol AND b2.side='BUY' AND b2.id<${alias}.id ORDER BY b2.id DESC LIMIT 1) IN (${TOP_PICK_SIGNAL_IDS})`;
// WP-4 pick card: D5 late cutoff is still VVS's decision; one named
// constant, proposed 10:30 IST, labelled "late, paper only".
export const LATE_CUTOFF_IST='10:30';
const HOLIDAYS=new Set(calendar.holidays);
// Expected pick bar date: latest completed session before today IST
// (the 08:45 scan ranks the previous completed bar). Null outside
// the known calendar (config.json, incl. provisional 2027): stale
// is then unknown, never guessed.
export function expectedBarDate(now=new Date()){
 const ist=new Date(now.getTime()+5.5*3600*1000);
 let d=new Date(Date.UTC(ist.getUTCFullYear(),ist.getUTCMonth(),ist.getUTCDate()));
 for(let i=0;i<14;i++){d=new Date(d.getTime()-86400000);const day=d.toISOString().slice(0,10);const wd=d.getUTCDay();
  if(day<calendar.calendar_valid_from||day>calendar.calendar_valid_through)return null;
  if(wd!==0&&wd!==6&&!HOLIDAYS.has(day))return day;}
 return null;
}
export function isLateFinal(finalizedAt){
 if(typeof finalizedAt!=='string')return false;
 const t=new Date(finalizedAt);if(Number.isNaN(t.getTime()))return false;
 const ist=new Date(t.getTime()+5.5*3600*1000);
 const hhmm=String(ist.getUTCHours()).padStart(2,'0')+':'+String(ist.getUTCMinutes()).padStart(2,'0');
 return hhmm>LATE_CUTOFF_IST;
}
export const missingTopPicks=e=>/no such table/i.test(String(e?.message??''))&&/paper_top_picks/i.test(String(e?.message??''));

export function parseJson(raw){if(typeof raw!=='string')return {};try{const v=JSON.parse(raw);return v&&typeof v==='object'&&!Array.isArray(v)?v:{};}catch{return {};}}

// Fee components in integer paise. Unknown keys are dropped; a corrupt row is "unavailable", never zero.
export function feeBreakdown(raw){
 const d=parseJson(raw);if(!Object.keys(d).length)return null;
 const out={};for(const k of FEE_KEYS)out[k]=int(d[k]);out.total=int(d.total);return out;
}

// Whitelisted run summary. Monitor runs: quotes/fresh_quotes/fills. Scan runs: funnel counts.
export function runSummary(raw){
 const d=parseJson(raw),s={};
 for(const k of ['fresh_quotes','quotes','fills','signals_queued','latest_qualifiers','universe_symbols','frozen_universe_symbols','invalid_rows_excluded','excluded_audit_symbols'])if(int(d[k])!==null)s[k]=int(d[k]);
 if(Array.isArray(d.unavailable_current_symbols))s.unavailable_symbols=d.unavailable_current_symbols.length;
 if(/^\d{4}-\d{2}-\d{2}$/.test(String(d.target_completed_bar??'')))s.target_bar=d.target_completed_bar;
 if(d.prefilter_counts&&typeof d.prefilter_counts==='object')s.prefilter={pass:int(d.prefilter_counts.PASS),fail:int(d.prefilter_counts.FAIL),unavailable:int(d.prefilter_counts.UNAVAILABLE)};
 if(typeof d.screen_only==='boolean')s.screen_only=d.screen_only;
 const st=word(d.status,/^[a-z_]{1,60}$/);if(st)s.detail_status=st;
 return s;
}

// Alert (paper_events) payload whitelist: price/threshold numbers, rule word, quote timestamp.
export function eventSummary(raw){
 const d=parseJson(raw),s={};
 for(const k of ['price','threshold','quantity','fills'])if(num(d[k])!==null)s[k]=num(d[k]);
 for(const k of ['reason','rule'])if(word(d[k],/^[A-Za-z0-9_:]{1,64}$/))s[k]=d[k];
 if(iso(d.quote_at))s.quote_at=d.quote_at;
 if(typeof d.target_defined==='boolean')s.target_defined=d.target_defined;
 return s;
}

// Stop threshold used by a stop exit: the engine's risk_hit audit event for the same stock, recorded on the exit
// session at or before the exit fill. Only the threshold / price / rule numbers are returned; nothing is guessed.
async function stopHits(select,namespace,exits){
 const syms=[...new Set(exits.map(r=>r.symbol))];if(!syms.length)return {available:true,rows:[]};
 try{
  const rows=await select(`SELECT strategy,symbol,source_at,data_json FROM paper_events WHERE namespace=? AND event_type='risk_hit' AND symbol IN (${syms.map(()=>'?').join(',')}) ORDER BY source_at DESC LIMIT 2000`,[namespace,...syms]);
  return {available:true,rows:rows.map(r=>({strategy:int(r.strategy),symbol:r.symbol,source_at:r.source_at,...eventSummary(r.data_json)}))};
 }catch(e){if(missingTable(e))return {available:false,rows:[]};throw e;}
}
const istDayOf=v=>{const t=Date.parse(v);return Number.isFinite(t)?new Date(t+19800000).toISOString().slice(0,10):null;};
export function closedPlan(r,reason,hits){
 const s=int(r.strategy),stopExit=STOP_EXIT_REASONS.includes(reason),closed=Date.parse(r.closed_at);
 let stop={defined:STOP_STRATEGIES.includes(s),hit:stopExit,threshold:null,source:null};
 if(stopExit){
  const day=istDayOf(r.closed_at);
  const hit=hits.rows.find(h=>h.symbol===r.symbol&&(h.strategy===null||h.strategy===s)&&istDayOf(h.source_at)===day&&Number.isFinite(Date.parse(h.source_at))&&Date.parse(h.source_at)<=closed+1000&&h.threshold!==undefined);
  stop=hit?{...stop,threshold:hit.threshold,trigger_price:hit.price??null,rule:hit.reason??hit.rule??null,recorded_at:hit.source_at,source:'Engine risk_hit audit event for this exit'}
   :{...stop,unavailable_reason:hits.available?'No risk_hit audit event with a threshold was recorded for this exit (legacy exits predate the audit log).':'The audit event log is not readable, so the threshold used is unavailable.'};
 }
 return {exit_rule:exitRule(s),engine_rule:engineExitRule(s),stop,target:{defined:false,label:NO_TARGET},risk_reward:{value:null,reason:RR_UNAVAILABLE}};
}

async function costsFor(select,namespace,ids){
 const list=[...new Set(ids.filter(i=>Number.isSafeInteger(Number(i))).map(Number))];
 if(!list.length)return {available:true,map:new Map()};
 try{
  const rows=await select(`SELECT fill_id,turnover_paise,total_paise,gross_cashflow_paise,net_cashflow_paise,policy_version,components_json FROM paper_fill_costs WHERE namespace=? AND fill_id IN (${list.map(()=>'?').join(',')})`,[namespace,...list]);
  return {available:true,map:new Map(rows.map(r=>[Number(r.fill_id),{turnover_paise:int(r.turnover_paise),charges_paise:int(r.total_paise),gross_cashflow_paise:int(r.gross_cashflow_paise),net_cashflow_paise:int(r.net_cashflow_paise),policy_version:word(r.policy_version),fees:feeBreakdown(r.components_json)}]))};
 }catch(e){if(missingTable(e))return {available:false,map:new Map()};throw e;}
}

const page=(options,count,rows,extra={})=>({page:options.page,limit:options.limit,total:Number(count?.[0]?.total??0),rows,...extra});
// WP-52.5 capped counts: ledger totals count at most LEDGER_COUNT_CAP
// matching rows (same cap as runs/quotes in server/data.mjs), so a total
// never scans an unbounded append-only table. totalCapped tells the UI
// to show "N+" (LedgerBrowser already renders it); a capped total is
// never presented as the exact total.
export const LEDGER_COUNT_CAP=5000;
const cappedCountSql=fromWhere=>`SELECT COUNT(*) AS total FROM (SELECT 1 FROM ${fromWhere} LIMIT ${LEDGER_COUNT_CAP})`;
const cappedExtra=(count,extra={})=>({totalCapped:Number(count?.[0]?.total??0)>=LEDGER_COUNT_CAP,...extra});

// Fills, enriched with the fee/cash-flow row of each fill when one exists.
export async function enrichFills(select,namespace,rows){
 const c=await costsFor(select,namespace,rows.map(r=>r.id));
 return {costsAvailable:c.available,rows:rows.map(r=>{const k=c.map.get(Number(r.id));const {execution_path,...rest}=r;return {...rest,execution_path:EXECUTION_PATHS.includes(execution_path)?execution_path:null,qty:int(r.qty),price:num(r.price),realized_pnl:num(r.realized_pnl),cashflow:num(r.cashflow),costs:k??null,industry:industryOf(r.symbol)};})};
}

export async function readLedgerView(options,select,day,publicRows){
 const ns=options.namespace;
 const strat=(col,args)=>{if(options.strategy===null)return '';args.push(options.strategy);return ` AND ${col}=?`;};
 const today=(col,args)=>{if(options.scope!=='today')return '';args.push(day);return todayClause(col);};
 const lim=[options.limit,(options.page-1)*options.limit];
 if(options.view==='trades'){
  // Closed round trips: each SELL fill paired with the latest earlier BUY fill of the same strategy+symbol.
  const args=[ns];let where='s.namespace=? AND s.side=\'SELL\''+strat('s.strategy',args)+today('s.filled_at',args);
  if(options.filteredBook){where+=' AND '+topPickTradeClause('s');args.push(ns);}
  let count,raw;
  try{[count,raw]=await Promise.all([
   select(cappedCountSql(`paper_fills s WHERE ${where}`),args),
   select(`SELECT s.id,s.strategy,s.symbol,s.qty,s.price AS exit_price,s.filled_at AS closed_at,s.quote_at AS exit_quote_at,s.reason AS exit_reason,s.realized_pnl,b.id AS entry_fill_id,b.qty AS entry_qty,b.price AS entry_price,b.filled_at AS opened_at,b.reason AS entry_reason,b.signal_id AS entry_signal_id FROM paper_fills s LEFT JOIN paper_fills b ON b.namespace=s.namespace AND b.id=(SELECT b2.id FROM paper_fills b2 WHERE b2.namespace=s.namespace AND b2.strategy=s.strategy AND b2.symbol=s.symbol AND b2.side='BUY' AND b2.id<s.id ORDER BY b2.id DESC LIMIT 1) WHERE ${where} ORDER BY s.filled_at DESC,s.id DESC LIMIT ? OFFSET ?`,[...args,...lim])]);}catch(e){if(options.filteredBook&&missingTopPicks(e))return page(options,[{total:0}],[],{available:true,totalCapped:false,costsAvailable:true,stopEventsAvailable:true,pairing:'Each exit is paired with the latest earlier BUY fill of the same strategy and stock. Unmatched exits show no entry.'});throw e;}
  const [c,hits]=await Promise.all([costsFor(select,ns,raw.flatMap(r=>[r.id,r.entry_fill_id]).filter(v=>v!==null&&v!==undefined)),stopHits(select,ns,raw.filter(r=>STOP_EXIT_REASONS.includes(r.exit_reason)))]);
  const rows=publicRows(raw.map(r=>({...r,reason:r.exit_reason}))).map(r=>{
   const {reason,...rest}=r;const exitCost=c.map.get(Number(r.id))??null,entryCost=r.entry_fill_id===null||r.entry_fill_id===undefined?null:c.map.get(Number(r.entry_fill_id))??null;
   const entry=num(r.entry_price),exit=num(r.exit_price),qty=int(r.qty),opened=Date.parse(r.opened_at),closed=Date.parse(r.closed_at);
   const matched=entry!==null&&int(r.entry_qty)===qty;
   const charges=exitCost?.charges_paise!=null&&entryCost?.charges_paise!=null?exitCost.charges_paise+entryCost.charges_paise:null;
   const net=matched&&exitCost?.net_cashflow_paise!=null&&entryCost?.net_cashflow_paise!=null?exitCost.net_cashflow_paise+entryCost.net_cashflow_paise:null;
   return {...rest,exit_reason:reason,qty,entry_price:entry,exit_price:exit,realized_pnl:num(r.realized_pnl),entry_matched:entry!==null,
    pnl_pct:matched&&entry>0&&exit!==null?(exit-entry)/entry*100:null,hold_hours:Number.isFinite(opened)&&Number.isFinite(closed)?(closed-opened)/3600000:null,
    charges_paise:charges,net_pnl_paise:net,entry_costs:entryCost,exit_costs:exitCost,industry:industryOf(r.symbol),exit_plan:closedPlan(r,reason,hits),
    entry_reason:word(r.entry_reason,/^[A-Za-z0-9_:.+-]{1,120}$/),entry_signal_id:word(r.entry_signal_id,/^[A-Za-z0-9_:.+-]{1,120}$/),
    break_even:matched&&charges!==null?closedBreakEven(entry,qty,charges):null,net_pnl_pct:matched&&net!==null&&entry>0?net/(Math.round(entry*100)*qty)*100:null};});
  return page(options,count,rows,cappedExtra(count,{...(options.filteredBook?{available:true}:{}),costsAvailable:c.available,stopEventsAvailable:hits.available,pairing:'Each exit is paired with the latest earlier BUY fill of the same strategy and stock. Unmatched exits show no entry.'}));
 }
 if(options.view==='costs'){
  // Transaction log with the running per-sleeve cash: sleeve capital + cumulative net cash flow.
  const args=[ns];const inner0="SELECT c.fill_id,c.day,c.strategy,c.symbol,c.side,c.turnover_paise,c.total_paise,c.gross_cashflow_paise,c.net_cashflow_paise,c.policy_version,SUM(c.net_cashflow_paise) OVER (PARTITION BY c.strategy ORDER BY c.fill_id ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) AS running_net_paise,f.filled_at,f.qty,f.price FROM paper_fill_costs c LEFT JOIN paper_fills f ON f.namespace=c.namespace AND f.id=c.fill_id WHERE c.namespace=?";
  const inner=options.filteredBook?inner0+' AND c.fill_id IN (SELECT id FROM paper_fills WHERE namespace=? AND '+topPickFillClause('paper_fills')+')':inner0;
  if(options.filteredBook)args.push(ns,ns,ns);
  let where='1=1';if(options.strategy!==null){where+=' AND t.strategy=?';args.push(options.strategy);}if(options.scope==='today'){where+=' AND t.day=?';args.push(day);}
  try{
   // Count directly on paper_fill_costs with the same filters (the
   // LEFT JOIN to fills cannot multiply rows), capped, instead of
   // counting over the window-function subquery.
   const countFrom='paper_fill_costs c WHERE c.namespace=?'+(options.filteredBook?' AND c.fill_id IN (SELECT id FROM paper_fills WHERE namespace=? AND '+topPickFillClause('paper_fills')+')':'')+(options.strategy!==null?' AND c.strategy=?':'')+(options.scope==='today'?' AND c.day=?':'');
   const [count,raw]=await Promise.all([select(cappedCountSql(countFrom),args),select(`SELECT * FROM (${inner}) t WHERE ${where} ORDER BY t.fill_id DESC LIMIT ? OFFSET ?`,[...args,...lim])]);
   const sleeve=Math.round(capital.sleeve_capital_inr*100);
   const rows=raw.map(r=>({fill_id:int(r.fill_id),day:r.day,strategy:int(r.strategy),symbol:r.symbol,side:r.side==='SELL'?'SELL':'BUY',qty:int(r.qty),price:num(r.price),filled_at:r.filled_at??null,turnover_paise:int(r.turnover_paise),charges_paise:int(r.total_paise),gross_cashflow_paise:int(r.gross_cashflow_paise),net_cashflow_paise:int(r.net_cashflow_paise),policy_version:word(r.policy_version),sleeve_cash_after_paise:int(r.running_net_paise)===null?null:sleeve+int(r.running_net_paise)}));
   return page(options,count,rows,cappedExtra(count,{available:true,sleeveCapitalPaise:sleeve,balanceNote:'Sleeve cash after each fill = sleeve capital + running net cash flow of that sleeve. Dividend or other cash credits are listed separately and are not folded into this running figure.'}));
  }catch(e){if(options.filteredBook&&missingTopPicks(e))return page(options,[{total:0}],[],{available:true,totalCapped:false,sleeveCapitalPaise:Math.round(capital.sleeve_capital_inr*100),balanceNote:'Sleeve cash after each fill = sleeve capital + running net cash flow of that sleeve. Dividend or other cash credits are listed separately and are not folded into this running figure.'});if(missingTable(e))return page(options,[{total:0}],[],{available:false,totalCapped:false,reason:'fee_ledger_unavailable'});throw e;}
 }
 if(options.view==='credits'){
  const args=[ns];const where='namespace=?'+strat('strategy',args)+today('recorded_at',args);
  try{
   const [count,raw]=await Promise.all([select(cappedCountSql(`paper_cash_credits WHERE ${where}`),args),select(`SELECT strategy,symbol,ex_date,kind,amount_paise,recorded_at FROM paper_cash_credits WHERE ${where} ORDER BY recorded_at DESC,symbol LIMIT ? OFFSET ?`,[...args,...lim])]);
   return page(options,count,raw.map(r=>({strategy:int(r.strategy),symbol:r.symbol,ex_date:r.ex_date,kind:word(r.kind,/^[a-z_]{1,40}$/)??'credit',amount_paise:int(r.amount_paise),recorded_at:r.recorded_at})),cappedExtra(count,{available:true}));
  }catch(e){if(missingTable(e))return page(options,[{total:0}],[],{available:false,totalCapped:false,reason:'cash_credits_unavailable'});throw e;}
 }
 if(options.view==='dataaudit'){
  const args=[ns];const where='namespace=?'+today('observed_at',args);
  const [count,raw]=await Promise.all([select(cappedCountSql(`paper_data_audit WHERE ${where}`),args),select(`SELECT symbol,bar_date,reason,observed_at FROM paper_data_audit WHERE ${where} ORDER BY observed_at DESC,symbol,bar_date LIMIT ? OFFSET ?`,[...args,...lim])]);
  return page(options,count,publicRows(raw),cappedExtra(count,{available:true}));
 }
 if(options.view==='events'){
  // Engine alerts: risk hits, blocked paper orders and WARN/ERROR/CRITICAL audit events.
  // B27 read burn, reworked: bound by session_day so both statements
  // seek paper_events_session (namespace,session_day,recorded_at,
  // event_id) instead of scanning the whole ~400K-row paper_events
  // table twice per call. Default scope ('recent', also when scope
  // is absent) is the last ALERTS_DEFAULT_WINDOW_DAYS=30 calendar
  // days including today (calendar days: session_day in
  // day-29..day). scope=all is unbounded, on explicit demand only.
  // scope=today restores the pre-B27 semantics, IST date of
  // source_at = today; source_at has no index, so session_day=?
  // (the index seek) plus the date(source_at,'+5:30')=? filter on
  // that one session day's rows. Return shape is unchanged.
  const args=[ns];let bound='';
  if(options.scope==='today'){bound=" AND session_day=? AND date(source_at,'+5 hours','+30 minutes')=?";args.push(day,day);}
  else if(options.scope==='all'){bound='';}
  else if(/^\d{4}-\d{2}-\d{2}$/.test(day)){bound=' AND session_day>=? AND session_day<=?';args.push(shiftDay(day,-(ALERTS_DEFAULT_WINDOW_DAYS-1)),day);}
  else{bound=' AND session_day=?';args.push(day);}
  const where="namespace=? AND (event_type IN ('risk_hit','paper_order_blocked') OR (event_type='paper_order_result' AND outcome='blocked') OR severity IN ('WARN','ERROR','CRITICAL'))"+bound+strat('strategy',args);
  try{
   const [count,raw]=await Promise.all([select(cappedCountSql(`paper_events WHERE ${where}`),args),select(`SELECT event_type,severity,outcome,strategy,symbol,bar_date,source_at,data_json FROM paper_events WHERE ${where} ORDER BY session_day DESC,recorded_at DESC,event_id DESC LIMIT ? OFFSET ?`,[...args,...lim])]);
   return page(options,count,raw.map(r=>({event_type:word(r.event_type,/^[a-z_]{1,48}$/)??'event',severity:['INFO','WARN','ERROR','CRITICAL'].includes(r.severity)?r.severity:'INFO',outcome:word(r.outcome,/^[A-Za-z0-9_:]{1,80}$/)??'unclassified',strategy:int(r.strategy),symbol:r.symbol??null,bar_date:r.bar_date??null,source_at:r.source_at,...eventSummary(r.data_json)})),cappedExtra(count,{available:true}));
  }catch(e){if(missingTable(e))return page(options,[{total:0}],[],{available:false,totalCapped:false,reason:'audit_events_unavailable'});throw e;}
 }
 if(options.view==='toppicks'){
  // One top pick per strategy per bar date, from paper_top_picks. Latest
  // bar date with rows by default; an optional bar_date (validated in
  // parseOptions) must be one of the last 10 bar dates with rows.
  // Read budget: at most 11 distinct dates + 21 pick rows + at most 21
  // rows from each of the four outcome joins = 116 rows per call.
  const barDate=options.bar_date??null;
  const joinRows=async(sql,args)=>{try{return await select(sql,args);}catch(e){if(missingTable(e))return [];throw e;}};
  try{
   const dates=await select('SELECT DISTINCT bar_date FROM paper_top_picks WHERE namespace=? ORDER BY bar_date DESC LIMIT 11',[ns]);
   if(!dates.length)return page(options,[{total:0}],[],{available:false,reason:'top_picks_unavailable'});
   const recent=dates.map(r=>r.bar_date);
   const target=barDate??recent[0];
   if(barDate!==null&&!recent.slice(0,10).includes(barDate))return page(options,[{total:0}],[],{available:false,reason:'bar_date_out_of_range'});
   const raw=await select('SELECT bar_date,strategy,rank,state,label,symbol,signal_id,score,unopposed,components_json,candidates_n,signals_n,missing_n,excluded_json,ref_close,shares_at_limit,not_affordable,limit_inr_used,ranking_version,created_at,finalized_at FROM paper_top_picks WHERE namespace=? AND bar_date=? ORDER BY strategy,rank',[ns,target]);
   const ids=[...new Set(raw.map(r=>r.signal_id).filter(Boolean))];
   const inList=ids.length?`(${ids.map(()=>'?').join(',')})`:null;
   const [fills,signals,skips,capSkips,sleeveRows]=await Promise.all([
    inList?joinRows(`SELECT signal_id,price,qty,filled_at FROM paper_fills WHERE namespace=? AND signal_id IN ${inList}`,[ns,...ids]):[],
    inList?joinRows(`SELECT id,status FROM paper_signals WHERE namespace=? AND id IN ${inList}`,[ns,...ids]):[],
    inList?joinRows(`SELECT signal_id,cause FROM paper_decisions WHERE namespace=? AND decision_type='SKIP' AND signal_id IN ${inList} ORDER BY seq DESC LIMIT 200`,[ns,...ids]):[],
    inList?joinRows(`SELECT signal_id,sector FROM paper_sector_cap_skips WHERE namespace=? AND signal_id IN ${inList}`,[ns,...ids]):[],
    joinRows('SELECT strategy,COUNT(*) AS n FROM paper_positions WHERE namespace=? AND qty>0 GROUP BY strategy',[ns]),
   ]);
   const sleeveByStrategy=new Map(sleeveRows.map(r=>[int(r.strategy),int(r.n)]));
   const sleeveMax=int(capital.max_positions_per_sleeve);
   const fillById=new Map(fills.map(f=>[f.signal_id,f]));
   const statusById=new Map(signals.map(s=>[s.id,s.status]));
   const skipById=new Map();for(const d of skips)if(!skipById.has(d.signal_id))skipById.set(d.signal_id,d.cause);
   const capById=new Map(capSkips.map(c=>[c.signal_id,c.sector]));
   const parseList=v=>{try{const x=JSON.parse(v);return Array.isArray(x)?x:[];}catch{return [];}};
   const rows=raw.map(r=>{
    const comp=parseJson(r.components_json);
    const excluded=parseList(r.excluded_json).map(x=>({symbol:typeof x?.symbol==='string'&&/^[A-Z0-9&_.-]{1,80}$/.test(x.symbol)?x.symbol:null,reason:word(x?.reason,/^[A-Za-z0-9_]{1,64}$/)})).filter(x=>x.symbol!==null);
    let outcome=null,outcome_reason=null,fill_price=null,fill_qty=null,filled_at=null;
    if(r.signal_id){
     const f=fillById.get(r.signal_id),st=statusById.get(r.signal_id),skip=skipById.get(r.signal_id);
     const reason=skip===undefined?null:word(skip,/^[A-Z0-9_]{1,64}$/);
     if(f){outcome='FILLED';fill_price=num(f.price);fill_qty=int(f.qty);filled_at=f.filled_at??null;}
     else if(st==='filled')outcome='FILLED';
     else if(st==='expired')outcome='EXPIRED';
     else if(skip!==undefined){outcome='NOT FILLED';outcome_reason=reason;}
     else if(st==='pending')outcome='PENDING';
     else{outcome='NOT FILLED';outcome_reason=reason;}
    }
    const sector=capById.get(r.signal_id);
    return {bar_date:r.bar_date,strategy:int(r.strategy),rank:int(r.rank),state:r.state==='FINAL'?'FINAL':'PROVISIONAL',label:['TOP_PICK','BACKUP','NO_SIGNAL'].includes(r.label)?r.label:'BACKUP',symbol:r.symbol??null,name:r.symbol?(instruments[r.symbol]?.name??r.symbol):null,signal_id:r.signal_id??null,score:num(r.score),unopposed:int(r.unopposed)===1?1:0,
     strength:num(comp.strength),relative63:num(comp.relative63),volume_ratio:num(comp.volume_ratio),prefilter_volume_ratio:num(comp.prefilter_volume_ratio),pct_strength:num(comp.pct_strength),pct_relative63:num(comp.pct_relative63),pct_volume:num(comp.pct_volume),measure_name:word(comp.measure_name,/^[a-z0-9_]{1,64}$/),missing_inputs:parseList(JSON.stringify(comp.missing_inputs??[])).filter(x=>typeof x==='string'),
     candidates_n:int(r.candidates_n),signals_n:int(r.signals_n),missing_n:int(r.missing_n),excluded,
     ref_close:num(r.ref_close),shares_at_limit:int(r.shares_at_limit),not_affordable:int(r.not_affordable)===1?1:0,limit_inr_used:num(r.limit_inr_used),ranking_version:word(r.ranking_version,/^[a-z0-9_]{1,64}$/),created_at:r.created_at??null,finalized_at:r.finalized_at??null,
     outcome,outcome_reason,fill_price,fill_qty,filled_at,sector_cap_sector:typeof sector==='string'&&sector.length<=80?sector:null,
     manual_buy:comp.manual_buy&&typeof comp.manual_buy==='object'?{fillable:comp.manual_buy.fillable===true,block_reason:word(comp.manual_buy.block_reason,/^[a-z_]{1,64}$/),flag:typeof comp.manual_buy.flag==='string'&&comp.manual_buy.flag.length<=120?comp.manual_buy.flag:null}:null,
     indicative_stop:comp.indicative_stop&&typeof comp.indicative_stop==='object'?{level:num(comp.indicative_stop.level),basis:typeof comp.indicative_stop.basis==='string'&&comp.indicative_stop.basis.length<=160?comp.indicative_stop.basis:null}:null,
     no_signal_reason:word(comp.no_signal_reason,/^[a-z_]{1,64}$/),
     skipped_manual_buy:parseList(JSON.stringify(comp.skipped_manual_buy??[])).map(x=>({symbol:typeof x?.symbol==='string'&&/^[A-Z0-9&_.-]{1,80}$/.test(x.symbol)?x.symbol:null,reason:word(x?.reason,/^[a-z_]{1,64}$/),flag:typeof x?.flag==='string'&&x.flag.length<=120?x.flag:null})).filter(x=>x.symbol!==null),
     sleeve_status:sleeveMax!==null?`sleeve ${sleeveByStrategy.get(int(r.strategy))??0} of ${sleeveMax} open`:'sleeve status not available',
     late:isLateFinal(r.finalized_at)};
   });
   const expected=expectedBarDate(options.now instanceof Date?options.now:new Date());
   return page(options,[{total:rows.length}],rows,{available:true,bar_date:target,bar_dates:recent.slice(0,10),expected_bar_date:expected,stale:expected!==null&&target<expected,late_cutoff_ist:LATE_CUTOFF_IST});
  }catch(e){if(missingTable(e))return page(options,[{total:0}],[],{available:false,reason:'top_picks_unavailable'});throw e;}
 }
 if(options.view==='toppicks-performance')return readToppicksPerformance(select,ns);
 if(options.view==='results-2week')return readResults2Week(select,ns,options.filteredBook);
 throw new Error('BAD_REQUEST');
}

// Top-pick tracking: the rank-1 pick vs the average of the filled paper
// signals of the same strategy and bar date, over the last 10 FINAL bar
// dates. Information only. Returns are gross, price move only:
// close / fill_price - 1 at the close of the 1st/3rd/5th session counting
// the fill session as 1st, from daily_ohlcv closes. A pick that never
// filled is a miss, never a zero and never counted as below. Days with
// fewer than 3 candidates are shown but left out of the summary counts.
// Same stock on two strategies is two independent rows.
// Read budget (worst case, sum of LIMITs): 10 dates + 70 picks + 350
// filled signals + 7000 closes + 350 closing fills = 7780 rows per call.
// Rows READ = rows returned: the closes query seeks each (trade_date,
// symbol) pair on daily_ohlcv's (trade_date, symbol) PK, it never scans
// the window. The closes bound is 20 trading days in the window (the 10
// FINAL dates span at most ~14 calendar days, +12) x at most 350 distinct
// filled symbols = 7000. In normal operation far fewer symbols are
// involved, so a typical call reads roughly 1,000-3,000 rows.
export const TOPPICKS_PERFORMANCE_NOTE='Information only. Very few days, so differences can be luck.';
export const TOPPICKS_PERFORMANCE_RETURNS_LABEL='gross, price move only';
const PERF_LIMITS={dates:10,picks:70,signals:350,closes:7000,sells:350};
export const TOPPICKS_PERFORMANCE_MAX_ROWS=PERF_LIMITS.dates+PERF_LIMITS.picks+PERF_LIMITS.signals+PERF_LIMITS.closes+PERF_LIMITS.sells;
const PERF_HORIZONS=['h1','h3','h5'];
const PERF_OFFSETS={h1:0,h3:2,h5:4};
const perfShiftDay=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);
async function readToppicksPerformance(select,ns){
 const unavailable=()=>({available:false,reason:'tracking_unavailable',note:TOPPICKS_PERFORMANCE_NOTE,returns_label:TOPPICKS_PERFORMANCE_RETURNS_LABEL,dates:[],days:[],summary:[],max_rows_per_call:TOPPICKS_PERFORMANCE_MAX_ROWS,truncated:false});
 try{
  const dateRows=await select(`SELECT DISTINCT bar_date FROM paper_top_picks WHERE namespace=? AND state='FINAL' ORDER BY bar_date DESC LIMIT ${PERF_LIMITS.dates}`,[ns]);
  const dates=dateRows.map(r=>r.bar_date).filter(d=>typeof d==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(d));
  const empty={available:true,note:TOPPICKS_PERFORMANCE_NOTE,returns_label:TOPPICKS_PERFORMANCE_RETURNS_LABEL,dates:[],days:[],summary:[],max_rows_per_call:TOPPICKS_PERFORMANCE_MAX_ROWS,truncated:false};
  if(!dates.length)return empty;
  const inDates=`(${dates.map(()=>'?').join(',')})`;
  const picks=await select(`SELECT p.bar_date,p.strategy,p.symbol,p.signal_id,p.score,p.candidates_n,p.label,s.status AS signal_status FROM paper_top_picks p LEFT JOIN paper_signals s ON s.namespace=p.namespace AND s.id=p.signal_id WHERE p.namespace=? AND p.state='FINAL' AND p.rank=1 AND p.bar_date IN ${inDates} ORDER BY p.bar_date DESC,p.strategy LIMIT ${PERF_LIMITS.picks}`,[ns,...dates]);
  const filled=await select(`SELECT f.id AS fill_id,s.strategy AS strategy,s.bar_date AS bar_date,s.symbol AS symbol,s.id AS signal_id,f.price AS fill_price,f.filled_at AS filled_at FROM paper_signals s JOIN paper_fills f ON f.namespace=s.namespace AND f.signal_id=s.id WHERE s.namespace=? AND s.bar_date IN ${inDates} AND s.side='BUY' ORDER BY s.bar_date DESC,s.strategy,s.id LIMIT ${PERF_LIMITS.signals}`,[ns,...dates]);
  const symbols=[...new Set(filled.map(f=>f.symbol).filter(s=>typeof s==='string'))];
  let closes=[],sells=[];
  if(symbols.length){
   const fillDates=filled.map(f=>String(f.filled_at??'').slice(0,10)).filter(d=>/^\d{4}-\d{2}-\d{2}$/.test(d));
   const minFill=fillDates.reduce((a,d)=>a===null||d<a?d:a,null),maxFill=fillDates.reduce((a,d)=>a===null||d>a?d:a,null);
   const inSymbols=`(${symbols.map(()=>'?').join(',')})`;
   // Explicit trade dates, not a date range: daily_ohlcv's PK is
   // (trade_date, symbol), so a range scan reads every symbol in the
   // window. trade_date IN (...) AND symbol IN (...) seeks each
   // date/symbol pair instead, so rows read = rows returned.
   if(minFill&&maxFill){
    const tradeDates=[];
    for(let d=minFill;d<=perfShiftDay(maxFill,12);d=perfShiftDay(d,1))tradeDates.push(d);
    const inTradeDates=`(${tradeDates.map(()=>'?').join(',')})`;
    closes=await select(`SELECT symbol,trade_date,close FROM daily_ohlcv WHERE trade_date IN ${inTradeDates} AND symbol IN ${inSymbols} ORDER BY trade_date,symbol LIMIT ${PERF_LIMITS.closes}`,[...tradeDates,...symbols]);
   }
   sells=await select(`SELECT id,strategy,symbol,filled_at,realized_pnl FROM paper_fills WHERE namespace=? AND side='SELL' AND symbol IN ${inSymbols} AND filled_at>=? ORDER BY id LIMIT ${PERF_LIMITS.sells}`,[ns,...symbols,minFill]);
  }
  const truncated=filled.length===PERF_LIMITS.signals||closes.length===PERF_LIMITS.closes||sells.length===PERF_LIMITS.sells;
  // Closes per symbol, in session order. daily_ohlcv holds one row per
  // session per symbol, so the 1st/3rd/5th session after the fill session
  // is the row at offset 0/2/4. A missing fill-date bar makes every
  // horizon "not yet" rather than shifting the offsets.
  const closesBySymbol=new Map();
  for(const c of closes){const close=num(c.close);if(close===null||close<=0)continue;const list=closesBySymbol.get(c.symbol)??[];list.push({date:c.trade_date,close});closesBySymbol.set(c.symbol,list);}
  const horizon=(symbol,fillPrice,fillDate)=>{
   const out={h1:null,h3:null,h5:null};
   const list=closesBySymbol.get(symbol)??[];
   const start=list.findIndex(b=>b.date>=fillDate);
   if(start<0||list[start].date!==fillDate)return {h1:'not yet',h3:'not yet',h5:'not yet'};
   for(const h of PERF_HORIZONS){const b=list[start+PERF_OFFSETS[h]];out[h]=b?b.close/fillPrice-1:'not yet';}
   return out;
  };
  const returnsBySignal=new Map();
  for(const f of filled){const fp=num(f.fill_price);returnsBySignal.set(f.signal_id,fp!==null&&fp>0?horizon(f.symbol,fp,String(f.filled_at??'').slice(0,10)):{h1:null,h3:null,h5:null});}
  const filledByCell=new Map();
  for(const f of filled){const k=`${f.strategy}|${f.bar_date}`;const list=filledByCell.get(k)??[];list.push(f);filledByCell.set(k,list);}
  const pickFill=new Map(filled.map(f=>[f.signal_id,f]));
  const sellsByKey=new Map();
  for(const s of sells){const k=`${s.strategy}|${s.symbol}`;const list=sellsByKey.get(k)??[];list.push(s);sellsByKey.set(k,list);}
  const closedFor=buy=>{
   const list=sellsByKey.get(`${buy.strategy}|${buy.symbol}`)??[];
   const sell=list.find(s=>Number(s.id)>Number(buy.fill_id)&&(!buy.filled_at||!s.filled_at||String(s.filled_at)>String(buy.filled_at)));
   return sell?{status:'closed',realized_pnl:num(sell.realized_pnl),closed_at:sell.filled_at??null}:{status:'open',realized_pnl:null,closed_at:null};
  };
  const days=picks.map(p=>{
   const strategy=int(p.strategy),barDate=p.bar_date;
   const cell=filledByCell.get(`${strategy}|${barDate}`)??[];
   const pickRow=p.signal_id?pickFill.get(p.signal_id):undefined;
   const miss=!pickRow;
   // No signal and a still-pending pick are shown separately from a
   // miss (an expired unfilled pick). miss stays true for every unfilled
   // pick, so the summary counts are unchanged.
   const pickState=p.label==='NO_SIGNAL'?'no_signal':miss?(p.signal_status==='pending'?'pending':'miss'):'filled';
   const pickRet=miss?{h1:null,h3:null,h5:null}:returnsBySignal.get(p.signal_id)??{h1:null,h3:null,h5:null};
   const average={h1:null,h3:null,h5:null};
   for(const h of PERF_HORIZONS){
    const vals=cell.map(f=>returnsBySignal.get(f.signal_id)?.[h]).filter(v=>typeof v==='number');
    average[h]=vals.length?vals.reduce((a,b)=>a+b,0)/vals.length:null;
   }
   const tooFew=(int(p.candidates_n)??0)<3;
   return {bar_date:barDate,strategy,pick_symbol:p.symbol??null,score:num(p.score),candidates_n:int(p.candidates_n),too_few:tooFew,miss,pick_state:pickState,
    fill_price:pickRow?num(pickRow.fill_price):null,filled_at:pickRow?.filled_at??null,pick:pickRet,average,
    closed:miss?{status:'no_fill',realized_pnl:null,closed_at:null}:closedFor(pickRow)};
  });
  const byStrategy=new Map();
  for(const d of days){
   const s=byStrategy.get(d.strategy)??{strategy:d.strategy,compared:{h1:0,h3:0,h5:0},above:{h1:0,h3:0,h5:0},diffs:{h1:[],h3:[],h5:[]}};
   if(!d.too_few&&!d.miss)for(const h of PERF_HORIZONS){
    const pv=d.pick[h],av=d.average[h];
    if(typeof pv==='number'&&typeof av==='number'){s.compared[h]++;if(pv>av)s.above[h]++;s.diffs[h].push(pv-av);}
   }
   byStrategy.set(d.strategy,s);
  }
  const summary=[...byStrategy.values()].sort((a,b)=>a.strategy-b.strategy).map(s=>({strategy:s.strategy,compared:s.compared,above:s.above,
   avg_diff:{h1:s.diffs.h1.length?s.diffs.h1.reduce((a,b)=>a+b,0)/s.diffs.h1.length:null,h3:s.diffs.h3.length?s.diffs.h3.reduce((a,b)=>a+b,0)/s.diffs.h3.length:null,h5:s.diffs.h5.length?s.diffs.h5.reduce((a,b)=>a+b,0)/s.diffs.h5.length:null}}));
  return {available:true,note:TOPPICKS_PERFORMANCE_NOTE,returns_label:TOPPICKS_PERFORMANCE_RETURNS_LABEL,dates,days,summary,max_rows_per_call:TOPPICKS_PERFORMANCE_MAX_ROWS,truncated};
 }catch(e){if(missingTable(e))return unavailable();throw e;}
}

// Results — last 14 days: every paper trade filled inside the window, plus
// any trade opened earlier that closed inside the window. One row per trade,
// labelled open or closed, sorted by P&L best first.
// P&L reuses the journal's own numbers, nothing new is computed:
//  - closed trade: paper_fills.realized_pnl of the exit fill (the same
//    number the trades view returns);
//  - open trade: (mark_price - entry_price) * qty, the same formula as
//    positionView in server/data.mjs, from the recorded mark in
//    paper_positions. A missing mark gives pnl null — never a guessed price.
// Read budget (Turso counts rows scanned, so every query is an index range):
//  1. MAX(trade_date) on daily_ohlcv's (trade_date, symbol) PK: 1 row.
//  2. Fills in the window, a plain string range on paper_fills_day_idx
//     (namespace, filled_at), UTC-safe margins, LIMIT 500. date() is NOT
//     applied to the column in SQL, so the index is used.
//  3. Only when a sell in the window has no buy in that range: the older
//     fills of just those symbols, again a filled_at range (lookback 90
//     days), LIMIT 500. A trade opened more than 90 days before the window
//     and closed inside it is not shown (swing holds are days, not months).
//  4. Only when the window has open trades: paper_positions marks for open
//     positions (paper_positions_open_idx), LIMIT 500.
// Pairing is done in code, per (strategy, symbol), in fill-id order: a SELL
// closes the latest preceding BUY that has no sell yet. If a second BUY
// arrives before any SELL, the earlier BUY is superseded and not listed,
// because the single SELL's realized_pnl would otherwise be counted twice.
const RESULTS2WEEK_DAYS=14;
const RESULTS2WEEK_LIMIT=500;
const RESULTS2WEEK_LOOKBACK_DAYS=90;
export const RESULTS2WEEK_MAX_ROWS=1+3*RESULTS2WEEK_LIMIT;
const fmtDayShort=d=>{try{return new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'UTC'}).format(new Date(d+'T00:00:00Z'));}catch{return d;}};
const shiftDay2=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);
// IST calendar date of a stored timestamp. Offset-less values are read as IST.
const istDay=v=>{if(typeof v!=='string')return null;const s=v.trim().replace(' ','T');const t=Date.parse(/([zZ]|[+-]\d\d:?\d\d)$/.test(s)?s:s+'+05:30');return Number.isFinite(t)?new Date(t+19800000).toISOString().slice(0,10):null;};
const FILL_COLS='id,signal_id,strategy,symbol,side,qty,price,filled_at,realized_pnl';
function pairFills(fills){
 const groups=new Map();
 for(const f of [...fills].sort((a,b)=>a.id-b.id)){const k=f.strategy+'|'+f.symbol;if(!groups.has(k))groups.set(k,[]);groups.get(k).push(f);}
 const trades=[],unmatchedSells=[];
 for(const list of groups.values()){
  let pending=null;
  for(const f of list){
   if(f.side==='BUY'){pending=f;}
   else if(f.side==='SELL'){if(pending){trades.push({buy:pending,sell:f});pending=null;}else unmatchedSells.push(f);}
  }
  if(pending)trades.push({buy:pending,sell:null});
 }
 return {trades,unmatchedSells};
}
export async function readResults2Week(select,ns,filteredBook){
 const unavailable=()=>({available:false,reason:'results_unavailable',window:null,rows:[],summary:null,max_rows_per_call:RESULTS2WEEK_MAX_ROWS,rows_read:0,truncated:false});
 let topIds=null;
 if(filteredBook){try{topIds=new Set((await select('SELECT signal_id FROM paper_top_picks WHERE namespace=? AND state=\'FINAL\' AND rank=1 AND signal_id IS NOT NULL LIMIT 5000',[ns])).map(r=>r.signal_id));}catch(e){if(missingTopPicks(e))return {available:true,window:null,rows:[],summary:null,max_rows_per_call:RESULTS2WEEK_MAX_ROWS,rows_read:0,truncated:false};throw e;}}
 try{
  const latestRows=await select('SELECT MAX(trade_date) AS latest FROM daily_ohlcv');
  const end=typeof latestRows[0]?.latest==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(latestRows[0].latest)?latestRows[0].latest:null;
  if(!end)return unavailable();
  const start=shiftDay2(end,-(RESULTS2WEEK_DAYS-1));
  const window={start,end,title:`${fmtDayShort(start)} – ${fmtDayShort(end)}`};
  const inWin=v=>{const d=istDay(v);return d!==null&&d>=start&&d<=end;};
  // Plain string bounds, one day wider on each side than the IST window, so
  // any offset (+05:30 or Z) is covered; the exact IST date check is in code.
  const lo=shiftDay2(start,-1),hi=shiftDay2(end,2);
  let rowsRead=1,truncated=false;
  const q1=await select('SELECT '+FILL_COLS+' FROM paper_fills WHERE namespace=? AND filled_at>=? AND filled_at<? ORDER BY id LIMIT '+RESULTS2WEEK_LIMIT,[ns,lo,hi]);
  rowsRead+=q1.length;if(q1.length===RESULTS2WEEK_LIMIT)truncated=true;
  const norm=r=>({id:int(r.id),signal_id:r.signal_id??null,strategy:int(r.strategy),symbol:r.symbol??null,side:r.side,qty:int(r.qty),price:num(r.price),filled_at:r.filled_at??null,realized_pnl:num(r.realized_pnl)});
  let fills=q1.map(norm);
  let paired=pairFills(fills);
  const orphan=paired.unmatchedSells.filter(s=>inWin(s.filled_at));
  if(orphan.length){
   const symbols=[...new Set(orphan.map(s=>s.symbol))].slice(0,100);
   const older=await select('SELECT '+FILL_COLS+' FROM paper_fills WHERE namespace=? AND filled_at>=? AND filled_at<? AND symbol IN ('+symbols.map(()=>'?').join(',')+') ORDER BY id LIMIT '+RESULTS2WEEK_LIMIT,[ns,shiftDay2(start,-RESULTS2WEEK_LOOKBACK_DAYS),lo,...symbols]);
   rowsRead+=older.length;if(older.length===RESULTS2WEEK_LIMIT)truncated=true;
   fills=fills.concat(older.map(norm));
   paired=pairFills(fills);
  }
  const trades=paired.trades.filter(t=>(!topIds||topIds.has(t.buy.signal_id))&&(inWin(t.buy.filled_at)||(t.sell&&inWin(t.sell.filled_at))));
  let marks=new Map();
  if(trades.some(t=>!t.sell)){
   const pos=await select('SELECT strategy,symbol,mark_price,mark_at FROM paper_positions WHERE namespace=? AND qty>0 LIMIT '+RESULTS2WEEK_LIMIT,[ns]);
   rowsRead+=pos.length;if(pos.length===RESULTS2WEEK_LIMIT)truncated=true;
   marks=new Map(pos.map(p=>[int(p.strategy)+'|'+p.symbol,p]));
  }
  const rows=trades.map(({buy,sell})=>{
   const closed=!!sell;
   const m=closed?null:marks.get(buy.strategy+'|'+buy.symbol);
   const mark=num(m?.mark_price);
   const entry=buy.price,qty=buy.qty;
   // Open P&L: same formula as positionView (server/data.mjs). A missing
   // or non-positive mark gives null — the UI shows "—", never a guess.
   const pnl=closed?sell.realized_pnl:(mark!==null&&mark>0&&entry!==null&&qty!==null?(mark-entry)*qty:null);
   return {entry_fill_id:buy.id,strategy:buy.strategy,symbol:buy.symbol,name:buy.symbol?(instruments[buy.symbol]?.name??buy.symbol):null,qty,entry_price:entry,opened_at:buy.filled_at,
    exit_price:closed?sell.price:null,closed_at:closed?sell.filled_at:null,
    status:closed?'closed':'open',pnl,pnl_kind:closed?'realised':'unrealised',
    realized_pnl:closed?sell.realized_pnl:null,
    mark_price:closed?null:mark,mark_at:closed?null:(m?.mark_at??null)};
  });
  // Best first; rows without a price go last.
  rows.sort((a,b)=>{if(a.pnl===null&&b.pnl===null)return 0;if(a.pnl===null)return 1;if(b.pnl===null)return -1;return b.pnl-a.pnl;});
  const priced=rows.filter(r=>r.pnl!==null);
  const closedRows=rows.filter(r=>r.status==='closed');
  const openRows=rows.filter(r=>r.status==='open');
  const closedPriced=closedRows.filter(r=>r.pnl!==null);
  const wins=closedPriced.filter(r=>r.pnl>0).length,losses=closedPriced.filter(r=>r.pnl<0).length;
  const byStrategy=new Map();
  for(const r of rows){
   const s=byStrategy.get(r.strategy)??{strategy:r.strategy,fills:0,pnl:0,priced:0};
   s.fills++;if(r.pnl!==null){s.pnl+=r.pnl;s.priced++;}
   byStrategy.set(r.strategy,s);
  }
  const best=priced[0]??null,worst=priced.length?priced[priced.length-1]:null;
  const summary={
   total_pnl:priced.reduce((a,r)=>a+r.pnl,0),
   closed_pnl:closedPriced.reduce((a,r)=>a+r.pnl,0),
   open_pnl:openRows.filter(r=>r.pnl!==null).reduce((a,r)=>a+r.pnl,0),
   fills:rows.length,closed:closedRows.length,open:openRows.length,
   missing_price_rows:rows.length-priced.length,
   wins,losses,
   win_rate:closedPriced.length?wins/closedPriced.length:null,
   best:best?{symbol:best.symbol,strategy:best.strategy,pnl:best.pnl}:null,
   worst:worst?{symbol:worst.symbol,strategy:worst.strategy,pnl:worst.pnl}:null,
   per_strategy:[...byStrategy.values()].sort((a,b)=>a.strategy-b.strategy).map(s=>({strategy:s.strategy,fills:s.fills,pnl:s.priced?s.pnl:null,priced:s.priced}))
  };
  return {available:true,window,rows,summary,max_rows_per_call:RESULTS2WEEK_MAX_ROWS,rows_read:rowsRead,truncated};
 }catch(e){if(missingTable(e))return unavailable();throw e;}
}

// Engine-health strip for the Engine runs tab: latest run of each kind and the newest accepted quote.
// Turso read budget: every statement is an index seek. Kinds are found by a
// skip-scan over (namespace,kind,at,id) (one seek per kind), per-kind counts
// are capped at RUN_COUNT_CAP, and the quote summary covers the latest quote
// day and the day before it (index (namespace,accepted,observed_at,id)).
export const RUN_COUNT_CAP=5000;
export async function runHealth(select,namespace){
 const kinds=[];let after='';
 for(let i=0;i<64;i++){const r=await select('SELECT kind FROM paper_runs WHERE namespace=? AND kind>? ORDER BY kind LIMIT 1',[namespace,after]);const k=r[0]?.kind;if(k===undefined||k===null)break;kinds.push(k);after=k;}
 const [perKind,anchor]=await Promise.all([
  Promise.all(kinds.map(k=>select(`SELECT kind,at,status,(SELECT COUNT(*) FROM (SELECT 1 FROM paper_runs c WHERE c.namespace=? AND c.kind=? LIMIT ${RUN_COUNT_CAP})) AS runs FROM paper_runs WHERE namespace=? AND kind=? ORDER BY at DESC,id DESC LIMIT 1`,[namespace,k,namespace,k]))),
  select('SELECT observed_at FROM paper_quote_audit WHERE namespace=? AND accepted=1 ORDER BY observed_at DESC,id DESC LIMIT 1',[namespace])
 ]);
 const latest=perKind.map(r=>r[0]).filter(Boolean).sort((a,b)=>String(b.at).localeCompare(String(a.at)));
 let quote=[];const last=anchor[0]?.observed_at;
 if(typeof last==='string'&&/^\d{4}-\d{2}-\d{2}/.test(last)){
  const from=new Date(Date.parse(last.slice(0,10)+'T00:00:00Z')-86400000).toISOString().slice(0,10);
  quote=await select('SELECT MAX(quote_at) AS last_accepted_quote_at,COUNT(DISTINCT symbol) AS quoted_symbols FROM (SELECT quote_at,symbol FROM paper_quote_audit WHERE namespace=? AND accepted=1 AND observed_at>=? ORDER BY observed_at DESC,id DESC LIMIT 50000)',[namespace,from]);
 }
 return {latestByKind:latest,lastAcceptedQuoteAt:quote[0]?.last_accepted_quote_at??null,quotedSymbols:Number(quote[0]?.quoted_symbols??0)};
}

// dashboard_daily_summary reader + Gate-G1 DDL live in
// server/dashboard-summary.mjs (kept out of the read modules, which
// must contain no write SQL); re-exported here for existing callers.
export {DASHBOARD_DAILY_SUMMARY_DDL,SUMMARY_BACKED_VIEWS,ADAPTIVE_SUMMARY_VIEWS,readDailySummary,readSummaryOrLive} from './dashboard-summary.mjs';
