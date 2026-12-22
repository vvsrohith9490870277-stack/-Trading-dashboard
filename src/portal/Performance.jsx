import {useEffect, useState} from 'react';
import {fetchEodBreakdown, paiseToInr, useAllPages, useDashboard} from './data';
import {grossNetSummary, maxDrawdown, openRisk} from './ledger-stats';
import {ACTIVE_BOOK, ADAPTIVE_BOOK, TOP_PICKS_BOOK, bookFromSearch, strategiesFor} from './book';
import {fmt, inr, istTime, pct, signedInr, strategyHue, strategyName, tone} from './format';
import {Blank, Callout, FitnessBadge, Loading, Section, SortTable, Tabs, Tag, Tile} from './ui';
import {Columns, Lines} from './charts';

const money = v => <span className={`ad-${tone(v)}`}>{signedInr(v)}</span>;
const strat = v => <span className="ad-strat"><i style={{background: strategyHue(v)}}/>{strategyName(v)}</span>;

// Phase 2 EOD metrics. A null value is shown as "not enough data yet", never 0, and no P&L
// number is computed or altered here — every figure is read from the API as stored.
const NOT_YET = 'not enough data yet';
const moneyOrNotYet = v => (v === null || v === undefined) ? NOT_YET : money(paiseToInr(v));
const bpsOrNotYet = v => (v === null || v === undefined) ? NOT_YET : `${fmt(v, 2)} bps`;
const ratioOrNotYet = v => (v === null || v === undefined) ? NOT_YET : pct(v * 100, 1);
const OUTAGE_LABELS = {no_monitoring: 'No monitoring', monitor_coverage_low: 'Low monitor coverage', scan_missing: 'Scan missing', eod_missing: 'EOD missing'};
const outageDetail = o => {
  const parts = [];
  if (o.coverage !== null && o.coverage !== undefined) parts.push(`coverage ${pct(o.coverage * 100, 1)}`);
  if (o.checks !== null && o.checks !== undefined) parts.push(`${o.checks} checks`);
  return parts.join(' · ');
};


