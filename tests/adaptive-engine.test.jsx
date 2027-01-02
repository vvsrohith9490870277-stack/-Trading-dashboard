// @vitest-environment jsdom
// Adaptive Engine screen: renders from the real data files, shows
// "not available" where no real source exists, and never invents a number.
import {readFileSync} from 'node:fs';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {act, cleanup, fireEvent, render, screen} from '@testing-library/react';
import Portal from '../src/portal/Portal';
import AdaptiveEngine from '../src/portal/AdaptiveEngine';
import {clearStaticCache} from '../src/portal/data';
import {
  adaptiveHealth, candidateRows, demotionWatch, fullMonths, mainAnalyticsRows,
  mainHealth, mainRows, promotionLabel, recentTrend, trailing12,
} from '../src/portal/adaptive';


// Owner decision 1 Jan 2027: the Adaptive Engine screen opens on Live paper.
// Tests of the live-shadow honesty rules switch to the Live shadow tab first.
async function openLiveShadow() {
  await screen.findByRole('tab', {name: /Live shadow/});
  await act(async () => { fireEvent.click(screen.getByRole('tab', {name: /Live shadow/})); });
}

const emptyShadow = {available: true, latest_trade_date: null, days_observed: 0, candidates: []};
const realCatalogue = JSON.parse(readFileSync(process.cwd() + '/public/data/adaptive-candidates.json', 'utf8'));

const overview = {
  readAt: '2026-11-09T11:00:00.000Z', namespace: 'paper_v2', day: '2026-11-09',
  market: {open: false, label: 'NSE session closed'},
  totals: {filledOrders: 0, closedTrades: 0, todayFills: 0, openPositions: 0, realized: 0, unrealized: 0, total: 0, daily: null, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  cappedLedger: {available: true, master_capital_paise: 700000000, cash_paise: 700000000, equity_paise: 700000000, headline_net_pnl_paise: 0, capital_return_pct: 0, max_positions_per_sleeve: 9, sleeves: {}},
  closedStats: {count: 0, winRate: null, averageHoldDays: null, matchedClosures: 0},
  performance: [], positions: [], dailyHistory: [], recentFills: [], recentSignals: [], lastRuns: [], quoteAudit: [], demoTrades: [],
};

function mockNetwork({compareFails = false, shadow = null} = {}) {
  clearStaticCache();
  vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url);
    if (u.startsWith('/api/dashboard')) {
      const view = new URLSearchParams(u.split('?')[1]).get('view');
      if (view === 'overview') return {ok: true, json: async () => overview};
      if (view === 'analytics') return {ok: true, json: async () => ({adaptive: {shadow_candidates: shadow}, book: 'adaptive', evidence: 'live_shadow', available: true, strategies: (shadow?.candidates ?? []).map(c => ({strategy: c.strategy, closed_trades: c.closed_trades, wins: c.wins, gross_paise: c.net_pnl_paise, open_positions: 0, win_rate: c.closed_trades ? c.wins / c.closed_trades * 100 : null}))})};
      return {ok: true, json: async () => ({total: 0, page: 1, limit: 25, rows: []})};
    }
    if (compareFails && u === '/data/adaptive-compare.json') return {ok: false, json: async () => ({})};
    return {ok: true, json: async () => JSON.parse(readFileSync(process.cwd() + '/public' + u.split('?')[0], 'utf8'))};
  }));
}

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, '', '/'); });

const monthly = (rows) => rows.map(([period, closed, winRate, mean]) => ({period, closed, winRate, mean, median: mean}));

