import React from 'react';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {act, cleanup, fireEvent, render, screen} from '@testing-library/react';
import {
  actionSheetMode, actionableBuys, daysHeld, distanceToStopPct,
  gttLimitPrice, maxEntryPrice, ntfyHealth, orderText, riskFirstQty,
} from '../src/actionSheet';
import ActionSheet, {ActionSheetView} from '../src/ActionSheet';
import Sev1Banner from '../src/Sev1Banner';
import {TopPicksPanel} from '../src/Beginner';
import App from '../src/App';

afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.history.replaceState(null, '', ''); });

const pick = (over = {}) => ({
  strategy: 7, rank: 1, state: 'FINAL', label: 'TOP_PICK', symbol: 'AAA-EQ', name: 'AAA',
  ref_close: 1000, shares_at_limit: 15, limit_inr_used: 15000, not_affordable: 0, late: false,
  indicative_stop: {level: 900, basis: '10% below entry reference'},
  manual_buy: {fillable: true, block_reason: null, flag: null}, ...over,
});
const picksEnv = rows => ({available: true, bar_date: '2026-12-18', stale: false, rows});
const position = (over = {}) => ({
  strategy: 7, symbol: 'AAA-EQ', qty: 40, entry_price: 1000, mark_price: 1100,
  entry_at: '2026-12-15T09:20:00+05:30', break_even: 1004.25, pending_exit: false,
  exit_plan: {exit_rule: 'Close < SMA50 OR the 10% trail', stop: {level: 990, distance_pct: 10}}, ...over,
});
const view = (over = {}) => (
  <ActionSheetView mode="morning" regime={{status: 'ok', regime: 'bull', tradeDate: '2026-12-18'}}
    picks={picksEnv([pick()])} picksError="" positions={{rows: [position()]}} positionsError=""
    insights={{rows: [], summary: {open_sev1: 0}}} insightsError=""
    now={new Date('2026-12-19T04:00:00Z')} {...over} />
);

describe('JM-2 maths', () => {
  it('gap-skip ceiling is ref close +1.5% and GTT limit is stop x 0.995', () => {
    expect(maxEntryPrice(1000)).toBe(1015);
    expect(maxEntryPrice(null)).toBeNull();
    expect(gttLimitPrice(900)).toBe(895.5);
    expect(gttLimitPrice(0)).toBeNull();
  });
  it('risk-first qty is floor(200/(entry-stop)) capped to the Rs5k ticket', () => {
    // entry 1015, stop 900: floor(200/115)=1 by risk.
    expect(riskFirstQty({entry: 1015, stop: 900})).toMatchObject({qty: 1, cappedBy: 'risk', belowTicketMin: true});
    // entry 100, stop 99: risk allows 200, ticket caps at floor(5000/100)=50.
    expect(riskFirstQty({entry: 100, stop: 99})).toMatchObject({qty: 50, notionalInr: 5000, cappedBy: 'ticket'});
    // sleeve left binds last.
    expect(riskFirstQty({entry: 100, stop: 99, sleeveLeftInr: 2500})).toMatchObject({qty: 25, cappedBy: 'sleeve'});
    expect(riskFirstQty({entry: 100, stop: 100})).toBeNull();
    expect(riskFirstQty({entry: 6000, stop: 5000})).toMatchObject({qty: 0, cappedBy: 'ticket'});
  });
  it('mode switches at 15:30 IST', () => {
    expect(actionSheetMode(new Date('2026-12-19T03:45:00Z'))).toBe('morning'); // 09:15 IST
    expect(actionSheetMode(new Date('2026-12-19T09:59:00Z'))).toBe('morning'); // 15:29 IST
    expect(actionSheetMode(new Date('2026-12-19T10:00:00Z'))).toBe('evening'); // 15:30 IST
    expect(actionSheetMode(new Date('2026-12-19T12:30:00Z'))).toBe('evening'); // 18:00 IST
  });
  it('days held and distance-to-stop, null when unrecorded', () => {
    expect(daysHeld('2026-12-15T09:20:00+05:30', new Date('2026-12-19T04:00:00Z'))).toBe(4);
    expect(daysHeld(null)).toBeNull();
    expect(distanceToStopPct(position())).toBe(10);
    expect(distanceToStopPct(position({exit_plan: {stop: {level: 990, distance_pct: null}}}))).toBeCloseTo(10);
    expect(distanceToStopPct(position({mark_price: null, exit_plan: {stop: {level: null}}}))).toBeNull();
  });
  it('allocates max 3 slots and the Rs15k sleeve in strategy order', () => {
    const rows = [1, 2, 3, 4].map(s => pick({strategy: s, symbol: `S${s}-EQ`, ref_close: 100, indicative_stop: {level: 99, basis: 'x'}}));
    const {buys, slotsUsed, sleeveLeftInr} = actionableBuys(rows, {regime: 'bull'});
    expect(slotsUsed).toBe(3);
    expect(buys).toHaveLength(4);
    expect(buys[3].waitReason).toMatch(/slots full \(3 \/ 3\)/);
    expect(buys[3].copyable).toBe(false);
    expect(sleeveLeftInr).toBeGreaterThanOrEqual(0);
    expect(actionableBuys(rows, {regime: 'bear'}).buys).toHaveLength(0);
    expect(actionableBuys(rows, {stale: true}).buys).toHaveLength(0);
  });
  it('ntfy health: failed only on evidence, unknown on read failure', () => {
    expect(ntfyHealth(null, 'boom').state).toBe('unknown');
    expect(ntfyHealth({rows: [], summary: {}}).state).toBe('ok');
    expect(ntfyHealth({rows: [{status: 'OPEN', detector: 'ntfy_delivery', detail: '429'}]}).state).toBe('failed');
    expect(ntfyHealth({rows: [], summary: {ntfy: {status: 'failed', http_status: 429}}}).detail).toMatch(/429/);
  });
  it('copy order text per broker', () => {
    const {buys} = actionableBuys([pick({ref_close: 100, indicative_stop: {level: 90, basis: 'x'}})], {regime: 'bull'});
    expect(orderText(buys[0], 'Groww')).toMatch(/Groww · BUY AAA · \d+ shares · Delivery \(CNC\)/);
    expect(orderText(buys[0], 'Upstox')).toMatch(/Upstox · BUY AAA /);
    expect(orderText(buys[0], 'Fyers')).toMatch(/Fyers · BUY NSE:AAA-EQ /);
    expect(orderText(buys[0], 'Groww')).toMatch(/GTT stop-loss: trigger ₹90\.00, limit ₹89\.55/);
  });
});

