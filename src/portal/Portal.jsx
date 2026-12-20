import {lazy, Suspense, useEffect, useState} from 'react';
import {Moon, RefreshCw, Sun, ShieldCheck, LayoutGrid} from 'lucide-react';
import {Link, PORTAL_ROUTES, parseRoute, useLocation} from './router';
import {ACTIVE_BOOK, ADAPTIVE_BANNER, ADAPTIVE_BOOK, ADAPTIVE_LABEL, ARCHIVE_BOOK, ARCHIVE_LABEL, TOP_PICKS_BOOK, TOP_PICKS_LABEL, bookFromSearch, bookHref} from './book';
import {useTheme} from './theme';
import {useDashboard} from './data';
import {regimeState, useRegime} from './fitness';
import {istTime} from './format';
import {Callout, Loading} from './ui';
import './portal.css';
import {AUTO_REFRESH_MS, autoRefreshAllowed} from '../refreshPolicy';
import Sev1Banner from '../Sev1Banner';
import {nextRefreshToken, refreshToken} from '../refreshToken';

const PaperDesk = lazy(() => import('./PaperDesk'));
const StrategyTester = lazy(() => import('./StrategyTester'));
const StrategyComparison = lazy(() => import('./StrategyComparison'));
const Performance = lazy(() => import('./Performance'));
const AdaptiveEngine = lazy(() => import('./AdaptiveEngine'));
const BacktestLab = lazy(() => import('./BacktestLab'));
const StockDetail = lazy(() => import('./StockDetail'));

const TITLES = {paper: 'Paper desk', tester: 'Strategy tester', compare: 'Strategy comparison', performance: 'Performance', adaptive: 'Adaptive Engine', backtest: 'Backtest Lab', stock: 'Stock detail'};

// WP-52.6b header strip: the EOD (D-1) market regime and the inputs behind
// it, read from view=regime. A missing/failed read says so; no regime is
// ever guessed. Only finite input values are shown.
export function RegimeStrip({regime}) {
  const state = regimeState(regime);
  if (state.status === 'loading')
    return <div className="ad-rail" aria-live="polite"><span>Market condition (EOD D-1): reading…</span></div>;
  if (state.status !== 'ok')
    return <div className="ad-rail" aria-live="polite"><span>Market condition (EOD D-1): Regime unavailable</span></div>;
  const i = state.inputs ?? {};
  const num = (v, digits = 2) => Number.isFinite(Number(v)) && v !== null && v !== undefined
    ? Number(v).toLocaleString('en-IN', {minimumFractionDigits: digits, maximumFractionDigits: digits}) : null;
  const pctOf = v => Number.isFinite(Number(v)) && v !== null && v !== undefined ? `${Math.round(Number(v) * 100)}%` : null;
  const parts = [
    num(i.index_close) && `NIFTY close ${num(i.index_close)}`,
    num(i.sma50) && `SMA50 ${num(i.sma50)}`,
    num(i.sma200) && `SMA200 ${num(i.sma200)}`,
    pctOf(i.breadth_above_sma50) && `breadth above SMA50 ${pctOf(i.breadth_above_sma50)}`,
    pctOf(i.breadth_above_sma200) && `breadth above SMA200 ${pctOf(i.breadth_above_sma200)}`,
    pctOf(i.vol_20_ann) && `20-session volatility ${pctOf(i.vol_20_ann)}`,
  ].filter(Boolean);
  return <div className="ad-rail" aria-live="polite">
    <span>Market condition (EOD D-1): {state.regime} · {state.tradeDate}{parts.length ? ` · ${parts.join(' · ')}` : ' · inputs not available'}{state.policyVersion ? ` · ${state.policyVersion}` : ''}</span>
  </div>;
}

