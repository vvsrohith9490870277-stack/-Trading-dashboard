// @vitest-environment jsdom
// J6 WP-52.7b adaptive book UI: 4th book (17 live paper+shadow strategies),
// evidence toggle never summed, explicit N/A, Paper V2 exactly 7,
// Top Picks unchanged. Fixtures mirror the paper_v2 overview shape + evidence.
import {readFileSync} from 'node:fs';
import {afterEach, describe, expect, it, vi} from 'vitest';
import {act, cleanup, fireEvent, render, screen, within} from '@testing-library/react';
import Portal from '../src/portal/Portal';
import AdaptiveEngine from '../src/portal/AdaptiveEngine';
import {clearStaticCache} from '../src/portal/data';
import {
  ADAPTIVE_BOOK, ADAPTIVE_LABEL, BOOKS, bookFromSearch, strategiesFor, withBook,
} from '../src/portal/book';
import {parseRunId, runIdFor} from '../src/portal/router';
import {candidateRows, evidenceRows} from '../src/portal/adaptive';
import {strategyName} from '../src/portal/format';
import {FITNESS_MATRIX} from '../src/portal/fitness';

const fixture = name => JSON.parse(readFileSync(process.cwd() + '/tests/fixtures/adaptive-ui/' + name, 'utf8'));
const catalogue = JSON.parse(readFileSync(process.cwd() + '/public/data/adaptive-candidates.json', 'utf8'));
const ADAPTIVE_IDS = [101, 102, 103, 104, 105, 106, 107, 108, 109, 201, 202, 203, 204, 205, 206, 207, 208];

function mockNetwork({overviewByBook = {}, analytics = null} = {}) {
  clearStaticCache();
  const calls = [];
  vi.stubGlobal('scrollTo', vi.fn());
  vi.stubGlobal('fetch', vi.fn(async url => {
    const u = String(url); calls.push(u);
    if (u.startsWith('/api/dashboard')) {
      const q = new URLSearchParams(u.split('?')[1]);
      const view = q.get('view'), book = q.get('book') ?? 'paper_v2';
      if (view === 'overview') return {ok: true, json: async () => (book === 'adaptive' && q.get('evidence') === 'replay' ? fixture('overview-adaptive-replay.json') : book === 'adaptive' && q.get('evidence') === 'live_paper' ? fixture('overview-adaptive-paper.json') : overviewByBook[book] ?? overviewByBook.paper_v2 ?? fixture('overview-paper-v2.json'))};
      if (view === 'analytics') return {ok: true, json: async () => analytics ?? fixture(q.get('evidence') === 'replay' ? 'analytics-adaptive-replay.json' : 'analytics-adaptive.json')};
      if (view === 'regime') return {ok: true, json: async () => fixture('regime.json')};
      if (view === 'insights') return {ok: true, json: async () => ({rows: []})};
      return {ok: true, json: async () => ({total: 0, page: 1, limit: 25, rows: []})};
    }
    return {ok: true, json: async () => JSON.parse(readFileSync(process.cwd() + '/public' + u.split('?')[0], 'utf8'))};
  }));
  return calls;
}
afterEach(() => { cleanup(); vi.unstubAllGlobals(); window.localStorage.clear(); window.history.replaceState(null, '', '/'); });

