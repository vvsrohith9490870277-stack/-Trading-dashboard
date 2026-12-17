// Pure helpers for the Adaptive Engine screen (src/portal/AdaptiveEngine.jsx).
// Nothing here invents a number. Candidate metrics come only from the live
// shadow tables (adaptive_candidate_daily / adaptive_candidate_trades,
// namespace adaptive_v1) read by server/automation-read.mjs. When those
// tables are empty or unavailable the screen shows "not available yet" —
// never the synthetic 21 Nov 2026 fixture numbers that used to be loaded
// from public/data/adaptive-compare.json (JM-9). A missing value is null.
export const NOT_AVAILABLE = 'not available';
export const NOT_AVAILABLE_YET = 'not available yet';
export const PROMOTION_NOT_EVALUATED = 'not yet evaluated on live data';
export const MAIN_IDS = [1, 2, 3, 4, 5, 6, 7];
export const CANDIDATE_IDS = [101, 102, 103, 104, 105, 106, 107, 108, 109];
// The compare's own floor: below this a sample is labelled insufficient_sample.
export const MIN_TRADES_FOR_SAMPLE = 30;

// Live shadow state for the candidate table: 'live' when the shadow tables
// hold rows, 'empty' when they exist but hold none, 'unavailable' when the
// read failed or has not loaded. Empty/unavailable both render
// "not available yet"; neither ever falls back to synthetic data.
export function shadowState(shadow) {
  if (!shadow || shadow.available !== true) return 'unavailable';
  return (shadow.candidates ?? []).length ? 'live' : 'empty';
}

// Candidate table rows (live shadow metrics only). A candidate with no live
// row keeps null metrics and an explicit missing reason.
export function candidateRows(catalogue, shadow) {
  const list = catalogue?.candidates ?? [];
  const live = new Map((shadow?.candidates ?? []).map(c => [Number(c.strategy), c]));
  const state = shadowState(shadow);
  return CANDIDATE_IDS.map(id => {
    const meta = list.find(c => Number(c.id) === id) ?? null;
    const row = live.get(id) ?? null;
    const closed = row ? Number(row.closed_trades ?? 0) : null;
    return {
      id, kind: 'candidate',
      name: meta?.name ?? `Candidate ${id}`,
      source: meta?.source ?? null, tier: meta?.tier ?? null,
      warmStartDays: meta?.warm_start_days ?? null,
      status: meta?.status ?? 'shadow_only',
      live: row,
      tradeDate: row?.trade_date ?? null,
      equityPaise: row?.equity_paise ?? null,
      trades: closed,
      winRate: row && closed > 0 ? Number(row.wins ?? 0) / closed * 100 : null,
      netPnlPaise: row?.net_pnl_paise ?? null,
      meanReturn: null, avgHoldDays: null,
      sampleLabel: row ? (closed >= MIN_TRADES_FOR_SAMPLE ? 'sufficient' : 'insufficient_sample') : null,
      missingReason: row ? null
        : state === 'live' ? 'no live shadow row for this candidate yet'
        : state === 'empty' ? 'live shadow tables are empty — not available yet'
        : 'live shadow read unavailable — not available yet',
    };
  });
}

// Main-7 rows from historical.json. Holding period is NOT in the export:
// metrics carry closed trades, win rate and mean gross return only, so the
// average hold is null ("not available") rather than derived from the 10
// top/bottom trades, which would not be an average over all trades.
export function mainRows(history) {
  const list = history?.strategies ?? [];
  return MAIN_IDS.map(id => {
    const s = list.find(x => Number(x.id) === id) ?? null;
    const m = s?.metrics ?? null;
    return {
      id, kind: 'main',
      name: s?.name ?? `Strategy ${id}`,
      trades: m?.closed_trades ?? null,
      winRate: m?.win_rate_pct ?? null,
      meanReturn: m?.mean_gross_return_pct ?? null,
      medianReturn: m?.median_gross_return_pct ?? null,
      openPositions: m?.open_positions ?? null,
      avgHoldDays: null,
      holdMissingReason: 'historical.json has no average holding period',
      monthly: s?.monthly ?? null,
    };
  });
}

