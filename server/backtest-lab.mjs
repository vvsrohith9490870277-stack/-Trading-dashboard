// W54 Backtest Lab read-only views. Summary tables only: individual
// backtest_trades stay in local SQLite and are NEVER queried from Turso.
// Every query names explicit columns and carries a strict LIMIT.
// Overview row budget: run 1 + equity count 1 + windows 6 + equity 44 = 52.
export const BACKTEST_VIEWS=['backtest_overview','signal_backtest'];
export const BACKTEST_LIMITS=Object.freeze({windows:6,equityPoints:44,signalSnapshots:50,overviewRows:52});
export const BROKER_PRESETS=Object.freeze(['groww','upstox','fyers','angel','zerodha','none']);
const RUN_COLUMNS='run_id,strategy_id,config_hash,code_sha,data_snapshot_date,universe,start_date,end_date,initial_capital,charges_model,slippage_bps,created_at,host_role,summary_hash,pit_confidence_note';
const WINDOW_COLUMNS='run_id,window,net_pnl,gross_profit,gross_loss,profit_factor,closed_trades,win_pct,expectancy,avg_win,avg_loss,largest_win,largest_loss,max_dd_close,max_dd_intra,max_dd_peak_date,max_dd_trough_date,cagr,sharpe,sharpe_rf0,sortino,calmar,exposure_pct,avg_bars_held,charges_total,benchmark_return,alpha,regime_json,yearly_json';
const EQUITY_COLUMNS='run_id,month,equity,drawdown,benchmark';
const SIGNAL_COLUMNS='trade_date,symbol,isin,strategy_id,scan_hash,runner_id,strategy_run_id,stock_trades_n,stock_win_pct,stock_avg_r,stock_net_pnl_inr,stock_max_dd_inr,stock_listing_year,low_sample_flag,computed_at';
const isMissingTable=error=>/no such table/i.test(String(error?.message??error));
const awaiting=(view,now)=>({ok:true,status:'awaiting_first_run',view,readAt:now.toISOString(),run:null,windows:[],equity:[],snapshots:[]});
function parseJson(value){if(value===null||value===undefined)return null;if(typeof value!=='string')return value;try{return JSON.parse(value);}catch{return null;}}
export async function readBacktestOverview(options,select,now=new Date()){
 try{
  const broker=options.broker??null;
  const runs=await select(`SELECT ${RUN_COLUMNS} FROM backtest_runs WHERE strategy_id=?${broker?' AND charges_model=?':''} ORDER BY created_at DESC,run_id DESC LIMIT 1`,broker?[String(options.strategy),broker]:[String(options.strategy)]);
  if(!runs.length)return {ok:true,status:'awaiting_first_run',view:'backtest_overview',readAt:now.toISOString(),run:null,windows:[],equity:[]};
  const run=runs[0];
  const windows=await select(`SELECT ${WINDOW_COLUMNS} FROM backtest_windows WHERE run_id=? LIMIT ${BACKTEST_LIMITS.windows}`,[run.run_id]);
  const counts=await select('SELECT COUNT(*) AS total FROM (SELECT 1 FROM backtest_equity_monthly WHERE run_id=? LIMIT 1000)',[run.run_id]);
  const total=Number(counts[0]?.total??0);
  const stride=Math.max(1,Math.ceil(total/BACKTEST_LIMITS.equityPoints));
  const equity=total===0?[]:await select(`SELECT ${EQUITY_COLUMNS} FROM (SELECT ${EQUITY_COLUMNS},ROW_NUMBER() OVER (ORDER BY month) AS rn FROM backtest_equity_monthly WHERE run_id=?) WHERE (rn-1)%? =0 ORDER BY month LIMIT ${BACKTEST_LIMITS.equityPoints}`,[run.run_id,stride]);
  return {ok:true,status:'ready',view:'backtest_overview',readAt:now.toISOString(),run,windows:windows.map(w=>({...w,regime:parseJson(w.regime_json),yearly:parseJson(w.yearly_json)})),equity:equity.map(row=>({run_id:row.run_id,month:row.month,equity:row.equity,drawdown:row.drawdown,benchmark:row.benchmark})),equityTotalMonths:total,equityStride:stride};
 }catch(error){if(isMissingTable(error))return awaiting('backtest_overview',now);throw error;}
}
export async function readSignalBacktest(options,select,now=new Date()){
 try{
  const snapshots=await select(`SELECT ${SIGNAL_COLUMNS} FROM signal_backtest_snapshots WHERE trade_date=? ORDER BY strategy_id,symbol LIMIT ${BACKTEST_LIMITS.signalSnapshots}`,[options.trade_date]);
  return {ok:true,status:snapshots.length?'ready':'awaiting_first_run',view:'signal_backtest',readAt:now.toISOString(),trade_date:options.trade_date,snapshots};
 }catch(error){if(isMissingTable(error))return {...awaiting('signal_backtest',now),trade_date:options.trade_date};throw error;}
}
export async function readBacktestView(options,select,now=new Date()){
 if(options.view==='backtest_overview')return readBacktestOverview(options,select,now);
 if(options.view==='signal_backtest')return readSignalBacktest(options,select,now);
 throw new Error('BAD_REQUEST');
}
