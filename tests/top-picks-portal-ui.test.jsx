// Top Picks · 1/strategy (?book=top_picks) Atlas Desk UI contract (jsdom, fetch stubbed).
// Frontend only: the filtered paper_v2 payload is mocked, including cappedLedger: null
// for full-book-only figures, which must render as not applicable, never invented.
import React from 'react';
import {readFileSync} from 'node:fs';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, render, renderHook, screen, waitFor} from '@testing-library/react';
import Portal from '../src/portal/Portal';
import {ACTIVE_BOOK, ARCHIVE_BOOK, BOOKS, TOP_PICKS_BOOK, TOP_PICKS_LABEL, bookFromSearch, bookHref, withBook} from '../src/portal/book';
import {clearStaticCache, fetchAllPages, useDashboard} from '../src/portal/data';
import {refreshToken} from '../src/refreshToken';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

const topPicksOverview = {
  readAt: '2026-12-12T11:00:00.000Z', namespace: 'paper_v2', book: 'top_picks', day: '2026-12-12',
  market: {open: false, label: 'NSE session closed'},
  cappedLedger: null,
  totals: {filledOrders: 1, closedTrades: 0, todayFills: 1, openPositions: 1, realized: 0, unrealized: 0.2, total: 0.2, daily: null, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  closedStats: {count: 0, winRate: null, averageHoldDays: null, matchedClosures: 0}, signalsToday: 1,
  performance: [1, 2, 3, 4, 5, 6, 7].map(i => ({strategy: i, closedTrades: 0, winRate: null, realized: 0, openPositions: i === 7 ? 1 : 0})),
  positions: [], dailyHistory: [],
  recentFills: [{id: 9, strategy: 7, symbol: 'MAHABANK-EQ', side: 'BUY', qty: 1, price: 86.9, filled_at: '2026-12-12T06:00:00Z', reason: 'daily_entry'}],
  recentSignals: [], lastRuns: [], quoteAudit: [], demoTrades: [],
};
const emptyTopPicksOverview = {
  ...topPicksOverview,
  totals: {filledOrders: 0, closedTrades: 0, todayFills: 0, openPositions: 0, realized: 0, unrealized: 0, total: 0, daily: null, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  signalsToday: 0,
  performance: [1, 2, 3, 4, 5, 6, 7].map(i => ({strategy: i, closedTrades: 0, winRate: null, realized: 0, openPositions: 0})),
  recentFills: [],
};

function mockNetwork(ov = topPicksOverview) {
  clearStaticCache();
  const calls = [];
  vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async (url, options) => {
    const u = String(url); calls.push([u, options]);
    if (u.startsWith('/api/dashboard')) {
      const view = new URLSearchParams(u.split('?')[1]).get('view');
      if (view === 'overview') return {ok: true, json: async () => ov};
      if (view === 'analytics' || view === 'scan') return {ok: true, json: async () => ({available: false, message: 'Not available for this view.'})};
      if (view === 'history') return {ok: true, json: async () => ({rows: []})};
      return {ok: true, json: async () => ({total: 0, page: 1, limit: 100, rows: []})};
    }
    return {ok: true, json: async () => JSON.parse(readFileSync(process.cwd() + '/public' + u.split('?')[0], 'utf8'))};
  }));
  return calls;
}
const apiCalls = calls => calls.filter(([u]) => u.startsWith('/api/dashboard'));

