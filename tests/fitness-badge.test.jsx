// WP-52.6b fitness badges: exact badge texts, EOD regime strip, honest
// unavailable state, and Track A pick order/content unchanged by badges.
import React from 'react';
import {readFileSync} from 'node:fs';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, render, screen, within} from '@testing-library/react';
import {FitnessBadge} from '../src/portal/ui';
import Portal, {RegimeStrip} from '../src/portal/Portal';
import {FITNESS_MATRIX, fitnessFor, parseRegimePayload} from '../src/portal/fitness';
import {clearStaticCache} from '../src/portal/data';
import {TopPickCard, TopPicksPanel} from '../src/Beginner';
import regimeFixture from './fixtures/adaptive-ui/regime.json';

const bull = parseRegimePayload(regimeFixture);
const unavailable = {status: 'unavailable'};

const pickRow = (over = {}) => ({strategy: 1, rank: 1, state: 'FINAL', label: 'TOP_PICK', symbol: 'AAA-EQ', name: 'AAA', score: 80, unopposed: 0,
  pct_strength: 90, pct_relative63: 80, pct_volume: 70, strength: 2, measure_name: 'donchian_breakout_atr', relative63: 0.1, volume_ratio: 1.5,
  signals_n: 3, candidates_n: 3, ref_close: 1000, shares_at_limit: 15, limit_inr_used: 15000, not_affordable: 0,
  finalized_at: '2026-12-17T09:10:00+05:30', late: false, sleeve_status: 'sleeve 3 of 9 open',
  indicative_stop: {level: 900, basis: '10% below entry reference'},
  manual_buy: {fillable: true, block_reason: null, flag: null}, skipped_manual_buy: [], ...over});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

describe('static fitness matrix copy (J1 strategy_fitness.json)', () => {
  it('has all 24 strategy ids with J1 values', () => {
    expect(Object.keys(FITNESS_MATRIX)).toHaveLength(24);
    expect(fitnessFor(1, 'bull')).toBe('best');
    expect(fitnessFor(1, 'choppy')).toBe('not');
    expect(fitnessFor(3, 'pullback')).toBe('best');
    expect(fitnessFor(5, 'choppy')).toBe('best');
    expect(fitnessFor(107, 'bear')).toBe('partial');
    expect(fitnessFor(208, 'bear')).toBe('partial');
    expect(fitnessFor(999, 'bull')).toBe('unclassified');
    expect(fitnessFor(1, 'unclassified')).toBe('unclassified');
  });
});

describe('FitnessBadge exact texts', () => {
  it('best / partial / not / unclassified / unavailable', () => {
    const {rerender} = render(<FitnessBadge strategyId={1} regime={bull}/>);
    expect(screen.getByText('Best fit for current market')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={3} regime={bull}/>);
    expect(screen.getByText('Partial fit')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={5} regime={{status: 'ok', regime: 'bear', tradeDate: '2026-12-17'}}/>);
    expect(screen.getByText('Not for current market — built for choppy')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={1} regime={{status: 'ok', regime: 'choppy', tradeDate: '2026-12-17'}}/>);
    expect(screen.getByText('Not for current market — built for bull')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={1} regime={{status: 'ok', regime: 'unclassified', tradeDate: '2026-12-17'}}/>);
    expect(screen.getByText('Regime unclassified')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={999} regime={bull}/>);
    expect(screen.getByText('Regime unclassified')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={1} regime={unavailable}/>);
    expect(screen.getByText('Regime unavailable')).toBeInTheDocument();
    rerender(<FitnessBadge strategyId={1}/>);
    expect(screen.getByText('Regime unavailable')).toBeInTheDocument();
    expect(screen.queryByText(/Best fit|Partial fit|Not for current/)).toBeNull();
  });
});

describe('regime payload parsing', () => {
  it('picks the latest trade_date row with its inputs', () => {
    expect(bull).toMatchObject({status: 'ok', regime: 'bull', tradeDate: '2026-12-17', policyVersion: 'regime_v1_provisional'});
    expect(bull.inputs.index_close).toBe(26123.45);
    expect(bull.inputs.breadth_above_sma50).toBe(0.68);
  });
  it('empty, malformed or unknown-regime payloads are unavailable, never guessed', () => {
    for (const bad of [null, {}, {rows: []}, {rows: [{trade_date: '2026-12-17', regime: 'moon'}]}, {rows: [{regime: 'bull'}]}])
      expect(parseRegimePayload(bad).status).toBe('unavailable');
  });
  it('accepts inputs stored as a JSON string', () => {
    const s = parseRegimePayload({rows: [{trade_date: '2026-12-17', regime: 'bear', inputs: '{"index_close":24000}'}]});
    expect(s).toMatchObject({status: 'ok', regime: 'bear'});
    expect(s.inputs.index_close).toBe(24000);
  });
});

describe('RegimeStrip', () => {
  it('shows market condition with EOD date and inputs', () => {
    render(<RegimeStrip regime={bull}/>);
    const strip = screen.getByText(/Market condition \(EOD D-1\):/);
    expect(strip.textContent).toContain('bull');
    expect(strip.textContent).toContain('2026-12-17');
    expect(strip.textContent).toContain('26,123.45');
    expect(strip.textContent).toContain('68%');
  });
  it('failed/missing read shows Regime unavailable and no regime name', () => {
    render(<RegimeStrip regime={unavailable}/>);
    expect(screen.getByText(/Market condition \(EOD D-1\): Regime unavailable/)).toBeInTheDocument();
    expect(screen.queryByText(/\bbull\b|\bbear\b|\bchoppy\b|\bpullback\b/)).toBeNull();
  });
  it('loading does not claim a regime', () => {
    render(<RegimeStrip regime={{status: 'loading'}}/>);
    expect(screen.getByText(/Market condition \(EOD D-1\): reading/)).toBeInTheDocument();
  });
});

