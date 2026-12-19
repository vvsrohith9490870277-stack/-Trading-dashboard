// J7 WP-52.9b adaptive top picks UI: two sections (Track A frozen +
// Adaptive Engine research) on Beginner panel and LedgerBrowser tab.
// view=adaptive-toppicks is mocked from the fixture contract; no server.
import React from 'react';
import {readFileSync} from 'node:fs';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, render, screen, within} from '@testing-library/react';
import {TopPicksPanel} from '../src/Beginner';
import LedgerBrowser, {LEDGER_TABS} from '../src/portal/LedgerBrowser';

const fixture = JSON.parse(readFileSync('tests/fixtures/adaptive-ui/adaptive-toppicks.json', 'utf8'));
const trackRow = {bar_date: '2026-12-17', strategy: 1, rank: 1, state: 'FINAL', label: 'TOP_PICK', symbol: 'ABB-EQ', name: 'ABB India Ltd.', signal_id: 'sig-1', score: 80, unopposed: 0, strength: 1.75, relative63: 0.15, volume_ratio: 1.6, pct_strength: 80, pct_relative63: 70, pct_volume: 60, measure_name: 'donchian_breakout_atr', candidates_n: 2, signals_n: 2, ref_close: 100, shares_at_limit: 150, not_affordable: 0, limit_inr_used: 15000, finalized_at: '2026-12-17T16:00:00+05:30', outcome: 'PENDING', sector_cap_sector: null};
const trackPayload = {available: true, bar_date: '2026-12-17', total: 1, page: 1, limit: 25, rows: [trackRow]};
const regimePayload = JSON.parse(readFileSync('tests/fixtures/adaptive-ui/regime.json', 'utf8'));

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

function mockFetch({adaptive = fixture, track = trackPayload, adaptiveError = false, trackError = false, adaptivePending = false} = {}) {
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url); calls.push(u);
    const view = new URLSearchParams(u.split('?')[1] ?? '').get('view');
    if (view === 'adaptive-toppicks') {
      if (adaptivePending) return new Promise(() => {});
      if (adaptiveError) return {ok: false, json: async () => ({available: false, message: 'adaptive read failed'})};
      return {ok: true, json: async () => adaptive};
    }
    if (view === 'toppicks') {
      if (trackError) return {ok: false, json: async () => ({available: false, message: 'track read failed'})};
      return {ok: true, json: async () => track};
    }
    if (view === 'toppicks-performance') return {ok: true, json: async () => ({available: false})};
    if (view === 'regime') return {ok: true, json: async () => regimePayload};
    return {ok: true, json: async () => ({rows: []})};
  }));
  return calls;
}
const overview = {day: '2026-12-17', totals: {openPositions: 0, pendingSignals: 0, filledOrders: 0, closedTrades: 0}, market: {open: false}};

describe('adaptive top picks fixture contract', () => {
  it('envelope like view=toppicks with cash_gate and contracted row fields', () => {
    expect(fixture.available).toBe(true);
    expect(['green', 'red', 'unknown']).toContain(fixture.cash_gate);
    for (const r of fixture.rows)
      for (const k of ['bar_date', 'strategy', 'rank', 'symbol', 'ref_close', 'shares_at_limit', 'fillable', 'fill_note', 'fitness', 'regime', 'computed_at'])
        expect(r, `${r.symbol}.${k}`).toHaveProperty(k);
  });
});

