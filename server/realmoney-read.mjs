// N7 real-money dashboard reader (read-only).
//
// Source: the Muse3/Render evening job (feat/rm-evening-job, N6) serves
// GET /realmoney/latest as {status, generated_at, generated_at_ist,
// report:{generated_at, session_date, next_session, sections:{
//   no_trade_gate_next_session:{status,result|error},
//   exit_risk_top_picks:{status,result:{top_picks,verdicts}},
//   go_no_go:{status,result}, shadow_tracker:{status,result},
//   fill_log:{status,result}}, section_errors}}.
// 404 {status:'not_available', reason, generated_at:null, report:null}
// until the first evening report exists. This module only GETs that
// JSON and normalises it for the dashboard tab: no DB access, no
// writes, no order path of any kind.
export const REALMONEY_DEFAULT_BASE='https://signal-atlas-paper.onrender.com';
export const REALMONEY_PATH='/realmoney/latest';
// Rulebook caps (realmoney/config.json on feat/rm-evening-job:
// stage1_pause_loss_inr / total_open_risk_cap_inr / fill_gap_limit_pct).
// Payload values win when the report carries them; these are fallbacks.
export const SHADOW_PAUSE_LOSS_INR=750;
export const SHADOW_OPEN_RISK_CAP_INR=300;
export const FILL_GAP_LIMIT_PCT=0.5;
const MAX_BODY_BYTES=1024*1024;
const TIMEOUT_MS=20000;

const obj=v=>(v&&typeof v==='object'&&!Array.isArray(v))?v:null;
const arr=v=>Array.isArray(v)?v:[];
const num=v=>(typeof v==='number'&&Number.isFinite(v))?v:null;
const str=v=>(typeof v==='string'&&v)?v:null;

// IST calendar date (YYYY-MM-DD) for an instant, via the fixed +05:30
// offset (India has no DST), independent of the host timezone.
export function istDate(instant){
 if(!instant)return null;
 const d=instant instanceof Date?instant:new Date(instant);
 if(Number.isNaN(d.getTime()))return null;
 return new Date(d.getTime()+5.5*3600*1000).toISOString().slice(0,10);
}
// Weekday sessions strictly after `fromDate` up to and including
// `toDate` (both YYYY-MM-DD). NSE holidays are not known to this
// reader, so this is a weekday count: a holiday can only make the
// report look one day older, never fresher (fail-closed for staleness).
export function tradingDaysBetween(fromDate,toDate){
 if(!fromDate||!toDate||toDate<=fromDate)return 0;
 let count=0;const cur=new Date(fromDate+'T00:00:00Z');const end=new Date(toDate+'T00:00:00Z');
 while(cur<end){cur.setUTCDate(cur.getUTCDate()+1);const day=cur.getUTCDay();if(day!==0&&day!==6)count++;}
 return count;
}
// Stale when generated more than one trading day before today (IST):
// Friday evening's report is fresh on Monday, stale on Tuesday.
export function staleness(generatedAt,now=new Date()){
 const generatedDate=istDate(generatedAt);const today=istDate(now);
 if(!generatedDate||!today)return{trading_days_old:null,stale:true};
 const age=tradingDaysBetween(generatedDate,today);
 return{trading_days_old:age,stale:age>1};
}

function sectionResult(sections,name){
 const section=obj(sections?.[name]);
 if(!section)return{result:null,error:'section_missing'};
 if(section.status!=='ok')return{result:null,error:str(section.error)??'section_error'};
 return{result:obj(section.result),error:obj(section.result)?null:'section_result_missing'};
}

