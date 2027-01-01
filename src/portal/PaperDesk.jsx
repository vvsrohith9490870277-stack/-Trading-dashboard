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
  // Adaptive sleeves read live_paper payload (E).
  const book = bookFromSearch(window.location.search);
  const topPicks = book === TOP_PICKS_BOOK;
  const adaptive = book === ADAPTIVE_BOOK;
  const perf = live.performance ?? [];
  const ids = strategiesFor(book, live);
  return <Section eyebrow="Capital sleeves" title={adaptive ? '17 strategy sleeves' : 'Seven strategy sleeves'}>
    <div className="ad-sleeves">{ids.map(id => {
      const s = capped?.sleeves?.[id], p = perf.find(r => Number(r.strategy) === id);
      const missing = adaptive && (!p || (!(p.openPositions > 0) && !(p.closedTrades > 0) && (p.equityPaise === null || p.equityPaise === undefined)));
      const used = s?.open_positions ?? p?.openPositions ?? 0, max = s?.slots_max ?? capped?.max_positions_per_sleeve ?? 0;
      const equityPaise = s?.equity_paise ?? p?.equityPaise ?? null;
      const netPaise = s?.net_pnl_paise ?? p?.netPnlPaise ?? (p?.realized !== null && p?.realized !== undefined ? Math.round(p.realized * 100) : null);
      return <article key={id} className="ad-sleeve" style={{'--ad-accent': strategyHue(id)}}>
        <header><span className="ad-sleeve-id">{strategyCode(id)}</span><h3>{strategyName(id)}</h3></header>
        <div className="ad-sleeve-row"><span>{adaptive ? 'Open positions' : 'Slots'}</span><strong className={max && used > max ? 'ad-down' : ''}>{missing ? 'N/A' : adaptive && !max ? `${used}` : `${used} / ${max || '—'}`}</strong></div>
        <Meter value={used} max={max} label={`${strategyName(id)} slots used`}/>
        <div className="ad-sleeve-row"><span>Equity</span><strong>{missing || equityPaise === null || equityPaise === undefined ? (adaptive ? 'N/A' : '—') : inr(paiseToInr(equityPaise), 0)}</strong></div>
        <div className="ad-sleeve-row"><span>Net P&amp;L</span><strong className={`ad-${tone(netPaise)}`}>{missing || netPaise === null || netPaise === undefined ? (adaptive ? 'N/A' : '—') : signedInr(paiseToInr(netPaise))}</strong></div>
        <div className="ad-sleeve-row"><span>Closed · win</span><strong>{missing ? 'N/A' : `${p?.closedTrades ?? 0} · ${pct(p?.winRate)}`}</strong></div>
        {missing && <Tag tone="neutral">{id >= 200 ? 'replay only — no live paper fill' : 'No live paper fill yet'}</Tag>}
        {adaptive && !missing && <Tag tone="neutral">{id >= 200 ? 'replay only' : 'live paper (simulated)'}</Tag>}
        {max > 0 && used > max && <Tag tone="bad">Over slot limit — no new buys</Tag>}
      </article>;
    })}</div>
    {topPicks && !capped && <p className="ad-muted ad-fine">Sleeve equity and net P&amp;L: not applicable to filtered subset.</p>}
    {adaptive && <p className="ad-muted ad-fine">Adaptive sleeves show simulated Live paper fills only, never orders and never summed with shadow/replay. Equity is N/A until a paper equity snapshot exists, never invented.</p>}
  </Section>;
}

