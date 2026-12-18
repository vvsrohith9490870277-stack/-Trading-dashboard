// Read-only data hooks. Every number on the portal comes from /api/dashboard (Turso paper book)
// or from the saved research exports in /public/data. Nothing here invents values.
import {useEffect, useRef, useState} from 'react';
import {manualFetchOptions, takeManualRefresh} from '../refreshToken';
import {ACTIVE_BOOK, bookFromSearch} from './book';

const staticCache = new Map();

export function loadStatic(path) {
  if (!staticCache.has(path)) {
    const p = fetch(path).then(async r => {
      if (!r.ok) throw new Error(`Saved research file unavailable (${path})`);
      return r.json();
    });
    p.catch(() => staticCache.delete(path));
    staticCache.set(path, p);
  }
  return staticCache.get(path);
}

export function clearStaticCache() { staticCache.clear(); }

export function useStatic(path) {
  const [state, setState] = useState({data: null, error: '', loading: Boolean(path)});
  useEffect(() => {
    if (!path) { setState({data: null, error: '', loading: false}); return undefined; }
    let active = true;
    setState(s => ({...s, loading: true, error: ''}));
    loadStatic(path)
      .then(data => active && setState({data, error: '', loading: false}))
      .catch(e => active && setState({data: null, error: e.message, loading: false}));
    return () => { active = false; };
  }, [path]);
  return state;
}


// WP-52.5 request coalescing: identical concurrent dashboard requests
// share one fetch instead of one per mounted component (Performance,
// PaperDesk and LedgerBrowser mount the same trades/positions reads on
// one screen). A page-1 read with a smaller limit may also share a
// concurrent larger-limit read of the same view by slicing rows
// (LedgerBrowser limit=25 sharing Performance/PaperDesk limit=100);
// the reverse never shares, page>1 never shares, and a manual refresh
// never shares a routine read. Subscribers are refcounted: unmounting
// one does not abort the shared fetch for the others, and when the
// last subscriber leaves the fetch is aborted and forgotten, so a
// pending request can never stick and block the next mount/refresh.
const inFlightDashboard = new Map();
const SHAREABLE_LIMIT_VIEWS = new Set(['trades', 'fills', 'positions', 'signals', 'costs', 'credits', 'events', 'dataaudit', 'runs', 'quotes']);
export function clearDashboardInFlight() {
  for (const entry of inFlightDashboard.values()) entry.controller.abort();
  inFlightDashboard.clear();
}
function canonicalDashboardParams(url) {
  const params = new URLSearchParams(url.split('?')[1] ?? '');
  const view = params.get('view') ?? '';
  params.delete('refresh');
  if (params.get('scope') === 'all') params.delete('scope');
  if (params.get('book') === ACTIVE_BOOK) params.delete('book');
  if (!params.has('page')) params.set('page', '1');
  if (!params.has('limit')) params.set('limit', view === 'insights' ? '200' : '25');
  const entries = [...params.entries()].sort(([a], [b]) => a.localeCompare(b));
  return {
    view,
    page: Number(params.get('page')),
    limit: Number(params.get('limit')),
    exact: entries.map(([k, v]) => `${k}=${v}`).join('&'),
    withoutLimit: entries.filter(([k]) => k !== 'limit').map(([k, v]) => `${k}=${v}`).join('&'),
  };
}
function abortError() { const e = new Error('The operation was aborted'); e.name = 'AbortError'; return e; }
function subscribeDashboard(entry, signal, sliceLimit) {
  entry.subscribers += 1;
  return new Promise((resolve, reject) => {
    let done = false;
    const cleanup = () => signal?.removeEventListener?.('abort', onAbort);
    const finish = (fn, value) => { if (done) return; done = true; cleanup(); fn(value); };
    const onAbort = () => {
      entry.subscribers -= 1;
      if (entry.subscribers <= 0 && !entry.settled) {
        entry.controller.abort();
        if (inFlightDashboard.get(entry.key) === entry) inFlightDashboard.delete(entry.key);
      }
      finish(reject, abortError());
    };
    if (signal?.aborted) { onAbort(); return; }
    signal?.addEventListener?.('abort', onAbort, {once: true});
    entry.promise.then(
      data => {
        entry.subscribers -= 1;
        const out = sliceLimit !== null && Array.isArray(data?.rows)
          ? {...data, rows: data.rows.slice(0, sliceLimit), limit: sliceLimit}
          : data;
        finish(resolve, out);
      },
      error => { entry.subscribers -= 1; finish(reject, error); },
    );
  });
}
export function fetchDashboardJson(url, {manual = false, signal, fallback = 'This read is unavailable.'} = {}) {
  if (signal?.aborted) return Promise.reject(abortError());
  const canon = canonicalDashboardParams(url);
  const key = `${manual ? 'manual' : 'routine'}|${canon.exact}`;
  let entry = inFlightDashboard.get(key);
  let sliceLimit = null;
  if (!entry && SHAREABLE_LIMIT_VIEWS.has(canon.view) && canon.page === 1) {
    // Smallest sufficient concurrent larger-limit page-1 read.
    for (const candidate of inFlightDashboard.values()) {
      if (candidate.manual !== manual || candidate.settled) continue;
      if (candidate.canon.withoutLimit !== canon.withoutLimit) continue;
      if (candidate.canon.page !== 1 || candidate.canon.limit <= canon.limit) continue;
      if (!entry || candidate.canon.limit < entry.canon.limit) entry = candidate;
    }
    if (entry) sliceLimit = canon.limit;
  }
  if (!entry) {
    const controller = new AbortController();
    const promise = (async () => {
      const r = await fetch(url, manualFetchOptions(manual, {signal: controller.signal}));
      const d = await r.json();
      if (!r.ok || d.available === false) throw new Error(d.error?.message ?? d.message ?? fallback);
      return d;
    })();
    entry = {key, manual, canon, controller, promise, subscribers: 0, settled: false};
    inFlightDashboard.set(key, entry);
    const forget = () => {
      entry.settled = true;
      if (inFlightDashboard.get(key) === entry) inFlightDashboard.delete(key);
    };
    promise.then(forget, forget);
  }
  return subscribeDashboard(entry, signal, sliceLimit);
}