describe('JM-2 Action Sheet screen', () => {
  it('morning mode: status strip, actionable buy maths, copy order, position exits', async () => {
    const writeText = vi.fn(async () => {});
    vi.stubGlobal('navigator', {...navigator, clipboard: {writeText}});
    render(view());
    expect(screen.getByText('Morning action sheet.')).toBeInTheDocument();
    expect(screen.getByText(/Regime:/)).toHaveTextContent('bull');
    expect(screen.getByText(/Buy slots today:/)).toHaveTextContent('1 / 3');
    expect(screen.getByText(/ntfy: no delivery failure recorded/)).toBeInTheDocument();
    expect(screen.getByText('Max entry (+1.5% — skip above)')).toBeInTheDocument();
    expect(screen.getByText('₹1,015.00')).toBeInTheDocument();
    expect(screen.getByText('₹895.50')).toBeInTheDocument(); // GTT limit 900 x 0.995
    expect(screen.getByText(/4 days/)).toBeInTheDocument();
    expect(screen.getByText('10.0%')).toBeInTheDocument(); // distance to stop
    expect(screen.getByText('₹1,004.25')).toBeInTheDocument(); // breakeven after charges
    fireEvent.click(screen.getByRole('button', {name: 'Fyers'}));
    expect(screen.getByLabelText('Fyers order for AAA')).toHaveTextContent('NSE:AAA-EQ');
    await act(async () => { fireEvent.click(screen.getByRole('button', {name: 'Copy Order'})); });
    expect(writeText).toHaveBeenCalledWith(expect.stringContaining('Fyers · BUY NSE:AAA-EQ'));
    expect(await screen.findByText('Copied for Fyers')).toBeInTheDocument();
  });
  it('evening mode leads with exits and tomorrow pending picks', () => {
    render(view({mode: 'evening'}));
    expect(screen.getByText('Evening action sheet.')).toBeInTheDocument();
    expect(screen.getByText('Check exits before tomorrow')).toBeInTheDocument();
    expect(screen.getByText('Tomorrow’s pending picks')).toBeInTheDocument();
    const text = document.body.textContent;
    expect(text.indexOf('Check exits')).toBeLessThan(text.indexOf('Tomorrow’s pending picks'));
  });
  it('bear regime and empty picks show the stay-in-cash state', () => {
    const {rerender} = render(view({regime: {status: 'ok', regime: 'bear', tradeDate: '2026-12-18'}}));
    expect(screen.getByText('Bear regime — stay in cash')).toBeInTheDocument();
    expect(screen.queryByRole('button', {name: 'Copy Order'})).not.toBeInTheDocument();
    rerender(view({picks: picksEnv([])}));
    expect(screen.getByText('No actionable buys — stay in cash')).toBeInTheDocument();
  });
  it('ntfy failure warning shows in strip and alert', () => {
    render(view({insights: {rows: [{status: 'OPEN', detector: 'ntfy_delivery', detail: 'HTTP 429'}], summary: {}}}));
    expect(screen.getAllByText(/ntfy delivery problem open/).length).toBeGreaterThanOrEqual(2);
  });
  it('is the default home screen; #journal still opens the paper journal', async () => {
    const live = {readAt: new Date().toISOString(), totals: {openPositions: 0, pendingSignals: 0, staleMarks: 0, total: 0}, market: {open: false}, lastRuns: [], recentSignals: [], dailyHistory: [], demoTrades: [], closedStats: {winRate: null, averageHoldDays: null, count: 0}};
    vi.stubGlobal('fetch', vi.fn(async url => ({ok: true, json: async () => (
      String(url).includes('view=toppicks') ? picksEnv([pick()])
        : String(url).includes('view=positions') ? {rows: [], total: 0}
        : String(url).includes('view=insights') ? {rows: [], summary: {open_sev1: 0}}
        : String(url).includes('view=regime') ? {rows: [{trade_date: '2026-12-18', regime: 'bull', inputs: {}}]}
        : live)})));
    window.history.replaceState(null, '', '/');
    const {unmount} = render(<App />);
    expect(await screen.findByText(/action sheet\./)).toBeInTheDocument();
    expect(screen.getByRole('button', {name: /Action Sheet/})).toBeInTheDocument();
    unmount();
    window.history.replaceState(null, '', '/#journal');
    render(<App />);
    expect(await screen.findByText('Your swing-trading journal.')).toBeInTheDocument();
  });
});

