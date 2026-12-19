// EOD breakdown Part 2 UI: lazy click-to-expand day rows on Performance,
// Top Picks lazy section, archive rows inert, labels never guessed.
// jsdom, fetch stubbed; call list asserted so initial load reads nothing extra.
import React from 'react';
import {readFileSync} from 'node:fs';
import {afterEach, beforeEach, describe, expect, it, vi} from 'vitest';
import {cleanup, fireEvent, render, screen, waitFor, within} from '@testing-library/react';
import Portal from '../src/portal/Portal';
import {SortTable} from '../src/portal/ui';
import {clearEodBreakdownCache, clearStaticCache} from '../src/portal/data';

const sleeve = (open, net) => ({cash_paise: 100000000, market_value_paise: 0, equity_paise: 100000000 + net, net_pnl_paise: net, open_positions: open, slots_max: 9});
const overviewFor = book => ({
  readAt: '2026-12-12T11:00:00.000Z', namespace: book === 'paper_v1' ? 'paper_v1' : 'paper_v2', book, day: '2026-12-12',
  market: {open: false, label: 'NSE session closed'},
  cappedLedger: book === 'top_picks' ? null : {available: true, master_capital_paise: 700000000, cash_paise: 690000000, equity_paise: 700025950, headline_net_pnl_paise: 25950, capital_return_pct: 0.0037, max_positions_per_sleeve: 9,
    sleeves: {1: sleeve(2, 22300), 2: sleeve(0, 3650), 3: sleeve(0, 0), 4: sleeve(0, 0), 5: sleeve(0, 0), 6: sleeve(0, 0), 7: sleeve(0, 0)}},
  totals: {filledOrders: 4, closedTrades: 1, todayFills: 2, openPositions: 2, realized: 40, unrealized: 225, total: 265, daily: 142.5, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  closedStats: {count: 1, winRate: 100, averageHoldDays: 3, matchedClosures: 1}, signalsToday: 0,
  performance: [1, 2, 3, 4, 5, 6, 7].map(i => ({strategy: i, closedTrades: i === 2 ? 1 : 0, winRate: i === 2 ? 100 : null, realized: i === 2 ? 40 : 0, openPositions: i === 1 ? 2 : 0})),
  positions: [], dailyHistory: [{day: '2026-12-11', daily: 142.5, total: 265}],
  recentFills: [], recentSignals: [], lastRuns: [], quoteAudit: [], demoTrades: [],
});
const eodRow = (day, daily, total) => ({day, as_of: day + 'T16:10:00+05:30', gross_total_paise: total + 500, net_total_accrued_paise: total,
  daily_gross_paise: daily + 50, daily_net_accrued_paise: daily, closing_valuation_complete: true, daily_baseline_known: true,
  revaluation: false, mark_basis: null, performance: null});
const analytics = {
  available: true, totals: {gross_total_paise: 26450, net_total_accrued_paise: 25950, accrued_cost_paise: 500, missing_marks: 0},
  charge_breakdown_paise: {}, strategies: [], cohorts: [],
  weekly: {net_paise: null, complete: false, week_start: '2026-12-07', reason: 'Awaiting complete EODs.'},
  health: null, heartbeatStale: false, ledger_reconciled: true,
  eods: [eodRow('2026-12-10', 11700, 11700), eodRow('2026-12-11', 14250, 25950)],
  outages: [],
};
const stock = (symbol, move, since, extra = {}) => ({symbol, qty: 10, entry_price: 100, mark_price: 120, state: 'open',
  day_move_paise: move, since_entry_paise: since, status: 'exact', mark_source: 'stored', ...extra});
const breakdownFor = (day, book = 'paper_v2', extra = {}) => ({
  available: true, mode: 'day', day, book, namespace: 'paper_v2', isArchive: false,
  ...(book === 'top_picks' ? {filteredBook: 'top_picks'} : {}),
  basis: {as_of: day + 'T16:10:00+05:30', baseline_day: '2026-12-10', closing_valuation_complete: true,
    daily_baseline_known: true, official_close: false, mark_basis_note: book === 'top_picks' ? 'Top Picks only, computed from its own fills and marks; no stored daily figure exists for this subset.' : 'Stored EOD marks.'},
  totals: book === 'top_picks'
    ? {daily_net_paise: 11850, net_total_paise: 23550, stored_daily_net_paise: null, stored_net_total_paise: null, daily_reconciled: null, total_reconciled: null}
    : {daily_net_paise: 14250, net_total_paise: 25950, stored_daily_net_paise: 14250, stored_net_total_paise: 25950, daily_reconciled: true, total_reconciled: true},
  strategies: [
    {strategy: 1, daily_net_paise: 12400, total_net_paise: 22300, status: 'reconciled', unattributed_daily_paise: null,
      stocks: [stock('AAA-EQ', 10000, 20000), stock('BBB-EQ', 2400, 2500, {qty: 5, entry_price: 50, mark_price: 55, state: 'opened_today'})]},
    {strategy: 2, daily_net_paise: 1850, total_net_paise: 3650, status: 'reconciled', unattributed_daily_paise: null,
      stocks: [stock('CCC-EQ', 1850, 4000, {qty: 2, entry_price: 200, mark_price: 220, state: 'closed_today', mark_source: null})]},
    {strategy: 3, daily_net_paise: 0, total_net_paise: 0, status: 'no_activity', unattributed_daily_paise: null, stocks: []},
  ],
  rows_read: 6, ...extra,
});

function mockNetwork({book = 'paper_v2', breakdown = breakdownFor, failFirstBreakdown = false} = {}) {
  clearStaticCache(); clearEodBreakdownCache();
  const calls = []; let breakdownCalls = 0;
  vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    const u = String(url); calls.push([u, options]);
    if (u.startsWith('/api/dashboard')) {
      const params = new URLSearchParams(u.split('?')[1]);
      const view = params.get('view');
      if (view === 'overview') return {ok: true, json: async () => overviewFor(book)};
      if (view === 'analytics') {
        if (book === 'top_picks') return {ok: true, json: async () => ({available: false, message: 'Net-of-cost book and EOD snapshots apply to the full paper_v2 ledger only, not the Top Picks filtered subset.'})};
        return {ok: true, json: async () => analytics};
      }
      if (view === 'eod-breakdown') {
        breakdownCalls++;
        if (failFirstBreakdown && breakdownCalls === 1)
          return {ok: false, status: 503, json: async () => ({error: {code: 'DATA_UNAVAILABLE', message: 'The paper database could not be reached.'}})};
        const day = params.get('day');
        if (!day) return {ok: true, json: async () => ({available: true, mode: 'days', book: 'top_picks', filteredBook: 'top_picks',
          days: [{day: '2026-12-11', as_of: '2026-12-11T16:10:00+05:30'}, {day: '2026-12-10', as_of: '2026-12-10T16:10:00+05:30'}], rows_read: 3})};
        return {ok: true, json: async () => breakdown(day, params.get('book') ?? 'paper_v2')};
      }
      return {ok: true, json: async () => ({total: 0, page: 1, limit: 25, rows: []})};
    }
    return {ok: true, json: async () => JSON.parse(readFileSync(process.cwd() + '/public' + u.split('?')[0], 'utf8'))};
  }));
  return calls;
}
// JM-23: Performance also reads trades/positions for closed-trade and open-risk tiles;
// this suite asserts the eod-breakdown read pattern, so those two views are excluded here.
const apiCalls = calls => calls.filter(([u]) => u.startsWith('/api/dashboard') && !/view=(trades|positions)/.test(u)).map(([u]) => u);
const breakdownCalls = calls => apiCalls(calls).filter(u => u.includes('view=eod-breakdown'));
async function openPerformance(book = 'paper_v2') {
  window.history.replaceState(null, '', '/performance' + (book === 'paper_v2' ? '' : `?book=${book}`));
  render(<Portal/>);
  await screen.findByText('The record so far');
  await screen.findByText('Net-of-cost book');
}
async function openEodTab() {
  const tab = await screen.findByRole('tab', {name: /End-of-day book/});
  fireEvent.click(tab);
  await screen.findByText('Execution quality');
}
const rowForDay = day => [...document.querySelectorAll('tr')].find(tr => tr.querySelector('td')?.textContent === day);