describe('Beginner top picks two sections', () => {
  it('shows Track A frozen and Adaptive research sections with badges, fillability, EOD line and flags', async () => {
    const calls = mockFetch();
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Paper V2 · Track A (frozen)');
    await screen.findByText('Adaptive Engine · research picks');
    expect(screen.getByText('One top pick per strategy')).toBeInTheDocument();
    expect(document.querySelectorAll('.track-a-top-picks .top-pick-card')).toHaveLength(7);
    const cards = document.querySelectorAll('.adaptive-pick-card');
    expect(cards).toHaveLength(4); // strategies present: 101, 107, 201, 208
    const c101 = within(cards[0]);
    expect(c101.getAllByText(/Adaptive Engine · research/).length).toBeGreaterThan(0);
    expect(c101.getByText('Best fit for current market')).toBeInTheDocument();
    expect(c101.getByText(/12 shares ≈ ₹12,000/)).toBeInTheDocument();
    expect(c101.getByText(/From EOD 2026-12-17 · Adaptive Engine · research/)).toBeInTheDocument();
    expect(c101.getByText(/BBB/)).toBeInTheDocument(); // backup
    const c107 = within(cards[1]);
    expect(c107.getByText(/1 share > ₹15,000 — not fillable/)).toBeInTheDocument();
    expect(c107.getByText('Partial fit')).toBeInTheDocument();
    expect(c107.getByText(/late/)).toBeInTheDocument();
    expect(c107.getByText(/sector cap/)).toBeInTheDocument();
    const a8 = within(cards[3]);
    expect(a8.getByText('stale')).toBeInTheDocument();
    expect(a8.getByText('paused')).toBeInTheDocument();
    expect(a8.getByText('Regime unclassified')).toBeInTheDocument();
    expect(calls).toContain('/api/dashboard?view=adaptive-toppicks&book=adaptive');
    expect(document.body.textContent).not.toMatch(/NaN|undefined/);
  });

  it('cash_gate red puts the no-new-buys line on the section and every adaptive card', async () => {
    mockFetch({adaptive: {...fixture, cash_gate: 'red'}});
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Adaptive Engine · research picks');
    const cards = document.querySelectorAll('.adaptive-pick-card');
    expect(cards.length).toBeGreaterThan(0);
    for (const card of cards) expect(within(card).getByText(/Cash gate: no new Adaptive buys/)).toBeInTheDocument();
    expect(screen.getAllByText(/Cash gate: no new Adaptive buys/).length).toBeGreaterThan(cards.length);
  });

  it('failed adaptive read is Unavailable, Track A still shows, never empty-as-zero', async () => {
    mockFetch({adaptiveError: true});
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Paper V2 · Track A (frozen)');
    await screen.findByText(/Adaptive Engine research picks Unavailable/);
    expect(document.querySelectorAll('.track-a-top-picks .top-pick-card')).toHaveLength(7);
    expect(document.querySelectorAll('.adaptive-pick-card')).toHaveLength(0);
    expect(screen.queryByText(/^0 shares/)).toBeNull();
  });

  it('failed Track A read does not blank the adaptive section', async () => {
    mockFetch({trackError: true});
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Adaptive Engine · research picks');
    await screen.findByText('Top picks are not available right now');
    expect(document.querySelectorAll('.adaptive-pick-card')).toHaveLength(4);
  });

  it('loading and empty adaptive states are honest', async () => {
    mockFetch({adaptivePending: true});
    const {unmount} = render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText('Paper V2 · Track A (frozen)');
    expect(screen.getByText(/Loading…/)).toBeInTheDocument();
    unmount();
    mockFetch({adaptive: {...fixture, rows: [], total: 0, cash_gate: 'unknown'}});
    render(<TopPicksPanel refreshKey={0}/>);
    await screen.findByText(/No Adaptive Engine research picks recorded/);
    expect(document.querySelectorAll('.adaptive-pick-card')).toHaveLength(0);
    expect(screen.queryByText(/₹0/)).toBeNull();
  });
});

describe('LedgerBrowser toppicks tab', () => {
  it('tab exists and renders both sections with red cash gate on every adaptive card', async () => {
    expect(LEDGER_TABS.map(t => t[0])).toContain('toppicks');
    const calls = mockFetch({adaptive: {...fixture, cash_gate: 'red'}});
    render(<LedgerBrowser overview={overview} refreshKey={0} view="toppicks" onView={vi.fn()}/>);
    await screen.findByText('Paper V2 · Track A (frozen)');
    await screen.findByText('Adaptive Engine · research picks');
    const cards = document.querySelectorAll('.adaptive-pick-card');
    expect(cards).toHaveLength(4);
    for (const card of cards) expect(within(card).getByText(/Cash gate: no new Adaptive buys/)).toBeInTheDocument();
    expect(screen.getByText(/12 shares ≈ ₹12,000/)).toBeInTheDocument();
    expect(screen.getByText(/1 share > ₹15,000 — not fillable/)).toBeInTheDocument();
    expect(screen.getAllByText(/From EOD 2026-12-17 · Adaptive Engine · research/).length).toBe(4);
    expect(calls).toContain('/api/dashboard?view=adaptive-toppicks&book=adaptive');
  });

  it('failed adaptive read in the tab is Unavailable while Track A shows', async () => {
    mockFetch({adaptiveError: true});
    render(<LedgerBrowser overview={overview} refreshKey={0} view="toppicks" onView={vi.fn()}/>);
    await screen.findByText('Paper V2 · Track A (frozen)');
    await screen.findByText(/Adaptive Engine research picks Unavailable/);
    expect(screen.getByText(/ABB/)).toBeInTheDocument();
  });
});