describe('top_picks book helpers', () => {
  it('exports the four books and label', () => {
    expect(BOOKS).toEqual(['paper_v2', 'top_picks', 'paper_v1', 'adaptive']); // J6 4th book; Top Picks itself unchanged
    expect(TOP_PICKS_BOOK).toBe('top_picks');
    expect(TOP_PICKS_LABEL).toBe('Top Picks · 1/strategy (filtered paper_v2)');
    expect(ACTIVE_BOOK).toBe('paper_v2');
    expect(ARCHIVE_BOOK).toBe('paper_v1');
  });

  it('bookFromSearch accepts only exact known books', () => {
    expect(bookFromSearch('?book=top_picks')).toBe('top_picks');
    expect(bookFromSearch('?foo=1&book=top_picks')).toBe('top_picks');
    expect(bookFromSearch('?book=paper_v1')).toBe('paper_v1');
    expect(bookFromSearch('?book=paper_v2')).toBe('paper_v2');
    expect(bookFromSearch('')).toBe('paper_v2');
    for (const bad of ['?book=other', '?book=TOP_PICKS', '?book=top_picks%20', '?book=paper_demo_v1'])
      expect(bookFromSearch(bad)).toBe('paper_v2');
  });

  it('withBook preserves top_picks and paper_v1, strips paper_v2', () => {
    expect(withBook('/paper', 'top_picks')).toBe('/paper?book=top_picks');
    expect(withBook('/paper?book=top_picks', 'top_picks')).toBe('/paper?book=top_picks');
    expect(withBook('/stock/MAHABANK?runId=scan-2026-12-12-s7', 'top_picks'))
      .toBe('/stock/MAHABANK?runId=scan-2026-12-12-s7&book=top_picks');
    expect(withBook('/paper', 'paper_v1')).toBe('/paper?book=paper_v1');
    expect(withBook('/paper?book=top_picks', 'paper_v2')).toBe('/paper');
    expect(withBook('/stock/MAHABANK?runId=scan-2026-12-12-s7&book=top_picks', 'paper_v2'))
      .toBe('/stock/MAHABANK?runId=scan-2026-12-12-s7');
  });

  it('bookHref sets every book explicitly', () => {
    expect(bookHref('/paper', 'paper_v2')).toBe('/paper?book=paper_v2');
    expect(bookHref('/paper', 'top_picks')).toBe('/paper?book=top_picks');
    expect(bookHref('/paper?book=top_picks', 'paper_v1')).toBe('/paper?book=paper_v1');
  });
});

describe('top_picks portal shell', () => {
  it('renders 3 pills, highlights Top Picks, banner, title, book param, no cache bypass', async () => {
    const calls = mockNetwork();
    window.history.replaceState(null, '', '/paper?book=top_picks');
    render(<Portal/>);
    await screen.findByText(TOP_PICKS_LABEL);
    expect(screen.getByText(/only trades from rank = 1 Top Picks \(1 stock per strategy\) are included/)).toBeInTheDocument();
    expect(screen.getByText(/Unfilled Top Picks are not included/)).toBeInTheDocument();
    expect(screen.getByRole('link', {name: /Back to live book/}).getAttribute('href')).toBe('/paper?book=paper_v2');
    expect(document.title).toBe('Paper desk · Atlas Desk (Top Picks)');

    const live = screen.getByRole('link', {name: /Live · paper_v2/});
    const picks = screen.getByRole('link', {name: /Top Picks · 1\/strategy/});
    const archive = screen.getByRole('link', {name: /Archive · paper_v1/});
    expect(live.getAttribute('aria-current')).toBeNull();
    expect(picks.getAttribute('aria-current')).toBe('page');
    expect(picks.getAttribute('href')).toBe('/paper?book=top_picks');
    expect(archive.getAttribute('aria-current')).toBeNull();

    // Internal links keep the filtered mode, including stock-row links.
    expect(screen.getByRole('link', {name: 'Performance'}).getAttribute('href')).toBe('/performance?book=top_picks');
    expect((await screen.findByRole('link', {name: 'MAHABANK'})).getAttribute('href')).toBe('/stock/MAHABANK?book=top_picks');

    // Full-book-only capped ledger is null: honest not-applicable, never NaN/invented.
    expect(screen.getAllByText(/Not applicable to filtered subset/).length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);

    await waitFor(() => expect(apiCalls(calls).length).toBeGreaterThan(0));
    // JM-22: insights banner read carries no book param (live namespace).
    for (const [u, options] of apiCalls(calls).filter(([u]) => !u.includes('view=insights'))) {
      expect(new URLSearchParams(u.split('?')[1]).get('book')).toBe('top_picks');
      expect(u).not.toContain('refresh=1');
      expect(options?.cache).not.toBe('no-store');
    }
  });

  it('paper_v2 mode: no Top Picks banner and no book param on API reads', async () => {
    const calls = mockNetwork({...topPicksOverview, book: 'paper_v2'});
    window.history.replaceState(null, '', '/paper');
    render(<Portal/>);
    await screen.findByText(/live figures from the paper_v2 ledger/);
    expect(screen.queryByText(TOP_PICKS_LABEL)).toBeNull();
    expect(screen.getByRole('link', {name: /Top Picks · 1\/strategy/}).getAttribute('href')).toBe('/paper?book=top_picks');
    expect(document.title).toBe('Paper desk · Atlas Desk');
    for (const [u] of apiCalls(calls)) expect(new URLSearchParams(u.split('?')[1]).has('book')).toBe(false);
  });

  it('useDashboard and fetchAllPages pass book=top_picks without bypassing cache', async () => {
    const calls = mockNetwork();
    window.history.replaceState(null, '', '/performance?book=top_picks');
    const token = refreshToken(0, false);
    const hook = renderHook(() => useDashboard({view: 'overview'}, token));
    await waitFor(() => expect(apiCalls(calls)).toHaveLength(1));
    expect(apiCalls(calls)[0][0]).toContain('book=top_picks');
    expect(apiCalls(calls)[0][0]).not.toContain('refresh=1');
    expect(apiCalls(calls)[0][1]?.cache).not.toBe('no-store');
    hook.unmount();

    await fetchAllPages({view: 'fills'}, undefined, false);
    const paged = apiCalls(calls).at(-1);
    expect(new URLSearchParams(paged[0].split('?')[1]).get('book')).toBe('top_picks');
    expect(paged[0]).not.toContain('refresh=1');
    expect(paged[1]?.cache).not.toBe('no-store');
  });
});