// EOD breakdown (Part 2): mounted only when a day row is expanded, so a
// collapsed Performance load reads nothing extra. Day move and total are
// the stored row figures (Live) or computed Top Picks sums; a mismatch is
// labelled, never plugged. Null marks read "marks unavailable", never 0.
const EOD_STATE_LABELS = {opened_today: 'Opened today', open: 'Open', closed_today: 'Closed today'};
const EOD_STATUS_LABELS = {reconciled: 'reconciled', not_reconciled: 'not reconciled', no_activity: 'no activity'};
function EodBreakdownPanel({day, book}) {
  const [state, setState] = useState({data: null, error: '', loading: true});
  useEffect(() => {
    const c = new AbortController();
    setState({data: null, error: '', loading: true});
    fetchEodBreakdown({day, book, signal: c.signal})
      .then(data => setState({data, error: '', loading: false}))
      .catch(e => { if (e.name !== 'AbortError') setState({data: null, error: e.message, loading: false}); });
    return () => c.abort();
  }, [day, book]);
  if (state.loading) return <div className="ad-eod-breakdown"><Loading label={`Reading breakdown for ${day}…`}/></div>;
  if (state.error) return <div className="ad-eod-breakdown"><Callout tone="warn" title="Breakdown unavailable.">{state.error} Click the row again to retry.</Callout></div>;
  const d = state.data, t = d.totals ?? {}, top = book === TOP_PICKS_BOOK;
  const sumOrNull = key => (d.strategies ?? []).every(s => s[key] !== null && s[key] !== undefined)
    ? (d.strategies ?? []).reduce((a, s) => a + s[key], 0) : null;
  const dailySum = sumOrNull('daily_net_paise'), totalSum = sumOrNull('total_net_paise');
  const mismatch = t.daily_reconciled === false || t.total_reconciled === false;
  return <div className="ad-eod-breakdown">
    <div className="ad-tiles">
      <Tile label="Day move" value={moneyOrNotYet(t.daily_net_paise)} tone={tone(t.daily_net_paise)}
        hint={mismatch ? `Strategies sum ${dailySum === null ? NOT_YET : signedInr(paiseToInr(dailySum))} · stored ${signedInr(paiseToInr(t.stored_daily_net_paise))}` : undefined}/>
      <Tile label="Total as of day" value={moneyOrNotYet(t.net_total_paise)} tone={tone(t.net_total_paise)}
        hint={mismatch ? `Strategies sum ${totalSum === null ? NOT_YET : signedInr(paiseToInr(totalSum))} · stored ${signedInr(paiseToInr(t.stored_net_total_paise))}` : undefined}/>
    </div>
    <p className="ad-eod-tags">
      {top ? <Tag tone="info">Computed from Top Picks only</Tag>
        : mismatch ? <Tag tone="warn">Not reconciled</Tag>
        : t.daily_reconciled === true && t.total_reconciled === true ? <Tag tone="good">Matches the row</Tag>
        : <Tag tone="warn">{NOT_YET}</Tag>}
      {d.basis?.mark_basis_note && <span className="ad-muted ad-fine"> {d.basis.mark_basis_note}</span>}
    </p>
    {(d.strategies ?? []).map(s => <div key={s.strategy} className="ad-eod-strategy">
      <div className="ad-eod-strategy-head">
        {strat(s.strategy)}
        <span>Day move {moneyOrNotYet(s.daily_net_paise)}</span>
        <span>Total as of day {moneyOrNotYet(s.total_net_paise)}</span>
        <Tag tone={s.status === 'reconciled' ? 'good' : s.status === 'not_reconciled' ? 'warn' : 'neutral'}>{EOD_STATUS_LABELS[s.status] ?? s.status}</Tag>
      </div>
      {(s.stocks ?? []).length > 0 && <div className="ad-table-scroll"><table className="ad-table">
        <thead><tr><th scope="col">Stock</th><th scope="col" className="r">Qty</th><th scope="col" className="r">Entry</th>
          <th scope="col" className="r">Mark</th><th scope="col" className="r">Day move</th>
          <th scope="col" className="r">Since entry (gross)</th><th scope="col">State</th></tr></thead>
        <tbody>{s.stocks.map(st => <tr key={st.symbol}>
          <td>{st.symbol}</td><td className="r num">{st.qty ?? '—'}</td>
          <td className="r num">{st.entry_price === null || st.entry_price === undefined ? '—' : inr(st.entry_price)}</td>
          <td className="r num">{st.mark_price === null || st.mark_price === undefined ? 'marks unavailable' : inr(st.mark_price)}</td>
          <td className="r num">{st.day_move_paise === null || st.day_move_paise === undefined
            ? (st.status === 'marks_unavailable' ? 'marks unavailable' : NOT_YET) : money(paiseToInr(st.day_move_paise))}</td>
          <td className="r num">{st.since_entry_paise === null || st.since_entry_paise === undefined
            ? (st.status === 'marks_unavailable' ? 'marks unavailable' : NOT_YET) : money(paiseToInr(st.since_entry_paise))}</td>
          <td>{EOD_STATE_LABELS[st.state] ?? st.state}</td>
        </tr>)}</tbody>
      </table></div>}
      {s.unattributed_daily_paise !== null && s.unattributed_daily_paise !== undefined &&
        <p className="ad-muted ad-fine">Unattributed (marks unavailable): {money(paiseToInr(s.unattributed_daily_paise))}</p>}
    </div>)}
    <p className="ad-muted ad-fine">Stock lines show the current holding since entry (gross); strategy and book totals include earlier trades and all charges.</p>
  </div>;
}

