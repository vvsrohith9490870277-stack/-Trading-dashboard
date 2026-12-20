import {useState} from 'react';
import {fmt,inr,isNum,pct} from './format';
import {Tile} from './ui';

const W=720,H=220,PAD=8;
function pathFor(points,min,max){
 if(points.length<2||!(max>min))return '';
 return points.map((v,i)=>`${i===0?'M':'L'}${(PAD+i*(W-2*PAD)/(points.length-1)).toFixed(1)},${(H-PAD-(v-min)/(max-min)*(H-2*PAD)).toFixed(1)}`).join(' ');
}
function SeriesChart({title,series,format}){
 const [active,setActive]=useState(null);
 const all=series.flatMap(s=>s.values).filter(isNum).map(Number);
 if(all.length<2)return <div className="ad-blank" role="img" aria-label={title}>Not enough monthly points to chart yet.</div>;
 const min=Math.min(...all),max=Math.max(...all);
 const months=series[0].months;
 const pick=e=>{const r=e.currentTarget.getBoundingClientRect();const i=Math.round(((e.clientX??0)-r.left)/Math.max(1,r.width)*(months.length-1));setActive(Math.max(0,Math.min(months.length-1,i)));};
 return <figure className="ad-chart"><figcaption>{title}</figcaption>
  <svg viewBox={`0 0 ${W} ${H}`} role="img" aria-label={title} onClick={pick} onMouseMove={pick} style={{width:'100%',height:'auto',touchAction:'manipulation'}}>
   {series.map(s=><path key={s.label} d={pathFor(s.values.map(v=>isNum(v)?Number(v):min),min,max)} fill="none" stroke={s.color} strokeWidth="2"/>)}
   {active!==null&&<line x1={PAD+active*(W-2*PAD)/Math.max(1,months.length-1)} x2={PAD+active*(W-2*PAD)/Math.max(1,months.length-1)} y1="0" y2={H} stroke="currentColor" strokeDasharray="3 3"/>}
  </svg>
  <div className="ad-muted" aria-live="polite">{active===null?'Tap or hover for values':`${months[active]} · ${series.map(s=>`${s.label} ${format(s.values[active])}`).join(' · ')}`}</div>
 </figure>;
}
export function filterEquityByWindow(equity,window){
 if(!equity?.length||window==='ALL')return equity??[];
 const years={'1Y':1,'3Y':3,'5Y':5,'8Y':8,'15Y':15}[window];
 if(!years)return equity;
 const last=equity[equity.length-1].month;
 const cutoff=`${Number(last.slice(0,4))-years}${last.slice(4)}`;
 return equity.filter(r=>r.month>cutoff);
}
export default function BacktestOverviewSvg({run,window:win,windowRow,equity}){
 const rows=filterEquityByWindow(equity??[],win);
 const months=rows.map(r=>r.month);
 const w=windowRow??{};
 const netPct=isNum(w.net_pnl)&&isNum(run?.initial_capital)&&Number(run.initial_capital)!==0?Number(w.net_pnl)/Number(run.initial_capital)*100:null;
 return <div>
  <div className="ad-tiles">
   <Tile label="Net profit" value={inr(w.net_pnl,0)} hint={netPct===null?'—':pct(netPct,1,true)+' of capital'}/>
   <Tile label="Closed trades" value={fmt(w.closed_trades,0)} hint={`Win ${pct(w.win_pct)}`}/>
   <Tile label="Profit factor" value={fmt(w.profit_factor)}/>
   <Tile label="Max drawdown" value={pct(w.max_dd_close)} hint={`Intrabar ${pct(w.max_dd_intra)}`}/>
   <Tile label="Sharpe (monthly)" value={fmt(w.sharpe)} hint={`rf=2% · rf=0% ${fmt(w.sharpe_rf0)}`}/>
   <Tile label="CAGR" value={pct(w.cagr)} hint={`Alpha vs Nifty ${pct(w.alpha,1,true)}`}/>
  </div>
  <SeriesChart title="Equity curve vs Nifty 50 buy-and-hold" format={v=>inr(v,0)} series={[
   {label:'Strategy',color:'#2bb8a3',months,values:rows.map(r=>r.equity)},
   {label:'Nifty 50',color:'#8ca5ff',months,values:rows.map(r=>r.benchmark)}]}/>
  <SeriesChart title="Underwater drawdown" format={v=>pct(v)} series={[
   {label:'Drawdown',color:'#e35d9c',months,values:rows.map(r=>r.drawdown)}]}/>
 </div>;
}