describe('JM-2 polish fixes', () => {
  it('Sev1Banner shows a checking state while loading, not calm silence', async () => {
    let resolve;
    vi.stubGlobal('fetch', vi.fn(() => new Promise(r => { resolve = r; })));
    render(<Sev1Banner refreshKey={0} />);
    expect(screen.getByText('Checking alert status…')).toBeInTheDocument();
    await act(async () => { resolve({ok: true, json: async () => ({rows: [], summary: {open_sev1: 0}})}); });
    expect(screen.queryByText('Checking alert status…')).not.toBeInTheDocument();
  });
  it('Beginner top picks do not blank on refresh', async () => {
    let calls = 0;
    vi.stubGlobal('fetch', vi.fn(async url => {
      if (String(url).includes('view=toppicks-performance')) return {ok: true, json: async () => ({available: false})};
      if (String(url).includes('view=adaptive-toppicks')) return {ok: true, json: async () => ({available: false, rows: []})};
      if (String(url).includes('view=regime')) return {ok: true, json: async () => ({rows: []})};
      calls += 1;
      if (calls === 1) return {ok: true, json: async () => picksEnv([pick()])};
      return new Promise(() => {}); // refresh hangs: old cards must stay
    }));
    const {rerender} = render(<TopPicksPanel refreshKey={{key: 0, manual: false}} />);
    expect((await screen.findAllByText('AAA')).length).toBeGreaterThan(0);
    rerender(<TopPicksPanel refreshKey={{key: 1, manual: false}} />);
    expect(screen.getAllByText('AAA').length).toBeGreaterThan(0);
    expect(screen.queryByText('Reading top picks…')).not.toBeInTheDocument();
  });
});

describe('W55 live strategy edge', () => {
  it('BuyCard badge shows strategy edge from strategyEdges map', () => {
    render(view({strategyEdges: {7: {strategy_id: '7', window: '5Y', profit_factor: 1.8, win_pct: 55, closed_trades: 120}},
      backtestSnapshots: [{strategy_id: 7, symbol: 'AAA', runner_id: 'junior-muse', stock_trades_n: 3, low_sample_flag: 1, stock_listing_year: 2015}]}));
    fireEvent.click(screen.getByRole('button',{name:/Backtest: stock N=3/}));
    expect(screen.getByText(/Strategy edge: PF 1\.80/)).toBeInTheDocument();
    expect(screen.getByText(/Low sample/)).toBeInTheDocument();
  });
});