// Filter health: is live shadow data present and complete enough to judge?
export function adaptiveHealth(shadow) {
  const state = shadowState(shadow);
  if (state === 'unavailable') return {available: false, state, checks: [{label: 'Live shadow tables', value: NOT_AVAILABLE_YET, ok: false}]};
  const present = new Set((shadow.candidates ?? []).map(c => Number(c.strategy)));
  const missing = CANDIDATE_IDS.filter(id => !present.has(id));
  const insufficient = (shadow.candidates ?? [])
    .filter(c => Number(c.closed_trades ?? 0) < MIN_TRADES_FOR_SAMPLE)
    .map(c => Number(c.strategy));
  return {
    available: true, state,
    latestTradeDate: shadow.latest_trade_date ?? null,
    daysObserved: Number(shadow.days_observed ?? 0),
    minTrades: MIN_TRADES_FOR_SAMPLE,
    missingCandidates: missing, insufficientCandidates: insufficient,
    checks: [
      {label: 'Live shadow tables', value: state === 'live' ? 'rows present' : 'empty', ok: state === 'live'},
      {label: 'Latest live shadow date', value: shadow.latest_trade_date ?? NOT_AVAILABLE_YET, ok: Boolean(shadow.latest_trade_date)},
      {label: 'Forward shadow days observed', value: String(shadow.days_observed ?? 0), ok: Number(shadow.days_observed) > 0},
      {label: 'Candidates with a live shadow row', value: `${CANDIDATE_IDS.length - missing.length} of ${CANDIDATE_IDS.length}`, ok: missing.length === 0},
      {label: 'Candidates with a sufficient sample', value: `${present.size - insufficient.length} of ${CANDIDATE_IDS.length}`, ok: present.size > 0 && insufficient.length === 0},
    ],
  };
}

export function mainHealth(history) {
  if (!history) return {available: false, checks: [{label: 'Research export', value: 'not available', ok: false}]};
  const c = history.coverage ?? {};
  const verification = history.verification ?? [];
  return {
    available: true,
    asOf: history.asOf ?? null,
    coverage: c,
    verificationCount: verification.length,
    caveatCount: (history.caveats ?? []).length,
    checks: [
      {label: 'Research export', value: history.asOf ? `as of ${history.asOf}` : 'loaded', ok: Boolean(history.asOf)},
      {label: 'Universe coverage', value: `${c.current ?? '?'} current of ${c.universe ?? '?'} (missing ${c.missing ?? '?'}, stale ${c.stale ?? '?'})`, ok: Number(c.missing) === 0 && Number(c.stale) === 0},
      {label: 'Strategies verified', value: `${verification.length} of 7`, ok: verification.length === 7},
      {label: 'Caveats recorded', value: String((history.caveats ?? []).length), ok: true},
    ],
  };
}

// --- Task 3: recent trend, trailing window, promotion / demotion (proposed) ---

// Full calendar months in the export: the export month itself is partial
// (asOf is a day inside it), so it is excluded. A month with no closed trades
// is absent from the breakdown and counts as unavailable, never zero.
export function fullMonths(monthly, asOf) {
  const month = String(asOf ?? '').slice(0, 7);
  return (monthly ?? []).filter(m => m.period < month && Number(m.closed) > 0)
    .sort((a, b) => a.period.localeCompare(b.period));
}

// Recent trend, exact definition (stated on the screen too):
//   recent month = last full month with closed trades;
//   prior month  = the full month before it;
//   long-run mean = unweighted mean of the monthly mean returns over all full
//   months with closed trades.
// Label: Improving if the recent mean is above BOTH the prior month and the
// long-run mean; Worsening if below BOTH; otherwise Mixed.
export function recentTrend(monthly, asOf) {
  const full = fullMonths(monthly, asOf);
  if (full.length < 2) return null;
  const recent = full.at(-1), prior = full.at(-2);
  const longRunMean = full.reduce((s, m) => s + Number(m.mean), 0) / full.length;
  const label = recent.mean > prior.mean && recent.mean > longRunMean
    ? 'Improving'
    : recent.mean < prior.mean && recent.mean < longRunMean ? 'Worsening' : 'Mixed';
  return {period: recent.period, trades: recent.closed, winRate: recent.winRate, mean: recent.mean,
    priorPeriod: prior.period, priorMean: prior.mean, longRunMean, label};
}

// Trailing 12 full months ending at the recent month, trade-weighted:
// mean = sum(closed * mean) / sum(closed); win rate the same way.
export function trailing12(monthly, asOf) {
  const full = fullMonths(monthly, asOf);
  if (!full.length) return null;
  const win = full.slice(-12);
  const trades = win.reduce((s, m) => s + Number(m.closed), 0);
  if (!trades) return null;
  return {from: win[0].period, to: win.at(-1).period, trades,
    mean: win.reduce((s, m) => s + Number(m.closed) * Number(m.mean), 0) / trades,
    winRate: win.reduce((s, m) => s + Number(m.closed) * Number(m.winRate), 0) / trades};
}

