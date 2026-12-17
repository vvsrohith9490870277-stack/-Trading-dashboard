// JM-23/JM-24 dashboard honesty: gross vs net, real drawdown, open-risk
// tile, clean top_picks N/A rendering. Fixtures only; fetch is stubbed.
import React from 'react';
import {afterEach, expect, it, vi} from 'vitest';
import {cleanup, render, screen, within} from '@testing-library/react';
import Performance from '../src/portal/Performance';
import PaperDesk from '../src/portal/PaperDesk';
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

function mockFetch({trades = [], positions = [], analyticsBody = analytics, analyticsOk = true, failViews = [], pendingViews = []} = {}) {
  clearStaticCache(); vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url);
    const view = new URLSearchParams(u.split('?')[1] ?? '').get('view');
    if (pendingViews.includes(view)) return new Promise(() => {});
    if (failViews.includes(view)) return {ok: false, json: async () => ({available: false, message: `${view} read failed`})};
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
  expect(t).toHaveTextContent(/1 without a downside stop level/);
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

const upsidePositions = [
  {strategy: 7, symbol: 'AAA-EQ', qty: 10, entry_price: 100, mark_price: 110, market_value: 1100,
    exit_plan: {stop: {kind: 'trail', level: 100, open_risk_to_stop: 100}}},
  {strategy: 3, symbol: 'BBB-EQ', qty: 10, entry_price: 90, mark_price: 94, market_value: 940,
    exit_plan: {stop: {kind: 'rule', level: 100, label: 'Exit if the next completed close is above this level (it would then be above SMA5).'}}},
  {strategy: 5, symbol: 'CCC-EQ', qty: 10, entry_price: 92, mark_price: 96, market_value: 960,
    exit_plan: {stop: {kind: 'rule', level: 100, label: 'Exit if the next completed close is at or above this level (Bollinger middle band).'}}},
];

it('test_open_risk_ignores_upside_exit_levels_and_never_goes_negative', () => {
  // S7 downside trail risk ₹100; S3/S5 upside levels would subtract ₹60/₹40
  // if counted. They have no downside stop: unpriced, deployed value shown.
  expect(openRisk(upsidePositions)).toMatchObject({riskToStop: 100, priced: 1, unpriced: 2, unpricedValue: 1900, positions: 3});
  // Downside level already breached (mark below stop) clamps to 0, never
  // subtracts from another position's risk.
  const breached = [
    {strategy: 7, symbol: 'AAA-EQ', qty: 10, mark_price: 110, market_value: 1100,
      exit_plan: {stop: {kind: 'trail', level: 100, open_risk_to_stop: 100}}},
    {strategy: 1, symbol: 'DDD-EQ', qty: 10, mark_price: 90, market_value: 900,
      exit_plan: {stop: {kind: 'rule', level: 95, label: 'Exit if the next completed close is below this level'}}},
    {strategy: 7, symbol: 'EEE-EQ', qty: 10, mark_price: 90, market_value: 900,
      exit_plan: {stop: {kind: 'trail', level: 100, open_risk_to_stop: -100}}},
  ];
  expect(openRisk(breached)).toMatchObject({riskToStop: 100, priced: 3, unpriced: 0});
});

it('test_paperdesk_open_risk_tile_ignores_upside_exit_levels', async () => {
  window.history.replaceState(null, '', '/desk');
  mockFetch({positions: upsidePositions});
  render(<PaperDesk overview={{data: overview({positions: upsidePositions}), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Open risk to stop / rule level')).toBeInTheDocument();
  const t = tile('Open risk to stop / rule level');
  await vi.waitFor(() => expect(t).toHaveTextContent('₹100'));
  expect(t).toHaveTextContent(/1 of 3 positions priced/);
  expect(t).toHaveTextContent(/2 without a downside stop level/);
  expect(t).not.toHaveTextContent('₹0.00');
});

it('test_performance_tiles_show_unavailable_when_trades_or_positions_read_fails', async () => {
  window.history.replaceState(null, '', '/performance');
  const livePositions = Array.from({length: 5}, (_, i) => ({strategy: 1, symbol: `S${i}-EQ`, qty: 1, mark_price: 10, market_value: 10}));
  mockFetch({failViews: ['trades', 'positions']});
  render(<Performance overview={{data: overview({
    totals: {daily: null, total: 100, realized: 100, unrealized: 0, openPositions: 5, staleMarks: 0, missingMarks: 0},
    closedStats: {count: 40, winRate: 50, averageHoldDays: 2, matchedClosures: 40},
    positions: livePositions,
  }), loading: false}} refreshKey={0}/>);
  await vi.waitFor(() => expect(tile('Open risk to stop / rule level')).toHaveTextContent('Unavailable'));
  expect(tile('Closed P&L (net, after charges)')).toHaveTextContent('Unavailable');
  expect(tile('Max drawdown (closed trades, net)')).toHaveTextContent('Unavailable');
  expect(screen.queryByText(/No closed trades yet/)).toBeNull();
  expect(tile('Open risk to stop / rule level')).not.toHaveTextContent('₹0.00');
  expect(tile('Open risk to stop / rule level')).not.toHaveTextContent(/0 of 5/);
});

it('test_performance_tiles_show_loading_while_reads_pending', async () => {
  window.history.replaceState(null, '', '/performance');
  mockFetch({pendingViews: ['trades', 'positions']});
  render(<Performance overview={{data: overview({
    closedStats: {count: 40, winRate: 50, averageHoldDays: 2, matchedClosures: 40},
  }), loading: false}} refreshKey={0}/>);
  expect(await screen.findByText('Open risk to stop / rule level')).toBeInTheDocument();
  expect(tile('Open risk to stop / rule level')).toHaveTextContent('Loading…');
  expect(tile('Closed P&L (net, after charges)')).toHaveTextContent('Loading…');
  expect(tile('Max drawdown (closed trades, net)')).toHaveTextContent('Loading…');
  expect(screen.queryByText(/No closed trades yet/)).toBeNull();
  expect(tile('Open risk to stop / rule level')).not.toHaveTextContent('₹0.00');
});