describe('top_picks screens render cleanly with cappedLedger: null and empty states', () => {
  it.each([
    ['/paper?book=top_picks', 'What the engine is holding right now'],
    ['/performance?book=top_picks', 'The record so far'],
    ['/strategy-comparison?book=top_picks', 'Metric matrix'],
    ['/stock/RELIANCE?book=top_picks', 'Open positions in this stock'],
  ])('%s', async (path, heading) => {
    const calls = mockNetwork(emptyTopPicksOverview);
    window.history.replaceState(null, '', path);
    render(<Portal/>);
    await screen.findByText(heading);
    expect((await screen.findAllByText(TOP_PICKS_LABEL)).length).toBeGreaterThan(0);
    expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
    // JM-22: insights banner read carries no book param (live namespace).
    for (const [u, options] of apiCalls(calls).filter(([u]) => !u.includes('view=insights'))) {
      expect(new URLSearchParams(u.split('?')[1]).get('book')).toBe('top_picks');
      expect(u).not.toContain('refresh=1');
      expect(options?.cache).not.toBe('no-store');
    }
  });

  it('performance shows not applicable for capped capital return', async () => {
    mockNetwork(emptyTopPicksOverview);
    window.history.replaceState(null, '', '/performance?book=top_picks');
    render(<Portal/>);
    await screen.findByText('The record so far');
    expect(screen.getAllByText(/not applicable to filtered subset/i).length).toBeGreaterThan(0);
    expect(document.title).toBe('Performance · Atlas Desk (Top Picks)');
  });

  it('stock detail labels and back link keep top_picks', async () => {
    mockNetwork(emptyTopPicksOverview);
    window.history.replaceState(null, '', '/stock/RELIANCE?book=top_picks');
    render(<Portal/>);
    await screen.findByText('Open positions in this stock');
    expect(screen.getByRole('link', {name: /Back to the paper desk/}).getAttribute('href')).toBe('/paper?book=top_picks');
    expect(screen.getByText(`Searched every ${TOP_PICKS_LABEL} fill read.`)).toBeInTheDocument();
  });
});