// PROPOSED promotion criteria (candidate -> main). A proposal only: nothing
// here promotes anything, and every promotion still needs Grok's review and
// VVS's approval. Judged on FORWARD shadow (observed, net of costs), never on
// the synthetic replay. Sources: NIFTY 50 / Next 50 review practice (fixed
// semi-annual review, full checklist, six-month data window) and the
// backtest sample-size arithmetic (30 trades is a floor, not a target;
// ~100 trades is where a trend starts to show).
export const PROPOSED_PROMOTION = {
  minForwardTrades: 100,
  minForwardSessions: 252, // ~12 months of sessions
  minWinRatePct: 30,
  maxDrawdownPct: 15,
  maxOverlapPct: 50,
  reviewCycle: 'semi-annual, NIFTY-style (data cutoffs 31 Jan / 31 Jul)',
  manualReview: 'Rules frozen for the whole shadow window; window covers at least one down month; recent trend not worsening; out-of-sample confirmation. Grok review + VVS approval required in all cases.',
};

// Read-only promotion label for one candidate (JM-30). Until a candidate
// has enough live forward-shadow trades and observed days to judge, the
// verdict is PROMOTION_NOT_EVALUATED — the promotion machinery has never
// run on live data and the screen must say so, not imply it is active.
export function promotionLabel(shadow, id) {
  const row = (shadow?.candidates ?? []).find(c => Number(c.strategy) === Number(id)) ?? null;
  const trades = Number(row?.closed_trades ?? 0);
  const days = Number(shadow?.days_observed ?? 0);
  if (!row || trades < PROPOSED_PROMOTION.minForwardTrades || days < PROPOSED_PROMOTION.minForwardSessions) {
    return {verdict: PROMOTION_NOT_EVALUATED, reasons: [
      row
        ? `${trades} live closed trades over ${days} observed days (need ≥ ${PROPOSED_PROMOTION.minForwardTrades} trades and ≥ ${PROPOSED_PROMOTION.minForwardSessions} sessions before promotion can be evaluated)`
        : 'no live shadow row yet — promotion has not been evaluated on live data',
    ]};
  }
  const winRate = trades > 0 ? Number(row.wins ?? 0) / trades * 100 : 0;
  const checks = [
    {key: 'sample', pass: trades >= PROPOSED_PROMOTION.minForwardTrades,
      text: `${trades} live closed trades (need ≥ ${PROPOSED_PROMOTION.minForwardTrades})`},
    {key: 'duration', pass: days >= PROPOSED_PROMOTION.minForwardSessions,
      text: `${days} observed live days (need ≥ ${PROPOSED_PROMOTION.minForwardSessions}, ~12 months)`},
    {key: 'edge', pass: Number(row.net_pnl_paise ?? 0) > 0 && winRate >= PROPOSED_PROMOTION.minWinRatePct,
      text: `net shadow P&L ${Number(row.net_pnl_paise ?? 0) > 0 ? 'positive' : 'not positive'}, win ${winRate.toFixed(1)}% (need net > 0 and win ≥ ${PROPOSED_PROMOTION.minWinRatePct}%)`},
  ];
  const failed = checks.filter(c => !c.pass);
  return {verdict: failed.length ? 'no' : 'yes', reasons: checks.map(c => `${c.pass ? '✓' : '✗'} ${c.text}`), checks};
}

// PROPOSED demotion watch (main -> adaptive). A watch flag only, never an
// automatic move: trailing-12-month mean gross return below 0% AND the recent
// trend worsening. Reviewed semi-annually; a single bad year never demotes
// on its own. Grok review + VVS approval required.
export function demotionWatch(mainRow) {
  const t12 = mainRow.trailing12, trend = mainRow.trend;
  if (!t12 || !trend) return {watch: false, evaluable: false, reasons: ['not evaluable — monthly breakdown missing']};
  const watch = Number(t12.mean) < 0 && trend.label === 'Worsening';
  return {watch, evaluable: true, reasons: [
    `trailing 12m mean ${Number(t12.mean).toFixed(2)}% / trade (${t12.from} to ${t12.to}, ${t12.trades} trades)`,
    `recent trend ${trend.label} (${trend.period} mean ${Number(trend.mean).toFixed(2)}% vs prior ${Number(trend.priorMean).toFixed(2)}% and long-run ${Number(trend.longRunMean).toFixed(2)}%)`,
  ]};
}

// Main-7 rows enriched with trend + trailing-12m analytics (Task 3).
export function mainAnalyticsRows(history) {
  return mainRows(history).map(r => {
    const trend = recentTrend(r.monthly, history?.asOf);
    const t12 = trailing12(r.monthly, history?.asOf);
    const row = {...r, trend, trailing12: t12};
    row.demotion = demotionWatch(row);
    return row;
  });
}
