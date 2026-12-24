import {ACTIVE_BOOK,ADAPTIVE_REGISTRY_LIMIT} from './books.mjs';
import {cappedLedger,PUBLIC_LABELS} from './capped-ledger.mjs';
import inputEvidence from '../automation/paper-trading/session_input_evidence.json' with {type:'json'};
import inputPolicy from '../automation/paper-trading/session_input_policy.json' with {type:'json'};
import gatePolicy from '../automation/paper-trading/prefilter_policy.json' with {type:'json'};
import auditExclusions from '../automation/paper-trading/prefilter_exclusions.json' with {type:'json'};
import symbolSeriesOverrides from '../automation/paper-trading/symbol_series_overrides.json' with {type:'json'};
// Server-only SELECT analytics. No CLI execution, migrations or broker access.
import instruments from './instruments.json' with {type:'json'};
import calendar from '../automation/paper-trading/config.json' with {type:'json'};
import adaptivePolicy from '../automation/paper-trading/adaptive_policy.json' with {type:'json'};
import {estimate,paise,policy as bundledPolicy} from '../automation/paper-trading/fees.mjs';

const DEFAULT_NS=ACTIVE_BOOK,buckets=['single','exactly_2','exactly_3','4_plus','unavailable'];
const safe=n=>{const x=Number(n??0);if(!Number.isSafeInteger(x))throw Error('PRECISION_UNAVAILABLE');return x;};
const parse=s=>{try{return JSON.parse(s);}catch{return null;}};
const MARK_BASES=['official_close_revaluation']
const CLOSE_STATUSES=['not_needed','not_applied','applied','unavailable','official_close_unavailable','official_close_incomplete','official_close_available']
const CLOSE_REASONS=['official_close_http_404','official_close_unavailable','official_close_incomplete','official_close_available','official_close_applied','official_close_disabled']
const dayKey=s=>typeof s==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(s)?s:null;
const OUTAGE_KINDS=['no_monitoring','monitor_coverage_low','scan_missing','eod_missing'];
const num=v=>{if(v===null||v===undefined)return null;const x=Number(v);return Number.isFinite(x)?x:null;};
const dayStr=v=>typeof v==='string'&&/^\d{4}-\d{2}-\d{2}$/.test(v)?v:null;
const intOrNull=v=>v===null||v===undefined?null:safe(v);
// Phase 2 EOD performance, trimmed to whitelisted numeric-safe fields only. Raw report_json,
// definitions, per-fill rows and free-text reasons never reach the dashboard. Missing input is
// null, never 0; an unsafe integer fails closed (PRECISION_UNAVAILABLE) like the rest of this read.
export function trimPerformance(p){
 if(!p||typeof p!=='object')return null;
 if(p.status==='unavailable')return {status:'unavailable'};
 if(p.status!=='ok')return null;
 const ex=p.expectancy??{},dd=p.drawdown??{},ct=p.cost_to_gross??{},isf=p.implementation_shortfall??{};
 return {status:'ok',
  expectancy:{closed_trades:intOrNull(ex.closed_trades),expectancy_net_paise:intOrNull(ex.expectancy_net_paise),expectancy_gross_paise:intOrNull(ex.expectancy_gross_paise)},
  drawdown:{max_drawdown_net_paise:intOrNull(dd.max_drawdown_net_paise),peak_day:dayStr(dd.peak_day),trough_day:dayStr(dd.trough_day),current_drawdown_net_paise:intOrNull(dd.current_drawdown_net_paise)},
  cost_to_gross:num(ct.cost_to_gross),
  implementation_shortfall_bps_vs_signal_close:num(isf.weighted_bps_vs_signal_close),
  implementation_shortfall_bps_vs_session_open:num(isf.weighted_bps_vs_session_open)};
}
export function groupFinance(rows){
 const empty=()=>({gross_paise:0,accrued_cost_paise:0,open_entry_cost_paise:0,missing_costs:0,missing_marks:0,stale_marks:0,fills:0,closed_trades:0,wins:0,open_positions:0});
 const total=empty(),strategies=Object.fromEntries(Array.from({length:7},(_,i)=>[i+1,empty()])),cohorts=Object.fromEntries(buckets.map(k=>[k,empty()]));
 for(const r of rows)for(const g of [total,strategies[r.strategy],cohorts[buckets.includes(r.cohort)?r.cohort:'unavailable']]){if(!g)throw Error('BAD_AGGREGATE');for(const key of Object.keys(g))g[key]=safe(g[key]+safe(r[key]));}
 const finish=g=>({...g,gross_total_paise:g.missing_marks?null:g.gross_paise,net_total_accrued_paise:g.missing_marks||total.missing_costs?null:safe(g.gross_paise-g.accrued_cost_paise),win_rate:g.closed_trades?g.wins/g.closed_trades*100:null});
 return {totals:finish(total),strategies:Object.entries(strategies).map(([strategy,g])=>({strategy:Number(strategy),...finish(g)})),cohorts:Object.entries(cohorts).map(([cohort,g])=>({cohort,...finish(g)}))};
}
export function weeklySummary(eods,day,calendar,now=new Date(day+'T23:59:00+05:30')){
 const clock=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit',hour12:false}).format(now);
 const end=new Date(day+'T00:00:00Z'),start=new Date(end);start.setUTCDate(end.getUTCDate()-((end.getUTCDay()+6)%7));const first=start.toISOString().slice(0,10),rows=eods.filter(r=>r.day>=first&&r.day<=day),expected=[];
 for(let d=new Date(start);d<=end;d.setUTCDate(d.getUTCDate()+1)){const s=d.toISOString().slice(0,10);if(d.getUTCDay()>0&&d.getUTCDay()<6&&!calendar.holidays.includes(s)&&(s<day||clock>='16:00'))expected.push(s);}
 const complete=day>=calendar.calendar_valid_from&&day<=calendar.calendar_valid_through&&expected.length>0&&expected.every(d=>rows.some(r=>r.day===d&&r.daily_gross_paise!==null&&r.daily_net_accrued_paise!==null));
 return {week_start:first,through:rows.at(-1)?.day??null,complete,expected_sessions:expected,gross_paise:complete?safe(rows.reduce((s,r)=>s+r.daily_gross_paise,0)):null,net_paise:complete?safe(rows.reduce((s,r)=>s+r.daily_net_accrued_paise,0)):null,reason:complete?'Verified daily changes only':'Awaiting complete, verified daily baselines and closing marks. Today is not finalized before EOD.'};
}

