import {useState} from 'react';
import LedgerBrowser from './LedgerBrowser';
import {Link, stockHref} from './router';
import {paiseToInr, useAllPages, useDashboard, useStatic} from './data';
import {openRisk} from './ledger-stats';
import {ADAPTIVE_BOOK, TOP_PICKS_BOOK, bookFromSearch, strategiesFor, withBook} from './book';
import {evidenceRows} from './adaptive';
import {fmt, inr, istTime, pct, signedInr, strategyCode, strategyHue, strategyName, ticker, tone} from './format';
import {Blank, EvidenceToggle, Loading, Meter, Section, SortTable, Tag, Tile} from './ui';

function SleeveBoard({live}) {
  const capped = live.cappedLedger;
  const book = bookFromSearch(window.location.search);
  const topPicks = book === TOP_PICKS_BOOK;
  const adaptive = book === ADAPTIVE_BOOK;
  const perf = live.performance ?? [];
  const ids = strategiesFor(book, live);
  return <Section eyebrow="Capital sleeves" title={adaptive ? '17 strategy sleeves' : 'Seven strategy sleeves'}>
    <div className="ad-sleeves">{ids.map(id => {
      const s = capped?.sleeves?.[id], p = perf.find(r => Number(r.strategy) === id);
      const missing = adaptive && !s && !p;
      const used = s?.open_positions ?? p?.openPositions ?? 0, max = s?.slots_max ?? capped?.max_positions_per_sleeve ?? 0;
      return <article key={id} className="ad-sleeve" style={{'--ad-accent': strategyHue(id)}}>
        <header><span className="ad-sleeve-id">{strategyCode(id)}</span><h3>{strategyName(id)}</h3></header>
        <div className="ad-sleeve-row"><span>Slots</span><strong className={max && used > max ? 'ad-down' : ''}>{missing ? 'N/A' : `${used} / ${max || '—'}`}</strong></div>
        <Meter value={used} max={max} label={`${strategyName(id)} slots used`}/>
        <div className="ad-sleeve-row"><span>Equity</span><strong>{missing || s?.equity_paise === null || s?.equity_paise === undefined ? (adaptive ? 'N/A' : inr(paiseToInr(s?.equity_paise), 0)) : inr(paiseToInr(s.equity_paise), 0)}</strong></div>
        <div className="ad-sleeve-row"><span>Net P&amp;L</span><strong className={`ad-${tone(s?.net_pnl_paise)}`}>{missing || (adaptive && (s?.net_pnl_paise === null || s?.net_pnl_paise === undefined)) ? 'N/A' : signedInr(paiseToInr(s?.net_pnl_paise))}</strong></div>
        <div className="ad-sleeve-row"><span>Closed · win</span><strong>{missing ? 'N/A' : `${p?.closedTrades ?? 0} · ${pct(p?.winRate)}`}</strong></div>
        {missing && <Tag tone="neutral">N/A — no sleeve row yet</Tag>}
        {adaptive && !missing && <Tag tone="neutral">{id >= 200 ? 'replay only' : 'shadow only'}</Tag>}
        {max > 0 && used > max && <Tag tone="bad">Over slot limit — no new buys</Tag>}
      </article>;
    })}</div>
    {topPicks && !capped && <p className="ad-muted ad-fine">Sleeve equity and net P&amp;L: not applicable to filtered subset.</p>}
    {adaptive && <p className="ad-muted ad-fine">Adaptive sleeves are shadow/replay research only, never orders. A missing sleeve row is explicit N/A, never a blank or a zero.</p>}
  </Section>;
}