// Generic /api/dashboard reader. `params` must only contain keys the API accepts.
// Turso read budget (fix/dashboard-read-burn): mount and five-minute timer
// loads never pass refresh=1/no-store, so the API's per-view cache and the
// CDN absorb repeat and multi-tab reads instead of rescanning Turso every
// refresh. Only an explicit Refresh-button click carries the manual flag
// in its refresh token and may bypass the caches.
export function useDashboard(params, refreshKey = 0, enabled = true) {
  const book = bookFromSearch(window.location.search);
  const query = new URLSearchParams({...params, ...(book !== ACTIVE_BOOK ? {book} : {})}).toString();
  const [state, setState] = useState({query: null, data: null, error: '', loading: enabled});
  const seenToken = useRef(null);
  useEffect(() => {
    if (!enabled) return undefined;
    const manual = takeManualRefresh(seenToken, refreshKey);
    const c = new AbortController();
    // A new query (e.g. another ledger tab) must never show the previous query's rows.
    setState(s => (s.query === query ? {...s, loading: true, error: ''} : {query, data: null, error: '', loading: true}));
    fetchDashboardJson('/api/dashboard?' + query + (manual ? '&refresh=1' : ''), {manual, signal: c.signal})
      .then(data => setState({query, data, error: '', loading: false}))
      .catch(e => { if (e.name !== 'AbortError') setState(s => ({query, data: s.query === query ? s.data : null, error: e.message, loading: false})); });
    return () => c.abort();
  }, [query, refreshKey, enabled]);
  if (!enabled) return {data: state.query === query ? state.data : null, error: '', loading: false};
  if (state.query !== query) return {data: null, error: '', loading: true};
  return {data: state.data, error: state.error, loading: state.loading};
}

