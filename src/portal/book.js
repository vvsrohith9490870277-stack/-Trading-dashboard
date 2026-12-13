// Book switch for the portal. The live book is paper_v2; top_picks is a
// filtered view of paper_v2 (rank = 1 Top Pick trades, 1 stock per
// strategy); paper_v1 is the read-only archive (9–18 Nov). The book comes
// only from the ?book= query param; anything else (missing, unknown, demo)
// means the live book.
export const ACTIVE_BOOK = 'paper_v2';
export const TOP_PICKS_BOOK = 'top_picks';
export const ARCHIVE_BOOK = 'paper_v1';
export const BOOKS = [ACTIVE_BOOK, TOP_PICKS_BOOK, ARCHIVE_BOOK];
export const ARCHIVE_LABEL = 'Archived book (paper_v1, 9–18 Nov)';
export const TOP_PICKS_LABEL = 'Top Picks · 1/strategy (filtered paper_v2)';

export function bookFromSearch(search) {
  try {
    const book = new URLSearchParams(search).get('book');
    return book === TOP_PICKS_BOOK ? TOP_PICKS_BOOK : book === ARCHIVE_BOOK ? ARCHIVE_BOOK : ACTIVE_BOOK;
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

// Adds book=top_picks / book=paper_v1 for those modes, removes the param
// for the active (live paper_v2) book.
export function withBook(href, book) {
  const p = parts(href);
  if (book === TOP_PICKS_BOOK || book === ARCHIVE_BOOK) p.params.set('book', book); else p.params.delete('book');
  return join(p);
}

// Always sets the book param explicitly, even for the active book.
export function bookHref(href, book) {
  const p = parts(href);
  p.params.set('book', book);
  return join(p);
}