export function normaliseRealMoney(payload,now=new Date()){
 const root=obj(payload);
 const report=obj(root?.report)??(obj(root?.sections)?root:null);
 if(!report)return{available:false,status:str(root?.status)??'not_available',reason:str(root?.reason)??'realmoney_report_not_generated_yet',generated_at:null,generated_at_ist:null,stale:true,trading_days_old:null};
 const generatedAt=str(report.generated_at)??str(root?.generated_at);
 const sections=obj(report.sections)??{};
 const gate=sectionResult(sections,'no_trade_gate_next_session');
 const exitRisk=sectionResult(sections,'exit_risk_top_picks');
 const goNoGo=sectionResult(sections,'go_no_go');
 const shadow=sectionResult(sections,'shadow_tracker');
 const fillLog=sectionResult(sections,'fill_log');
 const sectionErrors=[...arr(report.section_errors).filter(v=>typeof v==='string')];
 for(const[name,s]of[['no_trade_gate_next_session',gate],['exit_risk_top_picks',exitRisk],['go_no_go',goNoGo],['shadow_tracker',shadow],['fill_log',fillLog]])if(s.error&&!sectionErrors.includes(name))sectionErrors.push(name);

 const picks=arr(exitRisk.result?.top_picks);
 const rankBySymbol=new Map(picks.map(p=>[obj(p)?.symbol??p,obj(p)?.rank??null]));
 const candidates=arr(exitRisk.result?.verdicts).map(v=>{const r=obj(v)??{};return{symbol:str(r.symbol),rank:rankBySymbol.get(r.symbol)??null,decision:str(r.decision),reasons:arr(r.reasons).filter(x=>typeof x==='string'),flags:arr(r.flags).filter(x=>typeof x==='string'),warnings:arr(r.warnings).filter(x=>typeof x==='string')};});

 const g=goNoGo.result;const ci=arr(g?.expectancy_ci95_rs);
 const s=shadow.result;
 const cumulative=num(s?.cumulative_pnl_rs);
 // The shadow replay exports no current open-risk total; derive it
 // only from trades still open (no exit_date). When every exported
 // trade is closed the open risk is genuinely not reported — say so
 // instead of inventing a zero.
 let openRisk=num(s?.open_risk_rs)??num(s?.total_open_risk_rs)??num(s?.current_open_risk_rs);
 let openRiskReported=openRisk!==null;
 if(openRisk===null&&s){const open=arr(s.trades).filter(t=>obj(t)&&!t.exit_date);if(open.length){openRisk=open.reduce((sum,t)=>sum+(num(t.planned_risk_rs)??0),0);openRiskReported=true;}}
 const f=fillLog.result;
 const fillGap=num(f?.average_fill_gap_pct)??num(s?.average_fill_gap_pct);
 const fillGapLimit=num(f?.fill_gap_limit_pct)??num(s?.fill_gap_limit_pct)??FILL_GAP_LIMIT_PCT;

 return{
  available:true,status:'ok',read_only:true,
  generated_at:generatedAt,
  generated_at_ist:str(report.generated_at_ist)??str(root?.generated_at_ist),
  session_date:str(report.session_date),next_session:str(report.next_session),
  ...staleness(generatedAt,now),
  section_errors:sectionErrors,
  tomorrow:gate.result?{
   decision:str(gate.result.decision),session_date:str(gate.result.session_date),
   reasons:arr(gate.result.reasons).filter(x=>typeof x==='string'),
   unverified:arr(gate.result.unverified).filter(x=>typeof x==='string'),
   checks:Object.entries(obj(gate.result.checks)??{}).map(([name,c])=>({name,ok:obj(c)?.ok===true,reason:str(obj(c)?.reason)})),
  }:{decision:null,reasons:[],unverified:[],checks:[],error:gate.error},
  candidates,
  candidates_error:exitRisk.error,
  go_no_go:g?{
   decision:str(g.decision),failing_items:arr(g.failing_items).filter(x=>typeof x==='string'),
   unverified:arr(g.unverified).filter(x=>typeof x==='string'),trades:num(g.trades),
   expectancy_after_costs_rs:num(g.expectancy_after_costs_rs),
   expectancy_ci95_rs:[num(ci[0]),num(ci[1])],
   strategy_return_pct:num(g.strategy_return_pct),fd_return_pct:num(g.fd_return_pct),
   fd_annual_rate_pct:num(g.fd_annual_rate_pct),nifty50_return_pct:num(g.nifty50_return_pct),
   period:obj(g.period),capital_base_rs:num(g.capital_base_rs),total_costs_rs:num(g.total_costs_rs),
   cost_hurdle_table:arr(g.cost_hurdle_table).map(r=>{const c=obj(r)??{};return{ticket_inr:num(c.ticket_inr),round_trip_cost_rs:num(c.round_trip_cost_rs),min_move_pct_to_break_even:num(c.min_move_pct_to_break_even)};}),
  }:{decision:null,failing_items:[],unverified:[],cost_hurdle_table:[],error:goNoGo.error},
  shadow:s?{
   stage:num(s.stage),paused:s.paused===true,completed_trades:num(s.completed_trades),
   cumulative_pnl_rs:cumulative,
   cumulative_loss_rs:cumulative===null?null:Math.max(0,-cumulative),
   pause_loss_inr:num(s.pause_loss_inr)??num(arr(s.pause_events)[0]?.pause_loss_inr)??SHADOW_PAUSE_LOSS_INR,
   open_risk_rs:openRisk,open_risk_reported:openRiskReported,
   total_open_risk_cap_inr:num(s.total_open_risk_cap_inr)??SHADOW_OPEN_RISK_CAP_INR,
   missed_stops:num(s.missed_stops),overrides:num(s.overrides),
   unverified:arr(s.unverified).filter(x=>typeof x==='string'),
  }:{stage:null,paused:false,cumulative_pnl_rs:null,cumulative_loss_rs:null,pause_loss_inr:SHADOW_PAUSE_LOSS_INR,open_risk_rs:null,open_risk_reported:false,total_open_risk_cap_inr:SHADOW_OPEN_RISK_CAP_INR,unverified:[],error:shadow.error},
  fill_gap:{
   average_fill_gap_pct:fillGap,fill_gap_limit_pct:fillGapLimit,
   within_limit:fillGap===null?null:fillGap<=fillGapLimit,
   fills:num(f?.fills),mean_slippage_bps:num(f?.mean_slippage_bps),
   unverified:arr(f?.unverified).filter(x=>typeof x==='string'),
   error:fillLog.error,
  },
 };
}