// Top Picks has no stored EOD table, so its day list is fetched only when
// this closed-by-default section is opened (decision D1).
function TopPicksEodBook() {
  const [open, setOpen] = useState(false);
  const [days, setDays] = useState(null);
  const [error, setError] = useState('');
  const [openDay, setOpenDay] = useState(null);
  useEffect(() => {
    if (!open || days) return undefined;
    const c = new AbortController();
    setError('');
    fetchEodBreakdown({book: TOP_PICKS_BOOK, signal: c.signal})
      .then(d => setDays(d.days ?? []))
      .catch(e => { if (e.name !== 'AbortError') setError(e.message); });
    return () => c.abort();
  }, [open, days]);
  return <Section eyebrow="After charges" title="End-of-day book · Top Picks">
    <button className="ad-ghost" aria-expanded={open} onClick={() => setOpen(o => !o)}>
      {open ? 'Hide end-of-day book (Top Picks)' : 'Show end-of-day book (Top Picks)'}
    </button>
    {open && (error
      ? <Callout tone="warn" title="End-of-day book unavailable.">{error} Close and reopen the section to retry.</Callout>
      : !days ? <Loading label="Reading Top Picks end-of-day days…"/>
      : <SortTable caption="top picks end-of-day book" rows={days} rowKey={r => r.day}
          onRowClick={r => setOpenDay(d => (d === r.day ? null : r.day))}
          expandedKey={openDay} renderExpanded={r => <EodBreakdownPanel day={r.day} book={TOP_PICKS_BOOK}/>}
          columns={[{key: 'day', title: 'Session'}, {key: 'as_of', title: 'As of', render: v => istTime(v)}]}
          empty={{title: 'No end-of-day snapshot yet', text: 'Snapshots are written by the 16:10 IST EOD routine.'}}/>)}
  </Section>;
}

