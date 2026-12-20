import {useEffect,useRef,useState} from 'react';
import {manualFetchOptions,manualRefreshQuery,takeManualRefresh} from './refreshToken';
import {Activity,ArrowUpRight,Clock3,Leaf,ShieldCheck,TrendingUp,Wallet} from 'lucide-react';
import {ResponsiveContainer,LineChart,Line,XAxis,YAxis,Tooltip,CartesianGrid} from 'recharts';
import {Badge,Empty,Panel} from './components';import {dateIST,money,names,number} from './utils';
import {POLICY} from './policyText.js';
import {FitnessBadge} from './portal/ui';
import {FITNESS_MATRIX, builtForRegime, useRegime} from './portal/fitness';
import {TOP_PICKS_BOOK, strategiesFor} from './portal/book';
import SignalBacktestBadge,{snapshotFor} from './SignalBacktestBadge';
export const strategyWhy=[
 'The completed close broke above the previous 20-session high. The exit watches the previous 10-session low.',
 'Supertrend turned from red to green and price closed above its line. A reverse flip is the exit.',
 'Price closed above its 200-session average while Wilder RSI14 was below 40. The exit watches RSI above 60 or a close above the 5-session average.',
 'The 20-session EMA crossed above the 50-session EMA, with price above the 200-session average. The reverse EMA cross is the exit.',
 'Price closed at or below the lower Bollinger Band while above the 200-session average. A close back at the middle band is the exit.',
 'MACD crossed above its signal line while price was above the 50-session average. A reverse MACD cross is the exit.',
 'Price closed within 10% of its 252-session high and above the 200-session average. Exits use a 10% completed-close high-water stop or a close below the 50-session average.'
];
export function todayStatus(live,error){
 if(error)return {tone:'amber',title:'Paper data needs attention',text:live?'Showing an earlier read. New signals cannot be confirmed until the connection recovers.':'The database is not connected yet. We cannot confirm today’s signals.'};
 if(!live)return {tone:'muted',title:'Checking your paper journal…',text:'Reading the real ledger. No example trades are inserted.'};
 if((live.signalsToday??0)>0)return {tone:'green',title:'New signals recorded today',text:`${live.signalsToday} signal${live.signalsToday===1?'':'s'} detected today. A signal is an instruction to wait for an eligible fresh quote, not a filled trade.`};
 if(live.totals.pendingSignals>0)return {tone:'muted',title:'Signals are waiting',text:'An eligible market session and a fresh accepted quote are needed before a paper fill.'};
 if(!live.market.open)return {tone:'muted',title:'A quiet day. The market is closed.',text:'No new paper signals are recorded today. Nothing needs to be forced.'};
 return {tone:'green',title:'All quiet. No new signals yet.',text:'The paper ledger is connected. The next completed-candle scan may find a setup.'};
}
export function Sparkline({rows}){const points=rows.filter(r=>Number.isFinite(Number(r.price))&&Number(r.price)>0);if(points.length<2)return <div className="spark-empty">Price history will appear after two accepted quote observations.</div>;const vals=points.map(r=>Number(r.price)),lo=Math.min(...vals),hi=Math.max(...vals),range=hi-lo||1;const path=vals.map((v,i)=>`${i/(vals.length-1)*220},${44-(v-lo)/range*36}`).join(' ');return <div className="spark-real"><svg viewBox="0 0 220 52" role="img" aria-label={`${points.length} recorded accepted quote prices; historical observations, not a live feed`}><polyline points={path} fill="none" stroke="currentColor" strokeWidth="2" vectorEffect="non-scaling-stroke"/></svg><span>Recorded quotes · {dateIST(points.at(-1).quote_at)}</span></div>;}
// Turso read budget (fix/dashboard-read-burn): each symbol's history call
// scans its newest 2,000 accepted quotes, so one cache-bypassing request
// per open-position card on every five-minute auto-refresh cost ~24,000
// rows per refresh to redraw sparklines that gain only a few points.
// History now loads as ONE batched request for the visible positions, at
// most once per symbol set per 30 minutes, and mount/timer loads never
// pass refresh=1/no-store so the API/CDN caches can absorb repeat loads.
// Only an explicit Refresh-button click (manual flag) bypasses caches.
// Marks and P&L still update every refresh via the positions view; each
// sparkline labels its last recorded quote time.
export const HISTORY_TTL_MS=30*60*1000;
const historyBatchCache=new Map();
export function resetHistoryCache(){historyBatchCache.clear();}
function loadHistoryBatch(symbols,manual=false){
 const key=[...symbols].sort().join(',');
 const hit=historyBatchCache.get(key);
 if(!manual&&hit&&Date.now()-hit.at<HISTORY_TTL_MS)return hit.value;
 const value=fetch('/api/dashboard?view=history-batch&symbols='+encodeURIComponent(key)+manualRefreshQuery(manual),manualFetchOptions(manual))
  .then(async r=>{if(!r.ok)throw new Error('history');return r.json();})
  .then(d=>d.rowsBySymbol??{});
 historyBatchCache.set(key,{at:Date.now(),value});
 value.catch(()=>{if(historyBatchCache.get(key)?.value===value)historyBatchCache.delete(key);});
 return value;
}
export function PositionCard({position,history,historyError}){const points=history??[],error=Boolean(historyError);const pnl=position.unrealized_pnl;return <article className="position-card"><div className="position-heading"><div><h3>{position.symbol.replace(/-EQ$/,'')}</h3><span>{names[position.strategy-1]}</span></div><Badge tone={pnl===null?'muted':pnl>=0?'green':'rose'}>{pnl===null?'Mark unavailable':money(pnl)}</Badge></div><div className="price-pair"><div><small>Entry price</small><strong>{money(position.entry_price)}</strong></div><ArrowUpRight size={16}/><div><small>{position.mark_stale?'Last known price':'Recent recorded price'}</small><strong>{money(position.mark_price)}</strong></div></div><div className="mark-context"><Clock3 size={12}/>{position.mark_stale?'Stale / unknown quote':'Quote ≤60 seconds old'} · {dateIST(position.mark_at)}</div>{error?<div className="spark-empty">Recorded price history is temporarily unavailable.</div>:<Sparkline rows={points}/>}<div className="why-trade"><Leaf size={15}/><div><strong>Why this strategy takes a trade</strong><p>{strategyWhy[position.strategy-1]??'The strategy recorded an entry signal.'}</p><small>Rule explanation only. Historical indicator values for this entry are not stored.</small></div></div><div className="position-foot">{position.qty} share{position.qty===1?'':'s'} · opened {dateIST(position.entry_at)}</div></article>;}
export function PortfolioLine({rows}){const available=rows.some(r=>r.total!==null&&r.total!==undefined);return available?<><div className="simple-chart"><ResponsiveContainer width="100%" height={265}><LineChart data={rows}><CartesianGrid vertical={false} stroke="#27322f" strokeDasharray="2 7"/><XAxis dataKey="day" axisLine={false} tickLine={false} stroke="#82938d" fontSize={10} minTickGap={40}/><YAxis axisLine={false} tickLine={false} stroke="#82938d" fontSize={10} tickFormatter={v=>`₹${v}`}/><Tooltip contentStyle={{background:'#18231f',border:'1px solid #35483e',borderRadius:12}} formatter={v=>[money(v),'Last-known cumulative paper P&L']}/><Line type="linear" dataKey="total" stroke="#86cbb1" strokeWidth={2.5} dot={{r:4,fill:'#86cbb1'}} connectNulls={false}/></LineChart></ResponsiveContainer></div>{rows.filter(r=>r.total!==null).length===1&&<p className="gentle-note">One real observation so far. A line will grow as more daily snapshots are recorded.</p>}</>:<Empty title="Your curve starts with real observations" text="No paper P&L snapshot is available yet. We will not draw an example trend or pretend this is a funded equity curve."/>;}
export function DemoCard({trade}){return <article className="position-card manual-demo"><div className="position-heading"><div><h3>{trade.symbol.replace(/-EQ$/,'')}</h3><span>{trade.strategy_label}</span></div><Badge tone="amber">TEST · MANUAL</Badge></div><div className="price-pair"><div><small>Supplied test entry</small><strong>{money(trade.entry_price)}</strong></div><div><small>Live market price</small><strong>Not used</strong></div></div><p className="demo-warning">Not a Fyers quote. This is a user-requested visibility test, not a strategy signal.</p><div className="demo-status"><Badge>{trade.side} · {trade.qty} share · {trade.status}</Badge><span>{dateIST(trade.entry_at)}</span></div><div className="why-trade"><ShieldCheck size={15}/><div><strong>Excluded from real paper results</strong><p>No automated orders, stops or marking. Does not affect paper P&L, win rate, hold time, signal counts or the curve.</p></div></div></article>;}
export function SimpleSignals({rows=[]}){return rows.length?<div className="simple-signals"><div className="signal-labels"><span>Stock & strategy</span><span>Detected · IST</span><span>Status</span></div>{rows.map((r,i)=><div className="simple-signal" key={`${r.symbol}-${r.strategy}-${i}`}><div><strong>{r.symbol.replace(/-EQ$/,'')}</strong><small>{names[r.strategy-1]} · {r.side==='BUY'?'Entry setup':'Exit setup'}</small></div><time>{dateIST(r.created_at)}</time><Badge tone={r.status==='filled'?'green':'muted'}>{r.status==='pending'?'Waiting':r.status==='filled'?'Paper filled':r.status.replaceAll('_',' ')}</Badge></div>)}</div>:<Empty title="No paper signals yet" text="A strategy needs a completed daily candle before it can record a setup. Saved backtest qualifiers are not live orders."/>;}
const inr = v => v === null || v === undefined ? '—' : `₹${Math.round(Number(v)).toLocaleString('en-IN')}`;
const SKIP_REASONS = {
  SLEEVE_SLOT_FULL: 'the strategy sleeve was full',
  ISIN_CAP: 'the stock limit for this strategy was reached',
  ADV_FILTER_SKIP: 'average traded value was too low',
  UNAFFORDABLE_ZERO_SHARES: 'one share costs more than the paper trade size',
  EMPTY_ORDER_BOOK: 'no buyers or sellers were quoted',
};
const measureSentence = row => {
  const s = row.strength;
  if (s === null || s === undefined) return null;
  switch (row.measure_name) {
    case 'donchian_breakout_atr': return `closed ${number(s, 1)} ATR above its 20-day high`;
    case 'supertrend_gap_atr10': return `closed ${number(s, 1)} ATR10 above the prior Supertrend line`;
    case 'rsi_headroom': return `RSI14 was ${number(40 - s, 1)}`;
    case 'ema_spread_atr': return `the 20-day average sat ${number(s, 1)} ATR above the 50-day average`;
    case 'bollinger_reversion_std': return `closed ${number(s, 1)} standard deviations below the lower Bollinger Band`;
    case 'macd_histogram_atr': return `MACD histogram was ${number(s, 1)} ATR`;
    case 'high_proximity': return `closed ${number(-s, 1)} below its 52-week high`;
    default: return `strength ${number(s, 1)}`;
  }
};
function ScoreBar({label, pct}) {
  if (pct === null || pct === undefined) return <div className="top-pick-bar-row"><span>{label}</span><span className="muted">not recorded</span></div>;
  return <div className="top-pick-bar-row"><span>{label}</span><div className="top-pick-track"><span style={{width: `${Math.max(0, Math.min(100, pct))}%`}} /></div><strong>{Math.round(pct)}</strong></div>;
}
function Outcome({row}) {
  if (!row.signal_id || !row.outcome) return null;
  if (row.outcome === 'FILLED') return <p className="top-pick-outcome">Paper filled at {money(row.fill_price)} × {row.fill_qty} share{row.fill_qty === 1 ? '' : 's'}{row.filled_at ? ` · ${dateIST(row.filled_at)}` : ''}</p>;
  if (row.outcome === 'NOT FILLED') return <p className="top-pick-outcome">Not filled{row.outcome_reason ? ` — ${SKIP_REASONS[row.outcome_reason] ?? row.outcome_reason.replaceAll('_', ' ')}` : ''}</p>;
  if (row.outcome === 'PENDING') return <p className="top-pick-outcome">Waiting for the fill session</p>;
  if (row.outcome === 'EXPIRED') return <p className="top-pick-outcome">Expired — the fill session is over</p>;
  return null;
}
export function TopPickCard({strategy, rows, stale=false, regime, backtestSnapshot=null}) {
  const top = rows.find(r => r.rank === 1);
  const backups = rows.filter(r => r.rank > 1);
  const state = top?.state;
  const rel = top && top.relative63 !== null && top.relative63 !== undefined
    ? (top.relative63 >= 0 ? `beat Nifty by ${number(top.relative63 * 100, 1)} points over 63 sessions` : `trailed Nifty by ${number(-top.relative63 * 100, 1)} points over 63 sessions`) : null;
  const vol = top && top.volume_ratio !== null && top.volume_ratio !== undefined ? `volume ${number(top.volume_ratio, 1)}x its 20-day average` : null;
  const sharesText = top ? (top.shares_at_limit === null ? '—' : `${top.shares_at_limit} share${top.shares_at_limit === 1 ? '' : 's'} fit in ${inr(top.limit_inr_used)}`) : '';
  return <article className="top-pick-card">
    <div className="top-pick-head"><h3>{names[strategy - 1]}</h3>{state && <Badge tone={state === 'FINAL' ? 'green' : 'muted'}>{state === 'FINAL' ? `FINAL${top.finalized_at ? ' · ' + dateIST(top.finalized_at) : ''}` : 'PROVISIONAL until 09:10'}</Badge>}{top?.late && <Badge tone="rose">late, paper only</Badge>}{stale && <Badge tone="rose">stale</Badge>}<FitnessBadge strategyId={strategy} regime={regime}/></div>
    {!top && <p className="top-pick-empty">No pick recorded yet for this bar date.</p>}
    {top && top.label === 'NO_SIGNAL' && <><p className="top-pick-empty">No signal{top.no_signal_reason === 'no_fillable_candidate' ? ' — no candidate you can buy by hand' : ''}</p>{(top.skipped_manual_buy ?? []).map(x => <p className="top-pick-note" key={x.symbol}>{String(x.symbol).replace(/-EQ$/, '')}: {x.flag ?? x.reason}</p>)}</>}
    {top && top.label !== 'NO_SIGNAL' && <>
      <div className="top-pick-symbol"><h4>{String(top.symbol).replace(/-EQ$/, '')}</h4><span>{top.name}</span>{top.not_affordable === 1 && <Badge tone="rose">not affordable</Badge>}</div>
      {top.unopposed === 1
        ? <p className="top-pick-unopposed">unopposed — the only signal, so no score is shown.</p>
        : <><div className="top-pick-score"><strong>Score {Math.round(top.score)}</strong><span>out of 100</span></div>
          <ScoreBar label="Strength" pct={top.pct_strength} />
          <ScoreBar label="Relative strength" pct={top.pct_relative63} />
          <ScoreBar label="Volume" pct={top.pct_volume} /></>}
      <p className="top-pick-why">{[measureSentence(top), rel, vol].filter(Boolean).join(' · ')}</p>
      <p className="top-pick-counts">1 of {top.signals_n} signals · {top.candidates_n} ranked</p>
      <div className="top-pick-price"><div><small>Entry reference (last close) — recheck live price</small><strong>{money(top.ref_close)}</strong></div><div><small>Shares that fit</small><strong>{sharesText}</strong></div></div>
      <p className="top-pick-note">Indicative stop: {top.indicative_stop?.level !== null && top.indicative_stop?.level !== undefined ? money(top.indicative_stop.level) : 'no fixed level'}{top.indicative_stop?.basis ? ` (${top.indicative_stop.basis})` : ''}</p>
      <p className="top-pick-note">{top.sleeve_status ?? 'sleeve status not available'}{top.manual_buy && !top.manual_buy.fillable && top.manual_buy.flag ? ` · ${top.manual_buy.flag}` : ''}</p>
      {(top.skipped_manual_buy ?? []).length > 0 && <p className="top-pick-note">Skipped for manual buy: {top.skipped_manual_buy.map(x => `${String(x.symbol).replace(/-EQ$/, '')} (${x.flag ?? x.reason})`).join('; ')}</p>}
      <Outcome row={top} /><p className="top-pick-note"><SignalBacktestBadge snapshot={backtestSnapshot}/></p>
      {top.sector_cap_sector && <p className="top-pick-note">Sector-cap note: this signal was also flagged under the sector cap ({top.sector_cap_sector}).</p>}
      {backups.length > 0 && <div className="top-pick-backups">{backups.map(b => <div className="top-pick-backup" key={b.rank}>
        <div><strong>{String(b.symbol).replace(/-EQ$/, '')}</strong><small>Backup — not the pick{b.manual_buy && !b.manual_buy.fillable && b.manual_buy.flag ? ` · ${b.manual_buy.flag}` : ''}</small></div>
        <span>Score {Math.round(b.score)}</span>
        <span>{money(b.ref_close)}</span>
        <span>{b.shares_at_limit === null ? '—' : `${b.shares_at_limit} fit in ${inr(b.limit_inr_used)}`}</span>
        {b.not_affordable === 1 && <Badge tone="rose">not affordable</Badge>}
      </div>)}</div>}
    </>}
    <p className="top-pick-honest">Scores are relative to that bar date’s signals from this strategy only. They do not say a stock is strong in absolute terms.</p>
  </article>;
}
const HORIZON_LABELS = {h1: '1 session', h3: '3 sessions', h5: '5 sessions'};
const HORIZONS = ['h1', 'h3', 'h5'];
const perfPct = v => v === null || v === undefined ? '—' : `${v < 0 ? '-' : '+'}${(Math.abs(v) * 100).toFixed(1)}%`;
function TopPicksPerformance({data, error}) {
  if (error) return <p className="top-pick-empty">Top pick tracking is not available right now</p>;
  if (!data) return <p className="top-pick-empty">Reading top pick tracking…</p>;
  if (data.available === false) return <p className="top-pick-empty">Top pick tracking is not available yet</p>;
  return <div className="top-pick-performance">
    <h3>How the top picks did</h3>
    <p className="top-pick-performance-note">{data.note}</p>
    <p className="top-pick-performance-note">{data.returns_label}</p>
    {data.truncated && <p className="top-pick-performance-note">Showing the most recent days only.</p>}
    {!(data.days ?? []).length && <p className="top-pick-empty">No finished top pick days yet</p>}
    {(data.summary ?? []).length > 0 && <div className="top-pick-perf-summary">{data.summary.map(s => <div className="top-pick-perf-summary-row" key={s.strategy}>
      <strong>Strategy {s.strategy} · {names[s.strategy - 1]}</strong>
      {HORIZONS.map(h => <span key={h}>{HORIZON_LABELS[h]}: {s.compared[h] === 0 ? 'no compared days yet' : `above on ${s.above[h]} of ${s.compared[h]} day${s.compared[h] === 1 ? '' : 's'}${s.avg_diff[h] === null || s.avg_diff[h] === undefined ? '' : ` (average difference ${perfPct(s.avg_diff[h])})`}`}</span>)}
    </div>)}</div>}
    <div className="top-pick-perf-days">{(data.days ?? []).map((d, i) => <div className="top-pick-perf-day" key={`${d.bar_date}-${d.strategy}-${i}`}>
      <h4>{d.bar_date} · {names[d.strategy - 1]} — {String(d.pick_symbol ?? '').replace(/-EQ$/, '') || 'no pick'}</h4>
      {d.pick_state === 'no_signal'
        ? <p className="top-pick-perf-miss">no signal</p>
        : d.pick_state === 'pending'
        ? <p className="top-pick-perf-miss">pending — the pick has not filled yet</p>
        : d.miss
        ? <p className="top-pick-perf-miss">miss — the pick was not filled</p>
        : HORIZONS.map(h => <p key={h}>{HORIZON_LABELS[h]}: {d.pick[h] === 'not yet' ? 'not yet' : `pick ${perfPct(d.pick[h])} · average ${perfPct(d.average[h])}`}</p>)}
      {d.too_few && <p className="top-pick-perf-too-few">too few signals to compare</p>}
      {d.closed?.status === 'closed' && <p>closed — paper result {money(d.closed.realized_pnl)}</p>}
      {d.closed?.status === 'open' && <p>open</p>}
    </div>)}</div>
  </div>;
}

