import crypto from 'node:crypto';
import inputPolicy from './session_input_policy.json' with {type:'json'};
import prefilterPolicy from './prefilter_policy.json' with {type:'json'};
import fs from 'fs';import {createRequire} from 'module';const require=createRequire(import.meta.url);const{createClient}=require('@libsql/client');
import path from 'node:path';import {fileURLToPath} from 'node:url';import {policy,rates,paise,estimate,allocateOvernightDp,executionSlippage,baseOnlySlippage,fraction,DP_TOTAL_PAISE} from './fees.mjs';
import capitalPolicy from './capital_policy.json' with {type:'json'};
import engineConfig from './config.json' with {type:'json'};
import freezeLock from './freeze_lock.json' with {type:'json'};
// Sessions listed in config.json indicator_excluded_sessions (8 Nov 2026 Muhurat) are excluded from the ADV window, matching the indicator exclusion.
const ADV_EXCLUDED_SESSIONS=Object.keys(engineConfig.indicator_excluded_sessions||{}).sort();
const a=JSON.parse(fs.readFileSync(0,'utf8'));const root=path.dirname(fileURLToPath(import.meta.url));
const testRoot=path.resolve(root,'tests')+path.sep+'test_';if(a.test_database&&(!path.resolve(a.test_database).startsWith(testRoot)||!a.test_database.endsWith('.sqlite')))throw Error('invalid_test_path');
// box default: the legacy .env path is only read when the file exists;
// in render mode the process env (TURSO_*) is used instead (else branch).
const env={};if(!a.test_database){const ef=process.env.PAPER_ENV_FILE||'/workspace/sahil-fyers-turso/.env';if(fs.existsSync(ef)){for(const l of fs.readFileSync(ef,'utf8').split('\n')){const p=l.indexOf('=');if(p>0&&!l.startsWith('#'))env[l.slice(0,p).trim()]=l.slice(p+1).trim().replace(/^(['"])(.*)\1$/,'$2')}}else{for(const k of['TURSO_DATABASE_URL','TURSO_AUTH_TOKEN'])if(process.env[k])env[k]=process.env[k]}}
const db=createClient(a.test_database?{url:'file:'+a.test_database}:{url:env.TURSO_DATABASE_URL,authToken:env.TURSO_AUTH_TOKEN});let tx;
const rows=r=>r.rows.map(x=>Object.fromEntries(Object.entries(x).map(([k,v])=>[k,typeof v==='bigint'?Number(v):v])));
// Tuples form of a query result (render-deploy-03 Task 1): column names
// plus one array per row, so the Python side never builds a per-row
// dict list for the scan's history reads. Same bigint conversion.
const rowArrays=r=>r.rows.map(x=>r.columns.map(c=>{const v=x[c];return typeof v==='bigint'?Number(v):v}));
// Rows-read telemetry (WP-52.4): @libsql/client ResultSet does NOT
// expose the Turso-billed rows_read (raw Hrana HTTP results carry it
// and render_state.py sums those; the JS client drops it), so for
// db.mjs child processes rows read is "not exposed" today. Capture
// it if a future client surfaces rowsRead/rows_read on the query /
// batch action results (the evening db_sync reads go through the
// query action); with TURSO_ROWS_READ_TELEMETRY=1 one JSON line
// {rows_read, rows_read_source, statements} goes to STDERR on
// success only (stdout shape and error stderr unchanged; default
// off = zero behaviour change). Other actions (fill/decision/...)
// run many tx.execute calls and are not captured here. Until the
// client exposes it, measure a job by the dashboard-delta method:
// Turso dashboard rows-read total for DB2 immediately before vs
// after one isolated job run; never estimate from rows returned.
function rowsReadOf(result){
 if(!result||typeof result!=='object')return null;
 for(const key of['rowsRead','rows_read']){
  const v=result[key];
  if(typeof v==='number'&&Number.isFinite(v)&&v>=0)return v;
  if(typeof v==='bigint'&&v>=0n)return Number(v);
 }
 return null;
}
function emitRowsReadTelemetry(results,statements){
 if(process.env.TURSO_ROWS_READ_TELEMETRY!=='1')return;
 let total=null;
 for(const r of results){const n=rowsReadOf(r);if(n!==null)total=(total||0)+n;}
 process.stderr.write(JSON.stringify({rows_read:total,rows_read_source:total===null?'not_exposed':'libsql_result',statements})+'\n');
}
const GENESIS='0'.repeat(64);
// Policy numbers are read only from the locked JSON files; refuse to run if any differs from freeze_lock.json.
{const lockDigest=v=>crypto.createHash('sha256').update(stable(v)).digest('hex');const locked={'capital_policy.json':capitalPolicy,'charge_policy.json':policy,'charge_rates.json':rates};for(const [name,value] of Object.entries(locked))if(lockDigest(value)!==freezeLock.files?.[name])throw Error('freeze_policy_lock_mismatch');if(capitalPolicy.version!==freezeLock.capital_policy_version)throw Error('freeze_policy_lock_mismatch')}
const SLEEVE_SLOTS=capitalPolicy.max_positions_per_sleeve,ISIN_CAP=capitalPolicy.max_strategies_per_isin,SLEEVE_PAISE=capitalPolicy.sleeve_capital_inr*100;
// I32: the executed BUY notional may exceed target_notional only by the policy's own maximum slippage
// (max base bps + participation multiplier bps, x stress multiplier); mirrors capital.max_slippage_fraction.
const MAX_SLIP_BPS=(Math.max(capitalPolicy.slippage_base_bps_through_20cr,capitalPolicy.slippage_base_bps_above_20cr)+capitalPolicy.slippage_participation_multiplier_bps)*capitalPolicy.slippage_stress_multiplier;
const POST_FILL_CAP_PAISE=Math.floor(capitalPolicy.target_notional_inr*100*(10000+MAX_SLIP_BPS)/10000),MASTER_PAISE=capitalPolicy.master_capital_inr*100;
const PART=fraction(capitalPolicy.participation_rate),PART_LABEL=String(capitalPolicy.participation_rate).replace('.','_');
const EXECUTION_PATHS=new Set(['LTP_LEGACY','FEED_OPEN','AUCTION_CAPTURE','FALLBACK_OPEN']);
function stable(v){if(Array.isArray(v))return '['+v.map(stable).join(',')+']';if(v&&typeof v==='object')return '{'+Object.keys(v).sort().map(k=>JSON.stringify(k)+':'+stable(v[k])).join(',')+'}';return JSON.stringify(v===undefined?null:v)}
function executionPath(value){if(value==null||value==='')return 'LTP_LEGACY';if(!EXECUTION_PATHS.has(value))throw Error('execution_path_invalid');return value}
async function appendDecision(tx,row){
 const prev=rows(await tx.execute({sql:'SELECT seq,entry_hash FROM paper_decisions WHERE namespace=? ORDER BY seq DESC LIMIT 1',args:[row.namespace]}));
 const prevHash=prev[0]?.entry_hash||GENESIS;const seq=Number(prev[0]?.seq||0)+1;const recorded=new Date().toISOString();
 const source=new Date(row.source_at).toISOString();
 const body={namespace:row.namespace,seq,correlation_id:String(row.correlation_id),decision_type:row.decision_type,strategy:row.strategy??null,symbol:row.symbol??null,signal_id:row.signal_id??null,cause:row.cause??null,rule:row.rule??null,execution_path:row.execution_path??null,source_at:source,recorded_at:recorded,payload:row.payload||{}};
 const entry=crypto.createHash('sha256').update(prevHash+'\n'+stable(body)).digest('hex');
 await tx.execute({sql:'INSERT INTO paper_decisions(namespace,seq,correlation_id,decision_type,strategy,symbol,signal_id,cause,rule,execution_path,source_at,recorded_at,prev_hash,entry_hash,payload_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[body.namespace,seq,body.correlation_id,body.decision_type,body.strategy,body.symbol,body.signal_id,body.cause,body.rule,body.execution_path,source,recorded,prevHash,entry,stable(body.payload)]});
 return {correlation_id:body.correlation_id,seq,prev_hash:prevHash,entry_hash:entry,execution_path:body.execution_path};
}
function decisionBody(row){return {namespace:row.namespace,seq:Number(row.seq),correlation_id:row.correlation_id,decision_type:row.decision_type,strategy:row.strategy??null,symbol:row.symbol??null,signal_id:row.signal_id??null,cause:row.cause??null,rule:row.rule??null,execution_path:row.execution_path??null,source_at:row.source_at,recorded_at:row.recorded_at,payload:JSON.parse(row.payload_json)}}
async function recordShadowBuy(tx,row){
 const seen=rows(await tx.execute({sql:'SELECT 1 AS n FROM paper_shadow_costs WHERE namespace=? AND signal_id=?',args:[row.namespace,row.signal_id]}));
 if(seen.length)return {recorded:false,reason:'already_shadowed'};
 const slots=Number(rows(await tx.execute({sql:'SELECT COUNT(*) AS n FROM paper_shadow_positions WHERE namespace=? AND strategy=? AND qty>0',args:[row.namespace,row.strategy]}))[0].n);
 if(slots>=SLEEVE_SLOTS)return {recorded:false,reason:'shadow_sleeve_full'};
 const open=rows(await tx.execute({sql:'SELECT 1 AS n FROM paper_shadow_positions WHERE namespace=? AND strategy=? AND symbol=? AND qty>0',args:[row.namespace,row.strategy,row.symbol]}));
 if(open.length)return {recorded:false,reason:'shadow_already_open'};
 const spent=Number(rows(await tx.execute({sql:'SELECT COALESCE(SUM(net_cashflow_paise),0) AS n FROM paper_shadow_costs WHERE namespace=? AND strategy=?',args:[row.namespace,row.strategy]}))[0].n);
 const cash=SLEEVE_PAISE+spent;
 if(cash<row.need)return {recorded:false,reason:'shadow_cash'};
 const net=-row.need;
 await tx.execute({sql:'INSERT INTO paper_shadow_costs(namespace,signal_id,strategy,symbol,side,qty,price,total_paise,net_cashflow_paise,filled_at) VALUES(?,?,?,?,?,?,?,?,?,?)',args:[row.namespace,row.signal_id,row.strategy,row.symbol,'BUY',row.qty,row.price,row.fees,net,row.at]});
 await tx.execute({sql:'INSERT INTO paper_shadow_positions(namespace,strategy,symbol,qty,entry_price,entry_at,updated_at) VALUES(?,?,?,?,?,?,?) ON CONFLICT(namespace,strategy,symbol) DO UPDATE SET qty=excluded.qty,entry_price=excluded.entry_price,entry_at=excluded.entry_at,updated_at=excluded.updated_at',args:[row.namespace,row.strategy,row.symbol,row.qty,row.price,row.at,row.at]});
 return {recorded:true,reason:'shadow_entry'};
}
async function recordShadowSell(tx,row){
 const seen=rows(await tx.execute({sql:'SELECT 1 AS n FROM paper_shadow_costs WHERE namespace=? AND signal_id=?',args:[row.namespace,row.signal_id]}));
 if(seen.length)return {recorded:false,reason:'already_shadowed'};
 const pos=rows(await tx.execute({sql:'SELECT qty,entry_price FROM paper_shadow_positions WHERE namespace=? AND strategy=? AND symbol=? AND qty>0',args:[row.namespace,row.strategy,row.symbol]}));
 if(!pos.length)return {recorded:false,reason:'shadow_flat'};
 const qty=Number(pos[0].qty);const price=Number(row.price);const turnover=Math.round(price*100)*qty;
 const fees=row.fees!=null?Number(row.fees):estimate({turnover:BigInt(turnover),side:'SELL',prior:0n,priorBuy:0n,dp:false}).total;
 const net=turnover-fees;
 await tx.execute({sql:'INSERT INTO paper_shadow_costs(namespace,signal_id,strategy,symbol,side,qty,price,total_paise,net_cashflow_paise,filled_at) VALUES(?,?,?,?,?,?,?,?,?,?)',args:[row.namespace,row.signal_id,row.strategy,row.symbol,'SELL',qty,price,fees,net,row.at]});
 await tx.execute({sql:'UPDATE paper_shadow_positions SET qty=0,updated_at=? WHERE namespace=? AND strategy=? AND symbol=?',args:[row.at,row.namespace,row.strategy,row.symbol]});
 const buy=rows(await tx.execute({sql:"SELECT net_cashflow_paise AS n FROM paper_shadow_costs WHERE namespace=? AND strategy=? AND symbol=? AND side='BUY' ORDER BY filled_at DESC LIMIT 1",args:[row.namespace,row.strategy,row.symbol]}));
 const roundNet=(buy[0]?Number(buy[0].n):0)+net;
 await tx.execute({sql:'INSERT OR IGNORE INTO paper_closed_trades(namespace,book,strategy,trade_id,net_pnl_paise,closed_at) VALUES(?,?,?,?,?,?)',args:[row.namespace,'shadow',row.strategy,row.signal_id,roundNet,row.at]});
 return {recorded:true,reason:'shadow_exit',qty,net_pnl_paise:roundNet};
}
async function laggedAdv(tx,symbol,day){
 const lookback=capitalPolicy.adv_lookback_sessions;
 let got;
 try{got=rows(await tx.execute({sql:`SELECT trade_date,COALESCE(turnover,CASE WHEN volume>0 AND close>0 THEN close*volume END) AS turnover,CASE WHEN turnover IS NOT NULL THEN 0 ELSE 1 END AS derived FROM daily_ohlcv WHERE symbol=? AND trade_date<?${ADV_EXCLUDED_SESSIONS.length?` AND trade_date NOT IN (${ADV_EXCLUDED_SESSIONS.map(()=>'?').join(',')})`:''} AND (turnover IS NOT NULL OR (volume>0 AND close>0)) ORDER BY trade_date DESC LIMIT ?`,args:[symbol,day,...ADV_EXCLUDED_SESSIONS,lookback]}));}
 catch(e){if(/no such table|no such column/i.test(String(e.message||'')))return {ok:false,rule:'lagged_adv_history_short',sessions:0,median_inr:null};throw e;}
 if(got.length<lookback)return {ok:false,rule:'lagged_adv_history_short',sessions:got.length,median_inr:null};
 const paiseValues=got.map(x=>Math.round(Number(x.turnover)*100)).sort((a,b)=>a-b);
 const mid=Math.floor(lookback/2);const median=lookback%2?paiseValues[mid]:(paiseValues[mid-1]+paiseValues[mid])/2;const floor=capitalPolicy.adv_floor_inr*100;
 return {ok:median>=floor,rule:`median_${lookback}d_traded_value_vs_${capitalPolicy.adv_floor_review==='reviewed'?'reviewed':'placeholder'}_floor`,sessions:lookback,derived_close_x_volume_sessions:got.reduce((n,x)=>n+Number(x.derived||0),0),excluded_special_sessions:ADV_EXCLUDED_SESSIONS,median_inr:median/100,median_paise:median};
}
try{
if(a.action==='register_policy'){const val=JSON.stringify(policy);await db.execute({sql:'INSERT OR IGNORE INTO paper_charge_policies(version,policy_json) VALUES(?,?)',args:[policy.version,val]});const r=rows(await db.execute({sql:'SELECT policy_json FROM paper_charge_policies WHERE version=?',args:[policy.version]}))[0];if(r.policy_json!==val)throw Error('immutable_policy_changed');console.log(JSON.stringify({policy_version:policy.version}));}
else if(a.action==='query'){const r=await db.execute({sql:a.sql,args:a.args||[]});emitRowsReadTelemetry([r],1);console.log(JSON.stringify(a.tuples?{columns:r.columns,rows:rowArrays(r)}:rows(r)))}
else if(a.action==='batch'){const rs=await db.batch(a.statements,'write');emitRowsReadTelemetry(Array.isArray(rs)?rs:[rs],(a.statements||[]).length);console.log('{}')}
else if(a.action==='decision'){
 tx=await db.transaction('write');
 if(!['ENTRY','EXIT','SKIP','HOLD'].includes(a.decision_type)||!a.correlation_id||!a.namespace||!a.source_at)throw Error('decision_input_invalid');
 const out=await appendDecision(tx,{namespace:a.namespace,correlation_id:a.correlation_id,decision_type:a.decision_type,strategy:a.strategy??null,symbol:a.symbol??null,signal_id:a.signal_id??null,cause:a.cause??null,rule:a.rule??null,execution_path:executionPath(a.execution_path),source_at:a.source_at,payload:a.payload||{}});
 await tx.commit();console.log(JSON.stringify({ok:true,...out}));
}else if(a.action==='verify_decisions'){
 const chain=rows(await db.execute({sql:'SELECT * FROM paper_decisions WHERE namespace=? ORDER BY seq',args:[a.namespace]}));
 let prev=GENESIS;const breaks=[];
 for(const row of chain){const entry=crypto.createHash('sha256').update(prev+'\n'+stable(decisionBody(row))).digest('hex');if(row.prev_hash!==prev||row.entry_hash!==entry)breaks.push(Number(row.seq));prev=row.entry_hash}
 console.log(JSON.stringify({ok:breaks.length===0,count:chain.length,breaks}));
}else if(a.action==='fill'){
 tx=await db.transaction('write');const n=a.namespace,s=a.signal;const path=executionPath(a.execution_path);const fillRule=(typeof s.rule==='string'&&s.rule)||({LTP_LEGACY:'ltp_legacy_fill',FEED_OPEN:'feed_official_open',AUCTION_CAPTURE:'auction_equilibrium',FALLBACK_OPEN:'first_trade_fallback'}[path]);
 const decide=async(decision_type,cause,rule,payload)=>appendDecision(tx,{namespace:n,correlation_id:s.id,decision_type,strategy:s.strategy,symbol:s.symbol,signal_id:s.id,cause,rule,execution_path:path,source_at:a.at,payload:{strategy_version:a.strategy_version||null,...(payload||{})}});
 const orderAudit=async(kind,outcome,extra={})=>{const id=crypto.createHash('sha256').update([n,s.id,kind,outcome].join('|')).digest('hex'),recorded=new Date().toISOString(),source=new Date(a.at).toISOString(),symbol=/^[A-Z0-9&_.-]{1,80}$/.test(s.symbol)?s.symbol:null;const data={side:s.side==='BUY'?'BUY':'SELL',quantity:Number(a.quantity),price:Number(a.price),quote_at:new Date(a.quote_at).toISOString(),...extra};await tx.execute({sql:'INSERT OR IGNORE INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,strategy,symbol,bar_date,signal_id,policy_version,input_policy_version,data_json) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[n,id,/^[a-f0-9]{32}$/.test(a.audit_run_id||'')?a.audit_run_id:crypto.randomUUID().replaceAll('-',''),a.at.slice(0,10),source,recorded,kind,outcome==='filled'?'INFO':'WARN',outcome,s.strategy,symbol,signal?.bar_date||s.bar_date,/^[a-f0-9]{1,80}$/.test(s.id)?s.id:null,prefilterPolicy.version,inputPolicy.version,JSON.stringify(data)]})};
 let r=await tx.execute({sql:'SELECT * FROM paper_signals WHERE namespace=? AND id=?',args:[n,s.id]});let signal=rows(r)[0];
 if(!signal&&s.stop){await tx.execute({sql:'INSERT INTO paper_signals(namespace,id,strategy,symbol,bar_date,side,status,reason,created_at,eligible_date) VALUES(?,?,?,?,?,?,?,?,?,?)',args:[n,s.id,s.strategy,s.symbol,s.bar_date,'SELL','pending',s.reason,a.at,s.eligible_date]});signal=s}
 if(!signal||signal.status&&signal.status!=='pending'){await decide('SKIP','not_pending','signal_not_pending',{});await tx.commit();console.log(JSON.stringify({filled:false,reason:'not_pending',execution_path:path,correlation_id:s.id}));process.exit(0)}

 r=await tx.execute({sql:'SELECT * FROM paper_positions WHERE namespace=? AND strategy=? AND symbol=?',args:[n,s.strategy,s.symbol]});const p=rows(r)[0],qty=p?.qty||0;const side=s.side;
 if((side==='BUY'&&qty>0)||(side==='SELL'&&qty<=0)){if(side==='SELL'&&qty<=0){const shadowExit=await recordShadowSell(tx,{namespace:n,signal_id:s.id,strategy:s.strategy,symbol:s.symbol,price:Number(a.price),at:a.at});if(shadowExit.recorded){await tx.execute({sql:"UPDATE paper_signals SET status='shadow_closed' WHERE namespace=? AND id=?",args:[n,s.id]});await decide('EXIT','filled','shadow_exit_does_not_consume_isin_cap',{quantity:shadowExit.qty,price:Number(a.price),net_pnl_paise:shadowExit.net_pnl_paise,filters:{pause:'shadow'}});await tx.commit();console.log(JSON.stringify({filled:false,shadow_closed:true,reason:'shadow_exit',execution_path:path,correlation_id:s.id}));process.exit(0)}}await tx.execute({sql:"UPDATE paper_signals SET status='ignored_state' WHERE namespace=? AND id=?",args:[n,s.id]});await orderAudit('paper_order_blocked','position_guard');await decide('SKIP','position_guard','one_open_position_per_strategy_symbol',{});await tx.commit();console.log(JSON.stringify({filled:false,reason:'position_guard',execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(signal.strategy!==s.strategy||signal.symbol!==s.symbol||signal.side!==side)throw Error('signal_mismatch');
 if(signal.side==='BUY'){const proof=rows(await tx.execute({sql:`SELECT 1 FROM paper_entry_gate_proofs p JOIN paper_prefilter_states g ON g.namespace=p.namespace AND g.symbol=p.symbol AND g.bar_date=p.bar_date AND g.policy_version=p.policy_version JOIN paper_qualifier_states q ON q.namespace=p.namespace AND q.symbol=p.symbol AND q.bar_date=p.bar_date AND q.strategy=? AND q.qualified=1 JOIN paper_entry_input_proofs ip ON ip.namespace=p.namespace AND ip.signal_id=p.signal_id AND ip.bar_date=p.bar_date WHERE ip.observed_at=q.scanned_at AND g.observed_at=q.scanned_at AND ip.policy_version=? AND json_extract(q.checklist_json,'$.input_policy.version')=? AND p.namespace=? AND p.signal_id=? AND p.symbol=? AND p.policy_version=? AND p.bar_date=? AND g.status='PASS' LIMIT 1`,args:[s.strategy,inputPolicy.version,inputPolicy.version,n,s.id,s.symbol,prefilterPolicy.version,signal.bar_date]}));if(!proof.length){await tx.execute({sql: "UPDATE paper_signals SET status='blocked_prefilter',reason='blocked_prefilter_missing_active_pass' WHERE namespace=? AND id=?",args:[n,s.id]});await orderAudit('paper_order_blocked','missing_or_failed_current_prefilter_proof');await decide('SKIP','missing_or_failed_current_prefilter_proof','entry_requires_current_prefilter_proof',{});await tx.commit();console.log(JSON.stringify({filled:false,reason:'missing_or_failed_current_prefilter_proof',execution_path:path,correlation_id:s.id}));process.exit(0)}}
 const expected=s.expected_entry_at||(signal.reason?.startsWith('daily_exit:')?signal.reason.slice('daily_exit:'.length):null);
 if(side==='SELL'&&expected&&p.entry_at!==expected){await tx.execute({sql:"UPDATE paper_signals SET status='ignored_stale_position' WHERE namespace=? AND id=?",args:[n,s.id]});await orderAudit('paper_order_blocked','position_identity_guard');await decide('SKIP','position_identity_guard','sell_must_match_entry_at',{});await tx.commit();console.log(JSON.stringify({filled:false,reason:'position_identity_guard',execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(side==='BUY'&&rows(await tx.execute({sql:"SELECT 1 FROM paper_fills f JOIN paper_signals g ON g.namespace=f.namespace AND g.id=f.signal_id WHERE f.namespace=? AND f.strategy=? AND f.symbol=? AND f.side='BUY' AND g.bar_date=? LIMIT 1",args:[n,s.strategy,s.symbol,signal.bar_date]})).length){await tx.execute({sql:"UPDATE paper_signals SET status='ignored_same_bar' WHERE namespace=? AND id=?",args:[n,s.id]});await orderAudit('paper_order_blocked','same_bar_reentry_guard');await decide('SKIP','same_bar_reentry_guard','one_buy_per_signal_bar',{});await tx.commit();console.log(JSON.stringify({filled:false,reason:'same_bar_reentry_guard',execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(!Number.isInteger(s.strategy)||s.strategy<1||s.strategy>capitalPolicy.strategy_count||!Number.isInteger(a.quantity)||a.quantity<1||!Number.isFinite(a.price)||a.price<=0)throw Error('fill_input_guard');
 const day=a.at.slice(0,10);if(day<policy.effective_from||day>policy.valid_through)throw Error('charge_policy_expired');
 if(!a.isin||!/^IN[A-Z0-9]{10}$/.test(a.isin))throw Error('verified_isin_required');
 if(side==='BUY'&&rows(await tx.execute({sql:'SELECT COUNT(*) AS n FROM paper_fills f LEFT JOIN paper_fill_costs c ON c.namespace=f.namespace AND c.fill_id=f.id WHERE f.namespace=? AND c.fill_id IS NULL',args:[n]}))[0].n)throw Error('unpriced_legacy_fills_entry_paused');
 const open=Number(rows(await tx.execute({sql:'SELECT COUNT(*) AS n FROM paper_positions WHERE namespace=? AND strategy=? AND qty>0',args:[n,s.strategy]}))[0].n);
 const circuit=a.circuit==='UPPER'||a.circuit==='LOWER'?a.circuit:'NONE';const circuit_source=['explicit','depth_band','price_bands','book_heuristic','book_heuristic_unconfirmed'].includes(a.circuit_source)?a.circuit_source:'book_heuristic';const series=a.series==='BE'||a.series==='BZ'?a.series:'EQ';const surveillance=a.surveillance==='ASM'||a.surveillance==='GSM'?a.surveillance:null;
 if(side==='BUY'&&series!=='EQ'){await orderAudit('paper_order_blocked','SERIES_TRANSITION_BE_BZ',{quantity:0});await decide('SKIP','SERIES_TRANSITION_BE_BZ','non_eq_series_blocks_new_entries',{quantity:0,price:Number(a.price),series,open_positions:open,filters:{series:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'SERIES_TRANSITION_BE_BZ',quantity:0,execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(side==='BUY'&&surveillance){await orderAudit('paper_order_blocked','ASM_GSM_RESTRICTION',{quantity:0});await decide('SKIP','ASM_GSM_RESTRICTION','surveillance_stage_blocks_new_entries',{quantity:0,price:Number(a.price),surveillance,open_positions:open,filters:{surveillance:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'ASM_GSM_RESTRICTION',quantity:0,execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(side==='BUY'){const prior=rows(await tx.execute({sql:'SELECT 1 AS n FROM paper_upper_circuit_blocks WHERE namespace=? AND signal_id=? AND trade_date=?',args:[n,s.id,day]}));if(circuit==='UPPER'||prior.length){await tx.execute({sql:'INSERT OR IGNORE INTO paper_upper_circuit_blocks(namespace,signal_id,trade_date,recorded_at) VALUES(?,?,?,?)',args:[n,s.id,day,a.at]});await orderAudit('paper_order_blocked','CIRCUIT_LOCKED',{quantity:0});await decide('SKIP','CIRCUIT_LOCKED','upper_circuit_blocks_buys_until_close',{quantity:0,price:Number(a.price),circuit:'UPPER',circuit_source,open_positions:open,filters:{circuit:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'CIRCUIT_LOCKED',quantity:0,circuit_source,execution_path:path,correlation_id:s.id}));process.exit(0)}}
 if(side==='SELL'&&circuit==='LOWER'){await tx.execute({sql:'UPDATE paper_positions SET pending_exit=1,pending_exit_since=COALESCE(pending_exit_since,?) WHERE namespace=? AND strategy=? AND symbol=?',args:[day,n,s.strategy,s.symbol]});await tx.execute({sql:'INSERT OR IGNORE INTO paper_circuit_locks(namespace,strategy,symbol,trade_date,direction,locked_price,recorded_at) VALUES(?,?,?,?,?,?,?)',args:[n,s.strategy,s.symbol,day,'LOWER',Number(a.price),a.at]});await orderAudit('paper_order_blocked','CIRCUIT_LOCKED',{quantity:0});await decide('SKIP','CIRCUIT_LOCKED','lower_circuit_locks_pending_exit',{quantity:0,price:Number(a.price),circuit:'LOWER',circuit_source,pending_exit:true,open_positions:open,filters:{circuit:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'CIRCUIT_LOCKED',quantity:0,pending_exit:true,circuit_source,execution_path:path,correlation_id:s.id}));process.exit(0)}
 let advGate='not_applied',advMedian=null,advPass=null,partGate='not_applied';
 if(side==='BUY'){if(open>=SLEEVE_SLOTS){await orderAudit('paper_order_blocked','SLEEVE_SLOT_FULL',{quantity:0,open_positions:open});await decide('SKIP','SLEEVE_SLOT_FULL',`max_${SLEEVE_SLOTS}_open_positions_per_sleeve`,{quantity:0,price:Number(a.price),open_positions:open,max_positions:SLEEVE_SLOTS,filters:{sleeve_slot:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'SLEEVE_SLOT_FULL',quantity:0,open_positions:open,execution_path:path,correlation_id:s.id}));process.exit(0)}
  const holders=rows(await tx.execute({sql:'SELECT strategy FROM paper_positions WHERE namespace=? AND symbol=? AND qty>0 ORDER BY strategy',args:[n,s.symbol]}));
  if(holders.length>=ISIN_CAP){const shadowTurnover=paise(a.price)*BigInt(a.quantity);const shadowFees=estimate({turnover:shadowTurnover,side:'BUY',prior:0n,priorBuy:0n,dp:false});const shadow=await recordShadowBuy(tx,{namespace:n,signal_id:s.id,strategy:s.strategy,symbol:s.symbol,qty:Number(a.quantity),price:Number(a.price),fees:shadowFees.total,need:Number(shadowTurnover)+shadowFees.total,at:a.at});await orderAudit('paper_order_blocked','ISIN_CAP',{quantity:0});await decide('SKIP','ISIN_CAP',`max_${ISIN_CAP}_strategies_per_symbol`,{quantity:0,price:Number(a.price),open_positions:open,holders:holders.map(x=>Number(x.strategy)),max_strategies_per_isin:ISIN_CAP,shadow_recorded:shadow.recorded,shadow_reason:shadow.reason,filters:{sleeve_slot:'pass',isin_cap:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'ISIN_CAP',quantity:0,execution_path:path,correlation_id:s.id,shadow_recorded:shadow.recorded}));process.exit(0)}
  const adv=await laggedAdv(tx,s.symbol,day);
  if(!adv.ok){await orderAudit('paper_order_blocked','ADV_FILTER_SKIP',{quantity:0});await decide('SKIP','ADV_FILTER_SKIP',adv.rule,{quantity:0,price:Number(a.price),open_positions:open,adv_sessions:adv.sessions,adv_median_inr:adv.median_inr,adv_floor_inr:capitalPolicy.adv_floor_inr,adv_floor_review:capitalPolicy.adv_floor_review,filters:{sleeve_slot:'pass',isin_cap:'pass',adv_floor:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'ADV_FILTER_SKIP',quantity:0,execution_path:path,correlation_id:s.id,adv_rule:adv.rule}));process.exit(0)}
  advGate='pass';advMedian=adv.median_inr;advPass=adv;
  const capPaise=Math.floor(adv.median_paise*Number(PART.num)/Number(PART.den));
  const used=Number(rows(await tx.execute({sql:"SELECT COALESCE(SUM(turnover_paise),0) AS n FROM paper_fill_costs WHERE namespace=? AND day=? AND symbol=? AND side='BUY'",args:[n,day,s.symbol]}))[0].n);
  const orderPaise=Number(paise(a.price)*BigInt(a.quantity));
  if(used+orderPaise>capPaise){await orderAudit('paper_order_blocked','ADV_PARTICIPATION_CAP',{quantity:0});await decide('SKIP','ADV_PARTICIPATION_CAP',`aggregate_entry_notional_above_${PART_LABEL}_adv`,{quantity:0,price:Number(a.price),order_notional_paise:orderPaise,used_notional_paise:used,participation_cap_paise:capPaise,participation_rate:capitalPolicy.participation_rate,adv_median_inr:adv.median_inr,filters:{sleeve_slot:'pass',isin_cap:'pass',adv_floor:'pass',participation:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'ADV_PARTICIPATION_CAP',quantity:0,execution_path:path,correlation_id:s.id}));process.exit(0)}
  partGate='pass'
  const paused=rows(await tx.execute({sql:"SELECT cause FROM paper_pause_state WHERE namespace=? AND paused=1 AND ((scope='system' AND strategy=0) OR (scope='strategy' AND strategy=?)) LIMIT 1",args:[n,s.strategy]}));
  if(paused.length){const shadowTurnover=paise(a.price)*BigInt(a.quantity);const shadowFees=estimate({turnover:shadowTurnover,side:'BUY',prior:0n,priorBuy:0n,dp:false});const shadow=await recordShadowBuy(tx,{namespace:n,signal_id:s.id,strategy:s.strategy,symbol:s.symbol,qty:Number(a.quantity),price:Number(a.price),fees:shadowFees.total,need:Number(shadowTurnover)+shadowFees.total,at:a.at});await orderAudit('paper_order_blocked','KILL_PAUSE',{quantity:0});await decide('SKIP','KILL_PAUSE','pause_blocks_new_entries_exits_still_run',{quantity:0,price:Number(a.price),pause_cause:paused[0].cause,shadow_recorded:shadow.recorded,shadow_reason:shadow.reason,open_positions:open,hysteresis_shadow_trades:capitalPolicy.hysteresis_shadow_trades??null,filters:{adv_floor:'pass',participation:'pass',pause:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'KILL_PAUSE',quantity:0,execution_path:path,correlation_id:s.id,shadow_recorded:shadow.recorded,pause_cause:paused[0].cause}));process.exit(0)}}
 const q=side==='BUY'?a.quantity:qty;
 let fillPrice=Number(a.price);let slip={applied:false,rule:side==='SELL'?'exit_slippage_unavailable':'not_applied',reference_price:Number(a.price)};
 const slipOf=advRow=>{const out=executionSlippage({advPaise:Math.round(advRow.median_paise),orderPaise:paise(a.price)*BigInt(q),referencePaise:paise(a.price),side,stress:capitalPolicy.slippage_stress===true||(side==='SELL'&&(a.series==='BE'||a.series==='BZ'))});fillPrice=out.price;slip={applied:true,rule:'tiered_adv_slippage',reference_price:Number(a.price),...out};};
 if(side==='BUY'&&advPass)slipOf(advPass);
 else if(side==='SELL'){const sellAdv=await laggedAdv(tx,s.symbol,day);if(sellAdv.ok)slipOf(sellAdv);else{const fb=baseOnlySlippage({referencePaise:paise(a.price),side:'SELL'});fillPrice=fb.price;slip={applied:true,rule:'base_only_fallback',reference_price:Number(a.price),...fb,reason:sellAdv.rule==='lagged_adv_history_short'?'lagged_adv_history_short':'adv_below_floor'};}}
 const turnover=paise(fillPrice)*BigInt(q);if(turnover>BigInt(Number.MAX_SAFE_INTEGER))throw Error('turnover_bounds');
 const prior=rows(await tx.execute({sql:'SELECT side,turnover_paise,policy_version FROM paper_fill_costs WHERE namespace=? AND day=?',args:[n,day]}));
 if(prior.some(x=>x.policy_version!==policy.version))throw Error('mixed_daily_policy');
 const overnight=side==='SELL'&&p.entry_at.slice(0,10)<day;
 const fees=estimate({turnover,side,prior:prior.reduce((v,x)=>v+BigInt(x.turnover_paise),0n),priorBuy:prior.filter(x=>x.side==='BUY').reduce((v,x)=>v+BigInt(x.turnover_paise),0n),dp:false});
 const dpAdjust=[];
 if(overnight){
  const priors=rows(await tx.execute({sql:"SELECT fill_id,turnover_paise,components_json FROM paper_fill_costs WHERE namespace=? AND day=? AND isin=? AND side='SELL' AND substr(entry_at,1,10)<? ORDER BY fill_id",args:[n,day,a.isin,day]}));
  const shares=allocateOvernightDp([...priors.map(x=>x.turnover_paise),Number(turnover)]);
  for(let i=0;i<priors.length;i++){
   const old=JSON.parse(priors[i].components_json);const next=shares[i];
   const beforeDp=Number(old.dp)||0,beforeGst=Number(old.dp_gst)||0;const delta=beforeDp+beforeGst-next.dp-next.dp_gst;
   old.dp=next.dp;old.dp_gst=next.dp_gst;old.total=Number(old.total)-delta;
   await tx.execute({sql:'UPDATE paper_fill_costs SET components_json=?,total_paise=?,net_cashflow_paise=net_cashflow_paise+? WHERE namespace=? AND fill_id=?',args:[JSON.stringify(old),old.total,delta,n,Number(priors[i].fill_id)]});
   dpAdjust.push({fill_id:Number(priors[i].fill_id),dp_before:beforeDp,dp_after:next.dp,dp_gst_before:beforeGst,dp_gst_after:next.dp_gst});
  }
  const mine=shares[shares.length-1];fees.dp=mine.dp;fees.dp_gst=mine.dp_gst;fees.total+=mine.dp+mine.dp_gst;
 }
 if(side==='BUY'&&Number(turnover)>POST_FILL_CAP_PAISE){await orderAudit('paper_order_blocked','POST_FILL_NOTIONAL_CAP',{quantity:0});await decide('SKIP','POST_FILL_NOTIONAL_CAP','executed_notional_above_target_plus_max_policy_slippage',{quantity:Number(q),price:Number(a.price),fill_price:fillPrice,order_notional_paise:Number(turnover),notional_cap_paise:POST_FILL_CAP_PAISE,max_slippage_bps:MAX_SLIP_BPS,open_positions:open,filters:{post_fill_notional:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'POST_FILL_NOTIONAL_CAP',quantity:0,order_notional_paise:Number(turnover),notional_cap_paise:POST_FILL_CAP_PAISE,execution_path:path,correlation_id:s.id}));process.exit(0)}
 if(side==='BUY'){const invested=rows(await tx.execute({sql:'SELECT qty,entry_price FROM paper_positions WHERE namespace=? AND qty>0 AND strategy BETWEEN 1 AND ?',args:[n,capitalPolicy.strategy_count]})).reduce((v,x)=>v+Math.round(Number(x.qty)*Number(x.entry_price)*100),0);const after=invested+Number(turnover);if(after>MASTER_PAISE){await orderAudit('paper_order_blocked','MASTER_CAPITAL_CAP',{quantity:0});await decide('SKIP','MASTER_CAPITAL_CAP','total_invested_would_exceed_master_capital',{quantity:Number(q),price:Number(a.price),invested_paise:invested,order_notional_paise:Number(turnover),master_capital_paise:MASTER_PAISE,open_positions:open,filters:{master_capital:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'MASTER_CAPITAL_CAP',quantity:0,invested_paise:invested,order_notional_paise:Number(turnover),master_capital_paise:MASTER_PAISE,execution_path:path,correlation_id:s.id}));process.exit(0)}}
 if(side==='BUY'){const spent=Number(rows(await tx.execute({sql:'SELECT COALESCE(SUM(net_cashflow_paise),0) AS n FROM paper_fill_costs WHERE namespace=? AND strategy=?',args:[n,s.strategy]}))[0].n);const credited=Number(rows(await tx.execute({sql:'SELECT COALESCE(SUM(amount_paise),0) AS n FROM paper_cash_credits WHERE namespace=? AND strategy=?',args:[n,s.strategy]}))[0].n);const cash=capitalPolicy.sleeve_capital_inr*100+spent+credited;const need=Number(turnover)+fees.total;if(cash<need){await orderAudit('paper_order_blocked','INSUFFICIENT_CASH',{quantity:0});await decide('SKIP','INSUFFICIENT_CASH','sleeve_cash_must_cover_notional_and_fees',{quantity:Number(q),price:Number(a.price),cash_paise:cash,need_paise:need,open_positions:open,filters:{sleeve_slot:'pass',isin_cap:'pass',sleeve_cash:'fail'}});await tx.commit();console.log(JSON.stringify({filled:false,reason:'INSUFFICIENT_CASH',quantity:0,cash_paise:cash,need_paise:need,execution_path:path,correlation_id:s.id}));process.exit(0)}}
 const pol=JSON.stringify(policy);await tx.execute({sql:'INSERT OR IGNORE INTO paper_charge_policies(version,policy_json) VALUES(?,?)',args:[policy.version,pol]});
 if(rows(await tx.execute({sql:'SELECT policy_json FROM paper_charge_policies WHERE version=?',args:[policy.version]}))[0].policy_json!==pol)throw Error('immutable_policy_changed');
 const realized=side==='SELL'?(fillPrice-p.entry_price)*q:0;
 await tx.execute({sql:'INSERT INTO paper_fills(namespace,signal_id,strategy,symbol,side,qty,price,quote_at,filled_at,reason,realized_pnl,cashflow,execution_path) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[n,s.id,s.strategy,s.symbol,side,q,fillPrice,a.quote_at,a.at,s.reason,realized,(side==='BUY'?-1:1)*q*fillPrice,path]});
 const fillId=Number(rows(await tx.execute('SELECT last_insert_rowid() AS id'))[0].id);
 await tx.execute({sql:'INSERT INTO paper_fill_costs(namespace,fill_id,day,strategy,symbol,isin,side,turnover_paise,policy_version,components_json,total_paise,entry_at,gross_cashflow_paise,net_cashflow_paise) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?)',args:[n,fillId,day,s.strategy,s.symbol,a.isin,side,Number(turnover),policy.version,JSON.stringify(fees),fees.total,side==='BUY'?a.at:p.entry_at,Number(turnover)*(side==='BUY'?-1:1),Number(turnover)*(side==='BUY'?-1:1)-fees.total]});
 if(overnight&&!rows(await tx.execute({sql:'SELECT 1 FROM paper_dp_debits WHERE namespace=? AND day=? AND isin=?',args:[n,day,a.isin]})).length)await tx.execute({sql:'INSERT INTO paper_dp_debits(namespace,day,isin,fill_id,amount_paise) VALUES(?,?,?,?,?)',args:[n,day,a.isin,fillId,DP_TOTAL_PAISE]});
 if(side==='BUY'){
  const qq=rows(await tx.execute({sql:'SELECT strategy FROM paper_qualifier_states WHERE namespace=? AND bar_date=? AND symbol=? AND qualified=1 ORDER BY strategy',args:[n,signal.bar_date,s.symbol]})).map(x=>x.strategy);
  const cohort=qq.includes(s.strategy)?(qq.length===1?'single':qq.length===2?'exactly_2':qq.length===3?'exactly_3':'4_plus'):'unavailable';
  await tx.execute({sql:'INSERT INTO paper_entry_cohorts(namespace,strategy,symbol,entry_at,signal_bar,strategies_json,cohort) VALUES(?,?,?,?,?,?,?)',args:[n,s.strategy,s.symbol,a.at,signal.bar_date,JSON.stringify(qq),cohort]});
 }
 if(side==='BUY')await tx.execute({sql:'INSERT INTO paper_positions(namespace,strategy,symbol,qty,entry_price,entry_at,high_water,mark_price,mark_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?) ON CONFLICT(namespace,strategy,symbol) DO UPDATE SET qty=excluded.qty,entry_price=excluded.entry_price,entry_at=excluded.entry_at,high_water=excluded.high_water,mark_price=excluded.mark_price,mark_at=excluded.mark_at,updated_at=excluded.updated_at,pending_exit=0,pending_exit_since=NULL',args:[n,s.strategy,s.symbol,q,fillPrice,a.at,fillPrice,fillPrice,a.quote_at,a.at]});
 else await tx.execute({sql:'UPDATE paper_positions SET qty=0,mark_price=?,mark_at=?,updated_at=?,pending_exit=0,pending_exit_since=NULL WHERE namespace=? AND strategy=? AND symbol=?',args:[fillPrice,a.quote_at,a.at,n,s.strategy,s.symbol]});
 const shadow=side==='BUY'?await recordShadowBuy(tx,{namespace:n,signal_id:s.id,strategy:s.strategy,symbol:s.symbol,qty:Number(q),price:fillPrice,fees:fees.total,need:Number(turnover)+fees.total,at:a.at}):await recordShadowSell(tx,{namespace:n,signal_id:s.id,strategy:s.strategy,symbol:s.symbol,price:fillPrice,fees:fees.total,at:a.at});
 if(side==='SELL'){const entryNet=rows(await tx.execute({sql:"SELECT net_cashflow_paise AS n FROM paper_fill_costs WHERE namespace=? AND strategy=? AND symbol=? AND side='BUY' ORDER BY fill_id DESC LIMIT 1",args:[n,s.strategy,s.symbol]}));const sellNet=Number(turnover)-fees.total;const roundNet=(entryNet[0]?Number(entryNet[0].n):0)+sellNet;await tx.execute({sql:'INSERT OR IGNORE INTO paper_closed_trades(namespace,book,strategy,trade_id,net_pnl_paise,closed_at) VALUES(?,?,?,?,?,?)',args:[n,'capped',s.strategy,s.id,roundNet,a.at]});}
 await tx.execute({sql:"UPDATE paper_signals SET status='filled' WHERE namespace=? AND id=?",args:[n,s.id]});await orderAudit('paper_order_executed','filled',{fill_id:fillId,estimated_cost_paise:fees.total,charge_policy_version:policy.version,quantity:Number(q),execution_path:path});await decide(side==='BUY'?'ENTRY':'EXIT','filled',fillRule,{side,quantity:Number(q),price:fillPrice,reference_price:Number(a.price),circuit,circuit_source,slippage_rule:slip.rule,slippage_base_bps:slip.base_bps??null,slippage_applied:slip.applied,slippage_reason:slip.reason??null,series_exit_stress:side==='SELL'&&(series==='BE'||series==='BZ'),lock_unknown:a.lock_unknown===true,open_positions_before:open,max_positions:SLEEVE_SLOTS,fill_id:fillId,estimated_cost_paise:fees.total,dp_paise:fees.dp,dp_gst_paise:fees.dp_gst,dp_rule:overnight?'pro_rata_turnover_once_per_isin_day':'not_applied',dp_adjustments:dpAdjust,shadow_recorded:shadow.recorded,adv_median_inr:advMedian,adv_floor_review:side==='BUY'?capitalPolicy.adv_floor_review:null,filters:{sleeve_slot:side==='BUY'?'pass':'not_applied',isin_cap:side==='BUY'?'pass':'not_applied',sleeve_cash:side==='BUY'?'pass':'not_applied',adv_floor:advGate,participation:partGate,slippage:slip.applied?'pass':'not_applied'}});await tx.commit();console.log(JSON.stringify({filled:true,side,qty:q,price:fillPrice,circuit,circuit_source,slippage_rule:slip.rule,slippage_reason:slip.reason??null,realized_pnl:realized,estimated_cost_paise:fees.total,policy_version:policy.version,execution_path:path,correlation_id:s.id}));
}else if(a.action==='shadow_sell'){
 // C1 protective stop (shadow only): close the shadow mirror of a live position at the priced exit. Touches ONLY the shadow tables (paper_shadow_costs / paper_shadow_positions / paper_closed_trades book='shadow') plus the shadow signal row; never paper_positions, paper_signals or paper_fills.
 tx=await db.transaction('write');
 const r=await recordShadowSell(tx,{namespace:a.namespace,signal_id:a.signal_id,strategy:a.strategy,symbol:a.symbol,price:Number(a.price),at:a.at});
 if(r.recorded||r.reason==='already_shadowed'){await tx.execute({sql:"UPDATE paper_shadow_signals SET status='filled' WHERE namespace=? AND id=?",args:[a.namespace,a.signal_id]});}
 else{await tx.execute({sql:"UPDATE paper_shadow_signals SET status=? WHERE namespace=? AND id=?",args:[r.reason==='shadow_flat'?'shadow_flat':'shadow_blocked',a.namespace,a.signal_id]});}
 await tx.commit();console.log(JSON.stringify({recorded:r.recorded,reason:r.reason,qty:r.qty??null,net_pnl_paise:r.net_pnl_paise??null}));
}else if(a.action==='estimate'){console.log(JSON.stringify(estimate({turnover:paise(a.price)*BigInt(a.quantity),side:a.side,prior:BigInt(a.prior||0),priorBuy:BigInt(a.priorBuy||0),dp:!!a.dp})))}else if(a.action==='slippage'){console.log(JSON.stringify(executionSlippage({advPaise:a.adv_paise,orderPaise:a.order_paise,referencePaise:a.reference_paise,side:a.side,stress:!!a.stress})))}else throw Error('invalid_action');
}catch(e){if(tx)try{await tx.rollback()}catch{/* Preserve the original sanitized failure. */}const local=new Set(['price_requires_positive_paise','price_bounds','fee_inputs','fee_bounds','turnover_bounds','charge_policy_expired','mixed_daily_policy','verified_isin_required','immutable_policy_changed','fill_input_guard','signal_mismatch','unpriced_legacy_fills_entry_paused','sleeve_policy_required','isin_policy_required','sleeve_cash_policy_required','adv_policy_required','participation_policy_required','slippage_inputs','slippage_bounds','execution_path_invalid','decision_input_invalid','pause_policy_required','freeze_policy_lock_mismatch','charge_rates_policy_mismatch','policy_number_invalid']);const code=local.has(e.message)?e.message:(/^[A-Z0-9_]{1,60}$/.test(e.code||'')?e.code:'TURSO_OPERATION_FAILED');console.error(JSON.stringify({error:'database_operation_failed',code,type:e.name}));process.exitCode=1}finally{db.close()}