describe('adaptive logic', () => {
  it('candidate rows have no live metrics when shadow tables are empty, never synthetic', () => {
    const rows = candidateRows(realCatalogue, emptyShadow);
    expect(rows.map(r => r.id)).toEqual([101, 102, 103, 104, 105, 106, 107, 108, 109, 201, 202, 203, 204, 205, 206, 207, 208]);
    for (const r of rows) {
      expect(r.winRate).toBeNull();
      expect(r.trades).toBeNull();
      expect(r.netPnlPaise).toBeNull();
      expect(r.live).toBeNull();
      // All 17 live from Mon 2027-01-04: empty shadow is explicit
      // not-available-yet for every candidate, A1-A8 included.
      expect(r.missingReason).toMatch(/not available yet/);
      expect(r.status).toBe('shadow');
      expect(r.synthetic).toBeUndefined();
    }
    expect(rows.find(r => r.id === 107).name).toMatch(/protective stop/);
    expect(rows.find(r => r.id === 108).name).toMatch(/time stop/);
    const seeded = candidateRows(realCatalogue, {available: true, latest_trade_date: '2026-12-16', days_observed: 3,
      candidates: [{strategy: 102, trade_date: '2026-12-16', equity_paise: 50123400, closed_trades: 4, wins: 3, net_pnl_paise: 123400}]});
    expect(seeded.find(r => r.id === 102)).toMatchObject({trades: 4, winRate: 75, netPnlPaise: 123400, missingReason: null});
    expect(seeded.find(r => r.id === 105).missingReason).toMatch(/no live shadow row/);
  });

  it('main rows read metrics from historical.json and have no average hold', () => {
    const history = JSON.parse(readFileSync(process.cwd() + '/public/data/historical.json', 'utf8'));
    const rows = mainRows(history);
    expect(rows).toHaveLength(7);
    expect(rows.find(r => r.id === 4)).toMatchObject({trades: 10820, winRate: 36.081330868761555, meanReturn: 10.082743485152076, avgHoldDays: null});
    expect(rows.find(r => r.id === 5)).toMatchObject({winRate: 69.4211319130622, meanReturn: 1.604649342263887});
    for (const r of rows) expect(r.holdMissingReason).toMatch(/no average holding period/);
  });

  it('recent trend uses the last full month, never the partial export month', () => {
    const m = monthly([
      ['2026-08', 100, 40, 1.0], ['2026-09', 100, 40, 2.0],
      ['2026-10', 100, 40, 3.0], ['2026-11', 5, 40, 99.0],
    ]);
    const t = recentTrend(m, '2026-11-06');
    expect(t).toMatchObject({period: '2026-10', priorPeriod: '2026-09', priorMean: 2.0, mean: 3.0, label: 'Improving'});
    expect(t.longRunMean).toBeCloseTo(2.0);
    const down = recentTrend(monthly([
      ['2026-08', 100, 40, 5.0], ['2026-09', 100, 40, 2.0], ['2026-10', 100, 40, 1.0],
    ]), '2026-11-06');
    expect(down.label).toBe('Worsening');
    const mixed = recentTrend(monthly([
      ['2026-08', 100, 40, 0.0], ['2026-09', 100, 40, 2.0], ['2026-10', 100, 40, 1.0],
    ]), '2026-11-06');
    expect(mixed.label).toBe('Mixed');
    expect(recentTrend(monthly([['2026-10', 100, 40, 1.0]]), '2026-11-06')).toBeNull();
    expect(recentTrend([], '2026-11-06')).toBeNull();
  });

  it('trailing 12m is trade-weighted over the last 12 full months', () => {
    const periods = [];
    for (let y = 2025; y <= 2026; y++) for (let mo = 1; mo <= 12; mo++) periods.push(`${y}-${String(mo).padStart(2, '0')}`);
    const rows = periods.slice(0, 14).map((p, i) => [p, 10, 50, i]);
    // months 2025-01..2026-02, means 0..13: last 12 are 2025-03..2026-02, means 2..13
    const t = trailing12(monthly(rows), '2026-11-06');
    expect(t.trades).toBe(120);
    expect(t.mean).toBeCloseTo((2 + 3 + 4 + 5 + 6 + 7 + 8 + 9 + 10 + 11 + 12 + 13) / 12);
    expect(t.from).toBe('2025-03');
    expect(t.to).toBe('2026-02');
  });

  it('promotion is not yet evaluated on live data until live sample is sufficient', () => {
    expect(promotionLabel(emptyShadow, 102).verdict).toBe('not yet evaluated on live data');
    expect(promotionLabel(null, 102).verdict).toBe('not yet evaluated on live data');
    const small = {available: true, latest_trade_date: '2026-12-16', days_observed: 300,
      candidates: [{strategy: 102, trade_date: '2026-12-16', equity_paise: 1, closed_trades: 40, wins: 20, net_pnl_paise: 100}]};
    expect(promotionLabel(small, 102).verdict).toBe('not yet evaluated on live data');
    const good = {available: true, latest_trade_date: '2026-12-16', days_observed: 300,
      candidates: [{strategy: 102, trade_date: '2026-12-16', equity_paise: 1, closed_trades: 150, wins: 68, net_pnl_paise: 100000}]};
    expect(promotionLabel(good, 102).verdict).toBe('yes');
    const bad = {available: true, latest_trade_date: '2026-12-16', days_observed: 300,
      candidates: [{strategy: 102, trade_date: '2026-12-16', equity_paise: 1, closed_trades: 150, wins: 20, net_pnl_paise: -100000}]};
    expect(promotionLabel(bad, 102).verdict).toBe('no');
  });

  it('demotion watch needs a negative trailing 12m AND a worsening trend', () => {
    const watch = demotionWatch({trailing12: {mean: -0.02, from: '2025-11', to: '2026-10', trades: 100}, trend: {label: 'Worsening', period: '2026-10', mean: -1.21, priorMean: 0.88, longRunMean: 0.82}});
    expect(watch.watch).toBe(true);
    const calm = demotionWatch({trailing12: {mean: 0.08, from: '2025-11', to: '2026-10', trades: 100}, trend: {label: 'Worsening', period: '2026-10', mean: -1.72, priorMean: 1.7, longRunMean: 3.44}});
    expect(calm.watch).toBe(false);
    const mixed = demotionWatch({trailing12: {mean: -0.5, from: '2025-11', to: '2026-10', trades: 100}, trend: {label: 'Mixed', period: '2026-10', mean: 2.93, priorMean: 2.47, longRunMean: 7.11}});
    expect(mixed.watch).toBe(false);
    expect(demotionWatch({trailing12: null, trend: null}).evaluable).toBe(false);
  });

  it('filter health reports empty live shadow honestly', () => {
    const a = adaptiveHealth(emptyShadow);
    expect(a.state).toBe('empty');
    expect(a.daysObserved).toBe(0);
    expect(a.missingCandidates).toEqual([101, 102, 103, 104, 105, 106, 107, 108, 109, 201, 202, 203, 204, 205, 206, 207, 208]);
    expect(a.checks.find(c => c.label === 'Forward shadow days observed').ok).toBe(false);
    expect(adaptiveHealth(null).available).toBe(false);
    const history = JSON.parse(readFileSync(process.cwd() + '/public/data/historical.json', 'utf8'));
    const m = mainHealth(history);
    expect(m.asOf).toBe('2026-11-06');
    expect(m.coverage).toMatchObject({universe: 751, current: 692, missing: 52, stale: 7});
    expect(m.checks.find(c => c.label === 'Universe coverage').ok).toBe(false);
    expect(mainHealth(null).available).toBe(false);
  });

  it('main analytics: S7 is the only demotion watch, S1/S3/S5/S6/S7 worsening, S2/S4 mixed', () => {
    const history = JSON.parse(readFileSync(process.cwd() + '/public/data/historical.json', 'utf8'));
    const rows = mainAnalyticsRows(history);
    expect(rows.map(r => r.trend.label)).toEqual(['Worsening', 'Mixed', 'Worsening', 'Mixed', 'Worsening', 'Worsening', 'Worsening']);
    expect(rows.map(r => r.trend.period)).toEqual(Array(7).fill('2026-10'));
    expect(rows.filter(r => r.demotion.watch).map(r => r.id)).toEqual([7]);
    expect(rows.find(r => r.id === 7).trailing12.mean).toBeCloseTo(-0.02, 1);
    expect(rows.find(r => r.id === 1).trailing12.mean).toBeCloseTo(0.08, 1);
    expect(fullMonths(rows[0].monthly, '2026-11-06').at(-1).period).toBe('2026-10');
  });
});