export function realMoneyBaseUrl(env=process.env){
 const raw=str(env?.REALMONEY_RENDER_BASE_URL)??REALMONEY_DEFAULT_BASE;
 let url;try{url=new URL(raw);}catch{throw new Error('BAD_REQUEST');}
 const local=url.hostname==='localhost'||url.hostname==='127.0.0.1';
 if(url.protocol!=='https:'&&!(local&&url.protocol==='http:'))throw new Error('BAD_REQUEST');
 return url.origin;
}

// One bounded GET of the Render stub. Never throws for upstream
// problems: the tab must show "not available" honestly, not a 503
// that looks like a dashboard outage.
export async function readRealMoney({fetchImpl=fetch,env=process.env,now=new Date()}={}){
 let base;try{base=realMoneyBaseUrl(env);}catch{return{available:false,status:'not_available',reason:'realmoney_base_url_invalid',generated_at:null,stale:true,trading_days_old:null};}
 let res;
 try{res=await fetchImpl(base+REALMONEY_PATH,{method:'GET',headers:{accept:'application/json'},signal:AbortSignal.timeout(TIMEOUT_MS)});}
 catch{return{available:false,status:'not_available',reason:'realmoney_upstream_unreachable',generated_at:null,stale:true,trading_days_old:null};}
 let text;try{text=await res.text();}catch{return{available:false,status:'not_available',reason:'realmoney_upstream_unreadable',generated_at:null,stale:true,trading_days_old:null};}
 if(text.length>MAX_BODY_BYTES)return{available:false,status:'not_available',reason:'realmoney_upstream_too_large',generated_at:null,stale:true,trading_days_old:null};
 let payload=null;try{payload=JSON.parse(text);}catch{/* handled below */}
 if(res.status===404)return normaliseRealMoney(payload??{status:'not_available',reason:'realmoney_report_not_generated_yet'},now);
 if(!res.ok||!payload)return{available:false,status:'not_available',reason:`realmoney_upstream_http_${res.status}`,generated_at:null,stale:true,trading_days_old:null};
 return normaliseRealMoney(payload,now);
}