// Adaptive (Tracks A/B/C) read model. Column names below are the real schema.sql / adaptive_logging.py columns,
// aliased to the fields the UI renders. Numbers come from adaptive_policy.json, never from literals here.
export async function readAdaptiveSummary(select,ns=DEFAULT_NS){
 const def={observation_only:calendar.adaptive_observation_only!==false,ci_lookahead_passed:false,calibration_go:false,power_floor_target:adaptivePolicy.power_floor,max_concurrent_challengers_track_b:adaptivePolicy.max_track_b_challengers,max_champions_per_strategy_track_c:adaptivePolicy.max_track_c_champions,policy_version:adaptivePolicy.version,tracks:[],spawns:[],gate_evaluations:[],calibration_runs:[],probation:[],logs:[],shadow_candidates:{available:false,latest_trade_date:null,days_observed:0,candidates:[]},read_error:null};
 try{
  const metaRows=await select("SELECT key AS k,value AS v FROM paper_meta WHERE namespace=? AND key='adaptive_observation_only'",[ns]);
  const meta=Object.fromEntries(metaRows.map(r=>[r.k,r.v]));
  const obsOnly=meta.adaptive_observation_only!==undefined?!['false','0','no'].includes(String(meta.adaptive_observation_only).toLowerCase()):calendar.adaptive_observation_only!==false;
  // CI proof is never a stored flag (E6): show the result the latest promotion check actually verified for its exact SHA.
  const ciRows=await select("SELECT conditions_json FROM adaptive_decision_logs WHERE namespace=? AND category='PROMOTION' AND conditions_json LIKE '%ci_lookahead_passed%' ORDER BY seq DESC LIMIT 1",[ns]);
  const ciPass=parse(ciRows[0]?.conditions_json)?.ci_lookahead_passed===true;
  const tracks=await select("SELECT t.track||'-S'||t.strategy||'-'||t.slot_index AS track_id,t.track AS tier,t.strategy,t.slot_index,t.status,t.spawn_id,t.params_json,s.warm_start_days,s.eval_window_target_days AS target_window_days,s.extension_days,t.starting_equity_net_haircut_paise AS starting_equity_paise,s.exit_haircut_paise,s.harness_hash,s.data_snapshot_hash,t.created_at,t.updated_at FROM adaptive_tracks t LEFT JOIN adaptive_spawns s ON s.namespace=t.namespace AND s.spawn_id=t.spawn_id WHERE t.namespace=? ORDER BY t.track,t.strategy,t.created_at DESC LIMIT 100",[ns]);
  const spawns=await select('SELECT spawn_id,strategy,track AS track_id,tier,candidate_kind,k_cand,rho_bar,k_eff,effective_critical_value AS effective_critical_t,warm_start_days,eval_window_target_days AS target_window_days,extension_days,extension_reason,status,harness_hash,data_snapshot_hash,spawned_at,decided_at AS evaluated_at FROM adaptive_spawns WHERE namespace=? ORDER BY spawned_at DESC LIMIT 50',[ns]);
  const gates=await select('SELECT g.spawn_id,g.strategy,s.track AS track_id,g.decision_day AS evaluated_on_day,g.k_cand,g.rho_bar,g.k_eff,g.effective_critical_value AS effective_critical_t,g.t_hac,g.d_t_mean*10000.0 AS d_bar_bps,g.residual_alpha*10000.0 AS residualized_mean_bps,g.gate4_binding,g.overall_passed AS all_gates_passed,g.status AS terminal_status,g.observation_only,g.gates_json,g.recorded_at AS evaluated_at FROM adaptive_gate_evaluations g LEFT JOIN adaptive_spawns s ON s.namespace=g.namespace AND s.spawn_id=g.spawn_id WHERE g.namespace=? ORDER BY g.recorded_at DESC LIMIT 50',[ns]);
  const cal=await select("SELECT calibration_id AS run_id,strategy,partition_name,injected_edge*10000.0 AS injected_edge_bps,mde*10000.0 AS mde_bps,measured_power,power_floor AS power_floor_target,CASE WHEN go_no_go='GO' THEN 1 ELSE 0 END AS go_no_go_passed,go_no_go,pipeline_mode,holdout_touched,vault_spent,details_json AS summary_json,recorded_at AS created_at FROM adaptive_calibration_runs WHERE namespace=? ORDER BY recorded_at DESC LIMIT 20",[ns]);
  const prob=await select('SELECT strategy,spawn_id AS track_c_id,days_monitored AS probation_days,required_days,cumulative_active_return*10000.0 AS cumulative_d_t_bps,tracking_error_limit,status,meta_kill_triggered AS demoted,updated_at FROM adaptive_probation WHERE namespace=? ORDER BY strategy LIMIT 20',[ns]);
  const logs=await select('SELECT seq AS seq_id,prev_hash,entry_hash,correlation_id,spawn_id,track AS tier,strategy,category,decision_type AS event_type,named_cause,execution_details_json AS payload_json,recorded_at AS created_at FROM adaptive_decision_logs WHERE namespace=? ORDER BY seq DESC LIMIT 100',[ns]);
  // JM-9: live shadow candidate rows (adaptive_v1 namespace, written by
  // live/candidate_shadow.py). Every query is explicitly bounded so this
  // adds no read burn: latest date (1 row), that date's daily rows (<= registry size, max 32),
  // distinct observed days (subquery capped at 366), and per-candidate
  // closed-trade aggregates over a 400-day entry window (<= registry size rows out).
  // Missing shadow tables are an honest 'not available yet' state, never
  // synthetic fallback data, and never fail the whole adaptive summary.
  let shadowCandidates=def.shadow_candidates;
  try{
   const latest=(await select("SELECT MAX(trade_date) AS latest FROM adaptive_candidate_daily WHERE namespace='adaptive_v1'",[]))[0]?.latest??null;
   if(latest){
    const daily=await select(`SELECT strategy,trade_date,equity_paise FROM adaptive_candidate_daily WHERE namespace='adaptive_v1' AND trade_date=? ORDER BY strategy LIMIT ${ADAPTIVE_REGISTRY_LIMIT}`,[latest]);
    const days=(await select("SELECT COUNT(*) AS days FROM (SELECT trade_date FROM adaptive_candidate_daily WHERE namespace='adaptive_v1' GROUP BY trade_date LIMIT 366)",[]))[0]?.days??0;
    const trades=await select(`SELECT strategy,COUNT(*) AS closed_trades,SUM(CASE WHEN net_pnl_paise>0 THEN 1 ELSE 0 END) AS wins,COALESCE(SUM(net_pnl_paise),0) AS net_pnl_paise FROM adaptive_candidate_trades WHERE namespace='adaptive_v1' AND exit_date IS NOT NULL AND entry_date>=date(?,'-400 days') GROUP BY strategy ORDER BY strategy LIMIT ${ADAPTIVE_REGISTRY_LIMIT}`,[latest]);
    const byStrategy=new Map(trades.map(r=>[Number(r.strategy),r]));
    shadowCandidates={available:true,latest_trade_date:latest,days_observed:Number(days),candidates:daily.map(r=>{const t=byStrategy.get(Number(r.strategy));return {strategy:Number(r.strategy),trade_date:r.trade_date,equity_paise:safe(r.equity_paise),closed_trades:Number(t?.closed_trades??0),wins:Number(t?.wins??0),net_pnl_paise:safe(t?.net_pnl_paise??0)};})};
   }else shadowCandidates={available:true,latest_trade_date:null,days_observed:0,candidates:[]};
  }catch{shadowCandidates=def.shadow_candidates;}
  return {...def,shadow_candidates:shadowCandidates,observation_only:obsOnly,ci_lookahead_passed:ciPass,calibration_go:cal.some(c=>Number(c.go_no_go_passed)===1),tracks:tracks.map(r=>({...r,params:parse(r.params_json)})),spawns,gate_evaluations:gates.map(r=>({...r,gates:parse(r.gates_json)})),calibration_runs:cal.map(r=>({...r,summary:parse(r.summary_json)})),probation:prob,logs:logs.map(r=>({...r,payload:parse(r.payload_json)}))};
 }catch(e){
  // Missing adaptive tables are a normal 'not initialized' state; any other SQL failure is surfaced, not hidden.
  return {...def,read_error:/no such table/i.test(String(e?.message||''))?'adaptive_tables_not_initialized':'adaptive_read_failed'};
 }
}