describe('adaptive engine screen', () => {
  it('renders the route, candidates as not available yet, and no synthetic panel', async () => {
    mockNetwork();
    window.history.replaceState(null, '', '/adaptive-engine');
    render(<Portal/>);
    await screen.findByText('Adaptive Engine', {selector: 'h1'});
    await openLiveShadow();
    expect(screen.getByRole('link', {name: 'Adaptive Engine'})).toHaveAttribute('href', '/adaptive-engine');
    for (const name of ['Minervini Trend Template', 'Connors RSI(2)', 'Bollinger squeeze', 'Wilder ADX', '12-1 cross-sectional', 'Sector-adjusted 12-1']) {
      expect(screen.getAllByText(name, {exact: false}).length).toBeGreaterThanOrEqual(1);
    }
    expect(screen.getAllByText(/not available yet/).length).toBeGreaterThan(2);
    expect(screen.getAllByText('N/A').length).toBeGreaterThan(10);
    expect(screen.queryByText(/Synthetic fixture/)).toBeNull();
    expect(screen.queryByText('-4.86%', {exact: false})).toBeNull();
    // 17 candidates: C101-C109 shadow + A1-A8 replay-only, each with
    // no live metrics; promotion not yet evaluated on live data.
    expect(screen.getAllByText('not yet evaluated on live data').length).toBeGreaterThanOrEqual(9);
    expect(screen.queryByRole('button', {name: /promote|demote/i})).toBeNull();
  });

  it('shows the main-7 comparison with real figures, trend and demotion watch', async () => {
    mockNetwork();
    render(<AdaptiveEngine/>);
    await screen.findByText('Main 7 strategies — the comparison');
    expect(screen.getByText('10.08%', {exact: false})).toBeInTheDocument();
    expect(screen.getByText('69.4%', {exact: false})).toBeInTheDocument();
    expect(screen.getByText('27,669', {exact: false})).toBeInTheDocument();
    expect(screen.getAllByText('Worsening').length).toBeGreaterThanOrEqual(5);
    expect(screen.getAllByText('Mixed').length).toBe(2);
    expect(screen.getByText('Demotion watch (proposed)')).toBeInTheDocument();
    expect(screen.getAllByText('watch').length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('Proposed promotion / demotion criteria')).toBeInTheDocument();
    expect(screen.getByText(/Nothing here moves a strategy/)).toBeInTheDocument();
    expect(screen.getByText(/≥ 100 closed trades in forward shadow/)).toBeInTheDocument();
    expect(screen.getAllByRole('img').length).toBeGreaterThanOrEqual(3);
  });

  it('trend chart shows a line for a main strategy and not available for a candidate', async () => {
    mockNetwork();
    render(<AdaptiveEngine/>);
    await screen.findByText('Is it getting better or worse?');
    expect(screen.getByRole('button', {name: 'S1 Donchian / Turtle'})).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole('button', {name: 'C102'})); });
    await screen.findByText('Trend not available');
    expect(screen.getByText(/has no monthly series/)).toBeInTheDocument();
    await act(async () => { fireEvent.click(screen.getByRole('button', {name: 'S4 Dual MA'})); });
    await screen.findByText(/Mean gross return per closed trade, by exit month/);
  });

  it('shows not available yet everywhere when live shadow is unavailable', async () => {
    mockNetwork({shadow: null});
    render(<AdaptiveEngine/>);
    await openLiveShadow();
    await screen.findByText('Adaptive candidates', {selector: 'h2'});
    expect(screen.getAllByText(/not available yet/).length).toBeGreaterThan(2);
    expect(screen.getAllByText('N/A').length).toBeGreaterThan(10);
    expect(screen.queryByText(/Synthetic fixture/)).toBeNull();
    expect(screen.getByText('Main 7 strategies — the comparison')).toBeInTheDocument();
  });
});