function CostBook({refreshKey, book, regime}) {
  const top = book === TOP_PICKS_BOOK;
  const adaptive = book === ADAPTIVE_BOOK;
  const a = useDashboard({view: 'analytics'}, refreshKey); // top_picks: server answers unavailable (0 reads); UI shows N/A below, never the error
  const [tab, setTab] = useState('strategies');
  const [openDay, setOpenDay] = useState(null);
  if (adaptive) return <div className="ad-tiles">
    <Tile label="Gross total" value="N/A" hint="Adaptive book: shadow/replay evidence only, never summed into a cost book"/>
    <Tile label="Net after accrued costs" value="N/A" hint="See Replay / Live-shadow evidence on the paper desk"/>
    <Tile label="Net after est. exit costs" value="N/A" hint="No orders are placed from the adaptive book"/>
    <Tile label="Week to date (net)" value="N/A" hint="Research only; Paper V2 frozen strategies are not in this book"/>
    <Tile label="Ledger reconciled" value="N/A" hint="Full-book check applies to paper_v2 only"/>
  </div>;
  if (top) return <div className="ad-tiles">
    <Tile label="Gross total" value="N/A" hint="Not applicable to Top Picks (filtered subset)"/>
    <Tile label="Net after accrued costs" value="N/A" hint="Not applicable to Top Picks (filtered subset)"/>
    <Tile label="Net after est. exit costs" value="N/A" hint="Not applicable to Top Picks (filtered subset)"/>
    <Tile label="Week to date (net)" value="N/A" hint="Not applicable to Top Picks (filtered subset)"/>
    <Tile label="Ledger reconciled" value="N/A" hint="Full-book check; not applicable to Top Picks"/>
  </div>;
  if (a.loading && !a.data) return <Loading label="Reading net-of-cost analytics…"/>;
  if (a.error) return <Callout tone="warn" title="Net-of-cost analytics unavailable.">{a.error}</Callout>;
  const d = a.data, t = d.totals ?? {};
  const charges = Object.entries(d.charge_breakdown_paise ?? {}).map(([k, v]) => ({charge: k.replaceAll('_', ' '), amount: paiseToInr(v)}));
  return <>
    <div className="ad-tiles">
      <Tile label="Gross total" value={signedInr(paiseToInr(t.gross_total_paise))} tone={tone(t.gross_total_paise)} hint={t.missing_marks ? `${t.missing_marks} missing marks` : 'Realized + marked'}/>
      <Tile label="Net after accrued costs" value={signedInr(paiseToInr(t.net_total_accrued_paise))} tone={tone(t.net_total_accrued_paise)} hint={`Costs ${inr(paiseToInr(t.accrued_cost_paise))}`}/>
      <Tile label="Net after est. exit costs" value={signedInr(paiseToInr(d.net_after_estimated_exit_paise))} tone={tone(d.net_after_estimated_exit_paise)} hint={`Exit est. ${inr(paiseToInr(d.estimated_exit_cost_paise))}`}/>
      <Tile label="Week to date (net)" value={signedInr(paiseToInr(d.weekly?.net_paise))} tone={tone(d.weekly?.net_paise)} hint={d.weekly?.complete ? `Since ${d.weekly.week_start}` : 'Pending verified EODs'}/>
      <Tile label="Ledger reconciled" value={d.ledger_reconciled === true ? 'Yes' : d.ledger_reconciled === false ? 'No' : '—'} tone={d.ledger_reconciled === false ? 'down' : 'flat'} hint={d.health ? `Worker ${d.health.status} · ${istTime(d.health.heartbeat_at)}` : 'No worker heartbeat'}/>
    </div>
    {d.heartbeatStale && <Callout tone="warn">The monitoring worker heartbeat is older than 10 minutes during an expected session.</Callout>}
    {!d.weekly?.complete && d.weekly?.reason && <p className="ad-muted ad-fine">Week: {d.weekly.reason}</p>}
    <Tabs label="Breakdown" value={tab} onChange={setTab} items={[['strategies', 'By strategy'], ['cohorts', 'By overlap cohort'], ['eod', 'End-of-day book', d.eods?.length ?? 0], ['charges', 'Charges']]}/>
    {tab === 'strategies' && <SortTable caption="net by strategy" rows={d.strategies ?? []} columns={[
      {key: 'strategy', title: 'Strategy', render: strat},
      {key: 'fitness', title: 'Market fit', render: (v, r) => <FitnessBadge strategyId={r.strategy} regime={regime}/>},
      {key: 'fills', title: 'Fills', align: 'right'}, {key: 'open_positions', title: 'Open', align: 'right'},
      {key: 'closed_trades', title: 'Closed', align: 'right'}, {key: 'win_rate', title: 'Win (gross)', align: 'right', render: v => pct(v)},
      {key: 'gross_total_paise', title: 'Gross', align: 'right', render: v => money(paiseToInr(v))},
      {key: 'accrued_cost_paise', title: 'Costs', align: 'right', render: v => inr(paiseToInr(v))},
      {key: 'net_total_accrued_paise', title: 'Net', align: 'right', render: v => money(paiseToInr(v))},
    ]}/>}
    {tab === 'cohorts' && <SortTable caption="net by cohort" rows={d.cohorts ?? []} columns={[
      {key: 'cohort', title: 'Held by', render: v => v.replaceAll('_', ' ')}, {key: 'open_positions', title: 'Open', align: 'right'}, {key: 'closed_trades', title: 'Closed', align: 'right'},
      {key: 'gross_total_paise', title: 'Gross', align: 'right', render: v => money(paiseToInr(v))}, {key: 'net_total_accrued_paise', title: 'Net', align: 'right', render: v => money(paiseToInr(v))},
    ]}/>}
    {tab === 'eod' && <>
      {(() => {
        const eods = d.eods ?? [];
        const latestPerf = [...eods].reverse().find(e => e.performance);
        const perf = latestPerf?.performance?.status === 'ok' ? latestPerf.performance : null;
        const perfDay = latestPerf?.day;
        const closed = perf?.expectancy?.closed_trades;
        return <Section eyebrow={perfDay ? `Latest EOD · ${perfDay}` : 'Latest EOD'} title="Execution quality">
          <div className="ad-tiles">
            <Tile label="Expectancy (net)" value={moneyOrNotYet(perf?.expectancy?.expectancy_net_paise)} tone={tone(perf?.expectancy?.expectancy_net_paise)} hint={perf ? (closed === null || closed === undefined ? NOT_YET : `${closed} closed trades`) : NOT_YET}/>
            <Tile label="Expectancy (gross)" value={moneyOrNotYet(perf?.expectancy?.expectancy_gross_paise)} tone={tone(perf?.expectancy?.expectancy_gross_paise)} hint={perf ? (closed === null || closed === undefined ? NOT_YET : `${closed} closed trades`) : NOT_YET}/>
            <Tile label="Max drawdown" value={moneyOrNotYet(perf?.drawdown?.max_drawdown_net_paise)} tone={tone(perf?.drawdown?.max_drawdown_net_paise)} hint={perf?.drawdown?.peak_day && perf?.drawdown?.trough_day ? `Peak ${perf.drawdown.peak_day} → trough ${perf.drawdown.trough_day}` : undefined}/>
            <Tile label="Current drawdown" value={moneyOrNotYet(perf?.drawdown?.current_drawdown_net_paise)} tone={tone(perf?.drawdown?.current_drawdown_net_paise)}/>
            <Tile label="Cost / gross" value={ratioOrNotYet(perf?.cost_to_gross)} hint={perf ? 'Accrued costs over gross' : NOT_YET}/>
            <Tile label="Shortfall vs signal close" value={bpsOrNotYet(perf?.implementation_shortfall_bps_vs_signal_close)} hint={perf ? 'Positive = worse than reference' : NOT_YET}/>
            <Tile label="Shortfall vs session open" value={bpsOrNotYet(perf?.implementation_shortfall_bps_vs_session_open)} hint={perf ? 'Positive = worse than reference' : NOT_YET}/>
          </div>
          {latestPerf?.performance?.status === 'unavailable' && <p className="ad-muted ad-fine">Performance unavailable for {perfDay}.</p>}
          {!latestPerf && <p className="ad-muted ad-fine">No EOD has a performance block yet.</p>}
        </Section>;
      })()}
      <Section eyebrow="Sessions" title="Outages">
        {(d.outages ?? []).length === 0
          ? <p className="ad-muted">No outages recorded.</p>
          : <ul className="ad-outages">{(d.outages ?? []).map(o => <li key={`${o.session_day}-${o.kind}`} className="ad-outage-row">
            <span className="ad-outage-day">{o.session_day}</span>
            <span className="ad-outage-kind">{OUTAGE_LABELS[o.kind] ?? o.kind}</span>
            {outageDetail(o) && <span className="ad-muted ad-fine">{outageDetail(o)}</span>}
            <span className="ad-muted ad-fine">{istTime(o.detected_at)}</span>
          </li>)}</ul>}
      </Section>
      <SortTable caption="end-of-day book" rows={[...(d.eods ?? [])].reverse()} rowKey={r => r.day}
      {...(book === ACTIVE_BOOK ? {
        onRowClick: r => setOpenDay(day => (day === r.day ? null : r.day)),
        expandedKey: openDay,
        renderExpanded: r => <EodBreakdownPanel day={r.day} book={book}/>,
      } : {})} columns={[
      {key: 'day', title: 'Session'}, {key: 'daily_gross_paise', title: 'Daily gross', align: 'right', render: v => money(paiseToInr(v))},
      {key: 'daily_net_accrued_paise', title: 'Daily net', align: 'right', render: v => money(paiseToInr(v))},
      {key: 'net_total_accrued_paise', title: 'Net total', align: 'right', render: v => money(paiseToInr(v))},
      {key: 'closing_valuation_complete', title: 'Close valued', render: v => <Tag tone={v ? 'good' : 'warn'}>{v ? 'complete' : 'incomplete'}</Tag>},
      {key: 'revaluation', title: 'Revalued', render: (v, r) => (r.revaluation && r.mark_basis === 'official_close_revaluation' ? <Tag tone="good">Revalued from official close</Tag> : '—')},
      {key: 'as_of', title: 'Written', render: v => istTime(v)},
    ]} empty={{title: 'No end-of-day snapshot yet', text: 'Snapshots are written by the 16:10 IST EOD routine.'}}/>
    </>}
    {tab === 'charges' && <SortTable caption="charges" rows={charges} rowKey={r => r.charge} columns={[{key: 'charge', title: 'Charge'}, {key: 'amount', title: 'Accrued', align: 'right', render: v => inr(v)}]}/>}
  </>;
}