beforeEach(() => { clearEodBreakdownCache(); });
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, '', '/'); });

describe('eod breakdown ui', () => {
  it('initial_load_makes_no_eod_breakdown_call', async () => {
    let calls = mockNetwork({book: 'paper_v2'});
    await openPerformance('paper_v2');
    expect(apiCalls(calls)).toEqual(['/api/dashboard?view=insights&limit=200', '/api/dashboard?view=overview', '/api/dashboard?view=regime', '/api/dashboard?view=analytics']); // JM-22 banner read first; WP-52.6b regime strip read
    cleanup();

    calls = mockNetwork({book: 'top_picks'});
    await openPerformance('top_picks');
    expect(apiCalls(calls)).toEqual(['/api/dashboard?view=insights&limit=200', '/api/dashboard?view=overview&book=top_picks', '/api/dashboard?view=regime&book=top_picks', '/api/dashboard?view=analytics&book=top_picks']);
    expect(screen.getByRole('button', {name: 'Show end-of-day book (Top Picks)'})).toBeInTheDocument();
    cleanup();

    calls = mockNetwork({book: 'paper_v1'});
    await openPerformance('paper_v1');
    expect(apiCalls(calls)).toEqual(['/api/dashboard?view=insights&limit=200', '/api/dashboard?view=overview&book=paper_v1', '/api/dashboard?view=regime&book=paper_v1', '/api/dashboard?view=analytics&book=paper_v1']);
    expect(breakdownCalls(calls)).toEqual([]);
  });

  it('click_expands_once_then_collapses', async () => {
    const calls = mockNetwork();
    await openPerformance(); await openEodTab();
    expect(breakdownCalls(calls)).toEqual([]);
    fireEvent.click(rowForDay('2026-12-11'));
    await screen.findByText('Matches the row');
    const panel = document.querySelector('.ad-eod-breakdown');
    expect(within(panel).getAllByText('Day move').length).toBeGreaterThan(0);
    expect(within(panel).getAllByText('Total as of day').length).toBeGreaterThan(0);
    expect(screen.getByText('AAA-EQ')).toBeInTheDocument();
    expect(breakdownCalls(calls)).toHaveLength(1);
    expect(breakdownCalls(calls)[0]).toContain('day=2026-12-11');
    expect(breakdownCalls(calls)[0]).not.toContain('refresh');
    fireEvent.click(rowForDay('2026-12-11'));
    await waitFor(() => expect(document.querySelector('.ad-eod-breakdown')).toBeNull());
    expect(breakdownCalls(calls)).toHaveLength(1);
    fireEvent.click(rowForDay('2026-12-11'));
    await screen.findByText('Matches the row');
    expect(breakdownCalls(calls)).toHaveLength(1); // client cache
    fireEvent.click(rowForDay('2026-12-10'));
    await waitFor(() => expect(breakdownCalls(calls)).toHaveLength(2));
    expect(breakdownCalls(calls)[1]).toContain('day=2026-12-10');
    expect(rowForDay('2026-12-11').getAttribute('aria-expanded')).toBe('false');
    expect(rowForDay('2026-12-10').getAttribute('aria-expanded')).toBe('true');
  });

  it('keyboard_toggle_and_aria_expanded', async () => {
    const calls = mockNetwork();
    await openPerformance(); await openEodTab();
    const row = rowForDay('2026-12-11');
    expect(row.getAttribute('aria-expanded')).toBe('false');
    row.focus();
    fireEvent.keyDown(row, {key: 'Enter'});
    await screen.findByText('Matches the row');
    expect(rowForDay('2026-12-11').getAttribute('aria-expanded')).toBe('true');
    fireEvent.keyDown(rowForDay('2026-12-11'), {key: ' '});
    await waitFor(() => expect(document.querySelector('.ad-eod-breakdown')).toBeNull());
    expect(rowForDay('2026-12-11').getAttribute('aria-expanded')).toBe('false');
    expect(breakdownCalls(calls)).toHaveLength(1);
  });

  it('labels_not_reconciled_and_marks_unavailable_visible', async () => {
    const breakdown = day => breakdownFor(day, 'paper_v2', {
      totals: {daily_net_paise: 14000, net_total_paise: 25950, stored_daily_net_paise: 14000, stored_net_total_paise: 25950, daily_reconciled: false, total_reconciled: true},
      strategies: [
        {strategy: 1, daily_net_paise: 12400, total_net_paise: 22300, status: 'not_reconciled', unattributed_daily_paise: 10000,
          stocks: [stock('AAA-EQ', null, null, {mark_price: null, status: 'marks_unavailable', mark_source: null}),
            stock('BBB-EQ', 2400, 2500, {qty: 5, entry_price: 50, mark_price: 55, state: 'opened_today'})]},
      ],
    });
    mockNetwork({breakdown});
    await openPerformance(); await openEodTab();
    fireEvent.click(rowForDay('2026-12-11'));
    await waitFor(() => expect(document.querySelector('.ad-eod-breakdown')).not.toBeNull());
    const panel = document.querySelector('.ad-eod-breakdown');
    expect(within(panel).getByText('Not reconciled')).toBeInTheDocument();
    expect(within(panel).getByText('not reconciled')).toBeInTheDocument();
    expect(within(panel).getAllByText('marks unavailable').length).toBeGreaterThan(0);
    expect(within(panel).getByText(/Unattributed \(marks unavailable\)/)).toBeInTheDocument();
    expect(within(panel).queryByText(/₹0\.00/)).toBeNull();
    expect(within(panel).getByText('Stock lines show the current holding since entry (gross); strategy and book totals include earlier trades and all charges.')).toBeInTheDocument();
  });

  it('error_is_not_cached_and_retries', async () => {
    const calls = mockNetwork({failFirstBreakdown: true});
    await openPerformance(); await openEodTab();
    fireEvent.click(rowForDay('2026-12-11'));
    await screen.findByText(/Click the row again to retry/);
    expect(breakdownCalls(calls)).toHaveLength(1);
    fireEvent.click(rowForDay('2026-12-11')); // collapse
    await waitFor(() => expect(screen.queryByText(/Click the row again to retry/)).toBeNull());
    fireEvent.click(rowForDay('2026-12-11')); // retry: failure was not cached
    await screen.findByText('Matches the row');
    expect(breakdownCalls(calls)).toHaveLength(2);
  });

  it('top_picks_section_lazy', async () => {
    const calls = mockNetwork({book: 'top_picks'});
    await openPerformance('top_picks');
    expect(breakdownCalls(calls)).toEqual([]);
    expect(screen.getByText('End-of-day book · Top Picks')).toBeInTheDocument();
    fireEvent.click(screen.getByRole('button', {name: 'Show end-of-day book (Top Picks)'}));
    await waitFor(() => expect(rowForDay('2026-12-11')).toBeTruthy());
    expect(breakdownCalls(calls)).toHaveLength(1);
    expect(breakdownCalls(calls)[0]).toContain('book=top_picks');
    expect(breakdownCalls(calls)[0]).not.toContain('day=');
    fireEvent.click(rowForDay('2026-12-11'));
    await screen.findByText('Computed from Top Picks only');
    expect(screen.getByText(/Top Picks only, computed from its own fills and marks; no stored daily figure exists for this subset/)).toBeInTheDocument();
    expect(breakdownCalls(calls)).toHaveLength(2);
    expect(breakdownCalls(calls)[1]).toContain('day=2026-12-11');
    expect(breakdownCalls(calls)[1]).toContain('book=top_picks');
    expect(breakdownCalls(calls)[1]).not.toContain('refresh');
  });

  it('archive_rows_not_clickable', async () => {
    const calls = mockNetwork({book: 'paper_v1'});
    await openPerformance('paper_v1'); await openEodTab();
    const row = rowForDay('2026-12-11');
    expect(row.getAttribute('aria-expanded')).toBeNull();
    fireEvent.click(row);
    expect(document.querySelector('.ad-eod-breakdown')).toBeNull();
    expect(breakdownCalls(calls)).toEqual([]);
  });

  it('existing_sorttable_callers_unchanged', () => {
    const {container} = render(<SortTable caption="simple" rows={[{id: 1, name: 'AAA', value: 2}]}
      columns={[{key: 'name', title: 'Name'}, {key: 'value', title: 'Value', align: 'right'}]}/>);
    expect(container.innerHTML).toBe('<div class="ad-table-wrap"><div class="ad-table-scroll"><table class="ad-table"><caption class="ad-sr">simple</caption><thead><tr><th scope="col" class="" aria-sort="none"><button>Name</button></th><th scope="col" class="r" aria-sort="none"><button>Value</button></th></tr></thead><tbody><tr><td class="">AAA</td><td class="r num">2</td></tr></tbody></table></div></div>');
  });

  it('mobile_narrow_viewport_stock_table_scrolls', async () => {
    Object.defineProperty(window, 'innerWidth', {value: 375, configurable: true});
    mockNetwork();
    await openPerformance(); await openEodTab();
    fireEvent.click(rowForDay('2026-12-11'));
    const stockCell = await screen.findByText('AAA-EQ');
    expect(stockCell.closest('.ad-table-scroll')).not.toBeNull();
    expect(stockCell.closest('.ad-expand-row')).not.toBeNull();
    const css = readFileSync('src/portal/portal.css', 'utf8');
    expect(css).toMatch(/\.ad-expand-row>td\{[^}]*white-space:normal/);
    expect(css).toMatch(/\.ad-table tr\.ad-expandable td\{[^}]*height:44px/);
  });
});