// Prefilter completeness expectation, derived from config/universe
// (never a hard-coded count): eligible universe symbols
// (server/instruments.json, the same set as universe.csv db_symbol)
// plus the retained original-audit exclusions, minus D12
// expected-excluded symbols active on asOf (excluded, or quote
// override blocking new entries; mirrors symbol_series.py
// expected_excluded). A HELD D12 symbol stays expected: the scan
// keeps it for exit evaluation and writes its prefilter row.
// Malformed asOf fails closed (throws) rather than guessing.
const SERIES_SUFFIXES=['-EQ','-BE','-BZ','-SM','-ST'];
const baseSymbol=s=>{if(typeof s!=='string')return null;let t=s.trim().toUpperCase();if(t.includes(':'))t=t.slice(t.lastIndexOf(':')+1);for(const suf of SERIES_SUFFIXES)if(t.endsWith(suf)&&t.length>suf.length){t=t.slice(0,-suf.length);break;}return t||null;};
export function expectedPrefilterTotal({asOf,heldSymbols=[]}={}){
 if(typeof asOf!=='string'||!/^\d{4}-\d{2}-\d{2}$/.test(asOf)||Number.isNaN(Date.parse(asOf+'T00:00:00Z'))||new Date(asOf+'T00:00:00Z').toISOString().slice(0,10)!==asOf)throw Error('BAD_AS_OF');
 const universeSymbols=Object.keys(instruments);
 const auditSymbols=auditExclusions.map(r=>r.symbol).filter(s=>typeof s==='string'&&s);
 const original=new Set([...universeSymbols,...auditSymbols]);
 const held=new Set((heldSymbols??[]).filter(s=>typeof s==='string'));
 const activeBase=new Set();
 for(const e of symbolSeriesOverrides.excluded??[])if(typeof e?.effective_from==='string'&&e.effective_from<=asOf&&baseSymbol(e.symbol))activeBase.add(baseSymbol(e.symbol));
 for(const e of symbolSeriesOverrides.quote_symbol_overrides??[])if(e?.block_new_entries&&typeof e?.effective_from==='string'&&e.effective_from<=asOf&&baseSymbol(e.symbol))activeBase.add(baseSymbol(e.symbol));
 const d12ExpectedExcluded=[...original].filter(sym=>activeBase.has(baseSymbol(sym))&&!held.has(sym)).sort();
 return {expected_total:original.size-d12ExpectedExcluded.length,original_universe:original.size,eligible_universe:universeSymbols.length,excluded_audit:auditSymbols.length,d12_expected_excluded:d12ExpectedExcluded};
}

