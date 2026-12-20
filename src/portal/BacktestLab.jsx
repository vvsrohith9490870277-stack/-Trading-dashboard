import {useState} from 'react';
import {BACKTEST_LAB_CONFIG,windowLabel} from '../backtestLabConfig';
import {useDashboard} from './data';
import {fmt,inr} from './format';
import {Blank,Callout,Loading,Section,Tabs} from './ui';
import BacktestOverviewSvg from './BacktestOverviewSvg';
import BacktestPerformanceTab from './BacktestPerformanceTab';
import BacktestTradesLocalViewer from './BacktestTradesLocalViewer';

export function HonestyStrip({run}){
 if(!run)return null;
 return <Callout tone="warn" title="Hypothetical backtest — not live performance">
  <span>PIT confidence: {run.pit_confidence_note??'not recorded'} · Capital {inr(run.initial_capital,0)} · Charges model {run.charges_model??'—'} · Slippage {fmt(run.slippage_bps,0)} bps · Fill rule: next-session open · Snapshot {run.data_snapshot_date??'—'} · Universe {run.universe??'—'}.</span>
 </Callout>;
}
export function BacktestLabView({data,performanceTab=({data:d,window:w})=><BacktestPerformanceTab data={d} window={w}/>,tradesTab=()=><BacktestTradesLocalViewer/>}){
 const [win,setWin]=useState(BACKTEST_LAB_CONFIG.defaultWindow);
 const [tab,setTab]=useState('overview');
 if(!data||data.status==='awaiting_first_run'||!data.run)
  return <Blank title="Backtest Lab awaiting first run" text="No published backtest summary yet. The local runner publishes compact summaries; this page never queries individual trades from Turso."/>;
 const windowRow=(data.windows??[]).find(w=>w.window===win)??null;
 const items=[['overview','Overview'],['performance','Performance Summary']];
 if(tradesTab)items.push(['trades','List of Trades (local CSV)']);
 return <div>
  <HonestyStrip run={data.run}/>
  <Tabs label="Backtest window" value={win} onChange={setWin}
   items={BACKTEST_LAB_CONFIG.windowOrder.map(w=>[w,windowLabel(w)])}/>
  <Tabs label="Backtest Lab tab" value={tab} onChange={setTab} items={items}/>
  {tab==='overview'&&<Section title={`Overview · ${windowLabel(win)}`}>
   {windowRow?<BacktestOverviewSvg run={data.run} window={win} windowRow={windowRow} equity={data.equity}/>
    :<Blank title={`No ${windowLabel(win)} window in this run`} text="This window was not published for the latest run; nothing is estimated."/>}
  </Section>}
  {tab==='performance'&&(performanceTab?performanceTab({data,window:win,setWindow:setWin})
   :<Section title="Performance Summary"><p className="ad-muted">Full per-trade CSVs are generated locally on the runner with 0 Turso reads.</p></Section>)}
  {tab==='trades'&&tradesTab&&tradesTab({data,window:win})}
 </div>;
}
export default function BacktestLab({refreshKey,performanceTab=undefined,tradesTab=undefined}){
 const params=new URLSearchParams(window.location.search);
 const strategy=params.get('strategy')??'1';
 const broker=params.get('broker')??BACKTEST_LAB_CONFIG.defaultBroker;
 const {data,error,loading}=useDashboard({view:'backtest_overview',strategy,broker},refreshKey);
 return <div className="ad-screen">
  <div className="ad-hero compact"><div><span className="ad-eyebrow">Backtest Lab</span><h1>Strategy tester results</h1>
  <p>Pre-computed local backtests, published as compact summaries. Window switching is instant and makes no extra requests.</p></div></div>
  {loading&&!data?<Loading label="Reading backtest summary…"/>:error?<Callout tone="error">{error}</Callout>
   :<BacktestLabView data={data} performanceTab={performanceTab} tradesTab={tradesTab}/>}
 </div>;
}