describe('Top Picks card badge does not change pick order or content', () => {
  const rows = [pickRow(), pickRow({rank: 2, label: 'BACKUP', symbol: 'BBB-EQ', score: 70})];
  const textWithoutBadge = container => {
    const clone = container.cloneNode(true);
    clone.querySelectorAll('.fitness-badge').forEach(n => n.remove());
    return clone.textContent;
  };
  it('identical card text with and without a regime badge; AAA stays rank 1', () => {
    const withBadge = render(<TopPickCard strategy={1} rows={rows} regime={bull}/>);
    expect(within(withBadge.container).getByText('Best fit for current market')).toBeInTheDocument();
    const a = textWithoutBadge(withBadge.container);
    expect(a.indexOf('AAA')).toBeLessThan(a.indexOf('BBB'));
    cleanup();
    const without = render(<TopPickCard strategy={1} rows={rows}/>);
    expect(textWithoutBadge(without.container)).toBe(a);
  });
  it('panel: failed regime read still shows picks in order with Regime unavailable', async () => {
    vi.stubGlobal('fetch', vi.fn(async url => {
      const view = new URLSearchParams(String(url).split('?')[1]).get('view');
      if (view === 'toppicks') return {ok: true, json: async () => ({rows, bar_date: '2026-12-17', stale: false})};
      if (view === 'toppicks-performance') return {ok: true, json: async () => ({available: false})};
      if (view === 'regime') return {ok: false, json: async () => ({error: {message: 'regime read failed'}})};
      throw new Error('unexpected ' + url);
    }));
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Backup — not the pick');
    const badges = await screen.findAllByText('Regime unavailable');
    expect(badges.length).toBeGreaterThan(0);
    expect(document.body.textContent.indexOf('AAA')).toBeLessThan(document.body.textContent.indexOf('BBB'));
    expect(screen.queryByText(/Best fit for current market/)).toBeNull();
  });
});

const overview = {
  readAt: '2026-12-17T11:00:00.000Z', namespace: 'paper_v2', day: '2026-12-17', market: {open: false, label: 'NSE session closed'},
  cappedLedger: {available: true, sleeves: Object.fromEntries([1, 2, 3, 4, 5, 6, 7].map(i => [i, {cash_paise: 0, market_value_paise: 0, equity_paise: 100000000, net_pnl_paise: 0, open_positions: 1, slots_max: 9}]))},
  totals: {filledOrders: 7, closedTrades: 0, todayFills: 7, openPositions: 7, realized: 0, unrealized: 0, total: 0, daily: null, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  closedStats: {count: 0, winRate: null, averageHoldDays: null, matchedClosures: 0}, signalsToday: 7,
  performance: [1, 2, 3, 4, 5, 6, 7].map(i => ({strategy: i, closedTrades: 0, winRate: null, realized: 0, openPositions: 1})),
  positions: [], dailyHistory: [], recentFills: [], recentSignals: [], lastRuns: [], quoteAudit: [], demoTrades: [],
};

function mockPortal(regimeResponse) {
  clearStaticCache();
  vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url);
    if (u.startsWith('/api/dashboard')) {
      const view = new URLSearchParams(u.split('?')[1]).get('view');
      if (view === 'overview') return {ok: true, json: async () => overview};
      if (view === 'regime') return regimeResponse;
      if (view === 'analytics') return {ok: true, json: async () => ({available: false, message: 'No analytics yet.'})};
      return {ok: true, json: async () => ({total: 0, page: 1, limit: 25, rows: []})};
    }
    return {ok: true, json: async () => JSON.parse(readFileSync(process.cwd() + '/public' + u.split('?')[0], 'utf8'))};
  }));
}

describe('portal wiring', () => {
  it('header strip + Performance By-strategy badges from view=regime', async () => {
    mockPortal({ok: true, json: async () => regimeFixture});
    window.history.replaceState(null, '', '/performance');
    render(<Portal/>);
    await screen.findByText(/Market condition \(EOD D-1\): bull · 2026-12-17/);
    await screen.findByText('The record so far');
    expect((await screen.findAllByText('Best fit for current market')).length).toBeGreaterThanOrEqual(5);
    expect((await screen.findAllByText('Partial fit')).length).toBeGreaterThanOrEqual(2);
  });
  it('failed regime read: strip unavailable, screen still renders, no fake badge', async () => {
    mockPortal({ok: false, json: async () => ({error: {message: 'regime read failed'}})});
    window.history.replaceState(null, '', '/performance');
    render(<Portal/>);
    await screen.findByText(/Market condition \(EOD D-1\): Regime unavailable/);
    await screen.findByText('The record so far');
    expect((await screen.findAllByText('Regime unavailable')).length).toBeGreaterThan(1);
    expect(screen.queryByText(/Best fit for current market|Partial fit/)).toBeNull();
  });
  it('StrategyComparison chips and metric table carry badges', async () => {
    mockPortal({ok: true, json: async () => ({rows: [{trade_date: '2026-12-17', regime_raw: 'bear', regime: 'bear', inputs: {}, policy_version: 'regime_v1_provisional', computed_at: '2026-12-17T16:20:00+05:30'}]})});
    window.history.replaceState(null, '', '/strategy-comparison?ids=1,5');
    render(<Portal/>);
    await screen.findByText('Metric matrix');
    const chooser = screen.getByRole('group', {name: 'Strategies to compare'});
    expect(within(chooser).getAllByText('Not for current market — built for bull').length).toBeGreaterThanOrEqual(5);
    expect(within(chooser).getByText('Not for current market — built for choppy')).toBeInTheDocument();
    expect(screen.getByText('Market fit')).toBeInTheDocument();
  });
});
