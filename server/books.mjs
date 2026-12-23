// Book allowlist for the dashboard. The active book comes from the repo config
// (automation/paper-trading/config.json); paper_v1 is the read-only archive.
// paper_demo_v1 is never a book: it is only the isolated demo store.
import cfg from '../automation/paper-trading/config.json' with {type: 'json'};

export const TOP_PICKS_BOOK = 'top_picks';
// top_picks is a filtered view of the active book (paper_v2 rows whose
// signal was the FINAL rank-1 top pick), not a stored namespace.
export const BOOKS = ['paper_v2', TOP_PICKS_BOOK, 'paper_v1'];
export const ARCHIVE_BOOK = 'paper_v1';
export const ACTIVE_BOOK = cfg.namespace;
if (!BOOKS.includes(ACTIVE_BOOK)) throw new Error('ACTIVE_BOOK_NOT_IN_BOOKS');
// WP-52.7a (contract C4): the Adaptive Engine is a third, VIRTUAL book.
// It is not a stored paper namespace and never joins BOOKS (the paper
// books above); its rows live only under namespace 'adaptive_v1' in the
// adaptive_candidate_* tables. Strategy IDs are the registry: C101-C109
// live in shadow, A1-A8 (201-208) are replay_only in W52 and are never
// started by the runner (contract C5, Gate G2/G4 decides activation).
export const ADAPTIVE_BOOK = 'adaptive';
export const ADAPTIVE_BOOK_LABEL = 'Adaptive Engine · 17 strategies (shadow + replay)';
export const ADAPTIVE_NAMESPACE = 'adaptive_v1';
// Simulated adaptive paper book (2026-12-23): morning fills write
// adaptive_candidate_trades under this namespace with mode 'paper'
// (live/adaptive_morning_fill.py + live/adaptive_paper_policy.json).
// It is read only as evidence=live_paper, never summed with
// shadow/replay and never part of paper_v2.
export const ADAPTIVE_PAPER_NAMESPACE = 'adaptive_paper_v1';
export const ADAPTIVE_PAPER_MODE = 'paper';
export const ADAPTIVE_STRATEGY_IDS = Object.freeze([
  101, 102, 103, 104, 105, 106, 107, 108, 109,
  201, 202, 203, 204, 205, 206, 207, 208,
]);
export const ADAPTIVE_STRATEGY_STATUS = Object.freeze(Object.fromEntries(
  ADAPTIVE_STRATEGY_IDS.map(id => [id, id < 200 ? 'live_shadow' : 'replay_only']),
));
// Registry-sized read bound for adaptive summaries (WP-52.7a): the old
// LIMIT 9 assumed only C101-C109; cap at 32 so a registry row count can
// never turn into an unbounded read.
export const ADAPTIVE_REGISTRY_LIMIT = Math.min(ADAPTIVE_STRATEGY_IDS.length, 32);
export function isBook(v) { return typeof v === 'string' && (BOOKS.includes(v) || v === ADAPTIVE_BOOK); }
export function isAdaptiveStrategy(v) { return Number.isInteger(v) && ADAPTIVE_STRATEGY_IDS.includes(v); }