// Container wiring: the default ActionSheet (not just the view) must fetch
// view=signal_backtest for the picks bar_date and pass strategy_edges
// through to the BuyCard badge. Every fetch is mocked; any unmocked path
// throws, so these tests make zero live network calls.
describe('W55 ActionSheet container strategy edge', () => {
  const snapshot = {strategy_id: 7, symbol: 'AAA', runner_id: 'junior-muse', stock_trades_n: 3, low_sample_flag: 1, stock_listing_year: 2015};
  const stubFetch = signalBacktest => {
    const fetchMock = vi.fn(async url => {
      const u = String(url);
      if (u.includes('view=signal_backtest')) return signalBacktest(u);
      if (u.includes('view=toppicks')) return {ok: true, json: async () => picksEnv([pick()])};
      if (u.includes('view=positions')) return {ok: true, json: async () => ({rows: [], total: 0})};
      if (u.includes('view=insights')) return {ok: true, json: async () => ({rows: [], summary: {open_sev1: 0}})};
      if (u.includes('view=regime')) return {ok: true, json: async () => ({rows: [{trade_date: '2026-12-18', regime: 'bull', inputs: {}}]})};
      throw new Error(`unexpected fetch ${u}`);
    });
    vi.stubGlobal('fetch', fetchMock);
    return fetchMock;
  };
  const renderContainer = () => render(<ActionSheet refreshKey={0} now={new Date('2026-12-19T04:00:00Z')} />);

  it('mocked signal_backtest strategy_edges reach the BuyCard as the live 5Y edge, not the fallback', async () => {
    const fetchMock = stubFetch(async () => ({ok: true, json: async () => ({
      ok: true, status: 'ready', view: 'signal_backtest', trade_date: '2026-12-18',
      snapshots: [snapshot],
      strategy_edges: [{strategy_id: '7', window: '5Y', profit_factor: 1.8, win_pct: 55, closed_trades: 120}],
    })}));
    renderContainer();
    const badge = await screen.findByRole('button', {name: /Backtest: stock N=3/});
    expect(fetchMock.mock.calls.map(([url]) => String(url)))
      .toContain('/api/dashboard?view=signal_backtest&trade_date=2026-12-18');
    fireEvent.click(badge);
    expect(screen.getByText(/Strategy edge: PF 1\.80 · win 55\.0% · N=120\./)).toBeInTheDocument();
    expect(screen.queryByText(/Strategy edge: see Backtest Lab/)).not.toBeInTheDocument();
    expect(screen.queryByText('Backtest pending')).not.toBeInTheDocument();
  });

  it('signal_backtest fetch failure degrades to Backtest pending and keeps the buy card', async () => {
    stubFetch(async () => { throw new Error('network down'); });
    renderContainer();
    expect(await screen.findByText('Backtest pending')).toBeInTheDocument();
    await act(async () => {}); // let the rejected read settle
    expect(screen.getByText('Morning action sheet.')).toBeInTheDocument();
    expect(screen.getByRole('heading', {name: 'AAA'})).toBeInTheDocument();
    expect(screen.getByText('Backtest pending')).toBeInTheDocument();
    expect(screen.queryByText(/Strategy edge: PF/)).not.toBeInTheDocument();
  });

  it('empty strategy_edges degrades to the see-Backtest-Lab fallback and keeps the buy card', async () => {
    stubFetch(async () => ({ok: true, json: async () => ({
      ok: true, status: 'ready', view: 'signal_backtest', trade_date: '2026-12-18',
      snapshots: [snapshot], strategy_edges: [],
    })}));
    renderContainer();
    const badge = await screen.findByRole('button', {name: /Backtest: stock N=3/});
    fireEvent.click(badge);
    expect(screen.getByText(/Strategy edge: see Backtest Lab\./)).toBeInTheDocument();
    expect(screen.getByRole('heading', {name: 'AAA'})).toBeInTheDocument();
    expect(screen.queryByText(/Strategy edge: PF/)).not.toBeInTheDocument();
  });

  it('empty signal_backtest payload degrades to Backtest pending and keeps the buy card', async () => {
    stubFetch(async () => ({ok: true, json: async () => ({})}));
    renderContainer();
    expect(await screen.findByText('Backtest pending')).toBeInTheDocument();
    await act(async () => {}); // let the empty read settle
    expect(screen.getByText('Morning action sheet.')).toBeInTheDocument();
    expect(screen.getByRole('heading', {name: 'AAA'})).toBeInTheDocument();
    expect(screen.getByText('Backtest pending')).toBeInTheDocument();
    expect(screen.queryByText(/Strategy edge: PF/)).not.toBeInTheDocument();
  });
});
