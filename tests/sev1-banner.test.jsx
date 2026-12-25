import React from 'react';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {cleanup, render, screen} from '@testing-library/react';
import Sev1Banner from '../src/Sev1Banner';
import Portal from '../src/portal/Portal';
import {clearStaticCache} from '../src/portal/data';

const insights = (openSev1, rows = []) => ({
  view: 'insights', namespace: 'paper_v2', readAt: '2026-12-16T04:00:00.000Z',
  summary: {days: [], total: rows.length, open_sev1: openSev1, open_sev2: 0}, rows,
});
const sev1Row = {detector: 'adaptive_blocked', severity: 'SEV1', status: 'OPEN', detail: 'blocked', session_day: '2026-12-16'};
const overview = {
  readAt: '2026-12-16T04:00:00.000Z', namespace: 'paper_v2', day: '2026-12-16',
  market: {open: false, label: 'NSE session closed'}, cappedLedger: null,
  totals: {filledOrders: 0, closedTrades: 0, todayFills: 0, openPositions: 0, realized: 0, unrealized: 0, total: 0, daily: null, staleMarks: 0, missingMarks: 0, pendingSignals: 0},
  closedStats: {count: 0, winRate: null, averageHoldDays: null, matchedClosures: 0}, signalsToday: 0,
  performance: [], positions: [], dailyHistory: [], recentFills: [], recentSignals: [], lastRuns: [], quoteAudit: [], demoTrades: [],
};

function mockInsights(result) {
  const calls = [];
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url); calls.push(u);
    if (u.includes('view=insights')) return result;
    if (u.startsWith('/api/dashboard')) return {ok: true, json: async () => overview};
    return {ok: true, json: async () => ({strategies: [], caveats: [], verification: []})};
  }));
  return calls;
}
const okJson = data => ({ok: true, status: 200, json: async () => data});

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', '/'); });

describe('JM-22 SEV1 red banner', () => {
  it('shows a red banner naming the detector when a SEV1 is open', async () => {
    const calls = mockInsights(okJson(insights(1, [sev1Row])));
    render(<Sev1Banner/>);
    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toMatch(/SEV1 alert open/);
    expect(banner.textContent).toMatch(/adaptive_blocked/);
    expect(banner.textContent).toMatch(/do not buy/i);
    // Always the live paper_v2 namespace: no book param, never refresh=1.
    const insightsCall = calls.find(u => u.includes('view=insights'));
    expect(insightsCall).toBeTruthy();
    expect(insightsCall).not.toMatch(/book=|refresh=1/);
  });

  it('shows alert status unknown when insights returns 503', async () => {
    mockInsights({ok: false, status: 503, json: async () => ({error: {code: 'DATA_UNAVAILABLE', message: 'blocked'}})});
    render(<Sev1Banner/>);
    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toMatch(/Alert status unknown/);
  });

  it('shows no banner when no SEV1 is open', async () => {
    mockInsights(okJson(insights(0, [{...sev1Row, severity: 'SEV2'}])));
    render(<Sev1Banner/>);
    await vi.waitFor(() => expect(screen.queryByRole('alert')).toBeNull());
    // Give the fetch a chance to resolve, then confirm still nothing.
    await new Promise(r => setTimeout(r, 50));
    expect(screen.queryByText(/SEV1 alert open|Alert status unknown/)).toBeNull();
  });

  it('stale-only SEV1 shows amber note, not red do-not-buy alarm', async () => {
    const payload = insights(5, [{...sev1Row, detector: 'monitor_staleness',
      session_day: '2026-12-21', recorded_at: '2026-12-22T13:34:00+05:30'}]);
    payload.summary.open_sev1_current = 0;
    payload.summary.open_sev1_stale = 5;
    mockInsights(okJson(payload));
    render(<Sev1Banner/>);
    const note = await screen.findByText(/older SEV1 faults/);
    expect(note.textContent).toMatch(/No SEV1 for today's session/);
    expect(screen.queryByRole('alert')).toBeNull();
    expect(screen.queryByText(/do not buy/i)).toBeNull();
  });

  it('current SEV1 still red-alarms and names only current detectors', async () => {
    const today = new Intl.DateTimeFormat('en-CA', {timeZone: 'Asia/Kolkata',
      year: 'numeric', month: '2-digit', day: '2-digit'}).format(new Date());
    const payload = insights(6, [
      {...sev1Row, detector: 'archive_coverage', session_day: today,
        recorded_at: `${today}T09:20:00+05:30`},
      {...sev1Row, detector: 'monitor_staleness', session_day: '2026-12-21',
        recorded_at: '2026-12-22T13:34:00+05:30'},
    ]);
    payload.summary.open_sev1_current = 1;
    payload.summary.open_sev1_stale = 5;
    mockInsights(okJson(payload));
    render(<Sev1Banner/>);
    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toMatch(/1 serious fault/);
    expect(banner.textContent).toMatch(/archive_coverage/);
    expect(banner.textContent).not.toMatch(/monitor_staleness/);
    expect(banner.textContent).toMatch(/do not buy/i);
    expect(banner.textContent).toMatch(/5 older SEV1/);
  });

  it('banner shows on portal routes, not only the paper desk', async () => {
    clearStaticCache();
    mockInsights(okJson(insights(2, [sev1Row, {...sev1Row, detector: 'turso_read_blocked'}])));
    window.history.replaceState(null, '', '/performance');
    render(<Portal/>);
    const banner = await screen.findByRole('alert');
    expect(banner.textContent).toMatch(/2 serious faults/);
    expect(banner.textContent).toMatch(/turso_read_blocked/);
  });
});