export default function Portal() {
  const loc = useLocation();
  const route = parseRoute(loc.pathname, loc.search);
  const book = bookFromSearch(loc.search);
  const {theme, toggle} = useTheme();
  const [refreshKey, setRefreshKey] = useState(() => refreshToken(0, false));
  const overview = useDashboard({view: 'overview'}, refreshKey);
  const regime = useRegime(refreshKey);
  const [now, setNow] = useState(() => Date.now());
  useEffect(() => { const id = setInterval(() => setNow(Date.now()), 30000); return () => clearInterval(id); }, []);
  // Timer refresh only while visible and in NSE market hours (Turso read budget); the Refresh button is never gated.
  useEffect(() => { const id = setInterval(() => { if (autoRefreshAllowed()) setRefreshKey(k => nextRefreshToken(k, false)); }, AUTO_REFRESH_MS); return () => clearInterval(id); }, []);
  useEffect(() => { document.title = book === TOP_PICKS_BOOK ? `${TITLES[route.key]} · Atlas Desk (Top Picks)` : book === ARCHIVE_BOOK ? `${TITLES[route.key]} · Atlas Desk (archive)` : book === ADAPTIVE_BOOK ? `${TITLES[route.key]} · Atlas Desk (Adaptive)` : `${TITLES[route.key]} · Atlas Desk`; }, [route.key, book]);
  const market = overview.data?.market;

  const shared = {overview, refreshKey, route, regime};
  return <div className="ad-root" data-theme={theme}>
    <header className="ad-top">
      <Link href="/paper" className="ad-brand" aria-label="Atlas Desk home"><span className="ad-logo" aria-hidden="true"><i/><i/><i/></span>Atlas&nbsp;Desk</Link>
      <nav className="ad-nav" aria-label="Portal">
        {PORTAL_ROUTES.map(r => <Link key={r.key} href={r.path} aria-current={route.key === r.key ? 'page' : undefined} className={route.key === r.key ? 'on' : ''}>{r.title}</Link>)}
      </nav>
      <div className="ad-top-actions">
        <a className="ad-ghost" href="/#journal" title="Open the classic dashboard"><LayoutGrid size={15}/><span>Classic</span></a>
        <button className="ad-ghost" onClick={() => setRefreshKey(k => nextRefreshToken(k, true))} disabled={overview.loading} aria-label="Refresh live paper data"><RefreshCw size={15} className={overview.loading ? 'ad-spin' : ''}/></button>
        <button className="ad-ghost" onClick={toggle} aria-label={`Switch to ${theme === 'dark' ? 'light' : 'dark'} theme`}>{theme === 'dark' ? <Sun size={15}/> : <Moon size={15}/>}</button>
      </div>
    </header>
    <div className="ad-rail" aria-live="polite">
      <span className={`ad-dot ${market?.open ? 'live' : ''}`}/>
      <span>{market?.label ?? 'Market state unknown'}</span>
      <span className="ad-sep"/>
      <span>{overview.data ? `Ledger read ${istTime(overview.data.readAt)}` : overview.loading ? 'Reading paper ledger…' : 'Ledger not read'}</span>
      <span className="ad-sep"/>
      <span>{new Intl.DateTimeFormat('en-IN', {timeZone: 'Asia/Kolkata', weekday: 'short', day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit', hour12: false}).format(now)} IST</span>
      <span className="ad-sep"/>
      <nav className="ad-book-switch" aria-label="Book">
        <Link href={bookHref(loc.pathname + loc.search, ACTIVE_BOOK)} aria-current={book === ACTIVE_BOOK ? 'page' : undefined}>Live · paper_v2</Link>
        <Link href={bookHref(loc.pathname + loc.search, TOP_PICKS_BOOK)} aria-current={book === TOP_PICKS_BOOK ? 'page' : undefined}>Top Picks · 1/strategy</Link>
        <Link href={bookHref(loc.pathname + loc.search, ARCHIVE_BOOK)} aria-current={book === ARCHIVE_BOOK ? 'page' : undefined}>Archive · paper_v1</Link>
        <Link href={bookHref(loc.pathname + loc.search, ADAPTIVE_BOOK)} aria-current={book === ADAPTIVE_BOOK ? 'page' : undefined}>{ADAPTIVE_LABEL}</Link>
      </nav>
      <span className="ad-rail-guard"><ShieldCheck size={13}/>Paper only · read-only · no broker access</span>
    </div>
    <RegimeStrip regime={regime}/>
    <Sev1Banner refreshKey={refreshKey}/>
    {book === TOP_PICKS_BOOK && <div className="ad-book-banner"><Callout tone="warn" title={TOP_PICKS_LABEL}>Filtered view of paper_v2: only trades from rank = 1 Top Picks (1 stock per strategy) are included. Unfilled Top Picks are not included. Full-book figures that do not apply to this subset are shown as not applicable, never estimated. <Link href={bookHref(loc.pathname + loc.search, ACTIVE_BOOK)}>Back to live book</Link></Callout></div>}
    {book === ADAPTIVE_BOOK && <div className="ad-book-banner"><Callout tone="warn" title={ADAPTIVE_LABEL}><span>{ADAPTIVE_BANNER}</span> <Link href={bookHref(loc.pathname + loc.search, ACTIVE_BOOK)}>Back to live book</Link></Callout></div>}
    {book === ARCHIVE_BOOK && <div className="ad-book-banner"><Callout tone="warn" title={ARCHIVE_LABEL}>Read-only history. No trades are added here. The live book is paper_v2. <Link href={bookHref(loc.pathname + loc.search, ACTIVE_BOOK)}>Back to live book</Link></Callout></div>}
    <main className="ad-main">
      {overview.error && <Callout tone="error" title="Live ledger read failed.">{overview.error}{overview.data ? ' Showing the last successful read; do not treat it as current.' : ''}</Callout>}
      <Suspense fallback={<Loading label="Opening screen…"/>}>
        {route.key === 'paper' && <PaperDesk {...shared}/>}
        {route.key === 'tester' && <StrategyTester {...shared}/>}
        {route.key === 'compare' && <StrategyComparison {...shared}/>}
        {route.key === 'performance' && <Performance {...shared}/>}
        {route.key === 'adaptive' && <AdaptiveEngine {...shared}/>}
        {route.key === 'backtest' && <BacktestLab {...shared}/>}
        {route.key === 'stock' && <StockDetail {...shared}/>}
      </Suspense>
    </main>
    <footer className="ad-foot">Atlas Desk · {book === TOP_PICKS_BOOK ? 'filtered figures from the paper_v2 ledger (Top Picks · 1/strategy)' : book === ADAPTIVE_BOOK ? 'shadow/replay research figures from the adaptive book (never orders)' : `live figures from the ${book} ledger`}, research from saved backtest exports · not investment advice</footer>
  </div>;
}
