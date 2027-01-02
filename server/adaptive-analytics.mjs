// WP-52.7a Adaptive analytics API (contract C4): book=adaptive returns
// the same JSON shape as book=paper_v2 for every view used by
// Performance / Strategy Compare / Paper desk, plus top-level
// evidence: 'replay' | 'live_shadow' | 'live_paper' (query evidence=,
// default live_shadow). The evidence sources are NEVER summed: each
// read filters exactly one stored mode in exactly one namespace
// ('shadow'/'replay' in 'adaptive_v1'; 'paper' in the simulated
// adaptive paper book 'adaptive_paper_v1', written by the morning
// fill job). Paper fills are simulated only, never broker/paper_v2.
// Views that need orders,
// fills, quotes or engine runs are explicit N/A — the shadow book has
// no orders, so nothing is invented for them. All 17 strategies
// (101-109, 201-208) are live shadow + live paper from Mon
// 2027-01-04 (VVS 2027-01-01); a strategy with no rows yet reads as
// empty, not zero-filled performance.
// Every query is a namespace/PK seek with an explicit LIMIT; each view
// runs at most 2 statements here (+1 summary probe in server/data.mjs).
// Overview reads trades aggregates + latest daily equity in one UNION
// statement and reports a factual shadowStatus/emptyReason when the
// shadow tables hold no rows for the evidence mode.
import {ADAPTIVE_BOOK, ADAPTIVE_NAMESPACE, ADAPTIVE_PAPER_NAMESPACE, ADAPTIVE_PAPER_MODE, ADAPTIVE_STRATEGY_IDS, ADAPTIVE_REGISTRY_LIMIT} from './books.mjs';
import {PUBLIC_LABELS} from './capped-ledger.mjs';
import instruments from './instruments.json' with {type: 'json'};