// Adaptive evidence (J6, aligned 19 Dec; live paper 23 Dec): live
// paper (simulated adaptive_paper_v1 fills) vs replay vs live-shadow,
// one kind at a time, labelled and never summed. Switching refetches
// view=overview&book=adaptive&evidence=<kind>; payload evidence is a
// string and metrics live in performance[] (Senior adaptive-analytics).
// Live-paper open fills ride payload.positions / recentFills.
function AdaptiveEvidence({live}) {
  // Default Live paper (26 Dec): simulated fills are what VVS checks
  // first; empty shadow must not hide them. Shadow/replay stay one tap
  // away in the toggle, never summed.
  const [kind, setKind] = useState('live_paper');
  const catalogue = useStatic('/data/adaptive-candidates.json');
  const read = useDashboard({view: 'overview', book: 'adaptive', evidence: kind});
  const payload = read.data ?? (kind === 'live_shadow' ? live : null);
  const rows = evidenceRows(catalogue.data, payload, kind);
  const na = <span className="ad-muted">N/A</span>;
  const paperFills = kind === 'live_paper' ? (payload?.positions ?? []) : [];
  return <Section eyebrow="Adaptive evidence" title="Live paper, shadow and replay evidence">
    <EvidenceToggle value={kind} onChange={setKind}/>
    {kind === 'live_paper' && (paperFills.length
      ? <ul className="ad-feed" aria-label="Adaptive paper fills">{paperFills.map((f, i) => <li key={`${f.strategy}-${f.symbol}-${i}`}>
          <Tag tone="good">PAPER BUY</Tag>
          <div><span className="ad-sym">{ticker(f.symbol)}</span><small>{strategyCode(f.strategy)} · {strategyName(f.strategy)} · {f.qty} @ {inr(f.entry_price)} · entry {f.entry_at}{f.mark_price !== null && f.mark_price !== undefined ? ` · daily close ${inr(f.mark_price)} on ${f.mark_date ?? '—'} (not a live price) · unrealized ${signedInr(f.unrealized_pnl)}` : ' · daily close unavailable'}</small></div>
        </li>)}</ul>
      : <p className="ad-muted" role="note">{payload?.emptyReason ?? 'No adaptive paper fills yet — the simulated paper book holds no open fills.'}</p>)}
    <SortTable caption="adaptive evidence by strategy" rows={rows} rowKey={r => r.id} pageSize={rows.length} columns={[
      {key: 'id', title: 'Strategy', render: (v, r) => <span><strong>{strategyCode(v)}</strong> · {r.name}</span>},
      {key: 'openPositions', title: 'Open positions', align: 'right', render: v => v === null || v === undefined ? na : fmt(v, 0)},
      {key: 'trades', title: 'Closed trades', align: 'right', render: v => v === null || v === undefined ? na : fmt(v, 0)},
      {key: 'winRate', title: 'Win rate', align: 'right', render: v => v === null || v === undefined ? na : pct(v)},
      {key: 'netPnlPaise', title: 'Net P&L', align: 'right', render: v => v === null || v === undefined ? na : signedInr(v / 100)},
      {key: 'equityPaise', title: 'Equity', align: 'right', render: v => v === null || v === undefined ? na : inr(v / 100, 0)},
      {key: 'missingReason', title: 'Why N/A', render: (v, r) => v ? <span className="ad-muted ad-fine">{v}</span> : <span className="ad-muted ad-fine">{r.tradeDate ?? ''}</span>},
      {key: 'status', title: 'Status', render: v => <Tag tone="neutral">{v === 'replay_only' ? 'replay only' : kind === 'live_paper' ? 'live paper (simulated)' : 'shadow only'}</Tag>},
    ]}/>
  </Section>;
}