// J7 WP-52.9b Adaptive Engine research picks (view=adaptive-toppicks,
// Senior-owned server view; envelope like view=toppicks plus top-level
// cash_gate green|red|unknown). Research only, never orders, and never
// mixed into the frozen Track A cards above. A failed/empty read is
// Loading…/Unavailable, never empty-as-zero.
export const CASH_GATE_RED_TEXT = 'Cash gate: no new Adaptive buys';
const adaptiveName = id => FITNESS_MATRIX[Number(id)]?.name ?? `Strategy ${id}`;
export function adaptiveFillText(row) {
  const shares = Number(row.shares_at_limit), ref = Number(row.ref_close);
  if (row.fillable && Number.isFinite(shares) && shares > 0 && Number.isFinite(ref) && ref > 0)
    return `${shares} share${shares === 1 ? '' : 's'} ≈ ${inr(shares * ref)}`;
  if (!row.fillable && ((Number.isFinite(ref) && ref > 15000) || shares === 0))
    return '1 share > ₹15,000 — not fillable';
  if (!row.fillable) return row.fill_note ? `Not fillable within ₹15,000 — ${row.fill_note}` : 'Not fillable within ₹15,000';
  return 'Fillability unavailable';
}
export function adaptiveFlags(row, envelopeStale = false) {
  const note = String(row.fill_note ?? '').toLowerCase();
  const flags = [];
  if (envelopeStale || row.stale) flags.push('stale');
  if (row.late || /\blate\b/.test(note)) flags.push('late');
  const sector = row.sector_cap_sector ?? row.sector_cap ?? row.sector;
  if (sector) flags.push(`sector cap: ${sector}`);
  else if (/sector/.test(note)) flags.push('sector cap');
  if (row.paused || row.entry_pause?.paused || /paused/.test(note)) flags.push('paused');
  return flags;
}
function AdaptiveFitnessBadge({row}) {
  const f = row.fitness;
  if (f === 'best') return <Badge tone="green">Best fit for current market</Badge>;
  if (f === 'partial') return <Badge tone="amber">Partial fit</Badge>;
  if (f === 'not') { const built = builtForRegime(row.strategy); return <Badge tone="rose">{built ? `Not for current market — built for ${built}` : 'Regime unclassified'}</Badge>; }
  if (f === 'unclassified' || row.regime === 'unclassified') return <Badge tone="muted">Regime unclassified</Badge>;
  return <FitnessBadge strategyId={row.strategy} regime={row.regime}/>;
}
export function AdaptivePickCard({strategy, rows, cashGate, stale = false}) {
  const sorted = [...rows].sort((a, b) => (a.rank ?? 99) - (b.rank ?? 99));
  const top = sorted.find(r => r.rank === 1) ?? sorted[0];
  const backups = sorted.filter(r => r !== top);
  if (!top) return null;
  return <article className="adaptive-pick-card top-pick-card">
    <div className="top-pick-head"><h3>{adaptiveName(strategy)}</h3><Badge tone="amber">Adaptive Engine · research</Badge><AdaptiveFitnessBadge row={top}/>{adaptiveFlags(top, stale).map(f => <Badge key={f} tone="rose">{f}</Badge>)}</div>
    <div className="top-pick-symbol"><h4>{String(top.symbol ?? '').replace(/-EQ$/, '') || 'Symbol unavailable'}</h4><span>Rank {top.rank ?? '—'}</span></div>
    <div className="top-pick-price"><div><small>Entry reference (EOD close) — recheck live price</small><strong>{money(top.ref_close)}</strong></div><div><small>Within ₹15,000</small><strong>{adaptiveFillText(top)}</strong></div></div>
    {top.fill_note && <p className="top-pick-note">{top.fill_note}</p>}
    <p className="top-pick-note">From EOD {top.bar_date ?? 'date unavailable'} · Adaptive Engine · research</p>
    {cashGate === 'red' && <p className="top-pick-note"><Badge tone="rose">{CASH_GATE_RED_TEXT}</Badge></p>}
    {backups.length > 0 && <div className="top-pick-backups">{backups.map(b => <div className="top-pick-backup" key={`${b.rank}-${b.symbol}`}>
      <div><strong>{String(b.symbol ?? '').replace(/-EQ$/, '')}</strong><small>Backup — not the pick</small></div>
      <span>{money(b.ref_close)}</span><span>{adaptiveFillText(b)}</span>
      {adaptiveFlags(b, stale).map(f => <Badge key={f} tone="rose">{f}</Badge>)}
    </div>)}</div>}
    <p className="top-pick-honest">Research pick only: shadow/replay evidence, never an order and not part of Paper V2 Track A.</p>
  </article>;
}
export function AdaptiveTopPicksSection({data, error}) {
  const rows = Array.isArray(data?.rows) ? data.rows.filter(r => r && typeof r === 'object') : [];
  const byStrategy = {};
  for (const r of rows) (byStrategy[r.strategy] ??= []).push(r);
  const strategies = Object.keys(byStrategy).map(Number).sort((a, b) => a - b);
  return <div className="adaptive-top-picks" role="region" aria-label="Adaptive Engine research picks">
    <div className="calm-heading"><div><span className="eyebrow">ADAPTIVE ENGINE</span><h3>Adaptive Engine · research picks</h3><p>Shadow and replay research picks from the last EOD run. Research only — never orders, and separate from the frozen Paper V2 Track A picks.</p></div>{data?.bar_date && <Badge>{data.bar_date}</Badge>}</div>
    {data?.cash_gate === 'red' && <div className="notice amber" role="alert">{CASH_GATE_RED_TEXT}</div>}
    {data?.cash_gate === 'unknown' && <div className="notice amber" role="alert">Cash gate unknown — check before any Adaptive buy.</div>}
    {error && data && data.available !== false && <div className="notice amber" role="alert">Refresh failed — showing the previous Adaptive picks read.</div>}
    {error && (!data || data.available === false) ? <Empty title="Adaptive Engine research picks Unavailable" text="The adaptive picks read failed, so no Adaptive picks are shown. This is unavailable, not zero picks."/>
      : !data ? <p className="top-pick-empty">Loading… Adaptive Engine research picks</p>
      : data.available === false ? <Empty title="Adaptive Engine research picks Unavailable" text="The adaptive picks view is not available yet. This is unavailable, not zero picks."/>
      : !strategies.length ? <Empty title="No Adaptive Engine research picks recorded" text="No research picks were recorded for this bar date. Nothing is shown as zero."/>
      : <div className="top-picks-grid">{strategies.map(s => <AdaptivePickCard key={s} strategy={s} rows={byStrategy[s]} cashGate={data.cash_gate} stale={Boolean(data.stale)}/>)}</div>}
  </div>;
}