export default function Performance({overview, refreshKey, regime}) {
  const tradesRead = useAllPages({view: 'trades'}, refreshKey);
  const positionsRead = useAllPages({view: 'positions'}, refreshKey);
  const live = overview.data;
  if (!live) return overview.loading ? <Loading label="Reading performance…"/> : <Blank title="Live ledger unavailable" text="Performance is only shown from a successful ledger read."/>;
  const t = live.totals ?? {}, c = live.cappedLedger, cs = live.closedStats ?? {};
  const book = bookFromSearch(window.location.search);
  const adaptive = book === ADAPTIVE_BOOK;
  const subsetNa = book === TOP_PICKS_BOOK && !c;
  const shadow = live.shadow ?? null;
  const shadowEmpty = adaptive && (shadow?.shadowStatus === 'empty' || live.shadowStatus === 'empty');
  const shadowEquity = shadow?.equity ?? t.equity ?? null;
  const days = (live.dailyHistory ?? []).filter(d => d.daily !== null || d.total !== null);
  const closedTrades = tradesRead.data?.rows ?? [];
  const gn = grossNetSummary(closedTrades);
  const dd = maxDrawdown(closedTrades);
  // Failed/pending reads show Loading… / Unavailable, never a pretend
  // "No closed trades yet" or a ₹0 risk from the capped live.positions
  // fallback (20 rows, no exit_plan). No fallback: positions read only.
  const tradesState = tradesRead.error ? 'Unavailable' : !tradesRead.data ? 'Loading…' : null;
  const positionsState = positionsRead.error ? 'Unavailable' : !positionsRead.data ? 'Loading…' : null;
  const risk = openRisk(positionsRead.data?.rows ?? []);
  const riskPartial = risk.unpriced > 0 || (positionsRead.data && !positionsRead.data.complete);
  return <div className="ad-screen">
    <div className="ad-hero"><div><span className="ad-eyebrow">Performance · live paper</span><h1>The record so far</h1>
      <p>Every figure is read from the engine’s stored snapshots and fills. Days without a snapshot stay blank; nothing is interpolated. The isolated RELIANCE demo trade is excluded.</p></div>
      <div className="ad-hero-figure"><span>Total P&amp;L (gross, marked)</span><strong className={`ad-${tone(t.total)}`}>{signedInr(t.total)}</strong>
        <small>{t.total === null ? 'Unavailable while a mark is missing' : `Realized ${signedInr(t.realized)} · unrealized ${signedInr(t.unrealized)}`}</small></div>
    </div>
    <div className="ad-tiles">
      <Tile label="Today (stored snapshot)" value={signedInr(t.daily)} tone={tone(t.daily)} hint={t.daily === null ? 'No snapshot for today yet' : 'Daily mark-to-market'}/>
      {adaptive
        ? <Tile label="Shadow equity" value={shadowEmpty || shadowEquity === null ? 'N/A' : inr(shadowEquity, 0)} hint={shadowEmpty ? (shadow?.emptyReason ?? 'No adaptive shadow rows yet.') : `Shadow net P&L ${signedInr(t.realized)}${shadow?.latest_trade_date ? ` · latest ${shadow.latest_trade_date}` : ''}`}/>
        : <Tile label="Capital return (capped)" value={subsetNa ? 'N/A' : pct(c?.capital_return_pct, 3, true)} tone={tone(c?.capital_return_pct)} hint={subsetNa ? 'Not applicable to Top Picks (filtered subset)' : `Net ${signedInr(paiseToInr(c?.headline_net_pnl_paise))}`}/>}
      <Tile label="Closed trades" value={fmt(cs.count, 0)} hint={`${cs.matchedClosures ?? 0} matched to entries`}/>
      <Tile label="Closed P&L (gross)" value={tradesState ?? signedInr(gn.grossPnl)} tone={tradesState ? 'warn' : tone(gn.grossPnl)} hint={tradesState ? 'Closed-trades read ' + (tradesRead.error ? 'failed' : 'pending') : 'Before charges'}/>
      <Tile label="Closed P&L (net, after charges)" value={tradesState ?? signedInr(gn.netPnl)} tone={tradesState ? 'warn' : tone(gn.netPnl)} hint={tradesState ? 'Closed-trades read ' + (tradesRead.error ? 'failed' : 'pending') : gn.netPnl === null ? (gn.closedTrades ? `${gn.netMissing} trades missing charge rows` : 'No closed trades yet') : `Charges ${inr(gn.charges)}`}/>
      <Tile label="Win rate (gross)" value={pct(gn.grossWinRate ?? cs.winRate)} hint={cs.count ? 'Closed trades, before charges' : 'No closed trades yet'}/>
      <Tile label="Win rate (net, after charges)" value={tradesState ?? pct(gn.netWinRate)} tone={tradesState ? 'warn' : undefined} hint={tradesState ? 'Closed-trades read ' + (tradesRead.error ? 'failed' : 'pending') : gn.netWinRate === null ? 'Needs charge rows for every closed trade' : 'A gross win can be a net loss'}/>
      <Tile label={`Max drawdown (closed trades, ${dd?.basis ?? 'net'})`} value={tradesState ?? (dd ? signedInr(dd.maxDrawdown) : 'N/A')} tone={tradesState ? 'warn' : tone(dd?.maxDrawdown)} hint={tradesState ? 'Closed-trades read ' + (tradesRead.error ? 'failed' : 'pending') : dd ? `${dd.closedTrades} closed trades${dd.troughDay ? ` · trough ${dd.troughDay}` : ''}` : 'No closed trades yet'}/>
      <Tile label="Open risk to stop / rule level" value={positionsState ?? inr(risk.riskToStop)} tone={positionsState || riskPartial ? 'warn' : 'flat'} hint={positionsState ? 'Open-positions read ' + (positionsRead.error ? 'failed' : 'pending') : risk.positions === 0 ? 'No open positions' : `${risk.priced} of ${risk.positions} positions priced${risk.unpriced ? ` · ${risk.unpriced} without a downside stop level (${inr(risk.unpricedValue, 0)} deployed, not counted as 0)` : ''}${positionsRead.data && !positionsRead.data.complete ? ' · partial read' : ''}`}/>
      <Tile label="Avg hold" value={cs.averageHoldDays === null ? '—' : `${fmt(cs.averageHoldDays, 1)} d`}/>
    </div>
    <div className="ad-split">
      <Section eyebrow="Per session" title="Daily mark-to-market">
        <Columns unit="" rows={days.filter(d => d.daily !== null).map(d => ({label: d.day, value: d.daily}))} describe={() => '₹ daily MTM from the stored snapshot'}
          empty={book === TOP_PICKS_BOOK ? {title: 'N/A for Top Picks', text: 'Daily snapshots are full-book only; use the Top Picks end-of-day book below.'} : adaptive ? {title: 'N/A for Adaptive', text: 'No adaptive daily snapshot series yet; shadow/replay evidence is never summed into one.'} : {title: 'No daily snapshots yet', text: 'The first bar appears after an EOD snapshot is written.'}}/>
      </Section>
      <Section eyebrow="Cumulative" title="Latest known total P&L">
        <Lines baseline={0} series={[{name: 'Total P&L (₹)', color: 'var(--ad-brand)', points: days.filter(d => d.total !== null).map(d => ({x: d.day, y: d.total}))}]}
          empty={book === TOP_PICKS_BOOK ? {title: 'N/A for Top Picks', text: 'Cumulative totals are full-book only.'} : adaptive ? {title: 'N/A for Adaptive', text: 'No adaptive cumulative total; evidence kinds are never summed.'} : {title: 'No totals recorded yet'}}/>
      </Section>
    </div>
    <Section eyebrow="Gross ledger" title="By strategy">
      <SortTable caption="performance by strategy" pageSize={strategiesFor(book, live).length} rows={strategiesFor(book, live).map(id => {
        const p = (live.performance ?? []).find(r => Number(r.strategy) === id);
        return {strategy: id, openPositions: p?.openPositions ?? null, closedTrades: p?.closedTrades ?? null,
          winRate: p?.winRate ?? null, realized: p?.realized ?? null,
          slots: c?.sleeves?.[id]?.slots_max ?? null,
          equity: paiseToInr(c?.sleeves?.[id]?.equity_paise ?? p?.equityPaise),
          net: paiseToInr(c?.sleeves?.[id]?.net_pnl_paise ?? p?.netPnlPaise),
          missing: shadowEmpty || (!p && !c?.sleeves?.[id])};
      })} rowKey={r => r.strategy} columns={[
        {key: 'strategy', title: 'Strategy', render: strat},
        {key: 'fitness', title: 'Market fit', render: (v, r) => <FitnessBadge strategyId={r.strategy} regime={regime}/>},
        {key: 'openPositions', title: 'Open / slots', align: 'right', render: (v, r) => r.missing ? 'N/A' : <span className={r.slots && v > r.slots ? 'ad-down' : ''}>{v ?? 'N/A'}{r.slots ? ` / ${r.slots}` : ''}</span>},
        {key: 'closedTrades', title: 'Closed', align: 'right', render: v => v === null || v === undefined ? 'N/A' : fmt(v, 0)}, {key: 'winRate', title: 'Win (gross)', align: 'right', render: v => v === null || v === undefined ? 'N/A' : pct(v)},
        {key: 'realized', title: 'Realized (gross)', align: 'right', render: v => v === null || v === undefined ? 'N/A' : money(v)}, {key: 'equity', title: 'Sleeve equity', align: 'right', render: v => v === null || v === undefined ? 'N/A' : inr(v, 0)},
        {key: 'net', title: 'Sleeve net', align: 'right', render: v => v === null || v === undefined ? 'N/A' : money(v)},
      ]}/>
      {subsetNa && <p className="ad-muted ad-fine">Sleeve equity and sleeve net: not applicable to filtered subset.</p>}
      {shadowEmpty && <p className="ad-muted ad-fine" role="note">{shadow?.emptyReason ?? live.emptyReason ?? 'No adaptive shadow rows yet — no shadow run has written results yet.'}</p>}
    </Section>
    <Section eyebrow="After charges" title="Net-of-cost book"><CostBook refreshKey={refreshKey} book={book} regime={regime}/></Section>
    {book === TOP_PICKS_BOOK && <TopPicksEodBook/>}
    <p className="ad-muted ad-fine">Not shown on purpose: CAGR, Sharpe and other risk ratios. The paper record is too short for them to mean anything, so they are not computed. Max drawdown above is the closed-trade equity-curve drawdown only.</p>
  </div>;
}
