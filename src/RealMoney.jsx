import {useEffect,useState} from 'react';
import {Badge,DataTable,Empty,Metric,Notice,Panel} from './components';
import {dateIST,label,money,number} from './utils';

// N7 real-money tab: read-only view of the evening report served by
// Render GET /realmoney/latest via /api/realmoney?view=latest.
// Nothing here can place, modify or cancel an order, and a GO here is
// not a buy instruction — VVS still decides by hand.
const pct=v=>v===null||v===undefined?'—':`${number(v)}%`;
const reasons=list=>list?.length?list.map(label).join(' · '):'None recorded';
const decisionTone=d=>d==='GO'||d==='PASS'?'green':d==='NO_TRADE'||d==='NO_GO'||d==='REJECT'?'rose':'amber';

export default function RealMoney({refreshKey}){
 const [data,setData]=useState(null),[error,setError]=useState(''),[busy,setBusy]=useState(false);
 useEffect(()=>{const controller=new AbortController();let active=true;
  async function load(){setBusy(true);setError('');
   try{const res=await fetch('/api/realmoney?view=latest',{signal:controller.signal});const d=await res.json();
    if(!res.ok)throw new Error(d.error?.message??'Real-money read failed');
    if(active)setData(d);
   }catch(e){if(e.name!=='AbortError'&&active)setError(e.message);}
   finally{if(active)setBusy(false);}}
  load();return()=>{active=false;controller.abort();};
 },[refreshKey]);

 const head=<div className="page-title"><div><span className="eyebrow mint">REAL-MONEY SHADOW · READ-ONLY</span><h1>Tomorrow, before any real rupee</h1><p>Evening report from the Render job: no-trade gate, exit-risk candidates, go/no-go proof, shadow stage and fill gap. No order controls — a GO is never a buy instruction.</p></div>
  {data?.available&&<Badge tone={data.stale?'rose':'green'}>{data.stale?`Stale · ${data.trading_days_old??'unknown'} trading day(s) old`:'Fresh'}</Badge>}</div>;

 if(error)return <>{head}<Notice tone="rose"><strong>Real-money report unavailable. </strong>{error}</Notice></>;
 if(!data)return <>{head}<Empty title={busy?'Reading the evening report…':'No report loaded'} text="The dashboard only reads the latest evening report; it never generates one."/></>;
 if(!data.available)return <>{head}<Notice tone="amber"><strong>No evening report yet. </strong>{label(data.reason??'not_available')} — the tab stays empty until the Render evening job publishes its first report. Nothing is guessed in the meantime.</Notice></>;

 const t=data.tomorrow,g=data.go_no_go,s=data.shadow,f=data.fill_gap;
 const candidateRows=data.candidates.map(c=>({symbol:c.symbol,rank:c.rank,decision:c.decision,reasons:reasons(c.reasons),flags:[...c.flags,...c.warnings].map(label).join(' · ')||'None'}));
 const hurdleRows=g.cost_hurdle_table.map(r=>({ticket_inr:r.ticket_inr,round_trip_cost_rs:r.round_trip_cost_rs,min_move_pct_to_break_even:r.min_move_pct_to_break_even}));
 return <>{head}
  <Notice>Generated {data.generated_at_ist??dateIST(data.generated_at)} · session {data.session_date??'—'} · next session {data.next_session??'—'}{data.stale?` · STALE: more than one trading day old (${data.trading_days_old} weekday sessions) — do not act on it.`:' · within one trading day.'}{data.section_errors.length?` Section errors: ${data.section_errors.map(label).join(' · ')}.`:' All report sections read cleanly.'}</Notice>

  <Panel title={`Tomorrow: ${t.decision??'unknown'}`} kicker={`No-trade gate · ${t.session_date??data.next_session??'next session'}`} aside={<Badge tone={decisionTone(t.decision)}>{t.decision??'NO DATA'}</Badge>}>
   {t.error?<Notice tone="rose">Gate section failed: {label(t.error)}. Treat tomorrow as NO_TRADE until a clean report lands.</Notice>
   :<><p><strong>Reasons:</strong> {reasons(t.reasons)}</p>
     {t.unverified.length>0&&<p><strong>Unverified:</strong> {reasons(t.unverified)}</p>}
     <DataTable rows={t.checks} title="no-trade-gate-checks" columns={[{key:'name',title:'Check',render:v=>label(v)},{key:'ok',title:'Pass'},{key:'reason',title:'Reason',render:v=>v?label(v):'—'}]}/></>}
  </Panel>

  <Panel title="Candidate picks · exit-risk" kicker="Rejected candidates stay visible with their reasons" aside={<Badge tone={data.candidates.some(c=>c.decision==='REJECT')?'amber':'green'}>{data.candidates.length} candidates</Badge>}>
   {data.candidates_error?<Notice tone="rose">Exit-risk section failed: {label(data.candidates_error)}.</Notice>
   :<DataTable rows={candidateRows} title="realmoney-candidates" emptyText="No candidate picks in the latest report." columns={[{key:'symbol',title:'Stock'},{key:'rank',title:'Rank'},{key:'decision',title:'Exit-risk',render:v=><Badge tone={decisionTone(v)}>{v??'—'}</Badge>},{key:'reasons',title:'Rejection / decision reasons'},{key:'flags',title:'Flags & warnings'}]}/>}
  </Panel>

  <Panel title={`Go / no-go: ${g.decision??'unknown'}`} kicker="Pre-registered proof — every failing item named" aside={<Badge tone={decisionTone(g.decision)}>{g.decision??'NO DATA'}</Badge>}>
   {g.error?<Notice tone="rose">Go/no-go section failed: {label(g.error)}.</Notice>
   :<><p><strong>Failing items:</strong> {reasons(g.failing_items)}</p>
     {g.unverified.length>0&&<p><strong>Unverified:</strong> {reasons(g.unverified)}</p>}
     <div className="metric-grid">
      <Metric title="Expectancy after costs" value={money(g.expectancy_after_costs_rs)} sub={`${g.trades??0} closed trades · total costs ${money(g.total_costs_rs)}`}/>
      <Metric title="Expectancy 95% CI" value={`${money(g.expectancy_ci95_rs?.[0])} … ${money(g.expectancy_ci95_rs?.[1])}`} sub="Lower bound must stay above ₹0"/>
      <Metric title="Strategy vs FD" value={`${pct(g.strategy_return_pct)} vs ${pct(g.fd_return_pct)}`} sub={`FD at ${pct(g.fd_annual_rate_pct)} a year, same period`}/>
      <Metric title="Strategy vs Nifty 50" value={`${pct(g.strategy_return_pct)} vs ${pct(g.nifty50_return_pct)}`} sub={g.period?`${g.period.start??'—'} → ${g.period.end??'—'} · base ${money(g.capital_base_rs)}`:'Period not reported'}/>
     </div>
     <Panel title="Cost hurdle" kicker="Round-trip cost and minimum move to break even, by ticket size">
      <DataTable rows={hurdleRows} title="cost-hurdle" emptyText="No cost hurdle table in the latest report." columns={[{key:'ticket_inr',title:'Ticket ₹',render:v=>money(v)},{key:'round_trip_cost_rs',title:'Round-trip cost ₹',render:v=>money(v)},{key:'min_move_pct_to_break_even',title:'Min move to break even',render:v=>pct(v)}]}/>
     </Panel></>}
  </Panel>

  <div className="two-col">
   <Panel title={`Shadow stage ${s.stage??'—'}${s.paused?' · PAUSED':''}`} kicker="Simulated real-money book — no real fills" aside={<Badge tone={s.paused?'rose':'green'}>{s.paused?'Paused':'Running'}</Badge>}>
    {s.error?<Notice tone="rose">Shadow section failed: {label(s.error)}.</Notice>
    :<div className="metric-grid">
      <Metric title="Cumulative P&L" value={money(s.cumulative_pnl_rs)} sub={`${s.completed_trades??0} completed shadow trades`}/>
      <Metric title="Cumulative loss vs pause" value={`${money(s.cumulative_loss_rs)} / ${money(s.pause_loss_inr)}`} sub={s.paused?'Pause limit reached':'Stage pauses at this cumulative loss'}/>
      <Metric title="Open risk vs cap" value={s.open_risk_reported?`${money(s.open_risk_rs)} / ${money(s.total_open_risk_cap_inr)}`:`Not reported / ${money(s.total_open_risk_cap_inr)} cap`} sub={s.open_risk_reported?'Planned risk of open shadow positions':'Report exports no open-risk total; not guessed as ₹0'}/>
      <Metric title="Missed stops / overrides" value={`${s.missed_stops??'—'} / ${s.overrides??'—'}`} sub={s.unverified.length?`Unverified: ${reasons(s.unverified)}`:'Discipline counters from the replay'}/>
     </div>}
   </Panel>
   <Panel title="Fill gap (paper vs real)" kicker="Average gap must stay within the limit" aside={<Badge tone={f.within_limit===null?'amber':f.within_limit?'green':'rose'}>{f.within_limit===null?'No real fills yet':f.within_limit?'Within limit':'Over limit'}</Badge>}>
    {f.error&&f.average_fill_gap_pct===null?<Notice tone="amber">Fill log section: {label(f.error)}. No real fills are logged yet, so the gap is unproven — not zero.</Notice>
    :<div className="metric-grid">
      <Metric title="Average fill gap" value={pct(f.average_fill_gap_pct)} sub={`Limit ${pct(f.fill_gap_limit_pct)}`}/>
      <Metric title="Real fills logged" value={f.fills??'—'} sub={f.mean_slippage_bps===null||f.mean_slippage_bps===undefined?'Mean slippage not reported':`Mean slippage ${number(f.mean_slippage_bps)} bps`}/>
     </div>}
    {f.unverified.length>0&&<p><strong>Unverified:</strong> {reasons(f.unverified)}</p>}
   </Panel>
  </div>
  <Notice>Read-only shadow evidence only. Real-money orders stay manual and outside this dashboard; nothing on this tab authorises a buy.</Notice>
 </>;
}
