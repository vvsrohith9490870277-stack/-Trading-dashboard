import {useEffect, useRef, useState} from 'react';
import {Badge, Empty, Notice} from './components';
import {money, names, number} from './utils';
import {manualFetchOptions, manualRefreshQuery, takeManualRefresh} from './refreshToken';
import {regimeState, useRegime} from './portal/fitness';
import SignalBacktestBadge, {snapshotFor} from './SignalBacktestBadge';
import {
  BROKERS, GAP_SKIP_PCT, GTT_LIMIT_FACTOR, MAX_SLOTS, PAPER_TICKET_INR,
  RISK_PER_TRADE_INR, SLEEVE_INR, TICKET_MAX_INR, TICKET_MIN_INR,
  actionSheetMode, actionableBuys, daysHeld, distanceToStopPct,
  gttLimitPrice, ntfyHealth, orderText, positionStopLevel,
} from './actionSheet';

// JM-2 (W53): the 5-minute Action Sheet, default home screen. Morning
// mode (before 15:30 IST) leads with actionable buys; evening mode
// leads with open positions / exits and tomorrow's pending picks. It
// only assembles existing reads (view=toppicks, view=positions,
// view=regime, view=insights) — no new Turso queries. Refresh never
// blanks a loaded sheet: previous data stays visible, labelled, until
// the new read lands (same fix as Beginner.jsx).

function CopyOrder({buy}) {
  const [broker, setBroker] = useState('Groww');
  const [copied, setCopied] = useState('');
  if (!buy.copyable) return null;
  const text = orderText(buy, broker);
  const copy = async () => {
    try {
      await navigator.clipboard.writeText(text);
      setCopied(`Copied for ${broker}`);
    } catch {
      setCopied('Copy failed — long-press the text below to copy it');
    }
  };
  return <div className="action-copy">
    <div className="action-copy-brokers" role="group" aria-label={`Broker for ${buy.symbol} order`}>
      {BROKERS.map(b => <button key={b} type="button" aria-pressed={broker === b}
        className={broker === b ? 'active' : ''} onClick={() => { setBroker(b); setCopied(''); }}>{b}</button>)}
      <button type="button" className="action-copy-button" onClick={copy}>Copy Order</button>
    </div>
    <pre aria-label={`${broker} order for ${buy.symbol}`}>{text}</pre>
    {copied && <p className="action-copy-status" role="status">{copied}</p>}
  </div>;
}

function BuyCard({buy, backtestSnapshot = null, strategyEdge = null}) {
  const s = buy.sizing;
  return <article className="action-buy-card">
    <div className="top-pick-head">
      <h3>{buy.symbol}</h3>
      <span>{names[buy.strategy - 1] ?? `Strategy ${buy.strategy}`}</span>
      {buy.state && <Badge tone={buy.state === 'FINAL' ? 'green' : 'muted'}>{buy.state}</Badge>}
      {buy.waitReason && <Badge tone="amber">{buy.waitReason}</Badge>}
    </div>
    <div className="action-buy-grid">
      <div><small>Reference close</small><strong>{money(buy.refClose)}</strong></div>
      <div><small>Max entry (+{GAP_SKIP_PCT}% — skip above)</small><strong>{money(buy.maxEntry)}</strong></div>
      <div><small>Qty ({money(RISK_PER_TRADE_INR)} risk-first)</small><strong>{s ? `${s.qty} share${s.qty === 1 ? '' : 's'}` : 'unavailable — no stop level'}</strong></div>
      <div><small>Ticket</small><strong>{s && s.qty > 0 ? `${money(s.notionalInr)} of ${money(SLEEVE_INR)}` : '—'}</strong></div>
      <div><small>Hard stop trigger</small><strong>{buy.stop === null ? 'no fixed level' : money(buy.stop)}</strong></div>
      <div><small>GTT limit (stop × {GTT_LIMIT_FACTOR})</small><strong>{buy.gttLimit === null ? '—' : money(buy.gttLimit)}</strong></div>
    </div>
    {buy.stopBasis && <p className="top-pick-note">Stop basis: {buy.stopBasis}</p>}
    {s?.belowTicketMin && <p className="top-pick-note">Ticket is below {money(TICKET_MIN_INR)} because the {money(RISK_PER_TRADE_INR)} risk cap binds — quantity is not raised past the risk budget.</p>}
    {s && s.qty === 0 && !buy.waitReason && <p className="top-pick-note">No share fits inside the {money(TICKET_MAX_INR)} ticket / {money(SLEEVE_INR)} sleeve caps at the max entry — skip this pick.</p>}
    <p className="top-pick-note"><SignalBacktestBadge snapshot={backtestSnapshot} strategyEdge={strategyEdge ?? buy.strategyEdge ?? null} /></p>
    <CopyOrder buy={buy} />
  </article>;
}