describe('live shadow honesty (JM-9/JM-30)', () => {
  const seededShadow = {
    available: true, latest_trade_date: '2026-12-16', days_observed: 3,
    candidates: [
      {strategy: 102, trade_date: '2026-12-16', equity_paise: 50123400, closed_trades: 4, wins: 3, net_pnl_paise: 123400},
      {strategy: 105, trade_date: '2026-12-16', equity_paise: 49900000, closed_trades: 1, wins: 0, net_pnl_paise: -100000},
    ],
  };

  it('test_adaptive_page_renders_seeded_live_rows', async () => {
    mockNetwork({shadow: seededShadow});
    render(<AdaptiveEngine/>);
    await openLiveShadow();
    expect((await screen.findAllByText(/Live shadow rows as of 2026-12-16/)).length).toBeGreaterThanOrEqual(1);
    expect(screen.getByText('₹1,234', {exact: false})).toBeInTheDocument();
    expect(screen.queryByText(/Synthetic fixture/)).toBeNull();
    expect(screen.queryByText('-4.86%', {exact: false})).toBeNull();
  });

  it('test_adaptive_page_shows_not_available_yet_when_empty_never_synthetic', async () => {
    mockNetwork({shadow: {available: true, latest_trade_date: null, days_observed: 0, candidates: []}});
    render(<AdaptiveEngine/>);
    await screen.findByText('Adaptive candidates', {selector: 'h2'});
    expect(screen.getAllByText('not available yet').length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/Synthetic fixture/)).toBeNull();
    expect(screen.queryByText('-4.86%', {exact: false})).toBeNull();
    expect(screen.queryByText('3.7%', {exact: false})).toBeNull();
  });

  it('test_adaptive_promotion_labelled_not_yet_evaluated_on_live_data', async () => {
    mockNetwork({shadow: {available: true, latest_trade_date: null, days_observed: 0, candidates: []}});
    render(<AdaptiveEngine/>);
    await openLiveShadow();
    await screen.findByText('Adaptive candidates', {selector: 'h2'});
    expect(screen.getAllByText('not yet evaluated on live data').length).toBeGreaterThanOrEqual(1);
  });
});
