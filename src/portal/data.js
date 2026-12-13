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
    fetch('/api/dashboard?' + query + (manual ? '&refresh=1' : ''), manualFetchOptions(manual, {signal: c.signal}))
      .then(async r => {
        const d = await r.json();
        if (!r.ok || d.available === false) throw new Error(d.error?.message ?? d.message ?? 'This read is unavailable.');
        return d;
      })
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
    const r = await fetch('/api/dashboard?' + new URLSearchParams({...all, page: String(page), limit: '100'}), manualFetchOptions(manual, {signal}));
    const d = await r.json();
    if (!r.ok || d.available === false) throw new Error(d.error?.message ?? d.message ?? 'This read is unavailable.');
    meta ??= d;
    total = Number(d.total ?? 0);
    rows.push(...(d.rows ?? []));
    if (!d.rows?.length || rows.length >= total) break;
  }
  return {rows, total, complete: rows.length >= total, meta};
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

export const paiseToInr = v => (v === null || v === undefined || !Number.isFinite(Number(v)) ? null : Number(v) / 100);

// Candidate saved-research file names for a symbol typed in a URL (CUPID -> CUPID-EQ).
export function symbolCandidates(symbol) {
  if (!symbol) return [];
  return /-[A-Z]{2}$/.test(symbol) ? [symbol] : [symbol + '-EQ', symbol + '-BE', symbol];
}