export const NOT_APPLICABLE_REASON = 'N/A for Adaptive (shadow book has no orders)';
export const ADAPTIVE_VIEWS = Object.freeze(['overview', 'analytics', 'positions', 'trades', 'adaptive-toppicks']);
export const ADAPTIVE_NA_VIEWS = Object.freeze([
  'fills', 'signals', 'runs', 'quotes', 'history', 'history-batch', 'demo',
  'scan', 'qualifiers', 'prefilter', 'insights', 'eod-breakdown',
  'costs', 'credits', 'dataaudit', 'events',
  'toppicks', 'toppicks-performance', 'results-2week',
]);
export const EVIDENCE_MODES = Object.freeze({live_shadow: 'shadow', replay: 'replay', live_paper: ADAPTIVE_PAPER_MODE});
export const EVIDENCE_NAMESPACES = Object.freeze({live_shadow: ADAPTIVE_NAMESPACE, replay: ADAPTIVE_NAMESPACE, live_paper: ADAPTIVE_PAPER_NAMESPACE});
const NS = ADAPTIVE_NAMESPACE;
const COUNT_CAP = 5000;
// Per-strategy closed/open aggregates over the whole evidence window.
// GROUP BY on the (namespace,strategy,symbol,entry_date) PK prefix.
const TRADES_AGG = `SELECT strategy,SUM(CASE WHEN exit_date IS NOT NULL THEN 1 ELSE 0 END) AS closed_trades,SUM(CASE WHEN exit_date IS NOT NULL AND net_pnl_paise>0 THEN 1 ELSE 0 END) AS wins,COALESCE(SUM(CASE WHEN exit_date IS NOT NULL THEN net_pnl_paise ELSE 0 END),0) AS net_pnl_paise,SUM(CASE WHEN exit_date IS NULL THEN 1 ELSE 0 END) AS open_positions,AVG(CASE WHEN exit_date IS NOT NULL THEN julianday(exit_date)-julianday(entry_date) END) AS average_hold_days FROM adaptive_candidate_trades WHERE namespace=? AND mode=? GROUP BY strategy ORDER BY strategy LIMIT ${ADAPTIVE_REGISTRY_LIMIT}`;
// Newest daily equity rows first (PK namespace seek), capped at a year
// of book-level points after per-day aggregation in JS.
const DAILY = `SELECT strategy,trade_date,equity_paise FROM adaptive_candidate_daily WHERE namespace=? AND mode=? ORDER BY trade_date DESC,strategy LIMIT 366`;
// Overview needs trades aggregates AND latest daily equity within the
// <=3-statement budget (incl. the data.mjs summary probe), so both are
// read in one UNION ALL statement, split by the kind discriminator.
const OVERVIEW_AGG_DAILY = `SELECT * FROM (SELECT 'trade' AS kind,strategy,SUM(CASE WHEN exit_date IS NOT NULL THEN 1 ELSE 0 END) AS closed_trades,SUM(CASE WHEN exit_date IS NOT NULL AND net_pnl_paise>0 THEN 1 ELSE 0 END) AS wins,COALESCE(SUM(CASE WHEN exit_date IS NOT NULL THEN net_pnl_paise ELSE 0 END),0) AS net_pnl_paise,SUM(CASE WHEN exit_date IS NULL THEN 1 ELSE 0 END) AS open_positions,AVG(CASE WHEN exit_date IS NOT NULL THEN julianday(exit_date)-julianday(entry_date) END) AS average_hold_days,NULL AS trade_date,NULL AS equity_paise FROM adaptive_candidate_trades WHERE namespace=? AND mode=? GROUP BY strategy ORDER BY strategy LIMIT ${ADAPTIVE_REGISTRY_LIMIT}) UNION ALL SELECT * FROM (SELECT 'daily' AS kind,strategy,NULL,NULL,NULL,NULL,NULL,trade_date,equity_paise FROM adaptive_candidate_daily WHERE namespace=? AND mode=? ORDER BY trade_date DESC,strategy LIMIT 366)`;
const OPEN_WHERE = 'namespace=? AND mode=? AND exit_date IS NULL AND (? IS NULL OR strategy=?) AND (? IS NULL OR entry_date=?)';
const CLOSED_WHERE = 'namespace=? AND mode=? AND exit_date IS NOT NULL AND (? IS NULL OR strategy=?) AND (? IS NULL OR exit_date=?)';
export const ADAPTIVE_SQL = Object.freeze({
  overviewTrades: OVERVIEW_AGG_DAILY,
  overviewPositions: `SELECT strategy,symbol,qty,entry_price,entry_date FROM adaptive_candidate_trades WHERE ${OPEN_WHERE} ORDER BY strategy,symbol,entry_date LIMIT ? OFFSET ?`,
  analyticsTrades: TRADES_AGG,
  analyticsDaily: DAILY,
  positionsCount: `SELECT COUNT(*) AS total FROM (SELECT 1 FROM adaptive_candidate_trades WHERE ${OPEN_WHERE} LIMIT ${COUNT_CAP})`,
  positionsRows: `SELECT strategy,symbol,qty,entry_price,entry_date FROM adaptive_candidate_trades WHERE ${OPEN_WHERE} ORDER BY strategy,symbol,entry_date LIMIT ? OFFSET ?`,
  // Same page of open rows, each LEFT JOINed to its latest stored daily close
  // (one statement, so the marks add no extra read; owner decision 1 Jan 2027).
  positionsRowsMarked: `SELECT p.strategy,p.symbol,p.qty,p.entry_price,p.entry_date,d.close AS mark_close,d.trade_date AS mark_date FROM (SELECT strategy,symbol,qty,entry_price,entry_date FROM adaptive_candidate_trades WHERE ${OPEN_WHERE} ORDER BY strategy,symbol,entry_date LIMIT ? OFFSET ?) p LEFT JOIN daily_ohlcv d ON d.rowid=(SELECT x.rowid FROM daily_ohlcv x WHERE x.symbol=p.symbol ORDER BY x.trade_date DESC LIMIT 1) LIMIT ?`,
  tradesCount: `SELECT COUNT(*) AS total FROM (SELECT 1 FROM adaptive_candidate_trades WHERE ${CLOSED_WHERE} LIMIT ${COUNT_CAP})`,
  tradesRows: `SELECT strategy,symbol,qty,entry_price,exit_price,entry_date,exit_date,net_pnl_paise FROM adaptive_candidate_trades WHERE ${CLOSED_WHERE} ORDER BY exit_date DESC,strategy,symbol LIMIT ? OFFSET ?`,
});
export const ADAPTIVE_TOPPICKS_SQL = Object.freeze({
  // Contract C6 (WP-52.9a): latest bar date, then that date's picks.
  // PK (namespace,bar_date,strategy,rank) seeks, explicit LIMITs.
  date: `SELECT MAX(bar_date) AS bar_date FROM (SELECT bar_date FROM adaptive_top_picks WHERE namespace=? ORDER BY bar_date DESC LIMIT 1) LIMIT 1`,
  rows: `SELECT bar_date,strategy,rank,symbol,ref_close,shares_at_limit,fillable,fill_note,fitness,regime,computed_at FROM adaptive_top_picks WHERE namespace=? AND bar_date=? ORDER BY strategy,rank LIMIT 51`,
});
const num = v => { if (v === null || v === undefined || v === '') return null; const n = Number(v); return Number.isFinite(n) ? n : null; };
const int = v => { const n = num(v); return n !== null && Number.isSafeInteger(n) ? n : null; };
const missingTable = e => /no such (table|column)/i.test(String(e?.message ?? ''));
async function safeSelect(select, sql, args) {
  try { return await select(sql, args); }
  catch (e) { if (missingTable(e)) return []; throw e; }
}
const base = (options, now, market) => ({
  readAt: now.toISOString(),
  namespace: EVIDENCE_NAMESPACES[options.evidence ?? 'live_shadow'] ?? NS,
  book: ADAPTIVE_BOOK,
  evidence: options.evidence ?? 'live_shadow', isArchive: false, market,
});
export function notApplicable(options, now, market) {
  const reason = (options.evidence ?? 'live_shadow') === 'live_paper'
    ? 'N/A for Adaptive paper evidence (simulated fills are shown on the paper desk evidence read)'
    : NOT_APPLICABLE_REASON;
  return {...base(options, now, market), view: options.view, not_applicable: true, reason};
}
function aggregates(rows) {
  const byStrategy = new Map(rows.map(r => [int(r.strategy), r]));
  const per = ADAPTIVE_STRATEGY_IDS.map(id => {
    const r = byStrategy.get(id);
    return {
      strategy: id,
      closed_trades: int(r?.closed_trades) ?? 0,
      wins: int(r?.wins) ?? 0,
      net_pnl_paise: int(r?.net_pnl_paise) ?? 0,
      open_positions: int(r?.open_positions) ?? 0,
      average_hold_days: num(r?.average_hold_days),
    };
  });
  const totals = per.reduce((a, p) => ({
    closed_trades: a.closed_trades + p.closed_trades,
    wins: a.wins + p.wins,
    net_pnl_paise: a.net_pnl_paise + p.net_pnl_paise,
    open_positions: a.open_positions + p.open_positions,
  }), {closed_trades: 0, wins: 0, net_pnl_paise: 0, open_positions: 0});
  const hold = per.filter(p => p.average_hold_days !== null && p.closed_trades > 0);
  const averageHoldDays = hold.length
    ? hold.reduce((a, p) => a + p.average_hold_days * p.closed_trades, 0) / hold.reduce((a, p) => a + p.closed_trades, 0)
    : null;
  return {per, totals, averageHoldDays};
}
function dailyPoints(rows) {
  const byDay = new Map();
  for (const r of rows) {
    const equity = int(r.equity_paise);
    if (equity === null || typeof r.trade_date !== 'string') continue;
    byDay.set(r.trade_date, (byDay.get(r.trade_date) ?? 0) + equity);
  }
  return [...byDay.entries()].sort((a, b) => a[0].localeCompare(b[0]))
    .map(([day, equityPaise]) => ({day, equity_paise: equityPaise}));
}
function latestEquityByStrategy(rows) {
  // Rows arrive newest-first (DAILY order); first row per strategy is
  // its latest equity. Strategies with no daily row stay absent (null
  // downstream), never zero-filled.
  const by = new Map();
  for (const r of rows) {
    const id = int(r.strategy), equity = int(r.equity_paise);
    if (id === null || equity === null || typeof r.trade_date !== 'string') continue;
    if (!by.has(id)) by.set(id, {equity_paise: equity, trade_date: r.trade_date});
  }
  return by;
}
async function readAggregates(select, ns, mode) {
  const [tradeRows, dailyRows] = await Promise.all([
    safeSelect(select, TRADES_AGG, [ns, mode]),
    safeSelect(select, DAILY, [ns, mode]),
  ]);
  return {...aggregates(tradeRows), daily: dailyPoints(dailyRows)};
}
// Marks (owner decision 1 Jan 2027): the latest stored daily_ohlcv close
// per open symbol, labelled as a daily close, never a live price. One
// batched statement for all open symbols; each symbol is a
// (symbol, trade_date) index seek for its newest bar.
export const MARK_BASIS = 'daily_close';
export const MARK_BASIS_LABEL = 'Latest stored daily close (not a live price)';
// Marks joined in the positions statement. If daily_ohlcv is not readable,
// fall back to the plain positions read: marks stay missing, never invented.
async function selectMarked(select, args, plain) {
  try { return await select(ADAPTIVE_SQL.positionsRowsMarked, args); }
  catch (e) {
    if (missingTable(e) || /daily_ohlcv/i.test(String(e?.message ?? ''))) {
      try { return await plain(); } catch (e2) { if (missingTable(e2)) return []; throw e2; }
    }
    throw e;
  }
}
function marksFromJoined(rows) {
  const marks = new Map();
  for (const m of rows) {
    const close = num(m.mark_close);
    if (typeof m.symbol === 'string' && close !== null && close > 0) marks.set(m.symbol, {close, trade_date: typeof m.mark_date === 'string' ? m.mark_date.slice(0, 10) : null});
  }
  return marks;
}
const round2 = v => Math.round(v * 100) / 100;
const positionRow = (r, marks = new Map()) => {
  const qty = int(r.qty), entry = num(r.entry_price);
  const mark = marks.get(r.symbol) ?? null;
  const unreal = mark && qty !== null && entry !== null ? round2((mark.close - entry) * qty) : null;
  return {
  strategy: int(r.strategy), symbol: r.symbol, qty,
  entry_price: entry, entry_at: r.entry_date,
  high_water: null, mark_price: mark ? mark.close : null,
  mark_at: mark ? mark.trade_date : null, mark_date: mark ? mark.trade_date : null,
  mark_basis: mark ? MARK_BASIS : null, mark_basis_label: mark ? MARK_BASIS_LABEL : null,
  updated_at: null,
  mark_age_seconds: null, mark_stale: !mark, mark_state: mark ? 'daily_close' : 'missing',
  unrealized_pnl: unreal,
  unrealized_pct: unreal !== null && entry > 0 ? round2((mark.close - entry) / entry * 100) : null,
  cost_basis: num(r.entry_price) !== null && int(r.qty) !== null ? num(r.entry_price) * int(r.qty) : null,
  market_value: mark && qty !== null ? round2(mark.close * qty) : null, industry: instruments[r.symbol]?.industry ?? null,
  pending_exit: null, pending_exit_since: null, exit_plan: null, entry_pause: null, entry_signal: null,
  };
};

