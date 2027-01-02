// Unit tests for the portal book switch (src/portal/book.js).
import {describe, expect, it} from 'vitest';
import {ACTIVE_BOOK, ADAPTIVE_BOOK, ADAPTIVE_LABEL, ARCHIVE_BOOK, ARCHIVE_LABEL, BOOKS, bookFromSearch, bookHref, strategiesFor, withBook} from '../src/portal/book';

describe('portal book allowlist', () => {
  it('pins the active book to paper_v2 and the archive to paper_v1', () => {
    expect(BOOKS).toEqual(['paper_v2', 'top_picks', 'paper_v1', 'adaptive']);
    expect(ADAPTIVE_BOOK).toBe('adaptive');
    expect(ADAPTIVE_LABEL).toBe('Adaptive Engine · 17 strategies (live paper + shadow)');
    expect(strategiesFor('adaptive')).toHaveLength(17);
    expect(strategiesFor('paper_v2')).toEqual([1, 2, 3, 4, 5, 6, 7]);
    expect(ACTIVE_BOOK).toBe('paper_v2');
    expect(ARCHIVE_BOOK).toBe('paper_v1');
    expect(ARCHIVE_LABEL).toBe('Archived book (paper_v1, 9–18 Nov)');
  });

  it('bookFromSearch reads only an exact book=paper_v1', () => {
    expect(bookFromSearch('')).toBe('paper_v2');
    expect(bookFromSearch('?book=paper_v2')).toBe('paper_v2');
    expect(bookFromSearch('?book=paper_v1')).toBe('paper_v1');
    expect(bookFromSearch('?foo=1&book=paper_v1')).toBe('paper_v1');
    expect(bookFromSearch('?book=other')).toBe('paper_v2');
    expect(bookFromSearch('?book=paper_demo_v1')).toBe('paper_v2');
    expect(bookFromSearch('?book=PAPER_V1')).toBe('paper_v2');
    expect(bookFromSearch('?book=adaptive')).toBe('adaptive');
    expect(bookFromSearch('?book=adaptive_v1')).toBe('paper_v2');
    expect(bookFromSearch('?book=paper_v1%20OR%201=1')).toBe('paper_v2');
  });

  it('withBook adds book=paper_v1 and removes it for the active book', () => {
    expect(withBook('/paper', 'paper_v1')).toBe('/paper?book=paper_v1');
    expect(withBook('/paper?book=paper_v1', 'paper_v2')).toBe('/paper');
    expect(withBook('/paper?runId=scan-2026-11-09-s3', 'paper_v1')).toBe('/paper?runId=scan-2026-11-09-s3&book=paper_v1');
    expect(withBook('/stock/RELIANCE?runId=scan-2026-11-09-s3&book=paper_v1', 'paper_v2')).toBe('/stock/RELIANCE?runId=scan-2026-11-09-s3');
    expect(withBook('/paper?book=paper_v1', 'paper_v1')).toBe('/paper?book=paper_v1');
    expect(withBook('/paper', 'adaptive')).toBe('/paper?book=adaptive');
    expect(withBook('/paper?book=adaptive', 'paper_v2')).toBe('/paper');
  });

  it('bookHref always sets the book param explicitly', () => {
    expect(bookHref('/paper', 'paper_v2')).toBe('/paper?book=paper_v2');
    expect(bookHref('/paper', 'paper_v1')).toBe('/paper?book=paper_v1');
    expect(bookHref('/paper?book=paper_v1', 'paper_v2')).toBe('/paper?book=paper_v2');
  });
});
