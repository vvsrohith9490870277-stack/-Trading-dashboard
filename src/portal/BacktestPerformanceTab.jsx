import {BACKTEST_LAB_CONFIG,windowLabel} from '../backtestLabConfig';
import {fmt,inr,pct} from './format';
import {Section} from './ui';

const METRICS=[
 ['Net P&L',w=>inr(w.net_pnl,0)],['Gross profit',w=>inr(w.gross_profit,0)],['Gross loss',w=>inr(w.gross_loss,0)],
 ['Profit factor',w=>fmt(w.profit_factor)],['Closed trades',w=>fmt(w.closed_trades,0)],['Win %',w=>pct(w.win_pct)],
 ['Expectancy',w=>inr(w.expectancy,0)],['Avg win',w=>inr(w.avg_win,0)],['Avg loss',w=>inr(w.avg_loss,0)],
 ['Largest win',w=>inr(w.largest_win,0)],['Largest loss',w=>inr(w.largest_loss,0)],
 ['Max DD close',w=>pct(w.max_dd_close)],['Max DD intrabar',w=>pct(w.max_dd_intra)],
 ['CAGR',w=>pct(w.cagr)],['Sharpe rf=2%',w=>fmt(w.sharpe)],['Sharpe rf=0%',w=>fmt(w.sharpe_rf0)],
 ['Sortino',w=>fmt(w.sortino)],['Calmar',w=>fmt(w.calmar)],['Exposure',w=>pct(w.exposure_pct)],
 ['Avg bars held',w=>fmt(w.avg_bars_held,1)],['Charges total',w=>inr(w.charges_total,0)],
 ['Charge drag',w=>w.gross_profit?pct(Math.abs(Number(w.charges_total??0))/Math.abs(Number(w.gross_profit))*100):'—'],
 ['Benchmark return',w=>pct(w.benchmark_return)],['Alpha',w=>pct(w.alpha,1,true)],
];
function asObject(v){if(!v)return {};if(typeof v==='object')return v;try{const p=JSON.parse(v);return p&&typeof p==='object'?p:{};}catch{return {};}}
export default function BacktestPerformanceTab({data,window:active}){
 const byWindow=new Map((data.windows??[]).map(w=>[w.window,w]));
 const current=byWindow.get(active)??{};
 const regime=asObject(current.regime??current.regime_json);
 const yearly=asObject(current.yearly??current.yearly_json);
 return <div>
  <Section title="Performance Summary">
   <div style={{overflowX:'auto'}}><table className="ad-table"><thead><tr><th>Metric</th>
    {BACKTEST_LAB_CONFIG.windowOrder.map(w=><th key={w} aria-current={w===active?'true':undefined} className={w===active?'on':''}>{windowLabel(w)}{w===active?' ●':''}</th>)}
   </tr></thead><tbody>
    {METRICS.map(([label,render])=><tr key={label}><th>{label}</th>
     {BACKTEST_LAB_CONFIG.windowOrder.map(w=><td key={w} className={w===active?'on':''}>{byWindow.has(w)?render(byWindow.get(w)):'—'}</td>)}
    </tr>)}
   </tbody></table></div>
  </Section>
  <Section title={`Regime breakdown · ${windowLabel(active)}`}>
   {Object.keys(regime).length?<table className="ad-table"><thead><tr><th>Regime</th><th>Trades</th><th>Win %</th><th>Net P&L</th></tr></thead>
    <tbody>{['BULL','PULLBACK','CHOPPY','BEAR'].filter(r=>regime[r]).map(r=><tr key={r}><td>{r}</td><td>{fmt(regime[r].trades??regime[r].closed_trades,0)}</td><td>{pct(regime[r].win_pct)}</td><td>{inr(regime[r].net_pnl,0)}</td></tr>)}</tbody></table>
   :<p className="ad-muted">No regime breakdown published for this window.</p>}
  </Section>
  <Section title={`Yearly returns · ${windowLabel(active)}`}>
   {Object.keys(yearly).length?<div className="ad-tiles">{Object.entries(yearly).sort().map(([year,v])=>
    <div key={year} className="ad-tile"><span className="ad-tile-label">{year}</span><strong>{typeof v==='object'?pct(v.return_pct??v.net_return_pct):pct(v)}</strong></div>)}</div>
   :<p className="ad-muted">No yearly breakdown published for this window.</p>}
  </Section>
 </div>;
}