// Adaptive evidence (J6, aligned 19 Dec): Replay vs Live-shadow, one
// kind at a time, labelled and never summed. Switching refetches
// view=overview&book=adaptive&evidence=<kind>; payload evidence is a
// string and metrics live in performance[] (Senior adaptive-analytics).
function AdaptiveEvidence({live}) {
  const [kind, setKind] = useState('live_shadow');
  const catalogue = useStatic('/data/adaptive-candidates.json');
  const read = useDashboard({view: 'overview', book: 'adaptive', evidence: kind});
  const payload = read.data ?? (kind === 'live_shadow' ? live : null);
  const rows = evidenceRows(catalogue.data, payload, kind);
  const na = <span className="ad-muted">N/A</span>;
  return <Section eyebrow="Adaptive evidence" title="Shadow and replay evidence">
    <EvidenceToggle value={kind} onChange={setKind}/>
    <SortTable caption="adaptive evidence by strategy" rows={rows} rowKey={r => r.id} pageSize={rows.length} columns={[
      {key: 'id', title: 'Strategy', render: (v, r) => <span><strong>{strategyCode(v)}</strong> · {r.name}</span>},
      {key: 'trades', title: 'Closed trades', align: 'right', render: v => v === null || v === undefined ? na : fmt(v, 0)},
      {key: 'winRate', title: 'Win rate', align: 'right', render: v => v === null || v === undefined ? na : pct(v)},
      {key: 'netPnlPaise', title: 'Net P&L', align: 'right', render: v => v === null || v === undefined ? na : signedInr(v / 100)},
      {key: 'equityPaise', title: 'Equity', align: 'right', render: v => v === null || v === undefined ? na : inr(v / 100, 0)},
      {key: 'missingReason', title: 'Why N/A', render: (v, r) => v ? <span className="ad-muted ad-fine">{v}</span> : <span className="ad-muted ad-fine">{r.tradeDate ?? ''}</span>},
      {key: 'status', title: 'Status', render: v => <Tag tone="neutral">{v === 'replay_only' ? 'replay only' : 'shadow only'}</Tag>},
    ]}/>
  </Section>;
}

