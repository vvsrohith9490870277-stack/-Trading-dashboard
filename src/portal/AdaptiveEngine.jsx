// Adaptive Engine screen: the frozen seven (paper_v2, not in the
// adaptive book) vs the 17 adaptive strategies (C101-C109 shadow +
// A1-A8 replay-only).
// Read-only. Nothing here promotes, demotes, spawns or trades anything.
// Data provenance, stated on the screen itself:
//   - Main 7: public/data/historical.json (saved research export, as of 2026-11-06).
//     Win rate, mean gross return and closed trades come from each strategy's
//     `metrics`. The export has no average holding period, so that cell is
//     "not available" for the main 7, never estimated from the top/bottom lists.
//   - Candidates C101-C109 + A1-A8: public/data/adaptive-candidates.json
//     (J5 registry_summary facts) for names/sources; live-shadow numbers
//     from the shadow tables (adaptive_candidate_daily /
//     adaptive_candidate_trades, namespace adaptive_v1) and replay
//     numbers from view=analytics&book=adaptive&evidence=<kind>
//     via the cached analytics view pinned to paper_v2/adaptive (never
//     the active book). Evidence kinds are never summed. When the live
//     shadow tables are
//     empty or unavailable the screen shows "not available yet" — never the
//     synthetic 21 Nov 2026 fixture numbers. Promotion machinery is labelled
//     "not yet evaluated on live data" until live data can judge it (JM-30).
import {useEffect, useState} from 'react';
import {useStatic} from './data';
import {fmt, inr, pct, signedInr, strategyCode, strategyHue, strategyName} from './format';
import {Blank, Callout, EvidenceToggle, KeyValues, Loading, Section, SortTable, Tag, Tile} from './ui';
import {Columns, Lines, MonthGrid} from './charts';
import {adaptiveHealth, evidenceLabel, evidenceRows, fullMonths, mainAnalyticsRows, mainHealth, MAIN_IDS, CANDIDATE_IDS, NOT_AVAILABLE, NOT_AVAILABLE_YET, PROMOTION_NOT_EVALUATED, promotionLabel, PROPOSED_PROMOTION, shadowState} from './adaptive';

const na = <span className="ad-muted">{NOT_AVAILABLE}</span>;
const naCell = <span className="ad-muted">N/A</span>;

function HealthList({health}) {
  if (!health?.available) return <Blank title="Not available" text="The data file for this engine did not load, so its filters cannot be checked."/>;
  return <ul className="ad-outages">{health.checks.map(c => <li key={c.label} className="ad-outage-row">
    <span>{c.label}</span>
    <span className="ad-muted ad-fine">{c.value}</span>
    <Tag tone={c.ok ? 'good' : 'warn'}>{c.ok ? 'ok' : 'check'}</Tag>
  </li>)}</ul>;
}

// Analytics is pinned to the paper_v2/adaptive read (no book param),
// never the active book: useDashboard would append book=top_picks /
// paper_v1 / adaptive and the shadow block would vanish or change
// meaning. The adaptive shadow tables are book-independent research.
function usePinnedAnalytics(refreshKey = 0, url = '/api/dashboard?view=analytics') {
  const [state, setState] = useState({data: null, error: '', loading: true});
  useEffect(() => {
    const c = new AbortController();
    setState(st => ({...st, loading: true, error: ''}));
    fetch(url, {signal: c.signal})
      .then(async r => {
        const d = await r.json();
        if (!r.ok || d.available === false) throw new Error(d.error?.message ?? d.message ?? 'This read is unavailable.');
        return d;
      })
      .then(data => setState({data, error: '', loading: false}))
      .catch(e => { if (e.name !== 'AbortError') setState(st => ({data: st.data, error: e.message, loading: false})); });
    return () => c.abort();
  }, [refreshKey, url]);
  return state;
}