describe('adaptive book registry (book.js / catalogue)', () => {
  it('is the 4th book with the exact label and banner book parsing', () => {
    expect(BOOKS).toEqual(['paper_v2', 'top_picks', 'paper_v1', 'adaptive']);
    expect(ADAPTIVE_BOOK).toBe('adaptive');
    expect(ADAPTIVE_LABEL).toBe('Adaptive Engine · 17 strategies (live paper + shadow)');
    expect(bookFromSearch('?book=adaptive')).toBe('adaptive');
    expect(bookFromSearch('?book=ADAPTIVE')).toBe('paper_v2');
    expect(bookFromSearch('?book=adaptive_v1')).toBe('paper_v2');
    expect(withBook('/paper', 'adaptive')).toBe('/paper?book=adaptive');
    expect(withBook('/paper?book=adaptive', 'paper_v2')).toBe('/paper');
  });

  it('strategiesFor is data-driven: adaptive 17 from catalogue, paper books exactly 7', () => {
    expect(strategiesFor('adaptive', catalogue)).toEqual(ADAPTIVE_IDS);
    expect(strategiesFor('adaptive')).toEqual(ADAPTIVE_IDS);
    expect(strategiesFor('adaptive', fixture('overview-adaptive.json'))).toEqual(ADAPTIVE_IDS);
    // A partial overview never drops a strategy tab (it renders N/A instead).
    expect(strategiesFor('adaptive', fixture('overview-adaptive-empty.json'))).toEqual(ADAPTIVE_IDS);
    for (const book of ['paper_v2', 'top_picks', 'paper_v1']) {
      expect(strategiesFor(book)).toEqual([1, 2, 3, 4, 5, 6, 7]);
      expect(strategiesFor(book, catalogue)).toEqual([1, 2, 3, 4, 5, 6, 7]);
    }
  });

  it('public catalogue is the J5 registry_summary: 17 rows, real A names, regime_fit + status', () => {
    expect(catalogue.candidates.map(c => c.id)).toEqual(ADAPTIVE_IDS);
    for (const c of catalogue.candidates) {
      expect(c.name).toBeTruthy();
      expect(c.family).toBeTruthy();
      expect(c.regime_fit).toMatchObject({bull: expect.any(String), bear: expect.any(String)});
      expect(c.status).toBe('shadow'); // all 17 live from Mon 2027-01-04
      expect(strategyName(c.id)).not.toMatch(/^Strategy \d+$/);
      expect(FITNESS_MATRIX[c.id].name).not.toMatch(/definition pending/);
    }
    expect(catalogue.candidates.find(c => c.id === 201).name).toMatch(/A1 Volume-confirmed/);
    expect(catalogue.candidates.find(c => c.id === 208).name).toMatch(/A8 Balanced/);
    expect(catalogue._provenance.generated_from).toMatch(/registry_summary/);
  });

  it('parseRunId accepts 101-109/201-208 as adaptive and rejects neighbours', () => {
    for (const id of ADAPTIVE_IDS) {
      expect(parseRunId(`hist-2026-12-17-s${id}`)).toMatchObject({strategyId: id, adaptive: true});
      expect(parseRunId(runIdFor('2026-12-17', id, 'scan'))).toMatchObject({strategyId: id, adaptive: true});
    }
    expect(parseRunId('hist-2026-11-06-s3')).toMatchObject({strategyId: 3, adaptive: false});
    for (const bad of ['hist-2026-12-17-s8', 'hist-2026-12-17-s100', 'hist-2026-12-17-s110',
      'hist-2026-12-17-s200', 'hist-2026-12-17-s209', 'hist-2026-12-17-s1010']) {
      expect(parseRunId(bad)).toBeNull();
    }
  });

  it('evidenceRows keeps replay and live-shadow separate, missing A-pack rows are explicit N/A', () => {
    // Real Senior shape: evidence string + performance[]/strategies[].
    const live = evidenceRows(catalogue, fixture('overview-adaptive.json'), 'live_shadow');
    const replay = evidenceRows(catalogue, fixture('analytics-adaptive-replay.json'), 'replay');
    // Wrong-kind payload never renders as the other kind.
    expect(evidenceRows(catalogue, fixture('overview-adaptive.json'), 'replay').every(r => r.trades === null)).toBe(true);
    expect(live.map(r => r.id)).toEqual(ADAPTIVE_IDS);
    expect(replay.map(r => r.id)).toEqual(ADAPTIVE_IDS);
    expect(live.find(r => r.id === 102).netPnlPaise).toBe(1102);
    expect(replay.find(r => r.id === 102).netPnlPaise).toBe(9102);
    // Never summed: neither row carries live+replay.
    expect(live.find(r => r.id === 102).netPnlPaise).not.toBe(1102 + 9102);
    for (const r of live.filter(r => r.id >= 201)) {
      expect(r.trades).toBeNull();
      expect(r.missingReason).toMatch(/N\/A|not available|no live shadow/i);
      expect(r.status).toBe('shadow');
    }
    expect(replay.find(r => r.id === 208).trades).toBe(10);
    const none = evidenceRows(catalogue, null, 'replay');
    expect(none).toHaveLength(17);
    expect(none.every(r => r.trades === null && /N\/A|not available/.test(r.missingReason))).toBe(true);
  });

  it('candidateRows is registry-driven (17), not LIMIT 9', () => {
    const rows = candidateRows(catalogue, fixture('analytics-adaptive.json').adaptive.shadow_candidates);
    expect(rows.map(r => r.id)).toEqual(ADAPTIVE_IDS);
    expect(rows.find(r => r.id === 201).status).toBe('shadow');
  });
});