export default function PaperDesk({overview, refreshKey}) {
  const positionsRead = useAllPages({view: 'positions'}, refreshKey);
  const live = overview.data;
  const [ledgerView, setLedgerView] = useState('positions');
  const openLedger = v => { setLedgerView(v); document.getElementById('ad-ledger')?.scrollIntoView?.({behavior: 'smooth', block: 'start'}); };
  if (!live) return overview.loading ? <Loading label="Reading the paper ledger…"/> : <Blank title="Live ledger unavailable" text="The paper ledger could not be read. Nothing is shown rather than placeholder numbers."/>;
  const t = live.totals ?? {}, c = live.cappedLedger;
  const book = bookFromSearch(window.location.search);
  const adaptive = book === ADAPTIVE_BOOK;
  const subsetNa = (book === TOP_PICKS_BOOK || adaptive) && !c;
  const net = paiseToInr(c?.headline_net_pnl_paise);
  // No live.positions fallback (capped at 20, no exit_plan): a failed or
  // pending positions read shows Unavailable / Loading…, never ₹0 risk.
  const positionsState = positionsRead.error ? 'Unavailable' : !positionsRead.data ? 'Loading…' : null;
  const risk = openRisk(positionsRead.data?.rows ?? []);
  return <div className="ad-screen">
    <div className="ad-hero">
      <div><span className="ad-eyebrow">Paper desk · {live.day} IST</span><h1>What the engine is holding right now</h1>
        <p>{adaptive ? 'Research only: shadow/replay results, never orders. This desk is read-only — there is no order ticket and no broker connection.' : 'Orders are placed only by the scheduled paper engine. This desk is read-only — there is no order ticket and no broker connection.'}</p></div>
      <div className="ad-hero-figure"><span>Capped-ledger net P&amp;L</span><strong className={`ad-${tone(net)}`}>{subsetNa ? 'N/A' : signedInr(net)}</strong>
        <small>{subsetNa ? (adaptive ? 'N/A — no adaptive capped ledger read yet' : 'Not applicable to filtered subset') : c?.capital_return_pct !== null && c?.capital_return_pct !== undefined ? `${pct(c.capital_return_pct, Math.abs(c.capital_return_pct) < 0.01 ? 4 : 2, true)} of ${inr(paiseToInr(c.master_capital_paise), 0)} paper capital` : c?.marks_missing ? 'Unavailable: some marks or fee rows are missing' : 'Unavailable'}</small></div>
    </div>
    <div className="ad-tiles">
      <Tile label="Equity (capped book)" value={subsetNa ? 'N/A' : inr(paiseToInr(c?.equity_paise), 0)} hint={subsetNa ? (adaptive ? 'N/A — no adaptive capped ledger read yet' : 'Not applicable to Top Picks (filtered subset)') : `Cash ${inr(paiseToInr(c?.cash_paise), 0)}`}/>
      <Tile label="Open positions" value={adaptive && t.openPositions === undefined ? 'N/A' : fmt(t.openPositions, 0)} hint={`${t.staleMarks ?? 0} stale · ${t.missingMarks ?? 0} missing marks`} tone={t.staleMarks ? 'warn' : 'flat'}/>
      <Tile label="Unrealized (gross)" value={adaptive && (t.unrealized === null || t.unrealized === undefined) ? 'N/A' : signedInr(t.unrealized)} tone={tone(t.unrealized)} hint="Before charges, from last marks"/>
      <Tile label="Realized (gross)" value={adaptive && (t.realized === null || t.realized === undefined) ? 'N/A' : signedInr(t.realized)} tone={tone(t.realized)} hint={`${t.closedTrades} closed trades, before charges`}/>
      <Tile label="Open risk to stop / rule level" value={positionsState ?? inr(risk.riskToStop)} tone={positionsState || risk.unpriced ? 'warn' : 'flat'} hint={positionsState ? 'Open-positions read ' + (positionsRead.error ? 'failed' : 'pending') : risk.positions === 0 ? 'No open positions' : `${risk.priced} of ${risk.positions} positions priced${risk.unpriced ? ` · ${risk.unpriced} without a downside stop level (${inr(risk.unpricedValue, 0)} deployed, not counted as 0)` : ''}${positionsRead.data && !positionsRead.data.complete ? ' · partial read' : ''}`}/>
      <Tile label="Today’s fills" value={fmt(t.todayFills, 0)} hint={`${t.filledOrders} fills all-time`}/>
      <Tile label="Pending signals" value={fmt(t.pendingSignals, 0)} hint={`${live.signalsToday ?? 0} detected today`}/>
    </div>
    <SleeveBoard live={live}/>
    {adaptive && <AdaptiveEvidence live={live}/>}
    <div className="ad-split">
      <Section eyebrow="Latest activity" title="Recent fills">
        {live.recentFills?.length ? <ul className="ad-feed">{live.recentFills.map(f => <li key={f.id}>
          <Tag tone={f.side === 'BUY' ? 'good' : 'bad'}>{f.side}</Tag>
          <div><Link className="ad-sym" href={withBook(stockHref(f.symbol), book)}>{ticker(f.symbol)}</Link><small>{strategyName(f.strategy)} · {f.qty} @ {inr(f.price)}</small></div>
          <time>{istTime(f.filled_at)}</time></li>)}</ul> : <Blank title="No fills yet"/>}
        {live.recentFills?.length > 0 && <div className="ad-pager wide"><span>Latest {live.recentFills.length} of {t.filledOrders} fills</span><div><button onClick={() => openLedger('fills')}>Open all {t.filledOrders} fills</button></div></div>}
      </Section>
      <Section eyebrow="Engine" title="Recent engine runs">
        {live.lastRuns?.length ? <ul className="ad-feed">{live.lastRuns.map((r, i) => <li key={i}>
          <Tag tone={['ok', 'success'].includes(r.status) ? 'good' : r.status === 'failed' ? 'bad' : 'neutral'}>{r.status}</Tag><div><strong>{r.kind}</strong></div><time>{istTime(r.at)}</time></li>)}</ul> : <Blank title="No engine runs recorded"/>}
        <div className="ad-pager wide"><span>Latest {live.lastRuns?.length ?? 0} runs (mostly 5-minute monitor checks)</span><div><button onClick={() => openLedger('runs')}>Browse all runs</button></div></div>
      </Section>
    </div>
    <LedgerBrowser overview={live} refreshKey={refreshKey} view={ledgerView} onView={setLedgerView}/>
    {live.demoTrades?.length > 0 && <Section eyebrow="Isolated test record" title="Manual demo — excluded from every total" className="ad-demo">
      <p className="ad-muted">Stored separately in the {`paper_demo_v1`} namespace. It is not a strategy position and is never counted in P&amp;L or performance.</p>
      <ul className="ad-feed">{live.demoTrades.map(d => <li key={d.id}><Tag tone="warn">DEMO</Tag><div><strong>{ticker(d.symbol)}</strong><small>{d.strategy_label} · {d.side} {d.qty} @ {inr(d.entry_price)} · {d.status}</small></div><time>{istTime(d.entry_at)}</time></li>)}</ul>
    </Section>}
  </div>;
}
