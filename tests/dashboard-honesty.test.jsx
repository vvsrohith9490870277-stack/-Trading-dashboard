// JM-23/JM-24 dashboard honesty: gross vs net, real drawdown, open-risk
// tile, clean top_picks N/A rendering. Fixtures only; fetch is stubbed.
import React from 'react';
import {afterEach, expect, it, vi} from 'vitest';
import {cleanup, render, screen, within} from '@testing-library/react';
import Performance from '../src/portal/Performance';
import {clearStaticCache} from '../src/portal/data';
import {grossNetSummary, maxDrawdown, openRisk} from '../src/portal/ledger-stats';

const overview = (over = {}) => ({
  day: '2026-12-16', cappedLedger: null,
  totals: {daily: null, total: 100, realized: 100, unrealized: 0, openPositions: 3, staleMarks: 0, missingMarks: 0},
  closedStats: {count: 1, winRate: 100, averageHoldDays: 2, matchedClosures: 1},
  dailyHistory: [], positions: [], performance: [], ...over,
});
const analytics = {available: true, totals: {gross_total_paise: 10000, net_total_accrued_paise: -5000, accrued_cost_paise: 15000, missing_marks: 0},
  charge_breakdown_paise: {}, strategies: [], cohorts: [], weekly: {net_paise: null, complete: false, reason: 'x'},
  health: null, heartbeatStale: false, ledger_reconciled: true, eods: [], outages: []};

function mockFetch({trades = [], positions = [], analyticsBody = analytics, analyticsOk = true} = {}) {
  clearStaticCache(); vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url);
    const view = new URLSearchParams(u.split('?')[1] ?? '').get('view');
    if (view === 'analytics') return {ok: analyticsOk, json: async () => analyticsBody};
    if (view === 'trades') return {ok: true, json: async () => ({total: trades.length, page: 1, limit: 100, rows: trades})};
    if (view === 'positions') return {ok: true, json: async () => ({total: positions.length, page: 1, limit: 100, rows: positions})};
    return {ok: true, json: async () => ({total: 0, page: 1, limit: 100, rows: []})};
  }));
}
const tile = label => screen.getByText(label).closest('.ad-tile') ?? screen.getByText(label).parentElement;
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

it('test_gross_win_net_loss_displayed_honestly', async () => {
  const trades = [{symbol: 'AAA-EQ', strategy: 1, closed_at: '2026-12-10T10:00:00+05:30', realized_pnl: 100, net_pnl_paise: -5000, charges_paise: 15000, entry_matched: true, entry_price: 100, exit_price: 110, qty: 10}];
  expect(grossNetSummary(trades)).toMatchObject({grossPnl: 100, netPnl: -50, grossWinRate: 100, netWinRate: 0});
  window.history.replaceState(null, '', '/performance');
  mockFetch({trades});
  render(<Performance overview={{data: overview(), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Closed P&L (gross)')).toBeInTheDocument();
  expect(tile('Closed P&L (gross)')).toHaveTextContent('+₹100');
  expect(tile('Closed P&L (net, after charges)')).toHaveTextContent('−₹50');
  expect(tile('Win rate (gross)')).toHaveTextContent('100');
  expect(tile('Win rate (net, after charges)')).toHaveTextContent('0.0%');
});

it('test_max_drawdown_computed_from_closed_trades', async () => {
  const trades = [10000, -30000, 5000].map((net, i) => ({symbol: 'AAA-EQ', strategy: 1,
    closed_at: `2026-12-1${i}T10:00:00+05:30`, realized_pnl: net / 100, net_pnl_paise: net, charges_paise: 0}));
  expect(maxDrawdown(trades)).toMatchObject({maxDrawdown: -300, basis: 'net', closedTrades: 3});
  expect(maxDrawdown([])).toBeNull();
  window.history.replaceState(null, '', '/performance');
  mockFetch({trades});
  render(<Performance overview={{data: overview(), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Max drawdown (closed trades, net)')).toBeInTheDocument();
  expect(tile('Max drawdown (closed trades, net)')).toHaveTextContent('−₹300');
  expect(screen.queryByText(/drawdown.*not computed/i)).toBeNull();
});

it('test_open_risk_tile_sums_open_positions', async () => {
  const positions = [
    {strategy: 7, symbol: 'AAA-EQ', qty: 10, entry_price: 100, mark_price: 120, market_value: 1200,
      exit_plan: {stop: {kind: 'trail', level: 80, open_risk_to_stop: 400}}},
    {strategy: 1, symbol: 'BBB-EQ', qty: 10, entry_price: 95, mark_price: 100, market_value: 1000,
      exit_plan: {stop: {kind: 'rule', level: 90}}},
    {strategy: 4, symbol: 'CCC-EQ', qty: 10, entry_price: 50, mark_price: 50, market_value: 500,
      exit_plan: {stop: {kind: 'rule', level: null}}},
  ];
  expect(openRisk(positions)).toMatchObject({riskToStop: 500, priced: 2, unpriced: 1, unpricedValue: 500, deployed: 2700});
  window.history.replaceState(null, '', '/performance');
  mockFetch({positions});
  render(<Performance overview={{data: overview({positions}), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Open risk to stop / rule level')).toBeInTheDocument();
  const t = tile('Open risk to stop / rule level');
  expect(t).toHaveTextContent('₹500');
  expect(t).toHaveTextContent(/1 position without a level/);
  expect(t).toHaveTextContent(/not counted as 0/);
});

it('test_top_picks_mode_renders_na_without_error_callout', async () => {
  window.history.replaceState(null, '', '/performance?book=top_picks');
  mockFetch({analyticsOk: false, analyticsBody: {available: false, message: 'not applicable'}});
  render(<Performance overview={{data: overview(), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Net-of-cost book')).toBeInTheDocument();
  expect(screen.queryByText(/Net-of-cost analytics unavailable/)).toBeNull();
  expect(screen.getAllByText('N/A').length).toBeGreaterThan(0);
  expect(screen.getAllByText(/Not applicable to Top Picks/)[0]).toBeInTheDocument();
  expect(screen.queryByText('No daily snapshots yet')).toBeNull();
  const section = screen.getByText('Net-of-cost book').closest('section');
  expect(within(section).queryByText(/unavailable/i)).toBeNull();
});