// Reads every page of a paginated ledger view (limit 100 per page, the API maximum) so tabs that
// summarise the record (analytics, daily, history) are computed from the complete set, not a page.
export const MAX_PAGES = 50;
export async function fetchAllPages(params, signal, manual = false) {
  const all = {...params, ...(manual ? {refresh: '1'} : {})};
  const book = bookFromSearch(window.location.search);
  if (!all.book && book !== ACTIVE_BOOK) all.book = book;
  const rows = [];
  let total = 0, page = 1, meta = null;
  for (; page <= MAX_PAGES; page++) {
    const d = await fetchDashboardJson('/api/dashboard?' + new URLSearchParams({...all, page: String(page), limit: '100'}), {manual, signal});
    meta ??= d;
    total = Number(d.total ?? 0);
    rows.push(...(d.rows ?? []));
    if (!d.rows?.length || rows.length >= total) break;
  }
  // A capped total (WP-52.5) is a lower bound, never proof of completeness.
  return {rows, total, complete: rows.length >= total && !meta?.totalCapped, meta};
}

export function useAllPages(params, refreshKey = 0, enabled = true) {
  const book = bookFromSearch(window.location.search);
  const query = new URLSearchParams({...params, ...(book !== ACTIVE_BOOK ? {book} : {})}).toString();
  const [state, setState] = useState({query: null, data: null, error: '', loading: enabled});
  const seenToken = useRef(null);
  useEffect(() => {
    if (!enabled) return undefined;
    const manual = takeManualRefresh(seenToken, refreshKey);
    const c = new AbortController();
    setState(s => (s.query === query ? {...s, loading: true} : {query, data: null, error: '', loading: true}));
    fetchAllPages(Object.fromEntries(new URLSearchParams(query)), c.signal, manual)
      .then(data => setState({query, data, error: '', loading: false}))
      .catch(e => { if (e.name !== 'AbortError') setState({query, data: null, error: e.message, loading: false}); });
    return () => c.abort();
  }, [query, refreshKey, enabled]);
  if (!enabled) return {data: null, error: '', loading: false};
  if (state.query !== query) return {data: null, error: '', loading: true};
  return state;
}

// EOD breakdown (Part 2): fetched only when a day row is clicked, never on
// initial Performance load, and never with refresh=1. Successful responses
// are cached in memory for 10 minutes (matching the API TTL); failures and
// unavailable days are never cached, so the next click retries.
const eodBreakdownCache = new Map();
export const EOD_BREAKDOWN_TTL_MS = 600000;
export function clearEodBreakdownCache() { eodBreakdownCache.clear(); }
export async function fetchEodBreakdown({day, book, signal} = {}) {
  const key = `${book ?? ACTIVE_BOOK}|${day ?? 'days'}`;
  const hit = eodBreakdownCache.get(key);
  if (hit && Date.now() - hit.at < EOD_BREAKDOWN_TTL_MS) return hit.data;
  const params = new URLSearchParams({view: 'eod-breakdown'});
  if (day) params.set('day', day);
  if (book && book !== ACTIVE_BOOK) params.set('book', book);
  const d = await fetchDashboardJson('/api/dashboard?' + params, {signal, fallback: 'This breakdown is unavailable.'});
  if (d.error) throw new Error(d.error?.message ?? d.message ?? 'This breakdown is unavailable.');
  eodBreakdownCache.set(key, {at: Date.now(), data: d});
  return d;
}

export const paiseToInr = v => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v) / 100);

// Candidate saved-research file names for a symbol typed in a URL (CUPID -> CUPID-EQ).
export function symbolCandidates(symbol) {
  if (!symbol) return [];
  return /-[A-Z]{2}$/.test(symbol) ? [symbol] : [symbol + '-EQ', symbol + '-BE', symbol];
}