export function TopPicksPanel({refreshKey}) {
  const regime = useRegime(refreshKey);
  const seenToken = useRef(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  const [perf, setPerf] = useState(null);
  const [perfError, setPerfError] = useState('');
  const [adaptive, setAdaptive] = useState(null);
  const [adaptiveError, setAdaptiveError] = useState('');
  const [backtestSnapshots, setBacktestSnapshots] = useState([]);
  useEffect(() => {
    const manual = takeManualRefresh(seenToken, refreshKey);
    const c = new AbortController();
    // JM-2: do not blank loaded picks on refresh — previous cards stay
    // visible until the new read lands (error keeps them, labelled).
    setError('');
    fetch('/api/dashboard?view=toppicks' + manualRefreshQuery(manual), manualFetchOptions(manual, {signal: c.signal}))
      .then(async r => { if (!r.ok) throw new Error('Top picks could not be loaded.'); return r.json(); })
      .then(d => { setData(d); setError(''); })
      .catch(e => { if (e.name !== 'AbortError') setError(e.message); });
    setAdaptiveError('');
    fetch('/api/dashboard?view=adaptive-toppicks&book=adaptive' + manualRefreshQuery(manual), manualFetchOptions(manual, {signal: c.signal}))
      .then(async r => { if (!r.ok) throw new Error('Adaptive picks could not be loaded.'); return r.json(); })
      .then(d => { setAdaptive(d); setAdaptiveError(''); })
      .catch(e => { if (e.name !== 'AbortError') setAdaptiveError(e.message); });
    return () => c.abort();
  }, [refreshKey]);
  // Tracking is fetched once per panel mount, not on every dashboard
  // auto-refresh: it only gains a new finished day once a day (after
  // EOD), and a refetch costs up to ~7,780 rows per call
  // (fix/turso-read-quota-daily-ohlcv). The data lives in panel state,
  // so the picks refresh blanking the cards does not refetch it.
  useEffect(() => {
    const c = new AbortController();
    fetch('/api/dashboard?view=toppicks-performance', {signal: c.signal})
      .then(async r => { if (!r.ok) throw new Error('Top pick tracking could not be loaded.'); return r.json(); })
      .then(d => { setPerf(d); setPerfError(''); })
      .catch(e => { if (e.name !== 'AbortError') setPerfError(e.message); });
    return () => c.abort();
  }, []);
  // Non-blocking: badge snapshots load after picks; failure leaves
  // "Backtest pending" and never hides or delays the cards.
  useEffect(() => {
    if (!data?.bar_date) return undefined;
    const c = new AbortController();
    fetch('/api/dashboard?view=signal_backtest&trade_date=' + data.bar_date, {signal: c.signal})
      .then(async r => { if (!r.ok) throw new Error('pending'); return r.json(); })
      .then(d => setBacktestSnapshots(d.snapshots ?? []))
      .catch(() => setBacktestSnapshots([]));
    return () => c.abort();
  }, [data?.bar_date]);
  const byStrategy = {};
  for (const r of data?.rows ?? []) (byStrategy[r.strategy] ??= []).push(r);
  return <div className="top-picks">
    <div className="track-a-top-picks" role="region" aria-label="Paper V2 Track A frozen top picks">
      <div className="calm-heading"><div><span className="eyebrow">TOP PICKS</span><h2>One top pick per strategy</h2><h3>Paper V2 · Track A (frozen)</h3><p>{data?.stale ? `These picks are from ${data.bar_date}, not the latest session${data.expected_bar_date ? ` (${data.expected_bar_date})` : ''}. Do not treat them as new picks.` : 'Each frozen strategy’s best new paper signal, plus two backups. Rank 1 is a pick you can buy by hand within ₹15,000.'}</p></div>{data?.bar_date && <Badge>{data.bar_date}</Badge>}</div>
      {error && (!data || data.available === false) ? <Empty title="Top picks are not available right now" text={error} />
        : !data ? <Empty title="Reading top picks…" text="One pick per strategy, from today’s new paper signals." />
        : data.available === false ? <Empty title="Top picks are not available yet" text="The scan has not recorded any top picks for this bar date." />
        : <>
          {error && <div className="notice amber" role="alert">Refresh failed — showing the previous picks read. Recheck before buying.</div>}
          {data.stale && <div className="notice amber" role="alert">Stale picks: newest bar date {data.bar_date} is not the expected session{data.expected_bar_date ? ` ${data.expected_bar_date}` : ''}. The scan may have failed or not run yet.</div>}
          <div className="top-picks-grid">{strategiesFor(TOP_PICKS_BOOK).map(s => <TopPickCard key={s} strategy={s} rows={byStrategy[s] ?? []} stale={Boolean(data.stale)} regime={regime} backtestSnapshot={snapshotFor(backtestSnapshots, s, (byStrategy[s] ?? []).find(r => r.rank === 1)?.symbol)} />)}</div>
        </>}
      <TopPicksPerformance data={perf} error={perfError} />
    </div>
    <AdaptiveTopPicksSection data={adaptive} error={adaptiveError} />
  </div>;
}
function signedMoney(v){
  if(v===null||v===undefined) return '—';
  if(v>0) return `+${money(v)}`;
  if(v<0) return `−${money(Math.abs(v))}`;
  return money(0);
}
function shortDate(v){
  if(!v) return '—';
  const d=new Date(v);
  if(Number.isNaN(d.getTime())) return '—';
  return new Intl.DateTimeFormat('en-IN',{timeZone:'Asia/Kolkata',day:'2-digit',month:'short'}).format(d);
}
export function Results2Week({refreshKey}) {
  const seenToken = useRef(null);
  const [data, setData] = useState(null);
  const [error, setError] = useState('');
  useEffect(() => {
    const manual = takeManualRefresh(seenToken, refreshKey);
    const c = new AbortController();
    setError('');
    fetch('/api/dashboard?view=results-2week' + manualRefreshQuery(manual), manualFetchOptions(manual, {signal: c.signal}))
      .then(async r => { if (!r.ok) throw new Error('Results could not be loaded.'); return r.json(); })
      .then(d => { setData(d); setError(''); })
      .catch(e => { if (e.name !== 'AbortError') setError(e.message); });
    return () => c.abort();
  }, [refreshKey]);
  if (error && !data) return <div className="results-2week"><Empty title="Results are not available right now" text={error} /></div>;
  if (!data) return <div className="results-2week"><Empty title="Reading the last 14 days…" text="Every paper trade filled in the last 14 days, best first." /></div>;
  if (data.available === false) return <div className="results-2week"><Empty title="Results are not available yet" text="No paper fills have been recorded for the last 14 days." /></div>;
  const s = data.summary ?? {};
  const rows = data.rows ?? [];
  const pnlClass = v => v === null ? 'muted' : v > 0 ? 'profit' : v < 0 ? 'loss' : 'flat';
  return <div className="results-2week">
    <div className="calm-heading"><div><span className="eyebrow">RESULTS · LAST 14 DAYS</span><h2>Results — {data.window?.title ?? 'last 14 days'}</h2><p>Every paper trade filled in this window, plus trades opened earlier that closed inside it. Best first, so you can compare all the stocks at a glance. Positions opened before this window and still open are not included.</p></div>{data.window && <Badge>{data.window.start} to {data.window.end}</Badge>}</div>
    <div className="results-summary">
      <div><span>Total P&amp;L</span><strong className={pnlClass(s.total_pnl)}>{signedMoney(s.total_pnl)}</strong><p>{s.fills ?? 0} trades · {s.closed ?? 0} closed · {s.open ?? 0} open</p></div>
      <div><span>Closed-trade win rate</span><strong>{s.win_rate === null || s.win_rate === undefined ? 'Not yet' : `${number(s.win_rate * 100, 0)}%`}</strong><p>{s.wins ?? 0} wins · {s.losses ?? 0} losses, closed trades only</p></div>
      <div><span>Best stock</span><strong className={pnlClass(s.best?.pnl ?? null)}>{s.best ? `${String(s.best.symbol).replace(/-EQ$/, '')} · ${signedMoney(s.best.pnl)}` : '—'}</strong><p>{s.best ? `Strategy ${s.best.strategy}` : 'No priced trade yet'}</p></div>
      <div><span>Worst stock</span><strong className={pnlClass(s.worst?.pnl ?? null)}>{s.worst ? `${String(s.worst.symbol).replace(/-EQ$/, '')} · ${signedMoney(s.worst.pnl)}` : '—'}</strong><p>{s.worst ? `Strategy ${s.worst.strategy}` : 'No priced trade yet'}</p></div>
    </div>
    {(s.per_strategy ?? []).length > 0 && <div className="results-by-strategy">{s.per_strategy.map(p => <span key={p.strategy}>S{p.strategy} · {p.fills} trade{p.fills === 1 ? '' : 's'} · <b className={pnlClass(p.pnl)}>{signedMoney(p.pnl)}</b></span>)}</div>}
    {rows.length === 0
      ? <p className="results-empty">No paper trades in this window.</p>
      : <div className="results-table-wrap"><table className="results-table"><thead><tr><th>Stock</th><th>Strategy</th><th>Opened</th><th>Entry</th><th>Last price</th><th>P&amp;L</th><th>Status</th></tr></thead><tbody>
        {rows.map(r => <tr key={r.entry_fill_id}>
          <td><strong>{String(r.symbol ?? '').replace(/-EQ$/, '')}</strong><small>{r.name ?? ''}</small></td>
          <td>S{r.strategy}<small>{names[r.strategy - 1] ?? ''}</small></td>
          <td>{shortDate(r.opened_at)}</td>
          <td>{money(r.entry_price)}</td>
          <td>{r.status === 'closed'
            ? <>{money(r.exit_price)}<small>closed {shortDate(r.closed_at)}</small></>
            : r.mark_price === null || r.mark_price === undefined
            ? <>—<small>no price recorded</small></>
            : <>{money(r.mark_price)}<small>as of {dateIST(r.mark_at)}</small></>}</td>
          <td className={pnlClass(r.pnl)}><strong>{signedMoney(r.pnl)}</strong>{r.status === 'open' && r.pnl !== null && <small>unrealised, as of {dateIST(r.mark_at)}</small>}</td>
          <td>{r.status === 'closed' ? 'Closed' : 'Open'}</td>
        </tr>)}
      </tbody></table></div>}
    <p className="results-note">P&amp;L as shown in the journal. Open P&amp;L is unrealised, as of the last recorded price. No prices are estimated. A missing price shows “—”.</p>
  </div>;
}
export default function Beginner({live,error,refreshKey}){const seenPositionsToken=useRef(null),seenHistoryToken=useRef(null);const status=todayStatus(live,error),[page,setPage]=useState(1),[positions,setPositions]=useState(null),[positionError,setPositionError]=useState(''),[historyBySymbol,setHistoryBySymbol]=useState({}),[historyError,setHistoryError]=useState(false);const total=live?.totals.openPositions??0;const hp=live?.cappedLedger?.headline_net_pnl_paise,headline=hp===null||hp===undefined?null:hp/100;
 useEffect(()=>{if(!live)return;const manual=takeManualRefresh(seenPositionsToken,refreshKey);const c=new AbortController();fetch(`/api/dashboard?view=positions&limit=12&page=${page}`+manualRefreshQuery(manual),manualFetchOptions(manual,{signal:c.signal})).then(async r=>{if(!r.ok)throw new Error('Open positions could not be loaded.');return r.json();}).then(d=>{setPositions(d);setPositionError('');}).catch(e=>{if(e.name!=='AbortError')setPositionError(e.message);});return()=>c.abort();},[page,refreshKey,live]);
 const symbolsKey=[...new Set((positions?.rows??[]).map(p=>p.symbol))].sort().join(',');
 useEffect(()=>{if(!symbolsKey)return;const manual=takeManualRefresh(seenHistoryToken,refreshKey);let active=true;loadHistoryBatch(symbolsKey.split(','),manual).then(rows=>{if(active){setHistoryBySymbol(rows);setHistoryError(false);}}).catch(()=>{if(active)setHistoryError(true);});return()=>{active=false;};},[symbolsKey,refreshKey]);
 return <div className="beginner journal-light"><div className="calm-intro"><span className="eyebrow">A LITTLE CLARITY, EVERY DAY</span><h1>Your swing-trading journal.</h1><p>Follow your paper trades, understand each setup, and let the market come to you.</p></div>
 <section id="today" className={`today-card ${status.tone}`}><div className="today-icon"><Activity size={27}/></div><div><span className="eyebrow">01 / TODAY’S STATUS</span><h2>{status.title}</h2><p>{status.text}</p>{live&&<small>Ledger checked {dateIST(live.readAt)}. {live.lastRuns[0]&&`Last engine check ${dateIST(live.lastRuns[0].at)}.`} A page refresh does not scan new candles.</small>}</div><Badge tone={status.tone}>{error?'Connection issue':!live?'Checking…':live.market.open?'Market open':'No rush'}</Badge></section>
 <section id="positions"><div className="calm-heading"><div><span className="eyebrow">02 / OPEN POSITIONS</span><h2>What you’re holding</h2><p>Separate paper positions for each stock and strategy. Prices are recorded marks, not guaranteed live quotes.</p></div>{live&&<Badge>{total} open</Badge>}</div>{positionError?<div className="notice amber">{positionError} Previously loaded positions may be outdated.</div>:null}{!live?<Empty title="Waiting for the paper ledger" text="Open positions cannot be confirmed while the connection is unavailable."/>:total===0?<div className="empty-position"><div className="leaf-circle"><Leaf size={32}/></div><h3>Room for the next good setup.</h3><p>No open paper positions. Waiting is part of swing trading — there is no need to invent a trade.</p></div>:<><div className="positions-grid">{(positions?.rows??[]).map(p=><PositionCard key={`${p.strategy}-${p.symbol}`} position={p} history={historyBySymbol[p.symbol]} historyError={historyError}/>)}</div>{!positions&&<p className="gentle-note">Reading open positions…</p>}<div className="position-pagination"><span>Up to 12 positions per page · all {positions?.total??total} available</span><button disabled={page<=1} onClick={()=>setPage(page-1)}>Previous</button><span>{page}</span><button disabled={!positions||page*12>=positions.total} onClick={()=>setPage(page+1)}>Next</button></div></> }{live?.demoTrades?.length>0&&<div className="demo-section"><div className="calm-heading"><div><span className="eyebrow">ISOLATED VISIBILITY TEST</span><h3>Manual demo — not a strategy position</h3><p>Stored in Turso, separate from the real paper ledger.</p></div><Badge tone="amber">Excluded from totals</Badge></div><div className="positions-grid">{live.demoTrades.map(t=><DemoCard key={t.id} trade={t}/>)}</div></div>}</section>
 <section id="top-picks"><TopPicksPanel refreshKey={refreshKey} /></section>
 <section id="results-2week"><Results2Week refreshKey={refreshKey} /></section>
 <section id="curve"><Panel title="Cumulative paper P&L" kicker="03 / YOUR PAPER CURVE" aside={<Badge>Not a funded equity curve</Badge>}><p className="curve-explainer">Cumulative paper profit or loss on the virtual {POLICY.master} capped ledger — not an equity value, not funded capital, and not an investment return. The headline net P&amp;L in the scorecard below is the capped-ledger figure after modeled costs.</p><PortfolioLine rows={live?.dailyHistory??[]}/><p className="gentle-note">Actual daily snapshots of realized + last-known unrealized P&L. Not a sum of daily totals. Missing observations stay missing; stale marks can affect the curve.</p></Panel></section>
 <section id="signals"><Panel title="Recent setups, simply explained" kicker="04 / RECENT SIGNALS" aside={<Badge>Latest 12</Badge>}>{live?<><SimpleSignals rows={live.recentSignals??[]}/>{live.demoTrades?.length>0&&<div className="demo-recent"><span className="eyebrow">MANUAL TEST RECORD · NOT A SIGNAL</span>{live.demoTrades.map(t=><div className="simple-signal" key={t.id}><div><strong>{t.symbol.replace(/-EQ$/,'')}</strong><small>{t.strategy_label} · BUY {t.qty} @ {money(t.entry_price)}</small></div><time>{dateIST(t.entry_at)}</time><Badge tone="amber">TEST · {t.status}</Badge></div>)}</div>}</>:<Empty title="Signals are not available yet" text="Reconnect to the paper ledger before checking for new setups."/>}<p className="gentle-note">Waiting means a paper order has not filled. Completed daily-candle signals become eligible next session; the engine needs a fresh Fyers quote during an approved market session.</p></Panel></section>
 <section id="performance"><div className="calm-heading"><div><span className="eyebrow">05 / THE SIMPLE SCORECARD</span><h2>Learn from the results.</h2><p>Paper results only. No historical backtests are mixed into these numbers.</p></div><ShieldCheck size={23}/></div><div className="simple-scorecard"><div><Wallet size={19}/><span>Headline paper P&L · capped master ledger</span><strong className={headline===null?'muted':headline<0?'negative':'positive'}>{headline===null?'Unavailable':money(headline)}</strong><p>Virtual {POLICY.master} master ledger ({POLICY.sleevesWord} {POLICY.sleeve} strategy sleeves) after modeled costs: sleeve cash plus last-known marks, minus starting capital.{live?.totals.staleMarks>0?' Some marks are stale.':''}{headline===null&&live?' A missing mark or fee record makes it unavailable, not zero.':''}</p><small className="gentle-note">Before costs, closed plus open: {money(live?.totals.total)}</small></div><div><TrendingUp size={19}/><span>Closed-trade win rate</span><strong>{!live?'Unavailable':live.closedStats?.winRate==null?'Not yet':number(live.closedStats.winRate)+'%'}</strong><p>{live?.closedStats?.count?`${live.closedStats.count} closed paper trades. The percentage that finished with a strictly positive profit.`:'This becomes meaningful after a paper position closes. No closed trades means no win rate — not a loss.'}</p></div><div><Clock3 size={19}/><span>Average time in a trade</span><strong>{!live?'Unavailable':live.closedStats?.averageHoldDays==null?'Not yet':number(live.closedStats.averageHoldDays,1)+' days'}</strong><p>Calendar days between matched paper buy and sell timestamps. Closed trades only; unmatched exits are omitted.{live?.closedStats?.matchedClosures>0?` Based on ${live.closedStats.matchedClosures} matched closures.`:''}</p></div></div><div className="calm-footnote"><ShieldCheck size={15}/>Paper only · new entries target {POLICY.target} in whole shares (9 Nov positions are legacy 1-share fills) · modeled costs · no real broker orders. Historical research figures are gross, survivorship-biased and not jointly tested.</div></section>
 </div>;}