export default function AdaptiveEngine({refreshKey = 0} = {}) {
  const history = useStatic('/data/historical.json');
  const catalogue = useStatic('/data/adaptive-candidates.json');
  // Live shadow rows ride the cached analytics view (10-minute TTL),
  // pinned to paper_v2/adaptive (see usePinnedAnalytics). The server
  // shadow queries are still LIMIT 9 (Senior-owned); this screen is
  // registry-driven for all 17 and shows explicit N/A for any row the
  // read does not return, including replay-only A1-A8 live-shadow.
  const analytics = usePinnedAnalytics(refreshKey);
  const shadow = analytics.data?.adaptive?.shadow_candidates ?? null;
  const [trendId, setTrendId] = useState(1);
  const [evidenceKind, setEvidenceKind] = useState('live_shadow');
  // Candidate metrics: Senior adaptive analytics, evidence string +
  // strategies[]; switching kind refetches with evidence= param.
  const adaptiveRead = usePinnedAnalytics(refreshKey, `/api/dashboard?view=analytics&book=adaptive&evidence=${evidenceKind}`);

  if (history.error) return <Callout tone="error">{history.error}</Callout>;
  if (!history.data) return <Loading label="Loading saved runs…"/>;
  const mains = mainAnalyticsRows(history.data);
  const cands = evidenceRows(catalogue.data, adaptiveRead.data, evidenceKind);
  const aHealth = adaptiveHealth(shadow, catalogue.data);
  const mHealth = mainHealth(history.data);
  const liveState = shadowState(shadow);

  return <div className="ad-screen">
    <div className="ad-hero"><div><span className="ad-eyebrow">Adaptive engine · shadow + replay</span><h1>Adaptive Engine</h1>
      <p>The frozen seven run the live paper book and are not in the adaptive book. Candidates C101–C109 watch from the side (live shadow) and A1–A8 are replay-only; none of the 17 ever trades or places orders. Replay and live-shadow evidence are shown one kind at a time and never summed. No promotion or demotion happens here; promotion is {PROMOTION_NOT_EVALUATED}.</p></div>
      <div className="ad-hero-figure"><span>Latest live shadow date</span><strong>{aHealth.latestTradeDate ?? 'N/A'}</strong>
        <small>{liveState === 'live' ? `Live shadow rows as of ${aHealth.latestTradeDate}` : NOT_AVAILABLE_YET}</small></div>
    </div>
    <div className="ad-tiles">
      <Tile label="Adaptive candidates" value={String(cands.length)} hint="C101–C109 shadow + A1–A8 replay-only"/>
      <Tile label="Main strategies" value="7" hint="Frozen · run paper_v2, not in adaptive book"/>
      <Tile label="Forward shadow days" value={aHealth.daysObserved === undefined ? 'N/A' : String(aHealth.daysObserved)} hint={aHealth.available ? 'Observed live shadow, not replay' : NOT_AVAILABLE_YET}/>
      <Tile label="Shadow candidates with a live row" value={`${cands.filter(c => c.live).length} / 9`} hint="A1–A8 live-shadow is N/A (replay-only)"/>
      <Tile label="Evidence shown" value={evidenceLabel(evidenceKind)} hint="One kind at a time, never summed"/>
      <Tile label="Research export" value={history.data.asOf ?? 'N/A'} hint={`${history.data.coverage?.current ?? '?'} of ${history.data.coverage?.universe ?? '?'} symbols current`}/>
    </div>

    <Section eyebrow="Are the filters working?" title="Filter health">
      <div className="ad-split">
        <div><h3 className="ad-sub">Adaptive engine</h3>
          {analytics.error
            ? <Callout tone="warn" title="Live shadow read unavailable.">{analytics.error} Candidate metrics below are therefore “{NOT_AVAILABLE_YET}”.</Callout>
            : <HealthList health={aHealth}/>}
          {aHealth.available && <p className="ad-muted ad-fine">Live shadow: {aHealth.daysObserved} days observed{liveState === 'live' ? `, latest ${aHealth.latestTradeDate}` : ' — nothing has been observed live yet'}. Minimum trades for a sufficient sample: {aHealth.minTrades}. Promotion: {PROMOTION_NOT_EVALUATED}.</p>}
        </div>
        <div><h3 className="ad-sub">Main engine</h3><HealthList health={mHealth}/>
          {mHealth.available && <p className="ad-muted ad-fine">Coverage: {mHealth.coverage.current} current, {mHealth.coverage.missing} missing, {mHealth.coverage.stale} stale of {mHealth.coverage.universe}. {mHealth.verificationCount} of 7 strategies verified; {mHealth.caveatCount} caveats recorded in the export.</p>}
        </div>
      </div>
    </Section>

    <Section eyebrow="17 candidates · C101–C109 shadow + A1–A8 replay-only" title="Adaptive candidates">
      <EvidenceToggle value={evidenceKind} onChange={setEvidenceKind}/>
      {evidenceKind === 'live_paper'
        ? <p className="ad-muted">Live paper evidence only: simulated fills from the adaptive paper book (adaptive_paper_v1), otherwise explicit N/A. A1–A8 are replay-only and hold no live paper fills until a promotion policy decision. Paper figures are never summed with shadow or replay figures, and never touch Paper V2.</p>
        : evidenceKind === 'replay'
        ? <p className="ad-muted">Replay evidence only: historical simulation rows from the adaptive analytics read, otherwise explicit N/A. Replay figures are never summed with live-shadow figures.</p>
        : liveState === 'live'
        ? <p className="ad-muted">Live shadow rows as of {aHealth.latestTradeDate}, read from the live shadow tables. Simulated shadow equity and closed trades only; candidates never trade the paper book. A1–A8 are replay-only, so their live-shadow cells are N/A.</p>
        : <p className="ad-muted">Live shadow results are “{NOT_AVAILABLE_YET}”: the live shadow tables hold no candidate rows yet, so every live metric below is N/A (“{NOT_AVAILABLE_YET}”). No synthetic or fixture numbers are shown instead.</p>}
      <SortTable caption="adaptive candidates, evidence metrics" rows={cands} rowKey={r => r.id} pageSize={cands.length} columns={[
        {key: 'id', title: 'Candidate', render: (v, r) => <span><strong>{strategyCode(v)}</strong> · {r.name}</span>},
        {key: 'openPositions', title: 'Open positions', align: 'right', render: v => v === null || v === undefined ? naCell : fmt(v, 0)},
        {key: 'trades', title: 'Closed trades', align: 'right', render: v => v === null || v === undefined ? naCell : fmt(v, 0)},
        {key: 'winRate', title: 'Win rate', align: 'right', render: v => v === null || v === undefined ? naCell : pct(v)},
        {key: 'netPnlPaise', title: 'Net shadow P&L', align: 'right', render: v => v === null || v === undefined ? naCell : signedInr(v / 100, 0)},
        {key: 'equityPaise', title: 'Shadow equity', align: 'right', render: v => v === null || v === undefined ? naCell : inr(v / 100, 0)},
        {key: 'missingReason', title: 'Why N/A', render: (v, r) => v ? <span className="ad-muted ad-fine">{v}</span> : <span className="ad-muted ad-fine">live row {r.tradeDate ?? ''}</span>},
        {key: 'promotion', title: 'Promotion', render: (v, r) => {
          if (evidenceKind !== 'live_shadow' || r.id >= 200) return <span className="ad-muted ad-fine">N/A — promotion is judged on live shadow only</span>;
          const p = promotionLabel(shadow, r.id);
          return <span><Tag tone={p.verdict === 'yes' ? 'good' : p.verdict === 'no' ? 'warn' : 'neutral'}>{p.verdict}</Tag>{' '}<span className="ad-muted ad-fine">{p.reasons[0] ?? ''}</span></span>;
        }},
        {key: 'status', title: 'Status', render: v => <Tag tone="neutral">{v === 'replay_only' ? 'replay only' : evidenceKind === 'live_paper' ? 'live paper (simulated)' : 'shadow only'}</Tag>},
      ]}/>
      <KeyValues items={cands.map(c => [`${strategyCode(c.id)} · ${c.name}`, c.source ?? 'N/A', c.tier ? `tier ${c.tier} · warm-up ${c.warmStartDays ?? 'N/A'} days` : undefined])}/>
    </Section>

    <Section eyebrow={`Saved runs · as of ${history.data.asOf}`} title="Main 7 strategies — the comparison">
      <p className="ad-muted">Gross closed-trade statistics from the saved research export. Costs excluded. Survivorship-biased (present-day universe). Average holding period is “{NOT_AVAILABLE}” for all seven: the export does not record it.</p>
      <SortTable caption="main seven strategies" rows={mains} rowKey={r => r.id} columns={[
        {key: 'id', title: 'Strategy', render: (v, r) => <span className="ad-strat"><i style={{background: strategyHue(v)}}/>{r.name}</span>},
        {key: 'trades', title: 'Closed trades', align: 'right', render: v => fmt(v, 0)},
        {key: 'winRate', title: 'Win rate', align: 'right', render: v => pct(v)},
        {key: 'meanReturn', title: 'Mean gross / trade', align: 'right', render: v => pct(v, 2, true)},
        {key: 'medianReturn', title: 'Median gross / trade', align: 'right', render: v => pct(v, 2, true)},
        {key: 'avgHoldDays', title: 'Avg hold', align: 'right', render: () => na},
        {key: 'openPositions', title: 'Open at export', align: 'right', render: v => fmt(v, 0)},
        {key: 'trend', title: 'Recent trend', render: (v, r) => r.trend
          ? <span><Tag tone={r.trend.label === 'Improving' ? 'good' : r.trend.label === 'Worsening' ? 'warn' : 'neutral'}>{r.trend.label}</Tag>{' '}<span className="ad-muted ad-fine">{r.trend.period} mean {pct(r.trend.mean, 2, true)} · {r.trend.trades} trades</span></span>
          : na},
        {key: 'trailing12', title: 'Trailing 12m mean', align: 'right', render: (v, r) => r.trailing12 ? pct(r.trailing12.mean, 2, true) : na},
        {key: 'demotion', title: 'Demotion watch (proposed)', render: (v, r) => <Tag tone={r.demotion.watch ? 'warn' : 'good'}>{r.demotion.evaluable ? (r.demotion.watch ? 'watch' : 'no') : 'not evaluable'}</Tag>},
      ]}/>
      <p className="ad-muted ad-fine">Recent trend definition: recent month = last full month with closed trades ({mains[0]?.trend?.period ?? '—'}; the export month {history.data.asOf?.slice(0, 7)} is partial, so it is excluded). Improving = recent-month mean above both the prior month and the long-run mean of monthly means; Worsening = below both; otherwise Mixed. A month with no closed trades is “not available”, never 0. Trailing 12m = trade-weighted mean over the last 12 full months. Main 7 and candidates are never blended or ranked together: the main figures are gross, over 2004–2026 on 692 real symbols; candidate figures, when live shadow rows exist, are simulated shadow results, not real fills. Strategy names: {MAIN_IDS.map(id => `S${id} ${strategyName(id)}`).join(' · ')}.</p>
    </Section>

    <Section eyebrow="Charts · saved runs" title="Performance comparison">
      <div className="ad-split">
        <div><h3 className="ad-sub">Mean gross return per trade — main 7</h3>
          <Columns unit="%" rows={mains.map(r => ({label: `S${r.id}`, value: r.meanReturn}))} describe={r => mains.find(m => `S${m.id}` === r.label)?.name ?? ''}/>
        </div>
        <div><h3 className="ad-sub">Win rate — main 7</h3>
          <Columns unit="%" rows={mains.map(r => ({label: `S${r.id}`, value: r.winRate}))} describe={r => mains.find(m => `S${m.id}` === r.label)?.name ?? ''}/>
        </div>
      </div>
      <p className="ad-muted ad-fine">Candidates are not in these charts: there is no live candidate series to draw yet, and simulated shadow figures must not share an axis with the main figures (gross, 692 symbols).</p>
    </Section>

    <Section eyebrow="Trend over time · monthly mean gross return" title="Is it getting better or worse?">
      <div className="ad-chooser" role="group" aria-label="Strategy trend to show">{[...MAIN_IDS, ...CANDIDATE_IDS].map(id => {
        const isMain = id <= 7;
        const label = isMain ? `S${id} ${strategyName(id)}` : strategyCode(id);
        return <button key={id} aria-pressed={trendId === id} className={trendId === id ? 'on' : ''} style={{'--ad-accent': strategyHue(id)}} onClick={() => setTrendId(id)}><i/>{label}</button>;
      })}</div>
      {(() => {
        const row = mains.find(m => m.id === trendId);
        if (!row) {
          const cand = cands.find(c => c.id === trendId);
          return <Blank title="Trend not available" text={`${cand?.name ?? `Candidate ${trendId}`} has no monthly series: live shadow results are ${NOT_AVAILABLE_YET} for a monthly breakdown. Nothing is drawn instead of data.`}/>;
        }
        const months = fullMonths(row.monthly, history.data.asOf).slice(-24);
        return <>
          <p className="ad-muted">Mean gross return per closed trade, by exit month, last 24 full months{row.trend ? ` · recent ${row.trend.period}: ${pct(row.trend.mean, 2, true)} (${row.trend.label.toLowerCase()})` : ''}.</p>
          <Lines unit="%" baseline={0} series={[{name: row.name, color: strategyHue(row.id), points: months.map(m => ({x: m.period, y: m.mean}))}]}
            empty={{title: 'No monthly series', text: 'This strategy has no months with closed trades.'}}/>
          <h3 className="ad-sub">Month grid · mean gross return per closed trade</h3>
          <MonthGrid rows={fullMonths(row.monthly, history.data.asOf).map(m => ({period: m.period, mean: m.mean, closed: m.closed}))}/>
        </>;
      })()}
    </Section>

    <Section eyebrow="Proposal only — not a decision" title="Proposed promotion / demotion criteria">
      <Callout tone="info" title="Nothing here moves a strategy.">These criteria are a proposal for Grok’s review and VVS’s approval. There is no promote or demote button, and no label on this screen changes any strategy’s status.</Callout>
      <h3 className="ad-sub">Promotion — candidate → main (all must hold, judged on forward shadow, net of costs)</h3>
      <KeyValues items={[
        ['Sample', `≥ ${PROPOSED_PROMOTION.minForwardTrades} closed trades in forward shadow`, '30 is the compare’s floor; ~100 is where a trend starts to show'],
        ['Duration', `≥ ${PROPOSED_PROMOTION.minForwardSessions} forward sessions (~12 months)`, 'covers more than one regime'],
        ['Edge', `Mean net return per trade > 0% and win rate ≥ ${PROPOSED_PROMOTION.minWinRatePct}%`, 'trend systems in the main 7 win 36–41%'],
        ['Drawdown', `Max drawdown ≤ ${PROPOSED_PROMOTION.maxDrawdownPct}% of allocated capital`, 'backtest max drawdown understates the future worst case'],
        ['Overlap', `< ${PROPOSED_PROMOTION.maxOverlapPct}% of its trades share (symbol, entry date) with the frozen seven`, 'it must add something new'],
        ['Manual review', PROPOSED_PROMOTION.manualReview, ''],
        ['Review cycle', PROPOSED_PROMOTION.reviewCycle, 'like the NIFTY 50 / Next 50: fixed dates, full checklist, six-month data window'],
      ]}/>
      <h3 className="ad-sub">Demotion — main → adaptive (watch flag, never automatic)</h3>
      <KeyValues items={[
        ['Watch if', 'Trailing-12-month mean gross return per trade below 0% AND recent trend “Worsening”', 'both must hold at the same review'],
        ['Review', 'Semi-annually, same cycle as promotion', 'a single bad year never demotes on its own'],
        ['Decision', 'Grok review + VVS approval, as always', ''],
      ]}/>
      <p className="ad-muted ad-fine">Today: promotion is “{PROMOTION_NOT_EVALUATED}” for every candidate — the promotion machinery has never run on live data. Among the main 7, the demotion watch flags {mains.filter(m => m.demotion.watch).map(m => `S${m.id} ${m.name}`).join(', ') || 'none'}.</p>
    </Section>
  </div>;
}