function PositionRow({position, now}) {
  const stop = positionStopLevel(position);
  const distance = distanceToStopPct(position);
  const held = daysHeld(position.entry_at, now);
  const gtt = gttLimitPrice(stop);
  return <article className="action-position-card">
    <div className="top-pick-head">
      <h3>{String(position.symbol ?? '').replace(/-EQ$/, '')}</h3>
      <span>{names[position.strategy - 1] ?? `Strategy ${position.strategy}`}</span>
      <Badge tone={position.pending_exit ? 'rose' : 'muted'}>{position.pending_exit ? 'exit pending' : 'open'}</Badge>
    </div>
    <div className="action-buy-grid">
      <div><small>Days held</small><strong>{held === null ? 'not recorded' : `${held} day${held === 1 ? '' : 's'}`}</strong></div>
      <div><small>Entry → last mark</small><strong>{money(position.entry_price)} → {money(position.mark_price)}</strong></div>
      <div><small>Distance to stop</small><strong>{distance === null ? 'no stop level' : `${number(distance, 1)}%`}</strong></div>
      <div><small>GTT stop / limit</small><strong>{stop === null ? (position.exit_plan?.exit_rule ?? 'rule exit') : `${money(stop)} / ${money(gtt)}`}</strong></div>
      <div><small>Breakeven after charges</small><strong>{position.break_even === null || position.break_even === undefined ? 'unavailable' : money(position.break_even)}</strong></div>
      <div><small>Paper qty</small><strong>{position.qty} share{position.qty === 1 ? '' : 's'} (paper ref)</strong></div>
    </div>
    <p className="top-pick-note">Breakeven uses the recorded paper entry charges plus the engine exit-charge estimate; Groww / Upstox / Fyers charges on a real fill will differ slightly. Exit rule: {position.exit_plan?.exit_rule ?? 'not available'}.</p>
  </article>;
}

export function ActionSheetView({mode, regime, picks, picksError, positions, positionsError, insights, insightsError, backtestSnapshots = [], strategyEdges = {}, now = new Date()}) {
  const regimeInfo = regimeState(regime);
  const regimeName = regimeInfo.status === 'ok' ? regimeInfo.regime : null;
  const health = ntfyHealth(insights, insightsError);
  const stale = Boolean(picks?.stale);
  const {buys, slotsUsed, sleeveLeftInr} = actionableBuys(picks?.rows ?? [], {stale, regime: regimeName});
  const openPositions = Array.isArray(positions?.rows) ? positions.rows : [];
  const evening = mode === 'evening';

  const statusStrip = <div className="action-status-strip" role="region" aria-label="Action sheet status">
    <span>Regime: <strong>{regimeInfo.status === 'ok' ? `${regimeInfo.regime} (${regimeInfo.tradeDate ?? 'EOD D-1'})` : regimeInfo.status === 'loading' ? 'reading…' : 'unavailable'}</strong></span>
    <span className={health.state === 'failed' ? 'action-health-bad' : ''}>{health.detail}</span>
    <span>Buy slots today: <strong>{slotsUsed} / {MAX_SLOTS}</strong> · sleeve left {money(sleeveLeftInr)} of {money(SLEEVE_INR)}</span>
  </div>;

  const buysSection = <section aria-label="Actionable buys">
    <div className="calm-heading"><div>
      <span className="eyebrow">{evening ? 'TOMORROW · PENDING PICKS' : 'ACTIONABLE BUYS'}</span>
      <h2>{evening ? 'Tomorrow’s pending picks' : 'Actionable buys'}</h2>
      <p>Risk-first: {money(RISK_PER_TRADE_INR)} risk per trade, {money(TICKET_MIN_INR)}–{money(TICKET_MAX_INR)} ticket, {money(SLEEVE_INR)} sleeve, max {MAX_SLOTS} slots. Skip any pick that opens above its max entry (+{GAP_SKIP_PCT}%).</p>
    </div>{picks?.bar_date && <Badge>{picks.bar_date}</Badge>}</div>
    {regimeName === 'bear'
      ? <Empty title="Bear regime — stay in cash" text="No new manual buys while the market regime is bear. Open positions still follow their exit rules below." />
      : picksError && !picks
        ? <Empty title="Picks unavailable" text="The top-picks read failed, so no buys are shown. This is unavailable, not zero picks." />
        : !picks
          ? <p className="top-pick-empty">Reading today’s picks…</p>
          : picks.available === false
            ? <Empty title="No picks recorded yet" text="The scan has not recorded top picks for this bar date. Stay in cash until picks appear." />
            : stale
              ? <Empty title="Picks are stale — stay in cash" text={`Newest picks are from ${picks.bar_date}, not the latest session${picks.expected_bar_date ? ` (${picks.expected_bar_date})` : ''}. Do not buy from stale picks.`} />
              : buys.length === 0
                ? <Empty title="No actionable buys — stay in cash" text="No rank-1 pick is buyable by hand right now (no signal, not fillable, or late). Waiting is the position." />
                : <>
                    {picksError && <Notice tone="amber">Refresh failed — showing the previous picks read. Recheck before buying.</Notice>}
                    <div className="action-buys-grid">{buys.map(b => <BuyCard key={`${b.strategy}-${b.symbol}`} buy={b} backtestSnapshot={snapshotFor(backtestSnapshots, b.strategy, b.symbol)} strategyEdge={strategyEdges[b.strategy] ?? null} />)}</div>
                  </>}
  </section>;

  const positionsSection = <section aria-label="Open positions and exits">
    <div className="calm-heading"><div>
      <span className="eyebrow">OPEN POSITIONS &amp; EXITS</span>
      <h2>{evening ? 'Check exits before tomorrow' : 'Open positions'}</h2>
      <p>Paper positions with days held, distance to stop, GTT level and breakeven after charges. Update your broker GTT when the stop moves.</p>
    </div><Badge>{openPositions.length} open</Badge></div>
    {positionsError && !positions
      ? <Empty title="Positions unavailable" text="The positions read failed, so open positions cannot be confirmed. This is unavailable, not zero positions." />
      : !positions
        ? <p className="top-pick-empty">Reading open positions…</p>
        : openPositions.length === 0
          ? <Empty title="No open paper positions" text="Nothing is held right now. Waiting for the next good setup is part of the plan." />
          : <>
              {positionsError && <Notice tone="amber">Refresh failed — showing the previous positions read.</Notice>}
              <div className="action-buys-grid">{openPositions.map(p => <PositionRow key={`${p.strategy}-${p.symbol}`} position={p} now={now} />)}</div>
            </>}
  </section>;

  return <div className="action-sheet journal-light">
    <div className="calm-intro">
      <span className="eyebrow">ACTION SHEET · {evening ? 'EVENING (18:00)' : 'MORNING (09:15)'}</span>
      <h1>{evening ? 'Evening action sheet.' : 'Morning action sheet.'}</h1>
      <p>{evening
        ? 'Five minutes: check exits and GTT levels, note tomorrow’s pending picks, then log today’s real fills in the evening.'
        : 'Five minutes: check the status strip, copy the actionable orders, place GTT stop-losses, and skip anything that gaps past its max entry.'}</p>
    </div>
    {statusStrip}
    {health.state === 'failed' && <div className="notice amber" role="alert">{health.detail}. Do not rely on phone alerts until this clears.</div>}
    {evening ? <>{positionsSection}{buysSection}</> : <>{buysSection}{positionsSection}</>}
    <p className="gentle-note">Paper signals only — every real order is placed by hand in Groww / Upstox / Fyers. Quantities above are the {money(SLEEVE_INR)} manual-sleeve sizing, never the {money(PAPER_TICKET_INR)} paper quantity.</p>
  </div>;
}