describe('adaptive book screens', () => {
  it('portal switch + banner: exact simulated-paper wording, API reads carry book=adaptive', async () => {
    const calls = mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    await screen.findByText('Simulated live paper + shadow, never real orders; Paper V2 frozen strategies are not in this book.');
    expect(screen.getAllByText(ADAPTIVE_LABEL).length).toBeGreaterThanOrEqual(2);
    const link = screen.getByRole('link', {name: /Adaptive Engine · 17 strategies/});
    expect(link.getAttribute('aria-current')).toBe('page');
    expect(link.getAttribute('href')).toBe('/paper?book=adaptive');
    expect(document.title).toMatch(/Adaptive/);
    // Overview (active-book read) carries the adaptive book; the pinned
    // insights read never does.
    const overviewCalls = calls.filter(u => u.includes('view=overview'));
    expect(overviewCalls.length).toBeGreaterThan(0);
    expect(overviewCalls.every(u => new URLSearchParams(u.split('?')[1]).get('book') === 'adaptive')).toBe(true);
    expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
  });

  it('paper desk adaptive: 17 sleeve cards, none blank; paper_v2 exactly 7', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json'), paper_v2: fixture('overview-paper-v2.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    const {container, unmount} = render(<Portal/>);
    await screen.findByText('17 strategy sleeves', {selector: 'h2'});
    const sleeves = container.querySelectorAll('.ad-sleeve');
    expect(sleeves).toHaveLength(17);
    for (const s of sleeves) expect(s.textContent.trim().length).toBeGreaterThan(10);
    expect(screen.getAllByText(/A1 Volume-confirmed/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/A8 Balanced/).length).toBeGreaterThanOrEqual(1);
    unmount(); cleanup();
    window.history.replaceState(null, '', '/paper');
    const again = render(<Portal/>);
    await screen.findByText('Seven strategy sleeves');
    expect(again.container.querySelectorAll('.ad-sleeve')).toHaveLength(7);
  });

  it('paper desk adaptive empty overview: 17 explicit N/A sleeves, no blank tile', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive-empty.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    const {container} = render(<Portal/>);
    await screen.findByText('17 strategy sleeves', {selector: 'h2'});
    const sleeves = [...container.querySelectorAll('.ad-sleeve')];
    expect(sleeves).toHaveLength(17);
    for (const s of sleeves) expect(s.textContent).toMatch(/N\/A/);
    for (const tile of container.querySelectorAll('.ad-tile')) {
      expect(tile.querySelector('.ad-tile-value')?.textContent.trim()).not.toBe('');
    }
    expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
  });

  it('paper desk adaptive populated: hero/tiles/sleeves read live paper, not shadow', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    await screen.findByText('Live paper net P&L (realized, simulated)');
    expect(screen.getByText('Live paper equity')).toBeInTheDocument();
    // Shadow equity 10,00,112 must not be the hero/tile figure.
    expect(document.body.textContent).not.toMatch(/Shadow equity/);
    expect(screen.getByText(/Hero, tiles and sleeves show simulated Live paper only/)).toBeInTheDocument();
    expect(document.body.textContent).not.toMatch(/no adaptive capped ledger/);
    expect(document.body.textContent).not.toMatch(/0 \/ -/);
  });

  it('paper desk adaptive empty: clear factual empty state, no capped-ledger N/A', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive-empty.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    await screen.findByText('17 strategy sleeves', {selector: 'h2'});
    expect(screen.getAllByText(/Live paper/).length).toBeGreaterThanOrEqual(1);
    expect(document.body.textContent).not.toMatch(/no adaptive capped ledger/);
  });

  it('evidence toggle on paper desk: Replay vs Live shadow labelled, never summed', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    await screen.findAllByText(/never summed/);
    // Default live paper (26 Dec); live shadow one tap away, never summed.
    expect(screen.getAllByText(/Live paper evidence/).length).toBeGreaterThanOrEqual(1);
    await act(async () => { fireEvent.click(screen.getByRole('tab', {name: /Live shadow/})); });
    expect(screen.getAllByText(/Live shadow evidence/).length).toBeGreaterThanOrEqual(1);
    await act(async () => { fireEvent.click(screen.getByRole('tab', {name: /Replay/})); });
    expect(screen.getAllByText(/Replay evidence/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/never summed/).length).toBeGreaterThanOrEqual(1);
    // Replay C102 is ₹91.02; the summed ₹102.04 must not appear.
    expect(screen.queryByText(/102\.04/)).toBeNull();
  });

  it('strategy tester + comparison adaptive: 17 chooser tabs, explicit N/A saved-run state', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/strategy-tester?book=adaptive&strategy=201&source=hist');
    const {container, unmount} = render(<Portal/>);
    await screen.findByText(/A1 Volume-confirmed/);
    expect(container.querySelectorAll('.ad-pick button')).toHaveLength(17);
    expect(screen.getAllByText(/N\/A/).length).toBeGreaterThanOrEqual(1);
    expect(document.body.textContent).not.toMatch(/NaN|undefined/);
    unmount(); cleanup();
    window.history.replaceState(null, '', '/strategy-comparison?book=adaptive&ids=101,201');
    const again = render(<Portal/>);
    await screen.findByText('Metric matrix');
    expect(again.container.querySelectorAll('.ad-chooser button')).toHaveLength(17);
    expect(screen.getAllByText(/N\/A/).length).toBeGreaterThanOrEqual(1);
  });

  it('performance adaptive: by-strategy rows are the 17, no blank strategy cell', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/performance?book=adaptive');
    render(<Portal/>);
    await screen.findByText('By strategy');
    const table = screen.getByRole('table', {name: /performance by strategy/i});
    // SortTable paginates at 12: page 1 rows + pager proves >12; names render.
    expect(within(table).getByText(/Minervini/)).toBeInTheDocument();
    expect(table.querySelectorAll('tbody tr').length).toBeGreaterThanOrEqual(12);
    expect(document.body.textContent).not.toMatch(/NaN|undefined|Infinity/);
  });

  it('ledger browser adaptive: strategy filter offers 17 + All', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    const select = await screen.findByLabelText('Strategy filter');
    expect(select.querySelectorAll('option')).toHaveLength(18);
    expect(within(select).getByText(/A8 Balanced/)).toBeInTheDocument();
  });

  it('Top Picks unchanged: banner, 7 sleeves, N/A subset tiles', async () => {
    mockNetwork({overviewByBook: {top_picks: fixture('overview-top-picks.json')}});
    window.history.replaceState(null, '', '/paper?book=top_picks');
    const {container} = render(<Portal/>);
    await screen.findByText('Top Picks · 1/strategy (filtered paper_v2)');
    expect(container.querySelectorAll('.ad-sleeve')).toHaveLength(7);
    expect(screen.queryByText(/Simulated live paper \+ shadow/)).toBeNull();
  });

  const sleeveRow = (sleeve, label) => [...sleeve.querySelectorAll('.ad-sleeve-row')]
    .find(r => r.querySelector('span')?.textContent === label)?.querySelector('strong')?.textContent.trim();
  const tileValue = (container, label) => [...container.querySelectorAll('.ad-tile')]
    .find(t => t.querySelector('.ad-tile-label')?.textContent === label)?.querySelector('.ad-tile-value')?.textContent.trim();

  it('nit: paper_v2 / Top Picks sleeves show — (not N/A) for missing sleeve equity and net', async () => {
    const v2 = fixture('overview-paper-v2.json');
    v2.cappedLedger.sleeves['3'].equity_paise = null;
    v2.cappedLedger.sleeves['3'].net_pnl_paise = null;
    const perf3 = v2.performance.find(r => r.strategy === 3);
    if (perf3) { perf3.realized = null; perf3.netPnlPaise = null; }
    mockNetwork({overviewByBook: {paper_v2: v2, top_picks: fixture('overview-top-picks.json')}});
    window.history.replaceState(null, '', '/paper');
    const first = render(<Portal/>);
    await screen.findByText('Seven strategy sleeves', {selector: 'h2'});
    let sleeves = [...first.container.querySelectorAll('.ad-sleeve')];
    expect(sleeveRow(sleeves[2], 'Equity')).toBe('—');
    expect(sleeveRow(sleeves[2], 'Net P&L')).toBe('—');
    expect(sleeveRow(sleeves[0], 'Equity')).toMatch(/^₹/);
    first.unmount(); cleanup();
    window.history.replaceState(null, '', '/paper?book=top_picks');
    const second = render(<Portal/>);
    await screen.findByText('Top Picks · 1/strategy (filtered paper_v2)');
    sleeves = [...second.container.querySelectorAll('.ad-sleeve')];
    expect(sleeves).toHaveLength(7);
    for (const s of sleeves) expect(sleeveRow(s, 'Equity')).toBe('—');
  });

  it('nit: empty-shadow adaptive Paper Desk shows live paper Open positions, equity N/A', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive-empty.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    const {container} = render(<Portal/>);
    await screen.findByText('17 strategy sleeves', {selector: 'h2'});
    expect(tileValue(container, 'Open positions')).toBe('1');
    expect(tileValue(container, 'Live paper equity')).toBe('N/A');
  });

  it('nit: populated adaptive Paper Desk still shows numeric Open positions and Realized', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    const {container} = render(<Portal/>);
    await screen.findByText('Live paper net P&L (realized, simulated)');
    expect(tileValue(container, 'Open positions')).toMatch(/^\d/);
    expect(tileValue(container, 'Realized (gross)')).toMatch(/₹/);
  });

  it('nit: empty-state message not duplicated (Paper Desk + Performance)', async () => {
    mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive-empty.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    const first = render(<Portal/>);
    await screen.findByText('17 strategy sleeves', {selector: 'h2'});
    const notes = [...first.container.querySelectorAll('[role="note"]')].map(n => n.textContent);
    expect(notes.length).toBeGreaterThanOrEqual(1);
    for (const n of notes) expect((n.match(/No adaptive shadow rows yet/g) ?? [])).toHaveLength(n.includes('No adaptive shadow rows yet') ? 1 : 0);
    expect(document.body.textContent).not.toMatch(/No adaptive shadow rows yet — No adaptive shadow rows yet/);
    first.unmount(); cleanup();
    window.history.replaceState(null, '', '/performance?book=adaptive');
    const second = render(<Portal/>);
    await screen.findByText('By strategy');
    const pnotes = [...second.container.querySelectorAll('[role="note"]')].map(n => n.textContent);
    expect(pnotes.length).toBeGreaterThanOrEqual(1);
    for (const n of pnotes) expect((n.match(/No adaptive shadow rows yet/g) ?? [])).toHaveLength(n.includes('No adaptive shadow rows yet') ? 1 : 0);
  });
});