export default function PaperDesk({overview, refreshKey}) {
  const book0 = bookFromSearch(window.location.search);
  const adaptive0 = book0 === ADAPTIVE_BOOK;
  // E: adaptive hero/tiles/sleeves read live_paper, not empty shadow.
  // Same query AdaptiveEvidence defaults to, so requests coalesce.
  const paperRead = useDashboard({view: 'overview', book: 'adaptive', evidence: 'live_paper'}, refreshKey, adaptive0);
  const positionsRead = useAllPages({view: 'positions'}, refreshKey);
  const live = overview.data;
  const [ledgerView, setLedgerView] = useState('positions');
  const openLedger = v => { setLedgerView(v); document.getElementById('ad-ledger')?.scrollIntoView?.({behavior: 'smooth', block: 'start'}); };
  if (!live) return overview.loading ? <Loading label="Reading the paper ledger…"/> : <Blank title="Live ledger unavailable" text="The paper ledger could not be read. Nothing is shown rather than placeholder numbers."/>;
  const book = book0;
  const adaptive = adaptive0;
  const paper = adaptive ? paperRead.data : null;
  const heroLive = adaptive ? paper : live;
  const t = heroLive?.totals ?? {}, c = live.cappedLedger;
  const subsetNa = book === TOP_PICKS_BOOK && !c;
  const paperMeta = paper?.shadow ?? null;
  const paperEmpty = adaptive && (!paper || paperMeta?.shadowStatus === 'empty' || paper.shadowStatus === 'empty'
    || ((t.openPositions ?? 0) === 0 && (t.closedTrades ?? 0) === 0 && !(paper.positions?.length)));
  const paperEquity = paperMeta?.equity ?? t.equity ?? null;
  const net = adaptive ? (paperEmpty ? null : t.realized ?? null) : paiseToInr(c?.headline_net_pnl_paise);
  // No live.positions fallback (capped at 20, no exit_plan): a failed or
  // pending positions read shows Unavailable / Loading…, never ₹0 risk.
  const positionsState = positionsRead.error ? 'Unavailable' : !positionsRead.data ? 'Loading…' : null;
  const risk = openRisk(positionsRead.data?.rows ?? []);
  return <div className="ad-screen">
    <div className="ad-hero">
      <div><span className="ad-eyebrow">Paper desk · {live.day} IST</span><h1>What the engine is holding right now</h1>
        <p>{adaptive ? 'Simulated Live paper fills first; shadow/replay evidence below, never summed and never orders. This desk is read-only — there is no order ticket and no broker connection.' : 'Orders are placed only by the scheduled paper engine. This desk is read-only — there is no order ticket and no broker connection.'}</p></div>
      <div className="ad-hero-figure"><span>{adaptive ? 'Live paper net P&L (realized, simulated)' : 'Capped-ledger net P&L'}</span><strong className={`ad-${tone(net)}`}>{subsetNa ? 'N/A' : adaptive && !paper ? (paperRead.loading ? 'Loading…' : 'Unavailable') : paperEmpty ? 'No live paper fills yet' : signedInr(net)}</strong>
        <small>{subsetNa ? 'Not applicable to filtered subset' : adaptive ? (!paper ? 'Live paper read unavailable — shadow figures are not substituted.' : paperEmpty ? (paperMeta?.emptyReason ?? paper.emptyReason ?? 'No adaptive paper fills yet.') : `Live paper equity ${paperEquity === null || paperEquity === undefined ? 'N/A' : inr(paperEquity, 0)}${paperMeta?.latest_trade_date ? ` · latest ${paperMeta.latest_trade_date}` : ''} · ${t.openPositions ?? paper.positions?.length ?? 0} open`) : c?.capital_return_pct !== null && c?.capital_return_pct !== undefined ? `${pct(c.capital_return_pct, Math.abs(c.capital_return_pct) < 0.01 ? 4 : 2, true)} of ${inr(paiseToInr(c.master_capital_paise), 0)} paper capital` : c?.marks_missing ? 'Unavailable: some marks or fee rows are missing' : 'Unavailable'}</small></div>
    </div>
    {adaptive && <p className="ad-muted" role="note">Hero, tiles and sleeves show simulated Live paper only. Live shadow and replay stay in Adaptive evidence below, never summed; paper equity stays N/A until a paper equity snapshot exists.</p>}
    <div className="ad-tiles">
      <Tile label={adaptive ? 'Live paper equity' : 'Equity (capped book)'} value={subsetNa || paperEmpty || (adaptive && (paperEquity === null || paperEquity === undefined)) ? 'N/A' : adaptive ? inr(paperEquity, 0) : inr(paiseToInr(c?.equity_paise), 0)} hint={subsetNa ? 'Not applicable to Top Picks (filtered subset)' : adaptive ? (paperEmpty ? 'No live paper equity snapshot yet' : `Latest live paper equity${paperMeta?.latest_trade_date ? ` · ${paperMeta.latest_trade_date}` : ''}`) : `Cash ${inr(paiseToInr(c?.cash_paise), 0)}`}/>
      <Tile label="Open positions" value={paperEmpty || (adaptive && t.openPositions === undefined) ? 'N/A' : fmt(adaptive ? (t.openPositions ?? paper?.positions?.length) : t.openPositions, 0)} hint={`${t.staleMarks ?? 0} stale · ${t.missingMarks ?? 0} missing marks`} tone={t.staleMarks ? 'warn' : 'flat'}/>
      <Tile label="Unrealized (gross)" value={adaptive && (t.unrealized === null || t.unrealized === undefined) ? 'N/A' : signedInr(t.unrealized)} tone={tone(t.unrealized)} hint="Before charges, from last marks"/>
      <Tile label="Realized (gross)" value={paperEmpty || (adaptive && (t.realized === null || t.realized === undefined)) ? 'N/A' : signedInr(t.realized)} tone={tone(t.realized)} hint={`${t.closedTrades} closed trades, before charges`}/>
      <Tile label="Open risk to stop / rule level" value={adaptive ? 'N/A' : positionsState ?? inr(risk.riskToStop)} tone={adaptive || positionsState || risk.unpriced ? 'warn' : 'flat'} hint={adaptive ? 'Live paper fills carry no book stop-risk total here' : positionsState ? 'Open-positions read ' + (positionsRead.error ? 'failed' : 'pending') : risk.positions === 0 ? 'No open positions' : `${risk.priced} of ${risk.positions} positions priced${risk.unpriced ? ` · ${risk.unpriced} without a downside stop level (${inr(risk.unpricedValue, 0)} deployed, not counted as 0)` : ''}${positionsRead.data && !positionsRead.data.complete ? ' · partial read' : ''}`}/>
      <Tile label="Today’s fills" value={adaptive && paperEmpty ? 'N/A' : fmt(t.todayFills, 0)} hint={adaptive ? 'Simulated live paper fills today' : `${t.filledOrders} fills all-time`}/>
      <Tile label="Pending signals" value={adaptive ? 'N/A' : fmt(t.pendingSignals, 0)} hint={adaptive ? 'Live paper book has no pending signals' : `${live.signalsToday ?? 0} detected today`}/>
    </div>
    <SleeveBoard live={adaptive ? (paper ?? {...live, performance: [], shadowStatus: 'empty', shadow: {shadowStatus: 'empty'}}) : live}/>
    {adaptive && <AdaptiveEvidence live={live}/>}
    <div className="ad-split">
      <Section eyebrow="Latest activity" title="Recent fills">
        {(heroLive?.recentFills?.length ? heroLive.recentFills : adaptive ? (paper?.positions ?? []).map(f => ({id: `${f.strategy}-${f.symbol}`, side: 'BUY', symbol: f.symbol, strategy: f.strategy, qty: f.qty, price: f.entry_price, filled_at: f.entry_at})) : []).length ? <ul className="ad-feed">{(heroLive?.recentFills?.length ? heroLive.recentFills : adaptive ? (paper?.positions ?? []).map(f => ({id: `${f.strategy}-${f.symbol}`, side: 'BUY', symbol: f.symbol, strategy: f.strategy, qty: f.qty, price: f.entry_price, filled_at: f.entry_at})) : []).map(f => <li key={f.id}>
          <Tag tone={f.side === 'BUY' ? 'good' : 'bad'}>{f.side}</Tag>
          <div><Link className="ad-sym" href={withBook(stockHref(f.symbol), book)}>{ticker(f.symbol)}</Link><small>{strategyName(f.strategy)} · {f.qty} @ {inr(f.price)}</small></div>
          <time>{istTime(f.filled_at)}</time></li>)}</ul> : <Blank title="No fills yet"/>}
        {!adaptive && live.recentFills?.length > 0 && <div className="ad-pager wide"><span>Latest {live.recentFills.length} of {t.filledOrders} fills</span><div><button onClick={() => openLedger('fills')}>Open all {t.filledOrders} fills</button></div></div>}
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