export async function readAdaptiveView(options, select, now, market, day) {
  const evidence = options.evidence ?? 'live_shadow';
  const mode = EVIDENCE_MODES[evidence];
  const ns = EVIDENCE_NAMESPACES[evidence];
  if (!mode || !ns) throw new Error('BAD_REQUEST');
  const isPaper = evidence === 'live_paper';
  if (ADAPTIVE_NA_VIEWS.includes(options.view)) return notApplicable(options, now, market);
  const head = base(options, now, market);
  if (options.view === 'overview') {
    const [aggDailyRows, openRows] = await Promise.all([
      safeSelect(select, OVERVIEW_AGG_DAILY, [ns, mode, ns, mode]),
      selectMarked(select, [ns, mode, null, null, null, null, 20, 0, 20], () => select(ADAPTIVE_SQL.overviewPositions, [ns, mode, null, null, null, null, 20, 0])),
    ]);
    const overviewMarks = marksFromJoined(openRows);
    const marked = openRows.map(r => positionRow(r, overviewMarks));
    const missingMarks = marked.filter(p => p.mark_price === null).length;
    const tradeRows = aggDailyRows.filter(r => r.kind === 'trade');
    const dailyRows = aggDailyRows.filter(r => r.kind === 'daily');
    const {per, totals, averageHoldDays} = aggregates(tradeRows);
    // Unrealized total only when every open position is in the marked
    // page (17 sleeves, page 20) and every mark is present; a partial
    // page or a missing mark stays null, never a partial sum.
    const unrealizedTotal = totals.open_positions === 0 ? 0
      : (marked.length >= totals.open_positions && !missingMarks
        ? round2(marked.reduce((a, p) => a + p.unrealized_pnl, 0)) : null);
    const latestEquity = latestEquityByStrategy(dailyRows);
    const history = dailyPoints(dailyRows);
    const hasShadowRows = dailyRows.length > 0 || totals.closed_trades > 0 || totals.open_positions > 0;
    const shadowEquityPaise = latestEquity.size
      ? [...latestEquity.values()].reduce((a, v) => a + v.equity_paise, 0) : null;
    const latestTradeDate = dailyRows.reduce(
      (a, r) => (typeof r.trade_date === 'string' && (a === null || r.trade_date > a) ? r.trade_date : a), null);
    // Factual empty state: no daily/trade rows for this evidence mode
    // means no shadow run has written yet (e.g. adaptive_eod blocked
    // on the archive). The block reason itself is not stored in these
    // tables, so it is not invented here.
    const shadow = {
      shadowStatus: hasShadowRows ? 'available' : 'empty',
      emptyReason: hasShadowRows ? null
        : isPaper
          ? 'No adaptive paper fills yet — the simulated paper book holds no fills for this evidence yet.'
          : 'No adaptive shadow rows yet — no shadow run has written results for this evidence yet.',
      equity_paise: shadowEquityPaise,
      equity: shadowEquityPaise === null ? null : shadowEquityPaise / 100,
      net_pnl_paise: totals.net_pnl_paise,
      open_positions: totals.open_positions,
      closed_trades: totals.closed_trades,
      latest_trade_date: latestTradeDate,
    };
    return {
      ...head, day, cappedLedger: null, publicLabels: PUBLIC_LABELS, shadow,
      shadowStatus: shadow.shadowStatus, emptyReason: shadow.emptyReason,
      totals: {
        filledOrders: isPaper ? totals.closed_trades + totals.open_positions : 0,
        closedTrades: totals.closed_trades,
        todayFills: isPaper ? openRows.filter(r => r.entry_date === day).length : 0,
        openPositions: totals.open_positions, realized: totals.net_pnl_paise / 100,
        unrealized: unrealizedTotal,
        total: unrealizedTotal === null ? null : round2(totals.net_pnl_paise / 100 + unrealizedTotal),
        daily: null, staleMarks: missingMarks, missingMarks,
        mark_basis: MARK_BASIS, mark_basis_label: MARK_BASIS_LABEL,
        pendingSignals: 0,
        equity: shadow.equity, equity_paise: shadow.equity_paise,
      },
      closedStats: {
        count: totals.closed_trades,
        winRate: totals.closed_trades ? totals.wins / totals.closed_trades * 100 : null,
        averageHoldDays, matchedClosures: totals.closed_trades,
      },
      signalsToday: 0, demoTrades: [], positions: marked,
      performance: per.map(p => ({
        strategy: p.strategy, closedTrades: p.closed_trades,
        winRate: p.closed_trades ? p.wins / p.closed_trades * 100 : null,
        realized: p.net_pnl_paise / 100, openPositions: p.open_positions,
        netPnlPaise: p.net_pnl_paise,
        equityPaise: latestEquity.get(p.strategy)?.equity_paise ?? null,
        equity: latestEquity.has(p.strategy) ? latestEquity.get(p.strategy).equity_paise / 100 : null,
        tradeDate: latestEquity.get(p.strategy)?.trade_date ?? null,
      })),
      dailyHistory: history, latestSnapshot: history.at(-1) ?? null,
      // Paper evidence: the open rows ARE the simulated entry fills
      // (bounded to the 20 overview positions above); shadow/replay
      // have no fills and stay empty, never invented.
      recentFills: isPaper ? openRows.map(r => ({
        id: null, strategy: int(r.strategy), symbol: r.symbol, side: 'BUY',
        qty: int(r.qty), price: num(r.entry_price), filled_at: r.entry_date,
      })) : [],
      recentSignals: [], lastRuns: [], quoteAudit: [],
      coverage: {watermarks: 0, excluded_bars: 0, pending_signals: 0, signals_today: 0},
    };
  }
  if (options.view === 'analytics') {
    const {per, totals, daily} = await readAggregates(select, ns, mode);
    const empty = () => ({gross_paise: 0, accrued_cost_paise: 0, open_entry_cost_paise: 0, missing_costs: 0, missing_marks: 0, stale_marks: 0, fills: 0, closed_trades: 0, wins: 0, open_positions: 0, gross_total_paise: 0, net_total_accrued_paise: 0, win_rate: null});
    const finish = (g, p) => ({
      ...g, gross_paise: p.net_pnl_paise, closed_trades: p.closed_trades, wins: p.wins,
      open_positions: p.open_positions, missing_marks: p.open_positions, stale_marks: p.open_positions,
      gross_total_paise: p.open_positions ? null : p.net_pnl_paise,
      net_total_accrued_paise: p.open_positions ? null : p.net_pnl_paise,
      win_rate: p.closed_trades ? p.wins / p.closed_trades * 100 : null,
    });
    const totalRow = finish(empty(), totals);
    const components = ['brokerage', 'exchange', 'sebi', 'ipft', 'clearing', 'stt', 'stamp', 'gst', 'dp', 'dp_gst'];
    return {
      ...head, available: true, totals: totalRow,
      strategies: per.map(p => ({strategy: p.strategy, ...finish(empty(), p)})),
      cohorts: ['single', 'exactly_2', 'exactly_3', '4_plus', 'unavailable'].map(cohort => ({
        cohort, ...(cohort === 'unavailable' ? totalRow : empty()),
      })),
      capped_master_ledger: null, adaptive: null, public_labels: PUBLIC_LABELS,
      policy: null, policyCurrent: false,
      // Shadow net P&L already embeds modelled charges; the split is not
      // stored, so it is unavailable (null), never shown as zero charges.
      charge_breakdown_paise: Object.fromEntries(components.map(k => [k, null])),
      ledger_reconciled: false,
      gross_realized_paise: totals.net_pnl_paise, net_realized_paise: totals.net_pnl_paise,
      net_unrealized_accrued_paise: totals.open_positions ? null : 0,
      estimated_exit_cost_paise: null, net_after_estimated_exit_paise: null,
      eods: daily.map(d => ({
        day: d.day, as_of: null, gross_total_paise: null, net_total_accrued_paise: null,
        daily_gross_paise: null, daily_net_accrued_paise: null,
        closing_valuation_complete: false, daily_baseline_known: false,
        revaluation: false, mark_basis: null, official_close_status: null,
        official_close_reason: null, daily_baseline_day: null, performance: null,
        equity_paise: d.equity_paise,
      })),
      outages: [], weekly: null, calendarCurrent: true, sessionExpected: false,
      heartbeatStale: false, health: null, funded_capital: null, demoExcluded: true,
    };
  }
  if (options.view === 'adaptive-toppicks') {
    // Same envelope family as view=toppicks (page shape), C6 row keys,
    // plus top-level cash_gate. The table stores no gate marker, so
    // rows present reads green and no rows reads unknown -- red is
    // only ever written as zero picks by the publisher, which this
    // read cannot distinguish from not-yet-published, so it is never
    // invented here.
    const dates = await safeSelect(select, ADAPTIVE_TOPPICKS_SQL.date, [NS]);
    const barDate = dates[0]?.bar_date ?? null;
    if (!barDate) {
      return {...head, view: options.view, page: options.page,
        limit: options.limit, total: 0, rows: [], available: false,
        reason: 'adaptive_top_picks_unavailable', cash_gate: 'unknown',
        bar_date: null};
    }
    const raw = await safeSelect(select, ADAPTIVE_TOPPICKS_SQL.rows, [NS, barDate]);
    const rows = raw.map(r => ({
      bar_date: r.bar_date, strategy: int(r.strategy), rank: int(r.rank),
      symbol: r.symbol ?? null, ref_close: num(r.ref_close),
      shares_at_limit: int(r.shares_at_limit),
      fillable: int(r.fillable) === 1 ? 1 : 0,
      fill_note: typeof r.fill_note === 'string' && r.fill_note.length <= 160 ? r.fill_note : null,
      fitness: ['best', 'partial', 'not', 'unclassified'].includes(r.fitness) ? r.fitness : 'unclassified',
      regime: ['bull', 'pullback', 'choppy', 'bear', 'unclassified'].includes(r.regime) ? r.regime : 'unclassified',
      computed_at: r.computed_at ?? null,
    }));
    return {...head, view: options.view, page: options.page,
      limit: options.limit, total: rows.length, rows, available: true,
      cash_gate: rows.length ? 'green' : 'unknown', bar_date: barDate};
  }
  if (options.view === 'positions' || options.view === 'trades') {
    const isPositions = options.view === 'positions';
    const strategy = options.strategy ?? null;
    const scopeDay = options.scope === 'today' ? day : null;
    const args = [ns, mode, strategy, strategy, scopeDay, scopeDay];
    const [count, rows] = await Promise.all([
      safeSelect(select, isPositions ? ADAPTIVE_SQL.positionsCount : ADAPTIVE_SQL.tradesCount, args),
      isPositions
        ? selectMarked(select, [...args, options.limit, (options.page - 1) * options.limit, options.limit], () => select(ADAPTIVE_SQL.positionsRows, [...args, options.limit, (options.page - 1) * options.limit]))
        : safeSelect(select, ADAPTIVE_SQL.tradesRows, [...args, options.limit, (options.page - 1) * options.limit]),
    ]);
    const total = int(count[0]?.total) ?? 0;
    const pageHead = {...head, view: options.view, page: options.page, limit: options.limit, total};
    if (isPositions) {
      const marks = marksFromJoined(rows);
      return {...pageHead, pausesAvailable: false, mark_basis: MARK_BASIS,
        mark_basis_label: MARK_BASIS_LABEL, rows: rows.map(r => positionRow(r, marks))};
    }
    return {
      ...pageHead, totalCapped: total >= COUNT_CAP, costsAvailable: false, stopEventsAvailable: false,
      pairing: isPaper
        ? 'Adaptive paper round trips are stored as one row per entry/exit pair in the simulated paper book; charges are not split out.'
        : 'Shadow round trips are stored as one row per entry/exit pair; charges are embedded in net P&L and are not split out.',
      rows: rows.map(r => {
        const entry = num(r.entry_price), exit = num(r.exit_price), qty = int(r.qty);
        const netPaise = int(r.net_pnl_paise);
        const opened = Date.parse(r.entry_date), closed = Date.parse(r.exit_date);
        return {
          id: null, strategy: int(r.strategy), symbol: r.symbol, qty,
          exit_price: exit, closed_at: r.exit_date, exit_quote_at: null, exit_reason: null,
          realized_pnl: netPaise === null ? null : netPaise / 100,
          entry_fill_id: null, entry_qty: qty, entry_price: entry, opened_at: r.entry_date,
          entry_reason: null, entry_signal_id: null, entry_matched: entry !== null,
          pnl_pct: entry > 0 && exit !== null ? (exit - entry) / entry * 100 : null,
          hold_hours: Number.isFinite(opened) && Number.isFinite(closed) ? (closed - opened) / 3600000 : null,
          charges_paise: null, net_pnl_paise: netPaise,
          entry_costs: null, exit_costs: null,
          industry: instruments[r.symbol]?.industry ?? null, exit_plan: null,
          break_even: null,
          net_pnl_pct: netPaise !== null && entry > 0 && qty ? netPaise / (Math.round(entry * 100) * qty) * 100 : null,
        };
      }),
    };
  }
  throw new Error('BAD_REQUEST');
}
