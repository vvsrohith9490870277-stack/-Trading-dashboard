import {useState} from 'react';
import {BACKTEST_LAB_CONFIG} from './backtestLabConfig';

const num=(v,d=1)=>v===null||v===undefined||!Number.isFinite(Number(v))?'—':Number(v).toFixed(d);
const inr=v=>v===null||v===undefined||!Number.isFinite(Number(v))?'—':`₹${Math.round(Number(v)).toLocaleString('en-IN')}`;
// Compact expandable pill. Non-blocking: missing snapshot renders
// "Backtest pending" and never hides the pick card itself.
export default function SignalBacktestBadge({snapshot,strategyEdge=null}){
 const [open,setOpen]=useState(false);
 if(!snapshot)return <span className="signal-backtest-badge pending">Backtest pending</span>;
 const n=Number(snapshot.stock_trades_n??0);
 const low=snapshot.low_sample_flag===1||snapshot.low_sample_flag===true||n<BACKTEST_LAB_CONFIG.lowSampleThreshold;
 const runner=snapshot.runner_id==='grok'?'grok (failover)':snapshot.runner_id??'unknown runner';
 return <span className="signal-backtest-badge">
  <button type="button" aria-expanded={open} onClick={()=>setOpen(o=>!o)}>
   Backtest: stock N={n}{low?` · Low sample (N < ${BACKTEST_LAB_CONFIG.lowSampleThreshold})`:''} · {runner}
  </button>
  {open&&<span className="signal-backtest-detail">
   {strategyEdge?<span>Strategy edge: PF {num(strategyEdge.profit_factor,2)} · win {num(strategyEdge.win_pct)}% · N={strategyEdge.closed_trades??'—'}. </span>
    :<span>Strategy edge: see Backtest Lab. </span>}
   <span>Stock since listing {snapshot.stock_listing_year??'—'}: N={n}
   {low?' (low sample — averages hidden)':`, win ${num(snapshot.stock_win_pct)}%, avg ${num(snapshot.stock_avg_r,2)}R, net ${inr(snapshot.stock_net_pnl_inr)}, max DD ${inr(snapshot.stock_max_dd_inr)}`}
   {' '}· runner {runner} · computed {snapshot.computed_at??'—'}.</span>
  </span>}
 </span>;
}
export function snapshotFor(snapshots,strategy,symbol){
 return (snapshots??[]).find(s=>Number(s.strategy_id)===Number(strategy)&&String(s.symbol).replace(/-EQ$/,'')===String(symbol??'').replace(/-EQ$/,''))??null;
}
