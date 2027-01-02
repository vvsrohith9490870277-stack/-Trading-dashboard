import {ACTIVE_BOOK,ARCHIVE_BOOK,TOP_PICKS_BOOK,ADAPTIVE_BOOK,ADAPTIVE_STRATEGY_IDS,isBook} from './books.mjs';
import {readAdaptiveView,ADAPTIVE_VIEWS,ADAPTIVE_NA_VIEWS} from './adaptive-analytics.mjs';
import {readRegime} from './regime-read.mjs';
import {readBacktestView,BACKTEST_VIEWS,BROKER_PRESETS} from './backtest-lab.mjs';
import {readDailySummary} from './dashboard-summary.mjs';
import {cappedLedger,PUBLIC_LABELS} from './capped-ledger.mjs';
import {readAutomation} from './automation-read.mjs';
import {readEodBreakdown} from './eod-breakdown.mjs';
import {DEMO_NAMESPACE,DEMO_SELECT} from './demo-read.mjs';
import {createClient} from '@libsql/client/web';
import {loadExitInputs,planFor,pauseStates,pauseFor,entryPlan,entryCosts,entrySignals,positionMoney} from './exit-plan.mjs';
import {readLedgerView,runHealth,runSummary,enrichFills,industryOf,LEDGER_VIEWS,SIGNAL_STATUSES,RUN_KINDS,STRATEGY_VIEWS,topPickFillClause,topPickPositionClause,topPickSignalClause,topPickTradeClause,missingTopPicks} from './ledger-read.mjs';
// Dashboard calendar derives from the engine config (single source:
// holidays, special sessions, validity window incl. provisional 2027),
// so it can never drift from automation/paper-trading/engine.py again.
import calendar from '../automation/paper-trading/config.json' with {type:'json'};
export const NAMESPACE=ACTIVE_BOOK;
export const IST='Asia/Kolkata';
export function istDay(value=new Date()){return new Intl.DateTimeFormat('en-CA',{timeZone:IST,year:'numeric',month:'2-digit',day:'2-digit'}).format(new Date(value));}
export function numeric(value){if(value===null||value===undefined||value==='')return null;const n=Number(value);return Number.isFinite(n)?n:null;}
export function ageSeconds(value,now=Date.now()){const d=Date.parse(value);return Number.isFinite(d)?(now-d)/1000:null;}
export function marketState(now=new Date()){
 const day=istDay(now),time=new Intl.DateTimeFormat('en-GB',{timeZone:IST,hour:'2-digit',minute:'2-digit',hour12:false}).format(now),week=new Intl.DateTimeFormat('en-US',{timeZone:IST,weekday:'short'}).format(now);
 if(day<calendar.calendar_valid_from||day>calendar.calendar_valid_through)return {open:false,label:'Calendar review required',calendarValidThrough:calendar.calendar_valid_through};
 const special=calendar.special_sessions?.[day];const session=special??['09:15','15:30'];const trading=Boolean(special)||(!['Sat','Sun'].includes(week)&&!calendar.holidays.includes(day));
 return {open:trading&&time>=session[0]&&time<session[1],label:trading&&time>=session[0]&&time<session[1]?'NSE session open':'NSE session closed',calendarValidThrough:calendar.calendar_valid_through};
}
export function positionView(row,now=Date.now()){
 const qty=numeric(row.qty),entry=numeric(row.entry_price),mark=numeric(row.mark_price),age=ageSeconds(row.mark_at,now);
 const valid=mark!==null&&mark>0;
 const state=!valid?'missing':age===null?'missing':age< -5?'future':age>60?'stale':'fresh';
 return {...row,qty,entry_price:entry,mark_price:valid?mark:null,mark_age_seconds:age,mark_stale:!valid||age===null||age>60||age< -5,mark_state:state,unrealized_pnl:valid&&qty!==null&&entry!==null?(mark-entry)*qty:null,unrealized_pct:valid&&entry>0?(mark-entry)/entry*100:null,cost_basis:qty!==null&&entry!==null?entry*qty:null,market_value:valid&&qty!==null?mark*qty:null,high_water:numeric(row.high_water)};
}
export function publicRows(rows){return rows.map(row=>{const r={...row};if('reason' in r){const known=['trail_gap','trail_touch','pending_exit_carry','daily_entry:beta_momentum_v1','blocked_prefilter_missing_active_pass','daily_entry','observed_LTP_below_close_highwater_stop','market_closed_or_unverified','provider_quote_error','nonpositive_or_missing_price','missing_exchange_timestamp','stale_or_future_quote','quote_outside_verified_session','fresh','unverified_or_closed_session_candle','invalid_Fyers_OHLC','nonpositive_nonfinite_or_inconsistent_OHLC'];r.reason=known.includes(r.reason)||/^daily_entry:[A-Za-z0-9_.-]{1,60}$/.test(r.reason)?r.reason:/^daily_exit:\d{4}-\d{2}-\d{2}T[0-9:.+Z-]{8,40}$/.test(r.reason)?r.reason:'recorded_event';}if('status' in r&&!['blocked_prefilter','pending','filled','ignored_state','ignored_stale_position','ignored_same_bar','shadow_closed','expired','closed','ok','partial','failed','success','noop'].includes(r.status))r.status='recorded';if('kind' in r&&!['monitor','scan','bootstrap','probe','init','pnl','status'].includes(r.kind))r.kind='engine_run';if('source' in r)r.source=r.source==='FYERS_QUOTES'?'FYERS_QUOTES':'market_data';return r;});}
export function parseOptions(query={}){
 const view=query.view??'overview';if(!['overview','fills','positions','signals','runs','quotes','history','history-batch','demo','analytics','scan','qualifiers','prefilter','insights','eod-breakdown','regime','adaptive-toppicks',...BACKTEST_VIEWS,...LEDGER_VIEWS].includes(view))throw new Error('BAD_REQUEST');
 const integer=(v,def,max)=>{const n=v===undefined?def:Number(v);if(!Number.isInteger(n)||n<1||n>max)throw new Error('BAD_REQUEST');return n;};
 const page=integer(query.page,1,10000),limit=integer(query.limit,view==='insights'?200:25,view==='insights'?200:100);
 const rawBookEarly=query.book;
 const strategy=query.strategy===undefined||query.strategy===''?null:rawBookEarly===ADAPTIVE_BOOK
  ?(ADAPTIVE_STRATEGY_IDS.includes(Number(query.strategy))&&Number.isInteger(Number(query.strategy))?Number(query.strategy):(()=>{throw new Error('BAD_REQUEST');})())
  :integer(query.strategy,1,7);
 // B27 rework: alerts (events) default to the last 30 calendar days
 // ('recent'); scope=all stays unbounded on explicit demand, and
 // 'recent' is valid for the events view only.
 const scope=query.scope??(view==='events'?'recent':'all');if(!['all','today','recent'].includes(scope)||scope==='recent'&&view!=='events')throw new Error('BAD_REQUEST');
 const symbol=query.symbol;if(view==='history'||view==='qualifiers'&&symbol!==undefined){if(typeof symbol!=='string'||!/^\b[A-Z0-9&_.-]{1,80}$/.test(symbol)||view==='history'&&strategy!==null)throw new Error('BAD_REQUEST');}else if(symbol!==undefined)throw new Error('BAD_REQUEST');
 // History batch only (fix/dashboard-read-burn): one request carries every
 // open position's sparkline history instead of one request per card. The
 // symbol list is bounded and each entry is validated like `symbol` above;
 // values are bound, never interpolated, in the view itself.
 let symbols;if(view==='history-batch'){if(typeof query.symbols!=='string'||strategy!==null)throw new Error('BAD_REQUEST');symbols=[...new Set(query.symbols.split(','))];if(symbols.length<1||symbols.length>24||symbols.some(s=>!/^\b[A-Z0-9&_.-]{1,80}$/.test(s)))throw new Error('BAD_REQUEST');}else if(query.symbols!==undefined)throw new Error('BAD_REQUEST');
 const refresh=query.refresh;if(refresh!==undefined&&refresh!=='1')throw new Error('BAD_REQUEST');
 if(['scan','analytics','qualifiers'].includes(view)&&scope!=='all'||['scan','analytics','prefilter'].includes(view)&&strategy!==null)throw new Error('BAD_REQUEST');
 if(view==='qualifiers'&&strategy===null)throw new Error('BAD_REQUEST');
 const q=query.q;if(q!==undefined&&(!['qualifiers','prefilter'].includes(view)||typeof q!=='string'||q.length>60||!/^[A-Za-z0-9&_. -]*$/.test(q)))throw new Error('BAD_REQUEST');
 const allowed=new Set(['q','view','page','limit','strategy','scope','symbol','symbols','refresh','status','kind','accepted','book','bar_date','day','evidence','broker','trade_date']);if(Object.keys(query).some(k=>!allowed.has(k)))throw new Error('BAD_REQUEST');
 // Top picks only: an optional bar date, validated YYYY-MM-DD. Any other
 // view, or a malformed date, is rejected at the boundary (values are
 // bound, never interpolated, in the view itself).
 const barDate=query.bar_date;
 if(barDate!==undefined&&(view!=='toppicks'||typeof barDate!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(barDate)))throw new Error('BAD_REQUEST');
 // Tab filters: each is bound to exactly one view and a fixed enum.
 const status=query.status,kind=query.kind,accepted=query.accepted;
 if(status!==undefined&&(view!=='signals'||!SIGNAL_STATUSES.includes(status)))throw new Error('BAD_REQUEST');
 if(kind!==undefined&&(view!=='runs'||!RUN_KINDS.includes(kind)))throw new Error('BAD_REQUEST');
 if(accepted!==undefined&&(view!=='quotes'||!['0','1'].includes(accepted)))throw new Error('BAD_REQUEST');
 if(LEDGER_VIEWS.includes(view)&&strategy!==null&&!STRATEGY_VIEWS.includes(view))throw new Error('BAD_REQUEST');
 // EOD breakdown (Part 2): one stored day, Live or Top Picks only. The
 // archive book is rejected here; `live` is an alias normalised to the
 // active book before the cache key is built. The validated date rides as
 // eod_day so it cannot clash with the dispatcher's own `day`.
 let eodDay;
 if(view==='eod-breakdown'){
  if(page!==1||limit!==25||strategy!==null||scope!=='all')throw new Error('BAD_REQUEST');
  if(query.day!==undefined){
   if(typeof query.day!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(query.day))throw new Error('BAD_REQUEST');
   const parsed=new Date(query.day+'T00:00:00Z');
   if(Number.isNaN(parsed.getTime())||parsed.toISOString().slice(0,10)!==query.day)throw new Error('BAD_REQUEST');
   if(query.day<'2026-11-01'||query.day>istDay())throw new Error('BAD_REQUEST');
   eodDay=query.day;
  }
 }else if(query.day!==undefined)throw new Error('BAD_REQUEST');
 const evidence=query.evidence;
 if(evidence!==undefined&&(query.book!==ADAPTIVE_BOOK||!['replay','live_shadow','live_paper'].includes(evidence)))throw new Error('BAD_REQUEST');
 if(view==='regime'&&(strategy!==null||scope!=='all'))throw new Error('BAD_REQUEST');
 if(view==='adaptive-toppicks'&&(query.book!==ADAPTIVE_BOOK||strategy!==null||scope!=='all'))throw new Error('BAD_REQUEST');
 const broker=query.broker,tradeDate=query.trade_date;
 if(BACKTEST_VIEWS.includes(view)){
  if(scope!=='all')throw new Error('BAD_REQUEST');
  if(view==='backtest_overview'&&(strategy===null||tradeDate!==undefined||(broker!==undefined&&!BROKER_PRESETS.includes(broker))))throw new Error('BAD_REQUEST');
  if(view==='signal_backtest'&&(strategy!==null||broker!==undefined||typeof tradeDate!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(tradeDate)))throw new Error('BAD_REQUEST');
 }else if(broker!==undefined||tradeDate!==undefined)throw new Error('BAD_REQUEST');
 const rawBook=query.book;let book;
 if(view==='eod-breakdown'){
  if(rawBook===undefined||rawBook==='live'||rawBook===ACTIVE_BOOK)book=ACTIVE_BOOK;
  else if(rawBook===TOP_PICKS_BOOK)book=TOP_PICKS_BOOK;
  else if(rawBook===ADAPTIVE_BOOK)book=ADAPTIVE_BOOK;
  else throw new Error('BAD_REQUEST');
  if(book===ACTIVE_BOOK&&eodDay===undefined)throw new Error('BAD_REQUEST');
 }else{
  if(rawBook!==undefined&&!isBook(rawBook))throw new Error('BAD_REQUEST');
  book=rawBook??ACTIVE_BOOK;
 }
 return {view,page,limit,strategy,scope,book,...(book===ADAPTIVE_BOOK?{evidence:evidence??'live_shadow'}:{}),...(eodDay?{eod_day:eodDay}:{}),...(q?{q}:{}),...(symbol?{symbol}:{}),...(symbols?{symbols}:{}),...(status?{status}:{}),...(kind?{kind}:{}),...(accepted?{accepted:Number(accepted)}:{}),...(refresh==='1'?{forceRefresh:true}:{}),...(barDate?{bar_date:barDate}:{}),...(broker?{broker}:{}),...(tradeDate?{trade_date:tradeDate}:{})};
}
let client;
export function readConfig(env=process.env){
 const clean=v=>String(v??'').trim().replace(/^(["'])(.*)\1$/s,'$2').trim();
 const namespace=clean(env.PAPER_NAMESPACE),url=clean(env.TURSO_DATABASE_URL),authToken=clean(env.TURSO_AUTH_TOKEN);
 if(namespace&&(!isBook(namespace)||namespace===TOP_PICKS_BOOK||namespace===ADAPTIVE_BOOK))throw new Error('CONFIG_NAMESPACE');
 if(!url)throw new Error('CONFIG_MISSING_URL');if(!authToken)throw new Error('CONFIG_MISSING_TOKEN');
 if(!/^(libsql|https):\/\/[^\s]+$/.test(url))throw new Error('CONFIG_URL_INVALID');
 return {url,authToken};
}
function getClient(){const config=readConfig();return client??=createClient(config);}
// Insights redaction (Good Support Agent, Phase 2): the same rules as
// i22_alert._redact on the Python side — libsql:// URLs, key=value
// credentials, Bearer tokens and JWTs, plus the exact env values a
// finding's detail could echo. Findings are already redacted when
// stored; this is the display-side guard, so the public insights page
// can never show a DB URL, token, ntfy topic or Fyers ID.
const INSIGHT_SECRET_PATTERNS=[
 [/libsql:\/\/[^\s'"<>]+/g,'[redacted-db-url]'],
 [/(token|auth_token|authtoken|api[_-]?key|password|passwd|secret)[=:]\s*[^\s'"&,;]+/gi,'$1=[redacted]'],
 [/Bearer\s+[A-Za-z0-9._\-~+/=]+/g,'Bearer [redacted]'],
 [/eyJ[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+\.[A-Za-z0-9_-]+/g,'[redacted-jwt]'],
];
const INSIGHT_SECRET_ENV_KEYS=['TURSO_DATABASE_URL','TURSO_AUTH_TOKEN','NTFY_TOPIC','RESEND_API_KEY','TELEGRAM_BOT_TOKEN','TELEGRAM_CHAT_ID','FYERS_ACCESS_TOKEN','FYERS_APP_ID','FYERS_CLIENT_ID','FYERS_PIN'];
export function redactInsightText(text,env=process.env){
 let out=String(text??'');
 for(const [pattern,replacement] of INSIGHT_SECRET_PATTERNS)out=out.replace(pattern,replacement);
 for(const key of INSIGHT_SECRET_ENV_KEYS){const value=String(env?.[key]??'');if(value.length>=4&&out.includes(value))out=out.split(value).join('[redacted]');}
 return out;
}
export function publicError(error){
 const messages={CONFIG_MISSING_URL:'Server setup needed: TURSO_DATABASE_URL is missing.',CONFIG_MISSING_TOKEN:'Server setup needed: TURSO_AUTH_TOKEN is missing.',CONFIG_NAMESPACE:'Server setup needed: PAPER_NAMESPACE, when set, must be paper_v2 or paper_v1.',CONFIG_URL_INVALID:'Server setup needed: TURSO_DATABASE_URL is not a valid libsql:// or https:// address.'};
 if(messages[error.message])return {code:error.message,message:messages[error.message]};
 const code=String(error.code??''),message=String(error.message??'');
 if(/UNAUTHORIZED|AUTH_TOKEN|AUTHENTICATION|TOKEN_EXPIRED|FORBIDDEN/.test(code)||/HTTP_STATUS_(401|403)/.test(code)||/\b(401|403)\b|not authorized|invalid auth token|authentication failed/i.test(message))return {code:'DB_AUTH_REJECTED',message:'Turso rejected the server credential. Replace the server-only read token and redeploy.'};
 if(/no such table/i.test(message))return {code:'DB_SCHEMA_MISSING',message:'The configured database does not contain the expected paper tables. Check the server database selection.'};
 return {code:'DATA_UNAVAILABLE',message:'The paper database could not be reached. Check server connectivity or try refreshing shortly.'};
}
// Turso read budget: Turso bills every row a statement scans, so reads of the
// two big append-only tables (paper_quote_audit, paper_runs) are always
// index-served and bounded. Totals for those tables are counts capped at
// ROW_COUNT_CAP rows (totalCapped tells the UI to show "N+").
export const ROW_COUNT_CAP=5000;
const CAPPED_COUNT_VIEWS=new Set(['runs','quotes']);
// Turso read budget (fix/dashboard-read-burn): the overview coverage counts
// (paper_watermarks, paper_data_audit) are namespace-wide COUNT(*) scans —
// ~9,688 rows for watermarks alone on the live book — yet they only change
// when the engine processes completed bars (morning scan / evening sync),
// never during the session. Cache them per namespace for 30 minutes so a
// routine overview poll reads O(1) rows for coverage instead of rescanning
// both tables on every refresh. pending_signals / signals_today stay live
// in the overview query below (paper_signals is tiny and indexed). Cached
// coverage values can lag a scan/sync by up to the TTL; they are coverage
// statistics, not trading inputs.
export const COVERAGE_COUNTS_TTL_MS=30*60*1000;
const coverageCountsCache=new Map();
export function resetCoverageCountsCache(){coverageCountsCache.clear();}
async function coverageCounts(select,book,nowMs){
 const hit=coverageCountsCache.get(book);
 if(hit&&nowMs-hit.at<COVERAGE_COUNTS_TTL_MS)return hit.value;
 const value=select("SELECT (SELECT COUNT(*) FROM paper_watermarks WHERE namespace=?) AS watermarks,(SELECT COUNT(*) FROM paper_data_audit WHERE namespace=?) AS excluded_bars",[book,book])
  .then(rows=>({watermarks:Number(rows[0]?.watermarks??0),excluded_bars:Number(rows[0]?.excluded_bars??0)}));
 coverageCountsCache.set(book,{at:nowMs,value});
 try{return await value;}catch(error){coverageCountsCache.delete(book);throw error;}
}
// YYYY-MM-DD +/- n calendar days (UTC arithmetic on a plain date string).
const shiftDay=(day,n)=>new Date(Date.parse(day+'T00:00:00Z')+n*86400000).toISOString().slice(0,10);
// Only fixed SELECT statements below. No client SQL, namespaces, writes or broker access.
export async function readDashboard(options,execute,now=new Date()){
 const run=execute??(async(sql,args)=>(await getClient().execute({sql,args})).rows);
 const select=(sql,args=[])=>{if(!/^SELECT\s/i.test(sql))throw new Error('READ_ONLY_GUARD');return run(sql,args);};
 const book=options.book??ACTIVE_BOOK;
 // book=top_picks is a filtered view of the active book: every query
 // still reads the paper_v2 namespace, trade-bearing views add the
 // FINAL rank-1 top-pick filter, and the response carries
 // filteredBook:'top_picks'. paper_v2/paper_v1 are unchanged.
 const filtered=book===TOP_PICKS_BOOK;
 const nsBook=filtered?ACTIVE_BOOK:book;
 const isArchive=book===ARCHIVE_BOOK;
 const fb=filtered?{filteredBook:TOP_PICKS_BOOK}:{};
 const day=istDay(now),ns=[nsBook];
 // Contract C3: market regime (book-independent), PK range + 10-min TTL.
 if(options.view==='regime')return readRegime(select,now);
 if(BACKTEST_VIEWS.includes(options.view))return readBacktestView(options,select,now);
 // Contract C4: virtual adaptive book. N/A views answer with zero reads;
 // overview/analytics first probe the S4 dashboard_daily_summary reader
 // (exact trade_date, matching evidence only) and fall back to the live
 // bounded read when no summary row exists yet (Gate G1 writers: S5/S6).
 if(book===ADAPTIVE_BOOK){
  if(ADAPTIVE_NA_VIEWS.includes(options.view))return readAdaptiveView(options,select,now,marketState(now),day);
  if(!ADAPTIVE_VIEWS.includes(options.view))throw new Error('BAD_REQUEST');
  if(options.view==='overview'||options.view==='analytics'){
   const hit=await readDailySummary(select,{book:ADAPTIVE_BOOK,view:options.view,tradeDate:day});
   if(hit&&hit.data.book===ADAPTIVE_BOOK&&hit.data.evidence===(options.evidence??'live_shadow'))return {...hit.data,source:'summary',computed_at:hit.computed_at};
   return {...await readAdaptiveView(options,select,now,marketState(now),day),source:'live'};
  }
  return readAdaptiveView(options,select,now,marketState(now),day);
 }
 // Analytics is the full-book net-of-cost ledger + EOD snapshots; it has
 // no filtered-subset twin, so top_picks mode returns unavailable with
 // zero Turso reads instead of full paper_v2 figures. available:false
 // makes api/dashboard.js answer Cache-Control: no-store.
 if(options.view==='eod-breakdown'){try{return await readEodBreakdown(options,select,now);}catch(error){const e=String(error?.message)==='PRECISION_UNAVAILABLE'?{code:'PRECISION_UNAVAILABLE',message:'Money values exceed safe integer precision; breakdown unavailable.'}:publicError(error);return {readAt:now.toISOString(),namespace:ACTIVE_BOOK,book,isArchive:false,...fb,available:false,error:e};}}
 if(options.view==='analytics'&&filtered)return {ok:true,available:false,book:TOP_PICKS_BOOK,namespace:ACTIVE_BOOK,filteredBook:TOP_PICKS_BOOK,isArchive:false,reason:'not_applicable_filtered_book',message:'Net-of-cost book and EOD snapshots apply to the full paper_v2 ledger only, not the Top Picks filtered subset.'};
 if(['analytics','scan','qualifiers','prefilter'].includes(options.view)){try{return await readAutomation({...options,day,book:nsBook},select,now);}catch(error){const e=publicError(error);return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,available:false,error:e};}}
 if(options.view==='demo'){if(options.strategy!==null)throw new Error('BAD_REQUEST');const rows=await select(DEMO_SELECT,[DEMO_NAMESPACE]);return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,demoNamespace:DEMO_NAMESPACE,excludedFromPerformance:true,rows};}
 if(options.view==='history'||options.view==='history-batch'){
  // Newest 2000 accepted rows of the symbol by index (namespace,symbol,accepted,id), then the newest 60 by quote time.
  const readSymbolHistory=async symbol=>{
   const raw=await select('SELECT quote_at,price FROM (SELECT id,quote_at,price FROM paper_quote_audit WHERE namespace=? AND symbol=? AND accepted=1 ORDER BY id DESC LIMIT 2000) WHERE price>0 AND quote_at IS NOT NULL ORDER BY quote_at DESC,id DESC LIMIT 60',[nsBook,symbol]);
   const seen=new Set();return raw.filter(r=>{if(seen.has(r.quote_at))return false;seen.add(r.quote_at);return numeric(r.price)>0;}).reverse();
  };
  if(options.view==='history')return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,symbol:options.symbol,source:'Accepted recorded Fyers quotes',rows:await readSymbolHistory(options.symbol)};
  // Turso read budget (fix/dashboard-read-burn): one batched request serves
  // every open position's sparkline. Each symbol still uses its own indexed
  // LIMIT query, so rows read per cold load are unchanged; the saving is
  // that routine refreshes reuse the client/API caches instead of firing
  // one cache-bypassing request per card.
  const entries=await Promise.all(options.symbols.map(async symbol=>[symbol,await readSymbolHistory(symbol)]));
  return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,source:'Accepted recorded Fyers quotes',rowsBySymbol:Object.fromEntries(entries)};
 }
 if(options.view==='insights'){
  // Good Support Agent, Phase 2: the insights log as an endpoint, not a
  // file (Render's free disk is wiped on restart, and Vercel cannot read
  // it). Newest first, one line per finding (latest status row wins),
  // daily summary at top, at most 200 rows from the last 3 days. One
  // bounded index seek on support_findings_recorded_idx
  // (namespace, recorded_at); the agent writes recorded_at as an IST
  // ISO timestamp, so the IST-midnight string bound is exact for its
  // rows. Findings are already redacted when stored; the detail is
  // redacted again here before display. When Turso is blocked this
  // throws and the handler returns 503, like every other view — ntfy
  // or email stays the primary alarm.
  if(options.strategy!==null)throw new Error('BAD_REQUEST');
  const since=shiftDay(day,-3);
  const raw=await select('SELECT finding_id,detector,severity,status,correlation_id,first_event_at,session_day,details_json,recorded_at FROM support_findings WHERE namespace=? AND recorded_at>=? ORDER BY recorded_at DESC,status_seq DESC LIMIT ?',[nsBook,since+'T00:00:00+05:30',options.limit]);
  const seen=new Set();const rows=[];
  for(const r of raw){
   if(seen.has(r.finding_id))continue;seen.add(r.finding_id);
   let details={};try{details=JSON.parse(r.details_json??'{}');}catch{/* Unreadable detail stays unavailable. */}
   if(details&&typeof details==='object')delete details._chain;
   let detail='';
   if(typeof details.reason==='string')detail=details.reason;
   else if(Array.isArray(details.reasons)&&details.reasons.length)detail=String(details.reasons[0]);
   else if(typeof details.first_check==='string')detail='first_check '+details.first_check;
   else if(details.count!==undefined&&details.count!==null)detail=details.count+' events';
   if(typeof details.error==='string'&&details.error)detail=detail?detail+' — '+details.error:details.error;
   detail=redactInsightText(detail.replace(/\s+/g,' ').trim());
   rows.push({detector:r.detector,severity:r.severity,status:r.status,correlation_id:r.correlation_id,first_event_at:r.first_event_at,session_day:r.session_day,detail,recorded_at:r.recorded_at});
  }
  const days=new Map();
  for(const r of rows){const d=days.get(r.session_day)??{day:r.session_day,findings:0,open_sev1:0,open_sev2:0,resolved:0};d.findings++;if(r.status==='OPEN'&&r.severity==='SEV1')d.open_sev1++;if(r.status==='OPEN'&&r.severity==='SEV2')d.open_sev2++;if(r.status==='RESOLVED')d.resolved++;days.set(r.session_day,d);}
  // Current vs stale SEV1 (2026-12-25): findings never auto-resolve at
  // session end, so ended-session rows kept the red banner up for days.
  // Current = this session_day, or recorded today IST (a late detector
  // reporting an older session today still alarms). Older open rows are
  // counted separately as stale, never hidden.
  const openSev1=rows.filter(r=>r.status==='OPEN'&&r.severity==='SEV1');
  const currentSev1=openSev1.filter(r=>r.session_day===day||String(r.recorded_at??'').startsWith(day));
  const summary={days:[...days.values()].sort((a,b)=>b.day.localeCompare(a.day)),total:rows.length,open_sev1:openSev1.length,open_sev1_current:currentSev1.length,open_sev1_stale:openSev1.length-currentSev1.length,open_sev2:rows.filter(r=>r.status==='OPEN'&&r.severity==='SEV2').length};
  return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,view:'insights',market:marketState(now),summary,rows};
 }
 if(LEDGER_VIEWS.includes(options.view)){if(options.strategy!==null&&!STRATEGY_VIEWS.includes(options.view))throw new Error('BAD_REQUEST');return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,view:options.view,market:marketState(now),...await readLedgerView({...options,namespace:nsBook,...(filtered?{filteredBook:TOP_PICKS_BOOK}:{})},select,day,publicRows)};}
 if(options.view!=='overview'){
  const definitions={
   fills:{table:'paper_fills',fields:'id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow',order:'filled_at DESC,id DESC',date:'filled_at'},
   positions:{table:'paper_positions',fields:'strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at',order:'strategy,symbol',date:'entry_at'},
   signals:{table:'paper_signals',fields:'id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date',order:'created_at DESC,id DESC',date:'created_at'},
   runs:{table:'paper_runs',fields:'kind,at,status,details_json',order:'at DESC,id DESC',date:'at'},
   quotes:{table:'paper_quote_audit',fields:'symbol,observed_at,quote_at,price,accepted,reason,source',order:'observed_at DESC,id DESC',date:'observed_at'}
  };
  const d=definitions[options.view],args=[...ns];let where='namespace=?'+(options.view==='positions'?' AND qty>0':'');
  if(options.strategy!==null){if(!['fills','positions','signals'].includes(options.view))throw new Error('BAD_REQUEST');where+=' AND strategy=?';args.push(options.strategy);}
  if(options.status!==undefined){where+=' AND status=?';args.push(options.status);}
  if(options.kind!==undefined){where+=' AND kind=?';args.push(options.kind);}
  if(options.accepted!==undefined){where+=' AND accepted=?';args.push(options.accepted);}
  // Today (IST): an index-friendly string range that covers both UTC 'Z' and IST-offset timestamps of the day, plus the exact IST date test.
  if(options.scope==='today'){where+=` AND date(${d.date},'+5 hours','+30 minutes')=? AND ${d.date}>=? AND ${d.date}<?`;args.push(day,shiftDay(day,-1),shiftDay(day,1));}
  if(filtered&&options.view==='signals'){where+=' AND '+topPickSignalClause('paper_signals');args.push(nsBook,nsBook);}
  if(filtered&&options.view==='fills'){where+=' AND '+topPickFillClause('paper_fills');args.push(nsBook,nsBook);}
  if(filtered&&options.view==='positions'){where+=' AND '+topPickPositionClause('paper_positions');args.push(nsBook);}
  const pageArgs=[...args,options.limit,(options.page-1)*options.limit];
  const rowsSql=fields=>`SELECT ${fields} FROM ${d.table} WHERE ${where} ORDER BY ${d.order} LIMIT ? OFFSET ?`;
  // Newer engine columns (pending_exit on positions, execution_path on fills) are read when present; older databases fall back to the base fields.
  const extra={positions:',pending_exit,pending_exit_since',fills:',execution_path'}[options.view];
  const readRows=async()=>{if(!extra)return select(rowsSql(d.fields),pageArgs);try{return await select(rowsSql(d.fields+extra),pageArgs);}catch(e){if(/no such column/i.test(String(e?.message??'')))return select(rowsSql(d.fields),pageArgs);throw e;}};
  const countSql=CAPPED_COUNT_VIEWS.has(options.view)?`SELECT COUNT(*) AS total FROM (SELECT 1 FROM ${d.table} WHERE ${where} LIMIT ${ROW_COUNT_CAP})`:`SELECT COUNT(*) AS total FROM ${d.table} WHERE ${where}`;
  let counts,rows;
  try{[counts,rows]=await Promise.all([select(countSql,args),readRows()]);}
  catch(e){if(filtered&&missingTopPicks(e)){counts=[{total:0}];rows=[];}else throw e;}
  const base={readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,...(filtered?{available:true}:{}),view:options.view,market:marketState(now),page:options.page,limit:options.limit,total:Number(counts[0].total),...(CAPPED_COUNT_VIEWS.has(options.view)?{totalCapped:Number(counts[0].total)>=ROW_COUNT_CAP}:{})};
  if(options.view==='positions'){
   // Stop / target / exit rule per position: S7 trail = trail_level(high_water) from config TRAIL; S1-6 rule levels only from stored completed bars.
   const views=rows.map(r=>positionView(r,now.getTime()));const [inputs,pauses,costs,entries]=await Promise.all([loadExitInputs(select,nsBook,views),pauseStates(select,nsBook),entryCosts(select,nsBook,views),entrySignals(select,nsBook,views)]);
   return {...base,pausesAvailable:pauses.available,rows:views.map(v=>{const {pending_exit,pending_exit_since,...p}=v;return {...p,industry:industryOf(v.symbol),pending_exit:pending_exit===undefined||pending_exit===null?null:Number(pending_exit)===1,pending_exit_since:typeof pending_exit_since==='string'?pending_exit_since:null,exit_plan:planFor(v,inputs),entry_pause:pauseFor(pauses,v.strategy),...positionMoney(v,costs,now.getTime()),entry_signal:entries.get(`${Number(v.strategy)}|${v.symbol}|${v.entry_at}`)??null};})};
  }
  if(options.view==='runs'){const health=await runHealth(select,nsBook);return {...base,health:{...health,latestByKind:publicRows(health.latestByKind)},rows:publicRows(rows.map(({details_json,...r})=>({...r,summary:runSummary(details_json)})))};}
  if(options.view==='fills'){const e=await enrichFills(select,nsBook,publicRows(rows));return {...base,...e};}
  if(options.view==='signals'){
   // Attach the fill (qty/price/time) that executed each signal, when one exists.
   const ids=rows.map(r=>r.id).filter(Boolean);let fills=[];
   if(ids.length)fills=await select(`SELECT signal_id,qty,price,filled_at FROM paper_fills WHERE namespace=? AND signal_id IN (${ids.map(()=>'?').join(',')})`,[nsBook,...ids]);
   const byId=new Map(fills.map(f=>[f.signal_id,f]));
   // Pending orders: exits carry the held position's current stop / rule level; entries carry the policy sizing context and the signal-bar close.
   // Current price for each order's stock: the latest accepted recorded quote (never fetched live here).
   const qs=[...new Set(rows.map(r=>r.symbol))];const lastQuote=new Map();
   // One index seek per symbol on (namespace,symbol,accepted,id): newest accepted row with a positive price.
   if(qs.length)for(const q of await select(`SELECT q.symbol,q.price,q.quote_at FROM paper_quote_audit q WHERE q.id IN (SELECT (SELECT m.id FROM paper_quote_audit m WHERE m.namespace=? AND m.symbol=s.value AND m.accepted=1 AND m.price>0 ORDER BY m.id DESC LIMIT 1) FROM json_each(?) s) LIMIT ${qs.length}`,[nsBook,JSON.stringify(qs)]))lastQuote.set(q.symbol,{price:numeric(q.price),quote_at:q.quote_at??null});
   const pend=rows.filter(r=>r.status==='pending');let held=[],plans=new Map(),closes=new Map(),pauses={available:false,rows:[]};
   if(pend.length){
    const sells=pend.filter(r=>r.side==='SELL'),buys=pend.filter(r=>r.side==='BUY');
    if(sells.length){const syms=[...new Set(sells.map(r=>r.symbol))];held=(await select(`SELECT strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at FROM paper_positions WHERE namespace=? AND qty>0 AND symbol IN (${syms.map(()=>'?').join(',')})`,[nsBook,...syms])).map(r=>positionView(r,now.getTime()));const inputs=await loadExitInputs(select,nsBook,held);plans=new Map(held.map(p=>[`${p.strategy}|${p.symbol}`,planFor(p,inputs)]));}
    if(buys.length){try{const bs=[...new Set(buys.map(r=>r.symbol))],bd=[...new Set(buys.map(r=>r.bar_date))];const q=await select(`SELECT strategy,symbol,bar_date,plan_json FROM paper_qualifier_states WHERE namespace=? AND symbol IN (${bs.map(()=>'?').join(',')}) AND bar_date IN (${bd.map(()=>'?').join(',')})`,[nsBook,...bs,...bd]);for(const r of q){let plan={};try{plan=JSON.parse(r.plan_json);}catch{/* unreadable plan stays unavailable */}closes.set(`${r.strategy}|${r.symbol}|${r.bar_date}`,plan&&typeof plan==='object'?plan:{});}}catch(e){if(!/no such (table|column)/i.test(String(e?.message??'')))throw e;}}
    pauses=await pauseStates(select,nsBook);
   }
   return {...base,rows:publicRows(rows).map(r=>{const f=byId.get(r.id);const lq=lastQuote.get(r.symbol);const out={...r,fill_qty:f?numeric(f.qty):null,fill_price:f?numeric(f.price):null,filled_at:f?.filled_at??null,current_price:lq?.price??null,current_quote_at:lq?.quote_at??null};
    if(r.status!=='pending')return out;const k=`${r.strategy}|${r.symbol}`;
    if(r.side==='SELL'){const plan=plans.get(k)??null;const p=held.find(x=>`${x.strategy}|${x.symbol}`===k);return {...out,exit_plan:plan,position:p?{qty:p.qty,entry_price:p.entry_price,mark_price:p.mark_price,mark_state:p.mark_state,high_water:p.high_water}:null};}
    return {...out,entry_plan:entryPlan(r,closes.get(`${k}|${r.bar_date}`)),entry_pause:pauseFor(pauses,r.strategy)};})};
  }
  if(options.view==='quotes')return {...base,rows:publicRows(rows).map(r=>{const o=Date.parse(r.observed_at),q=Date.parse(r.quote_at);return {...r,price:numeric(r.price),lag_seconds:Number.isFinite(o)&&Number.isFinite(q)?(o-q)/1000:null};})};
  return {...base,rows:publicRows(rows)};
 }
 // Overview. For book=top_picks every total below is recomputed from the
 // filtered positions/fills/signals only; full-book-only figures are
 // never invented for the subset: cappedLedger (master equity) is null,
 // dailyHistory is [] and latestSnapshot/totals.daily are null because
 // paper_pnl snapshots are full-book daily MTM with no filtered twin.
 // lastRuns/quoteAudit/coverage watermarks stay paper_v2 engine data.
 const fillF=filtered?' AND '+topPickFillClause('paper_fills'):'';
 const posF=filtered?' AND '+topPickPositionClause('paper_positions'):'';
 const sigF=filtered?' AND '+topPickSignalClause('paper_signals'):'';
 const fArgs=filtered?[nsBook,nsBook]:[];
 let totals,positions,pnl,performance,recentFills,recentSignals,lastRuns,audit,coverageSlow,coverageLive,closedStats,demoTrades;
 try{
 [totals,positions,pnl,performance,recentFills,recentSignals,lastRuns,audit,coverageSlow,coverageLive,closedStats,demoTrades]=await Promise.all([
  select("SELECT COUNT(*) AS filled_orders,COALESCE(SUM(realized_pnl),0) AS realized,COALESCE(SUM(CASE WHEN side='SELL' THEN 1 ELSE 0 END),0) AS closed_trades,COALESCE(SUM(CASE WHEN date(filled_at,'+5 hours','+30 minutes')=? THEN 1 ELSE 0 END),0) AS today_fills FROM paper_fills WHERE namespace=?"+fillF,[day,nsBook,...fArgs]),
  select('SELECT strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at FROM paper_positions WHERE namespace=? AND qty>0'+posF+' ORDER BY strategy,symbol LIMIT 5000',[nsBook,...(filtered?[nsBook]:[])]),
  filtered?Promise.resolve([]):select('SELECT day,as_of,report_json FROM paper_pnl WHERE namespace=? ORDER BY day DESC LIMIT 366',ns),
  select("SELECT strategy,SUM(CASE WHEN side='SELL' THEN 1 ELSE 0 END) AS closed_trades,SUM(CASE WHEN side='SELL' AND realized_pnl>0 THEN 1 ELSE 0 END) AS wins,COALESCE(SUM(realized_pnl),0) AS realized FROM paper_fills WHERE namespace=?"+fillF+" GROUP BY strategy ORDER BY strategy",[nsBook,...fArgs]),
  select('SELECT id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl FROM paper_fills WHERE namespace=?'+fillF+' ORDER BY filled_at DESC,id DESC LIMIT 12',[nsBook,...fArgs]),
  select('SELECT strategy,symbol,bar_date,side,status,reason,created_at,eligible_date FROM paper_signals WHERE namespace=?'+sigF+' ORDER BY created_at DESC LIMIT 12',[nsBook,...(filtered?[nsBook,nsBook]:[])]),
  select('SELECT kind,at,status FROM paper_runs WHERE namespace=? ORDER BY at DESC,id DESC LIMIT 10',ns),
  select('SELECT symbol,observed_at,quote_at,price,accepted,reason,source FROM paper_quote_audit WHERE namespace=? ORDER BY observed_at DESC,id DESC LIMIT 8',ns),
  coverageCounts(select,nsBook,now.getTime()),
  filtered
   ?select("SELECT (SELECT COUNT(*) FROM paper_signals WHERE namespace=? AND status='pending'"+sigF+") AS pending_signals,(SELECT COUNT(*) FROM paper_signals WHERE namespace=? AND date(created_at,'+5 hours','+30 minutes')=?"+sigF+") AS signals_today",[nsBook,nsBook,nsBook,nsBook,day,nsBook,nsBook])
   :select("SELECT (SELECT COUNT(*) FROM paper_signals WHERE namespace=? AND status='pending') AS pending_signals,(SELECT COUNT(*) FROM paper_signals WHERE namespace=? AND date(created_at,'+5 hours','+30 minutes')=?) AS signals_today",[nsBook,nsBook,day]),
  select("SELECT COUNT(*) AS closed_count,SUM(CASE WHEN s.realized_pnl>0 THEN 1 ELSE 0 END) AS wins,AVG(julianday(s.filled_at)-julianday((SELECT b.filled_at FROM paper_fills b WHERE b.namespace=s.namespace AND b.strategy=s.strategy AND b.symbol=s.symbol AND b.side='BUY' AND b.id<s.id ORDER BY b.id DESC LIMIT 1))) AS average_hold_days,COUNT((SELECT b.id FROM paper_fills b WHERE b.namespace=s.namespace AND b.strategy=s.strategy AND b.symbol=s.symbol AND b.side='BUY' AND b.id<s.id ORDER BY b.id DESC LIMIT 1)) AS matched_closures FROM paper_fills s WHERE s.namespace=? AND s.side='SELL'"+(filtered?' AND '+topPickTradeClause('s'):''),[nsBook,...(filtered?[nsBook]:[])]),
  select(DEMO_SELECT,[DEMO_NAMESPACE])
 ]);
 }catch(e){
  if(!(filtered&&missingTopPicks(e)))throw e;
  // No paper_top_picks table yet: clean empty filtered overview, never a 500.
  totals=[{filled_orders:0,realized:0,closed_trades:0,today_fills:0}];positions=[];pnl=[];performance=[];recentFills=[];recentSignals=[];lastRuns=[];audit=[];coverageSlow={watermarks:0,excluded_bars:0};coverageLive=[{pending_signals:0,signals_today:0}];closedStats=[{closed_count:0,wins:0,average_hold_days:null,matched_closures:0}];demoTrades=[];
 }
 const coverage={watermarks:coverageSlow.watermarks,excluded_bars:coverageSlow.excluded_bars,pending_signals:Number(coverageLive[0]?.pending_signals??0),signals_today:Number(coverageLive[0]?.signals_today??0)};
 const capped=filtered?null:await cappedLedger(select,nsBook,positions);
 const pos=positions.map(r=>positionView(r,now.getTime()));const unrealized=pos.some(r=>r.unrealized_pnl===null)?null:pos.reduce((a,r)=>a+r.unrealized_pnl,0);
 const reports=pnl.map(r=>{let d={};try{d=JSON.parse(r.report_json);}catch{/* Corrupt snapshots stay unavailable. */}return {day:r.day,asOf:r.as_of,daily:numeric(d.daily_mark_to_market_pnl_INR),total:numeric(d.latest_known_total_pnl_INR),realizedClosuresToday:numeric(d.realized_on_closures_today_INR),valuationIsLive:d.valuation_is_live===true,missingDailyBasis:d.missing_daily_basis_symbols??[]};});
 const latest=reports[0]??null,today=latest?.day===day?latest:null,realized=numeric(totals[0].realized);
 return {readAt:now.toISOString(),namespace:nsBook,book,isArchive,...fb,...(filtered?{available:true}:{}),day,market:marketState(now),cappedLedger:capped,publicLabels:PUBLIC_LABELS,totals:{filledOrders:Number(totals[0].filled_orders),closedTrades:Number(totals[0].closed_trades),todayFills:Number(totals[0].today_fills),openPositions:pos.length,realized,unrealized,total:unrealized===null?null:realized+unrealized,daily:today?.daily??null,staleMarks:pos.filter(r=>r.mark_stale).length,missingMarks:pos.filter(r=>r.unrealized_pnl===null).length,pendingSignals:coverage.pending_signals},closedStats:{count:Number(closedStats[0]?.closed_count??0),winRate:Number(closedStats[0]?.closed_count)>0?Number(closedStats[0].wins)/Number(closedStats[0].closed_count)*100:null,averageHoldDays:numeric(closedStats[0]?.average_hold_days),matchedClosures:Number(closedStats[0]?.matched_closures??0)},signalsToday:coverage.signals_today,demoTrades,positions:pos.slice(0,20),performance:Array.from({length:7},(_,i)=>{const row=performance.find(r=>Number(r.strategy)===i+1);const closed=Number(row?.closed_trades??0);const open=pos.filter(r=>Number(r.strategy)===i+1);return {strategy:i+1,closedTrades:closed,winRate:closed?Number(row.wins)/closed*100:null,realized:numeric(row?.realized??0),openPositions:open.length,...(filtered?{unrealized:open.some(r=>r.unrealized_pnl===null)?null:open.reduce((a,r)=>a+r.unrealized_pnl,0)}:{})};}),dailyHistory:reports.reverse(),latestSnapshot:latest,recentFills:publicRows(recentFills),recentSignals:publicRows(recentSignals),lastRuns:publicRows(lastRuns),quoteAudit:publicRows(audit),coverage};
}