export async function readAutomation(o,select,now){
 const NS=o.book??DEFAULT_NS;
 const readAt=now.toISOString(),base={readAt,namespace:NS,available:true};
 if(o.view==='scan'||o.view==='qualifiers'||o.view==='prefilter'){
  const latest=(await select(`SELECT bar_date,scanned_at,status,json_extract(report_json,'$.input_validation') AS input_validation_json FROM paper_scan_batches WHERE namespace=? ORDER BY bar_date DESC LIMIT 1`,[NS]))[0];
  if(!latest)return {...base,available:false,code:'NO_SCAN',message:'No completed-bar scan has been saved yet.'};
  const inputValidation=parse(latest.input_validation_json);delete latest.input_validation_json;
  if(o.view==='prefilter'){
   const args=[NS,latest.bar_date,gatePolicy.version];let where='namespace=? AND bar_date=? AND policy_version=?';
   if(o.q){where+=' AND instr(symbol,?)>0';args.push(o.q.toUpperCase());}
   const total=(await select(`SELECT COUNT(*) total FROM paper_prefilter_states WHERE ${where}`,args))[0].total;
   const rows=await select(`SELECT symbol,status,metrics_json FROM paper_prefilter_states WHERE ${where} ORDER BY CASE status WHEN 'PASS' THEN 0 WHEN 'FAIL' THEN 1 ELSE 2 END,json_extract(metrics_json,'$.relative63') DESC,symbol LIMIT ? OFFSET ?`,[...args,o.limit,(o.page-1)*o.limit]);
   return {...base,...latest,policy:gatePolicy,total,page:o.page,limit:o.limit,rows:rows.map(r=>({symbol:r.symbol,name:instruments[r.symbol]?.name??r.symbol,status:r.status,metrics:parse(r.metrics_json)}))};
  }
  if(o.view==='scan'){
   // Held symbols keep their prefilter row even when D12-expected-
   // excluded, so the expectation needs the open-position symbols:
   // one bounded DISTINCT read (LIMIT = eligible universe size).
   let expectation=null;
   try{
    const heldRows=await select('SELECT DISTINCT symbol FROM paper_positions WHERE namespace=? AND qty>0 LIMIT ?',[NS,Object.keys(instruments).length]);
    const asOf=typeof latest.scanned_at==='string'&&/^\d{4}-\d{2}-\d{2}/.test(latest.scanned_at)?latest.scanned_at.slice(0,10):latest.bar_date;
    expectation=expectedPrefilterTotal({asOf,heldSymbols:heldRows.map(r=>r.symbol)});
   }catch{expectation=null;}
   const counts=await select(`SELECT strategy,COUNT(*) AS screened,SUM(CASE WHEN qualified=1 AND EXISTS(SELECT 1 FROM paper_prefilter_states pg WHERE pg.namespace=paper_qualifier_states.namespace AND pg.bar_date=paper_qualifier_states.bar_date AND pg.symbol=paper_qualifier_states.symbol AND pg.status='PASS' AND pg.observed_at=paper_qualifier_states.scanned_at AND pg.policy_version='beta_momentum_v1') AND json_extract(checklist_json,'$.input_policy.version')='${inputPolicy.version}' THEN 1 ELSE 0 END) AS qualified FROM paper_qualifier_states WHERE namespace=? AND bar_date=? GROUP BY strategy ORDER BY strategy LIMIT 7`,[NS,latest.bar_date]);
   const overlap=await select(`SELECT symbol,GROUP_CONCAT(strategy) AS strategies FROM paper_qualifier_states WHERE namespace=? AND bar_date=? AND qualified=1 AND EXISTS(SELECT 1 FROM paper_prefilter_states pg WHERE pg.namespace=paper_qualifier_states.namespace AND pg.bar_date=paper_qualifier_states.bar_date AND pg.symbol=paper_qualifier_states.symbol AND pg.status='PASS' AND pg.observed_at=paper_qualifier_states.scanned_at AND pg.policy_version='beta_momentum_v1') AND json_extract(checklist_json,'$.input_policy.version')='${inputPolicy.version}' GROUP BY symbol ORDER BY symbol LIMIT ?`,[NS,latest.bar_date,expectation?.original_universe??Object.keys(instruments).length]);
   const stocks=overlap.map(x=>({symbol:x.symbol,name:instruments[x.symbol]?.name??x.symbol,strategies:String(x.strategies).split(',').map(Number).sort((a,b)=>a-b)}));
   let prefilter;
   try{const r=(await select(`SELECT COUNT(*) total,SUM(status='PASS') passed,SUM(status='FAIL') failed,SUM(status='UNAVAILABLE') unavailable,SUM(status IN ('PASS','FAIL')) data_usable,SUM(json_extract(metrics_json,'$.checks.beta_at_least_1_2')=1) beta_pass FROM paper_prefilter_states WHERE namespace=? AND bar_date=? AND policy_version=?`,[NS,latest.bar_date,gatePolicy.version]))[0];prefilter={...r,policy:gatePolicy,expected_total:expectation?.expected_total??null,d12_expected_excluded:expectation?.d12_expected_excluded??[],ready:expectation!==null&&Number(r.total)===expectation.expected_total&&inputValidation?.policy?.version===inputPolicy.version};}catch{prefilter={ready:false,policy:gatePolicy,expected_total:expectation?.expected_total??null,d12_expected_excluded:expectation?.d12_expected_excluded??[]};}
   return {...base,...latest,counts:prefilter.ready?counts:counts.map(r=>({...r,qualified:0})),stocks:prefilter.ready?stocks:[],prefilter,inputValidation,inputEvidence,excludedAudit:expectation?.excluded_audit??auditExclusions.length,originalUniverse:expectation?.original_universe??null,eligibleUniverse:expectation?.eligible_universe??Object.keys(instruments).length};
  }
  const args=[NS,latest.bar_date,o.strategy],like=o.q?`%${o.q.toUpperCase().replace(/[_%\\]/g,'\\$&')}%`:null;let where=`namespace=? AND bar_date=? AND strategy=? AND qualified=1 AND EXISTS(SELECT 1 FROM paper_prefilter_states pg WHERE pg.namespace=paper_qualifier_states.namespace AND pg.bar_date=paper_qualifier_states.bar_date AND pg.symbol=paper_qualifier_states.symbol AND pg.status='PASS' AND pg.observed_at=paper_qualifier_states.scanned_at AND pg.policy_version='beta_momentum_v1') AND json_extract(checklist_json,'$.input_policy.version')='${inputPolicy.version}'`;
  if(o.symbol){where+=' AND symbol=?';args.push(o.symbol);}if(like){where+=" AND symbol LIKE ? ESCAPE '\\'";args.push(like);}
  const count=(await select(`SELECT COUNT(*) total FROM paper_qualifier_states WHERE ${where}`,args))[0];
  const rows=await select(`SELECT strategy,symbol,bar_date,checklist_json,plan_json FROM paper_qualifier_states WHERE ${where} ORDER BY symbol LIMIT ? OFFSET ?`,[...args,o.limit,(o.page-1)*o.limit]);
  return {...base,...latest,total:safe(count.total),page:o.page,limit:o.limit,rows:rows.map(r=>({strategy:r.strategy,symbol:r.symbol,name:instruments[r.symbol]?.name??r.symbol,industry:instruments[r.symbol]?.industry??'',bar_date:r.bar_date,checklist:parse(r.checklist_json),plan:parse(r.plan_json)}))};
 }
 const sql=`SELECT strategy,cohort,SUM(gross_paise) gross_paise,SUM(accrued_cost_paise) accrued_cost_paise,SUM(open_entry_cost_paise) open_entry_cost_paise,SUM(missing_costs) missing_costs,SUM(missing_marks) missing_marks,SUM(stale_marks) stale_marks,SUM(fills) fills,SUM(closed_trades) closed_trades,SUM(wins) wins,SUM(open_positions) open_positions FROM (
 SELECT f.strategy,CASE WHEN h.cohort IN ('single','exactly_2','exactly_3','4_plus') THEN h.cohort ELSE 'unavailable' END cohort,CAST(ROUND(f.realized_pnl*100) AS INTEGER) gross_paise,COALESCE(c.total_paise,0) accrued_cost_paise,CASE WHEN f.side='BUY' AND EXISTS(SELECT 1 FROM paper_positions p WHERE p.namespace=f.namespace AND p.strategy=f.strategy AND p.symbol=f.symbol AND p.entry_at=c.entry_at AND p.qty>0) THEN COALESCE(c.total_paise,0) ELSE 0 END open_entry_cost_paise,CASE WHEN c.fill_id IS NULL THEN 1 ELSE 0 END missing_costs,0 missing_marks,0 stale_marks,1 fills,CASE WHEN f.side='SELL' THEN 1 ELSE 0 END closed_trades,CASE WHEN f.side='SELL' AND f.realized_pnl>0 THEN 1 ELSE 0 END wins,0 open_positions
 FROM paper_fills f LEFT JOIN paper_fill_costs c ON c.namespace=f.namespace AND c.fill_id=f.id LEFT JOIN paper_entry_cohorts h ON h.namespace=f.namespace AND h.strategy=f.strategy AND h.symbol=f.symbol AND h.entry_at=COALESCE(c.entry_at,CASE WHEN f.side='BUY' THEN f.filled_at END) WHERE f.namespace=? AND f.strategy BETWEEN 1 AND 7
 UNION ALL SELECT p.strategy,CASE WHEN h.cohort IN ('single','exactly_2','exactly_3','4_plus') THEN h.cohort ELSE 'unavailable' END,CASE WHEN p.mark_price IS NULL OR p.mark_price<=0 THEN 0 ELSE CAST(ROUND((p.mark_price-p.entry_price)*p.qty*100) AS INTEGER) END,0,0,0,CASE WHEN p.mark_price IS NULL OR p.mark_price<=0 THEN 1 ELSE 0 END,CASE WHEN p.mark_at IS NULL OR (julianday(?)-julianday(p.mark_at))*86400>60 OR julianday(p.mark_at)>julianday(?)+5.0/86400 THEN 1 ELSE 0 END,0,0,0,1 FROM paper_positions p LEFT JOIN paper_entry_cohorts h ON h.namespace=p.namespace AND h.strategy=p.strategy AND h.symbol=p.symbol AND h.entry_at=p.entry_at WHERE p.namespace=? AND p.qty>0 AND p.strategy BETWEEN 1 AND 7) GROUP BY strategy,cohort LIMIT 36`;
 const grouped=groupFinance(await select(sql,[NS,readAt,readAt,NS]));
 const components=['brokerage','exchange','sebi','ipft','clearing','stt','stamp','gst','dp','dp_gst'];
 const costs=(await select(`SELECT COALESCE(SUM(total_paise),0) total,COALESCE(SUM(gross_cashflow_paise),0) cashgross,COALESCE(SUM(net_cashflow_paise),0) cashnet,COALESCE(SUM(CASE WHEN day=? THEN turnover_paise ELSE 0 END),0) prior,COALESCE(SUM(CASE WHEN day=? AND side='BUY' THEN turnover_paise ELSE 0 END),0) priorbuy,${components.map(k=>`COALESCE(SUM(CAST(json_extract(components_json,'$.${k}') AS INTEGER)),0) ${k}`).join(',')} FROM paper_fill_costs WHERE namespace=?`,[o.day,o.day,NS]))[0];
 const positions=await select('SELECT strategy,symbol,qty,entry_at,mark_price,mark_at FROM paper_positions WHERE namespace=? AND qty>0 AND strategy BETWEEN 1 AND 7 ORDER BY symbol,strategy LIMIT 5000',[NS]);
 const capped=await cappedLedger(select,NS,positions);
 const debited=new Set((await select('SELECT isin FROM paper_dp_debits WHERE namespace=? AND day=?',[NS,o.day])).map(r=>r.isin));let exit=0,prior=BigInt(safe(costs.prior)),marked=0,projection=true;
 for(const p of positions){if(!p.mark_price||!instruments[p.symbol]||!Number.isSafeInteger(Number(p.qty))){projection=false;continue;}const v=paise(p.mark_price)*BigInt(p.qty);marked=safe(marked+Number(v));const isin=instruments[p.symbol].isin,dp=p.entry_at.slice(0,10)<o.day&&!debited.has(isin);const c=estimate({turnover:v,side:'SELL',prior,priorBuy:BigInt(safe(costs.priorbuy)),dp});exit=safe(exit+c.total);prior+=v;if(dp)debited.add(isin);}
 const policyRows=await select('SELECT version,policy_json FROM paper_charge_policies ORDER BY version DESC LIMIT 20',[]);const policy=policyRows.map(r=>parse(r.policy_json)).find(p=>p?.effective_from<=o.day&&p?.valid_through>=o.day)??null;
 projection=projection&&positions.length===grouped.totals.open_positions&&policy?.version===bundledPolicy.version;
 const t=grouped.totals;const reconcile=positions.length===t.open_positions&&!t.missing_marks&&!t.missing_costs&&safe(costs.total)===t.accrued_cost_paise&&safe(safe(costs.cashgross)+marked)===t.gross_total_paise&&safe(safe(costs.cashnet)+marked)===t.net_total_accrued_paise;
 const realized=(await select("SELECT COALESCE(SUM(CAST(ROUND(realized_pnl*100) AS INTEGER)),0) total FROM paper_fills WHERE namespace=? AND side='SELL' AND strategy BETWEEN 1 AND 7",[NS]))[0];
 const raw=await select('SELECT day,as_of,report_json FROM paper_eod WHERE namespace=? AND day<=? ORDER BY day DESC LIMIT 366',[NS,o.day]);const eods=raw.map(row=>{const r=parse(row.report_json)??{},out={day:row.day,as_of:row.as_of,closing_valuation_complete:r.closing_valuation_complete===true,daily_baseline_known:r.daily_baseline_known===true};for(const k of ['gross_total_paise','net_total_accrued_paise','daily_gross_paise','daily_net_accrued_paise'])out[k]=r[k]===null||r[k]===undefined?null:safe(r[k]);if(!out.closing_valuation_complete||!out.daily_baseline_known){out.daily_gross_paise=null;out.daily_net_accrued_paise=null;}out.revaluation=r.revaluation===true;out.mark_basis=MARK_BASES.includes(r.mark_basis)?r.mark_basis:null;out.official_close_status=CLOSE_STATUSES.includes(r.official_close_status)?r.official_close_status:null;out.official_close_reason=CLOSE_REASONS.includes(r.official_close_reason)?r.official_close_reason:null;out.daily_baseline_day=dayKey(r.daily_baseline_day);out.performance=trimPerformance(r.performance);return out;}).reverse();
 const outageRows=await select('SELECT session_day,kind,detected_at,detail_json FROM paper_outages WHERE namespace=? ORDER BY session_day DESC LIMIT 366',[NS]);
 const outages=outageRows.filter(r=>OUTAGE_KINDS.includes(r.kind)&&dayStr(r.session_day)).map(r=>{const d=parse(r.detail_json)??{};return {session_day:r.session_day,kind:r.kind,detected_at:typeof r.detected_at==='string'?r.detected_at:null,checks:intOrNull(d.checks),coverage:num(d.coverage)};});
 const health=(await select('SELECT heartbeat_at,status FROM paper_monitor_health WHERE namespace=? LIMIT 1',[NS]))[0]??null;
 const clock=new Intl.DateTimeFormat('en-GB',{timeZone:'Asia/Kolkata',hour:'2-digit',minute:'2-digit',hour12:false}).format(now),weekday=new Date(o.day+'T12:00:00Z').getUTCDay(),calendarCurrent=o.day>=calendar.calendar_valid_from&&o.day<=calendar.calendar_valid_through,sessionExpected=calendarCurrent&&weekday>0&&weekday<6&&!calendar.holidays.includes(o.day)&&clock>='09:15'&&clock<'15:30';const age=health&&Number.isFinite(Date.parse(health.heartbeat_at))?(now-Date.parse(health.heartbeat_at))/1000:null;
 const adaptive=await readAdaptiveSummary(select,NS);
 return {...base,...grouped,capped_master_ledger:capped,adaptive,public_labels:PUBLIC_LABELS,policy,policyCurrent:!!policy,charge_breakdown_paise:Object.fromEntries(components.map(k=>[k,safe(costs[k])])),ledger_reconciled:reconcile,gross_realized_paise:safe(realized.total),net_realized_paise:t.missing_costs?null:safe(safe(realized.total)-(t.accrued_cost_paise-t.open_entry_cost_paise)),net_unrealized_accrued_paise:t.missing_marks||t.missing_costs?null:safe(t.gross_paise-safe(realized.total)-t.open_entry_cost_paise),estimated_exit_cost_paise:projection?exit:null,net_after_estimated_exit_paise:projection&&t.net_total_accrued_paise!==null?safe(t.net_total_accrued_paise-exit):null,eods:eods.map(r=>({day:r.day,as_of:r.as_of,gross_total_paise:r.gross_total_paise,net_total_accrued_paise:r.net_total_accrued_paise,daily_gross_paise:r.daily_gross_paise??null,daily_net_accrued_paise:r.daily_net_accrued_paise??null,closing_valuation_complete:r.closing_valuation_complete===true,daily_baseline_known:r.daily_baseline_known===true,revaluation:r.revaluation===true,mark_basis:r.mark_basis??null,official_close_status:r.official_close_status??null,official_close_reason:r.official_close_reason??null,daily_baseline_day:r.daily_baseline_day??null,performance:r.performance??null})),outages,weekly:weeklySummary(eods,o.day,calendar,now),calendarCurrent,sessionExpected,heartbeatStale:sessionExpected&&(age===null||age>600),health:health?{heartbeat_at:health.heartbeat_at,status:['polling','healthy','waiting_for_engine_lock','backoff','paused_auth','stopped'].includes(health.status)?health.status:'recorded'}:null,funded_capital:null,demoExcluded:true};
}
