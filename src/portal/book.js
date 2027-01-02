// Book switch for the portal. The live book is paper_v2; top_picks is a
// filtered view of paper_v2 (rank = 1 Top Pick trades, 1 stock per
// strategy); paper_v1 is the read-only archive (9–18 Nov); adaptive is
// the adaptive book of 17 strategies (C101-C109 + A1-A8, live shadow
// + simulated live paper from Mon 2027-01-04) — never real orders, and the Paper V2 frozen
// strategies are not in it. The book comes only from the ?book= query
// param; anything else (missing, unknown, demo) means the live book.
export const ACTIVE_BOOK = 'paper_v2';
export const TOP_PICKS_BOOK = 'top_picks';
export const ARCHIVE_BOOK = 'paper_v1';
export const ADAPTIVE_BOOK = 'adaptive';
export const BOOKS = [ACTIVE_BOOK, TOP_PICKS_BOOK, ARCHIVE_BOOK, ADAPTIVE_BOOK];
export const ARCHIVE_LABEL = 'Archived book (paper_v1, 9–18 Nov)';
export const TOP_PICKS_LABEL = 'Top Picks · 1/strategy (filtered paper_v2)';
export const ADAPTIVE_LABEL = 'Adaptive Engine · 17 strategies (live paper + shadow)';
export const ADAPTIVE_BANNER = 'Simulated live paper + shadow, never real orders; Paper V2 frozen strategies are not in this book.';

// Registry defaults. The adaptive set mirrors the J5 registry_summary
// in public/data/adaptive-candidates.json; strategiesFor() below lets
// a loaded catalogue/overview extend it, but a partial or missing read
// never drops a strategy — its tab renders explicit N/A instead.
export const PAPER_STRATEGY_IDS = [1, 2, 3, 4, 5, 6, 7];
export const ADAPTIVE_STRATEGY_IDS = [101, 102, 103, 104, 105, 106, 107, 108, 109,
  201, 202, 203, 204, 205, 206, 207, 208];

export const isPaperStrategyId = id => PAPER_STRATEGY_IDS.includes(Number(id));
export const isAdaptiveStrategyId = id => ADAPTIVE_STRATEGY_IDS.includes(Number(id));

function idsFromSource(source) {
  if (!source) return [];
  const rows = Array.isArray(source) ? source
    : source.candidates ?? source.strategies ?? source.performance ?? null;
  if (rows) return rows.map(r => Number(typeof r === 'object' && r !== null ? (r.id ?? r.strategy) : r));
  const sleeves = source.cappedLedger?.sleeves ?? source.sleeves;
  if (sleeves && typeof sleeves === 'object') return Object.keys(sleeves).map(Number);
  return [];
}

// Data-driven strategy list for a book: registry defaults unioned with
// any ids the loaded data (catalogue / overview / rows) actually
// carries, filtered to the book's own id space. Paper books are
// therefore always exactly the frozen seven; the adaptive book is
// the 17 adaptive strategies and grows only if the registry does.
export function strategiesFor(book, source) {
  const adaptive = book === ADAPTIVE_BOOK;
  const defaults = adaptive ? ADAPTIVE_STRATEGY_IDS : PAPER_STRATEGY_IDS;
  const inSpace = adaptive
    ? id => Number.isInteger(id) && ((id >= 101 && id <= 109) || (id >= 201 && id <= 208))
    : id => Number.isInteger(id) && id >= 1 && id <= 7;
  return [...new Set([...defaults, ...idsFromSource(source).filter(inSpace)])].sort((a, b) => a - b);
}

export function bookFromSearch(search) {
  try {
    const book = new URLSearchParams(search).get('book');
    return BOOKS.includes(book) ? book : ACTIVE_BOOK;
  } catch { return ACTIVE_BOOK; }
}

function parts(href) {
  const u = new URL(href, 'http://localhost');
  return {base: u.pathname, hash: u.hash, params: u.searchParams};
}
function join({base, hash, params}) {
  const q = params.toString();
  return base + (q ? '?' + q : '') + hash;
}

// Adds book=top_picks / book=paper_v1 / book=adaptive for those modes,
// removes the param for the active (live paper_v2) book.
export function withBook(href, book) {
  const p = parts(href);
  if (book && book !== ACTIVE_BOOK && BOOKS.includes(book)) p.params.set('book', book);
  else p.params.delete('book');
  return join(p);
}

// Always sets the book param explicitly, even for the active book.
export function bookHref(href, book) {
  const p = parts(href);
  p.params.set('book', book);
  return join(p);
}