// One existing dashboard view, keeping the previous payload visible on
// refresh instead of blanking the sheet every five minutes.
function useSheetRead(path, refreshKey) {
  const seenToken = useRef(null);
  const [state, setState] = useState({data: null, error: ''});
  useEffect(() => {
    const manual = takeManualRefresh(seenToken, refreshKey);
    const c = new AbortController();
    fetch(path + manualRefreshQuery(manual), manualFetchOptions(manual, {signal: c.signal}))
      .then(async r => { if (!r.ok) throw new Error('read failed'); return r.json(); })
      .then(d => setState({data: d, error: ''}))
      .catch(e => { if (e.name !== 'AbortError') setState(s => ({data: s.data, error: e.message})); });
    return () => c.abort();
  }, [path, refreshKey]);
  return state;
}

export default function ActionSheet({refreshKey = 0, now} = {}) {
  const regime = useRegime(refreshKey);
  const picks = useSheetRead('/api/dashboard?view=toppicks', refreshKey);
  const positions = useSheetRead('/api/dashboard?view=positions&limit=100', refreshKey);
  const insights = useSheetRead('/api/dashboard?view=insights&limit=200', refreshKey);
  const [backtestSnapshots, setBacktestSnapshots] = useState([]);
  const [strategyEdges, setStrategyEdges] = useState({});
  const barDate = picks.data?.bar_date;
  useEffect(() => {
    if (!barDate) return undefined;
    const c = new AbortController();
    fetch('/api/dashboard?view=signal_backtest&trade_date=' + barDate, {signal: c.signal})
      .then(async r => { if (!r.ok) throw new Error('pending'); return r.json(); })
      .then(d => {
        setBacktestSnapshots(d.snapshots ?? []);
        const edges = {};
        for (const edge of d.strategy_edges ?? []) edges[edge.strategy_id] = edge;
        setStrategyEdges(edges);
      })
      .catch(() => { setBacktestSnapshots([]); setStrategyEdges({}); });
    return () => c.abort();
  }, [barDate]);
  const at = now ?? new Date();
  return <ActionSheetView
    mode={actionSheetMode(at)}
    regime={regime}
    picks={picks.data} picksError={picks.error}
    positions={positions.data} positionsError={positions.error}
    insights={insights.data} insightsError={insights.error}
    backtestSnapshots={backtestSnapshots}
    strategyEdges={strategyEdges}
    now={at}
  />;
}