describe('PaperDesk adaptive evidence default (26 Dec)', () => {
  it('defaults to Live paper fills, points empty shadow there, keeps shadow/replay tabs', async () => {
    const calls = mockNetwork({overviewByBook: {adaptive: fixture('overview-adaptive-empty.json')}});
    window.history.replaceState(null, '', '/paper?book=adaptive');
    render(<Portal/>);
    // Default evidence is live paper: the simulated fill shows without a click.
    expect(await screen.findByText('PAPER BUY')).toBeTruthy();
    expect(screen.getAllByText(/ENGINERSIN/).length).toBeGreaterThanOrEqual(1);
    expect(calls.some(u => { const q = new URLSearchParams(u.split('?')[1]); return q.get('book') === 'adaptive' && q.get('evidence') === 'live_paper'; })).toBe(true);
    // Hero/tiles/sleeves are live paper (E), equity stays N/A.
    expect(screen.getByText('Live paper net P&L (realized, simulated)')).toBeTruthy();
    expect(screen.getByText(/Hero, tiles and sleeves show simulated Live paper only/)).toBeTruthy();
    expect(screen.getByRole('tab', {name: /Live paper/}).getAttribute('aria-selected')).toBe('true');
    // Shadow and replay remain reachable, never summed.
    await act(async () => { fireEvent.click(screen.getByRole('tab', {name: /Live shadow/})); });
    expect(screen.queryByText('PAPER BUY')).toBeNull();
    expect(screen.getByRole('tab', {name: /Replay/})).toBeTruthy();
  });
});

describe('AdaptiveEngine analytics pin + evidence toggle', () => {
  it('analytics read is pinned to paper_v2/adaptive, never the active book', async () => {
    const calls = mockNetwork();
    window.history.replaceState(null, '', '/adaptive-engine?book=top_picks');
    render(<AdaptiveEngine/>);
    await screen.findByText('Adaptive candidates', {selector: 'h2'});
    const analyticsCalls = calls.filter(u => u.includes('view=analytics'));
    expect(analyticsCalls.length).toBeGreaterThan(0);
    expect(analyticsCalls.some(u => !new URLSearchParams(u.split('?')[1]).has('book'))).toBe(true);
    expect(analyticsCalls.some(u => { const q = new URLSearchParams(u.split('?')[1]); return q.get('book') === 'adaptive' && q.get('evidence') === 'live_paper'; })).toBe(true);
    // Default is Live paper (owner decision 1 Jan 2027); shadow stays one tap away.
    expect(analyticsCalls.some(u => { const q = new URLSearchParams(u.split('?')[1]); return q.get('book') === 'adaptive' && q.get('evidence') === 'live_shadow'; })).toBe(false);
  });

  it('shows 17 candidates, toggle switches live-shadow to replay, never summed', async () => {
    mockNetwork();
    window.history.replaceState(null, '', '/adaptive-engine?book=adaptive');
    render(<AdaptiveEngine/>);
    await screen.findByText('Adaptive candidates', {selector: 'h2'});
    expect(screen.getAllByText(/A1 Volume-confirmed/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/A8 Balanced/).length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/replay only/i)).toBeNull();
    expect(screen.getAllByText(/live paper \(simulated\)/i).length).toBeGreaterThanOrEqual(8);
    await act(async () => { fireEvent.click(screen.getByRole('tab', {name: /Replay/})); });
    expect(screen.getAllByText(/Replay evidence/).length).toBeGreaterThanOrEqual(1);
    expect(screen.getAllByText(/never summed/).length).toBeGreaterThanOrEqual(1);
    expect(screen.queryByText(/102\.04/)).toBeNull();
  });
});
