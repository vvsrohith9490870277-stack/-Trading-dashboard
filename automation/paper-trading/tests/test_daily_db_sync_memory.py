"""Memory/paging tests for the daily DB sync (fix/db-sync-memory).

The 2026-12-14 19:00 db_sync run was killed at 378 MB against the
350 MB supervisor cap after PR #57 raised the per-table caps: the
old sync_target loaded a whole table window as one list of dicts
and built every INSERT statement before one target batch call.
These tests pin the paged replacement: bounded source reads,
bounded target batches, identical written rows, caps enforced
across pages, mid-table failure semantics, and seekable queries.

Local temp SQLite only. No Turso, no network, no node.
"""
import math
import sqlite3
import sys
import tempfile
import tracemalloc
import unittest
from datetime import datetime
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import daily_db_sync as dds
from test_daily_db_sync import (BatchOnlyTarget, SqliteFake, _build_db)

IST = ZoneInfo('Asia/Kolkata')
NOW = datetime(2026, 12, 11, 19, 0, tzinfo=IST)
ENV = {'TURSO_SYNC_TARGET_URL': 'libsql://db1.example',
       'TURSO_SYNC_TARGET_AUTH_TOKEN': 'tok-db1'}


def _rows_in_statements(statements):
    """Rows carried by a batch: args per statement divided by the
    INSERT column count parsed from the SQL."""
    total = 0
    for st in statements:
        cols = st['sql'].split('(', 1)[1].split(')', 1)[0]
        ncols = len([c for c in cols.split(',') if c.strip()])
        total += len(st['args']) // ncols
    return total


class RecordingSource(SqliteFake):
    """Source fake recording (sql, result length) per query."""

    def __init__(self, conn):
        super().__init__(conn)
        self.queries = []

    def query(self, sql, args=()):
        rows = super().query(sql, args)
        self.queries.append((sql, len(rows)))
        return rows


class RecordingTarget(BatchOnlyTarget):
    """Target fake recording each batch call's statements."""

    def __init__(self, conn):
        super().__init__(conn)
        self.calls = []

    def batch(self, statements):
        self.calls.append(statements)
        super().batch(statements)


class DiscardingTarget:
    """Target fake that counts and drops what it is given, so the
    memory test measures the sync, not the fake."""

    def __init__(self):
        self.rows = 0
        self.calls = 0

    def batch(self, statements):
        self.calls += 1
        self.rows += _rows_in_statements(statements)


class MemorySyncTest(unittest.TestCase):
    def _require_paging(self):
        self.assertTrue(
            hasattr(dds, 'PAGE_ROWS'),
            'daily_db_sync.PAGE_ROWS missing: paged sync not present')

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.src_conn = _build_db(Path(self.tmp.name) / 'src.sqlite')
        self.tgt_conn = _build_db(Path(self.tmp.name) / 'tgt.sqlite')
        self.source = SqliteFake(self.src_conn)
        self.target = BatchOnlyTarget(self.tgt_conn)

    def tearDown(self):
        self.src_conn.close()
        self.tgt_conn.close()
        self.tmp.cleanup()

    # -- seeding helpers -------------------------------------------------
    def _seed_events(self, n, day='2026-12-11'):
        self.src_conn.executemany(
            'INSERT INTO paper_events(namespace,event_id,run_id,'
            'session_day,source_at,recorded_at,event_type,severity,'
            'outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            [('paper_v2', 'ev-%d' % i, 'run-1', day,
              day + 'T09:15:00', day + 'T09:15:00',
              'QUOTE', 'INFO', 'OK', '{}') for i in range(n)])
        self.src_conn.commit()

    def _seed_pnl(self, days):
        self.src_conn.executemany(
            'INSERT INTO paper_pnl(namespace,day,as_of,report_json)'
            ' VALUES(?,?,?,?)',
            [('paper_v2', d, d + 'T18:00:00', '{}') for d in days])
        self.src_conn.commit()

    def _run(self, **kw):
        kw.setdefault('now', NOW)
        kw.setdefault('dry_run', False)
        kw.setdefault('source', self.source)
        kw.setdefault('targets', [('db1', self.target)])
        kw.setdefault('env', ENV)
        return dds.run_sync(**kw)

    def _tgt_count(self, table):
        return self.tgt_conn.execute(
            'SELECT COUNT(*) FROM %s' % table).fetchone()[0]

    # -- 1: memory bounded on a large table ------------------------------
    def test_memory_bounded_on_large_table(self):
        self._require_paging()
        # 160,000 bhavcopy rows (the cap size) + 40,000 quote_audit
        # rows in the window, seeded in chunks.
        for base in range(0, 160000, 10000):
            self.src_conn.executemany(
                'INSERT INTO bhavcopy_series_archive(trade_date,'
                'symbol,series,close,source,data_hash,recorded_at)'
                ' VALUES(?,?,?,?,?,?,?)',
                [('2026-12-%02d' % (1 + (i // 20000) % 11),
                  'SYM%06d' % i, 'EQ', 100.0, 'bhav', 'h%d' % i,
                  '2026-12-10T20:00:00')
                 for i in range(base, base + 10000)])
        for base in range(0, 40000, 10000):
            self.src_conn.executemany(
                'INSERT INTO paper_quote_audit(namespace,symbol,'
                'observed_at,price,accepted,reason)'
                ' VALUES(?,?,?,?,?,?)',
                [('paper_v2', 'SYM%06d' % i,
                  '2026-12-11T09:15:00', 100.0, 1, 'ok')
                 for i in range(base, base + 10000)])
        self.src_conn.commit()
        target = DiscardingTarget()
        tracemalloc.start()
        try:
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(target), NOW,
                dry_run=False)
            _current, peak = tracemalloc.get_traced_memory()
        finally:
            tracemalloc.stop()
        self.assertEqual(rep['status'], 'ok', rep['failed'])
        self.assertEqual(
            rep['tables']['bhavcopy_series_archive']['written'],
            160000)
        self.assertEqual(
            rep['tables']['paper_quote_audit']['written'], 40000)
        self.assertEqual(target.rows, 200000)
        # One page of dicts + its statements, not 200k rows: the
        # old whole-table load peaks well over 100 MB here.
        self.assertLess(
            peak, 30 * 1024 * 1024,
            'tracemalloc peak %.1f MB' % (peak / 1048576.0))

    # -- 2: source reads are paged ---------------------------------------
    def test_source_reads_are_paged(self):
        self._require_paging()
        self._seed_events(20)
        source = RecordingSource(self.src_conn)
        with mock.patch.object(dds, 'PAGE_ROWS', 7):
            rep = dds.sync_target(
                source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        self.assertEqual(rep['tables']['paper_events']['written'], 20)
        event_queries = [(sql, n) for sql, n in source.queries
                         if 'paper_events' in sql]
        self.assertGreater(len(event_queries), 1)
        for sql, n in source.queries:
            if 'sqlite_master' in sql:
                continue  # table discovery, bounded by schema size
            self.assertLessEqual(n, 7, sql)
            self.assertNotIn('OFFSET', sql.upper())
        # Keyset seek on every page after the first; the first
        # page has no rowid lower bound (rowid 0/negative rows
        # must not be dropped).
        for sql, _n in event_queries[1:]:
            self.assertIn('rowid >', sql)

    # -- 3: target batches are bounded ------------------------------------
    def test_target_batches_are_bounded(self):
        self._require_paging()
        self._seed_events(20)
        target = RecordingTarget(self.tgt_conn)
        with mock.patch.object(dds, 'PAGE_ROWS', 7), \
                mock.patch.object(dds, 'BATCH_ROWS', 2):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(target), NOW,
                dry_run=False)
        self.assertEqual(rep['tables']['paper_events']['written'], 20)
        self.assertGreater(len(target.calls), 1)
        max_statements = math.ceil(7 / 2)
        for statements in target.calls:
            self.assertLessEqual(len(statements), max_statements)
            self.assertLessEqual(_rows_in_statements(statements), 7)

    # -- 4: paged copy equals whole-table copy, idempotent -----------------
    def test_paged_copy_equals_old_copy(self):
        self._seed_events(11)
        self._seed_pnl(['2026-12-07', '2026-12-08', '2026-12-11'])
        self.src_conn.executemany(
            'INSERT INTO daily_ohlcv(trade_date,symbol,close)'
            ' VALUES(?,?,?)',
            [('2026-12-09', 'SYM%d' % i, 100.0 + i)
             for i in range(5)])
        self.src_conn.executemany(
            'INSERT INTO paper_price_bands(symbol,trade_date,'
            'upper_price,lower_price,source) VALUES(?,?,?,?,?)',
            [('SYM%d' % i, '2026-12-10', 110.0, 90.0, 'test')
             for i in range(5)])
        self.src_conn.executemany(
            'INSERT INTO bhavcopy_series_archive(trade_date,symbol,'
            'series,close,source,data_hash,recorded_at)'
            ' VALUES(?,?,?,?,?,?,?)',
            [('2024-10-11', 'SYM%d' % i, 'EQ', 100.0, 'bhav',
              'h%d' % i, '2026-12-10T20:00:00') for i in range(5)])
        self.src_conn.execute(
            'INSERT INTO paper_meta(namespace,key,value)'
            ' VALUES(?,?,?)', ('paper_v2', 'k1', 'v1'))
        self.src_conn.commit()

        def dump(conn):
            out = {}
            for (name,) in conn.execute(
                    "SELECT name FROM sqlite_master"
                    " WHERE type='table' ORDER BY name"):
                out[name] = sorted(
                    (tuple(r) for r in conn.execute(
                        'SELECT * FROM %s' % name)),
                    key=repr)
            return out

        with mock.patch.object(dds, 'PAGE_ROWS', 3, create=True):
            rep_small = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        small_dump = dump(self.tgt_conn)

        tgt2_conn = _build_db(Path(self.tmp.name) / 'tgt2.sqlite')
        try:
            with mock.patch.object(dds, 'PAGE_ROWS', 1000000, create=True):
                rep_big = dds.sync_target(
                    self.source,
                    dds.WriteOnlyStore(BatchOnlyTarget(tgt2_conn)),
                    NOW, dry_run=False)
            self.assertEqual(small_dump, dump(tgt2_conn))
        finally:
            tgt2_conn.close()
        self.assertEqual(rep_small['written'], rep_big['written'])
        self.assertEqual(rep_small['read'], rep_big['read'])

        # Rerun changes nothing (idempotent, no duplicates).
        with mock.patch.object(dds, 'PAGE_ROWS', 3, create=True):
            self._run()
        self.assertEqual(small_dump, dump(self.tgt_conn))

    # -- 5: caps enforced across pages --------------------------------------
    def test_cap_enforced_across_pages(self):
        self._require_paging()
        for cap, page in ((10, 3), (9, 3), (1, 5)):
            with self.subTest(cap=cap, page=page):
                self.src_conn.execute('DELETE FROM paper_events')
                self.tgt_conn.execute('DELETE FROM paper_events')
                self.src_conn.commit()
                self.tgt_conn.commit()
                self._seed_events(cap + 5)
                with mock.patch.dict(dds.PLAN['paper_events'],
                                     {'cap': cap}), \
                        mock.patch.object(dds, 'PAGE_ROWS', page):
                    report, code = self._run()
                entry = (report['targets']['db1']['tables']
                         ['paper_events'])
                self.assertEqual(code, 3)
                self.assertEqual(entry['written'], cap)
                self.assertEqual(entry['read'], cap + 1)
                self.assertTrue(entry['capped'])
                self.assertEqual(self._tgt_count('paper_events'), cap)

    def test_total_cap_spanning_tables_mid_page(self):
        self._require_paging()
        # paper_pnl is planned before paper_events: 2 pnl rows +
        # 10 events, total cap 7, page 3 -> events truncated
        # mid-page at 5 written, later tables skipped unread.
        self._seed_pnl(['2026-12-08', '2026-12-11'])
        self._seed_events(10)
        with mock.patch.object(dds, 'PAGE_ROWS', 3):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False, total_cap=7)
        self.assertEqual(rep['status'], 'partial')
        self.assertTrue(rep['total_cap_hit'])
        self.assertEqual(rep['written'], 7)
        events = rep['tables']['paper_events']
        self.assertEqual(events['written'], 5)
        self.assertEqual(events['read'], 10)
        self.assertEqual(events['skipped'], 5)
        later = rep['tables']['daily_ohlcv']
        self.assertEqual(later['read'], 0)
        self.assertEqual(later['reason'], 'total cap reached')

    # -- 6: failure mid-table, rerun completes ------------------------------
    def test_failure_mid_table_is_partial_then_rerun_completes(self):
        self._require_paging()
        self._seed_pnl(['2026-12-08', '2026-12-11'])
        self._seed_events(10)
        self.src_conn.execute(
            'INSERT INTO daily_ohlcv(trade_date,symbol,close)'
            ' VALUES(?,?,?)', ('2026-12-09', 'RELIANCE', 101.0))
        self.src_conn.commit()

        class FlakyTarget(BatchOnlyTarget):
            def __init__(self, conn):
                super().__init__(conn)
                self.event_batches = 0

            def batch(self, statements):
                if any('paper_events' in st['sql']
                       for st in statements):
                    self.event_batches += 1
                    if self.event_batches == 2:
                        raise RuntimeError('boom')
                super().batch(statements)

        flaky = FlakyTarget(self.tgt_conn)
        with mock.patch.object(dds, 'PAGE_ROWS', 3):
            report, code = self._run(targets=[('db1', flaky)])
        self.assertEqual(code, 3)
        rep = report['targets']['db1']
        self.assertEqual(rep['status'], 'partial')
        self.assertIn('paper_events', rep['failed'])
        self.assertEqual(
            rep['tables']['paper_events']['reason'],
            'write failed: RuntimeError')
        # First page landed before the failure; other tables copied.
        self.assertEqual(self._tgt_count('paper_events'), 3)
        self.assertEqual(self._tgt_count('paper_pnl'), 2)
        self.assertEqual(self._tgt_count('daily_ohlcv'), 1)

        # Rerun with a healthy target completes the table exactly.
        with mock.patch.object(dds, 'PAGE_ROWS', 3):
            report, code = self._run()
        self.assertEqual(code, 0, report)
        self.assertEqual(self._tgt_count('paper_events'), 10)
        ids = [r[0] for r in self.tgt_conn.execute(
            'SELECT event_id FROM paper_events')]
        self.assertEqual(len(ids), len(set(ids)))

    # -- 7: paged queries seek, no temp B-tree -------------------------------
    def test_paged_queries_use_no_temp_btree_and_keep_seeks(self):
        self._require_paging()
        conn = sqlite3.connect(':memory:')
        try:
            schema = (HERE.parent / 'schema.sql').read_text()
            render = (HERE.parent / 'render_schema.sql').read_text()
            from test_daily_db_sync import (DAILY_OHLCV_DDL,
                                            _CODE_CREATED_DDL)
            conn.executescript(schema + '\n' + render + '\n'
                               + DAILY_OHLCV_DDL + ';\n'
                               + _CODE_CREATED_DDL)
            date_bound, ts_bound = dds.window_bounds(NOW)
            for entry in dds._TABLE_PLAN:
                if entry['mode'] not in ('window', 'small'):
                    continue
                bound = (date_bound if entry.get('bound') == 'date'
                         else ts_bound)
                sql, args = dds._page_sql(entry, bound, None,
                                          dds.PAGE_ROWS)
                plan = [r[3] for r in conn.execute(
                    'EXPLAIN QUERY PLAN ' + sql, args)]
                for line in plan:
                    self.assertNotIn(
                        'TEMP B-TREE', line,
                        '%s: %s' % (entry['table'], plan))
                if entry['table'] in ('paper_price_bands',
                                      'daily_ohlcv'):
                    self.assertTrue(
                        any(line.startswith('SEARCH')
                            and 'USING INDEX' in line
                            for line in plan),
                        '%s lost its seek: %s'
                        % (entry['table'], plan))
        finally:
            conn.close()

    # -- 8: ties on the window column ----------------------------------------
    def test_ties_on_window_column_are_not_lost_or_duplicated(self):
        self.src_conn.executemany(
            'INSERT INTO bhavcopy_series_archive(trade_date,symbol,'
            'series,close,source,data_hash,recorded_at)'
            ' VALUES(?,?,?,?,?,?,?)',
            [('2026-12-10', 'SYM%02d' % i, 'EQ', 100.0, 'bhav',
              'h%d' % i, '2026-12-10T20:00:00') for i in range(25)])
        # Same trade_date ties on the col-paged tables too.
        self.src_conn.executemany(
            'INSERT INTO paper_price_bands(symbol,trade_date,'
            'upper_price,lower_price,source) VALUES(?,?,?,?,?)',
            [('SYM%02d' % i, '2026-12-10', 110.0, 90.0, 'test')
             for i in range(25)])
        self.src_conn.executemany(
            'INSERT INTO daily_ohlcv(trade_date,symbol,close)'
            ' VALUES(?,?,?)',
            [('2026-12-10', 'SYM%02d' % i, 100.0) for i in range(25)])
        self.src_conn.commit()
        with mock.patch.object(dds, 'PAGE_ROWS', 4, create=True):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        self.assertEqual(rep['status'], 'ok', rep['failed'])
        for table in ('bhavcopy_series_archive', 'paper_price_bands',
                      'daily_ohlcv'):
            self.assertEqual(self._tgt_count(table), 25, table)
            self.assertEqual(rep['tables'][table]['written'], 25,
                             table)

    # -- 9: decisions copied in ascending order -------------------------------
    def test_decisions_copied_in_ascending_order(self):
        self.src_conn.executemany(
            'INSERT INTO paper_decisions(namespace,seq,'
            'correlation_id,decision_type,source_at,recorded_at,'
            'prev_hash,entry_hash,payload_json)'
            ' VALUES(?,?,?,?,?,?,?,?,?)',
            [('paper_v2', i, 'c%d' % i, 'SKIP',
              '2026-12-11T09:15:00', '2026-12-11T09:15:00',
              'h%d' % (i - 1), 'h%d' % i, '{}')
             for i in range(1, 11)])
        self.src_conn.commit()
        target = RecordingTarget(self.tgt_conn)
        with mock.patch.object(dds, 'PAGE_ROWS', 3, create=True):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(target), NOW,
                dry_run=False)
        self.assertEqual(
            rep['tables']['paper_decisions']['written'], 10)
        seqs = []
        for statements in target.calls:
            for st in statements:
                if 'paper_decisions' not in st['sql']:
                    continue
                cols = [c.strip() for c in
                        st['sql'].split('(', 1)[1]
                        .split(')', 1)[0].split(',')]
                idx = cols.index('seq')
                seqs.extend(st['args'][idx::len(cols)])
        self.assertEqual(seqs, list(range(1, 11)))

        # A cap hit leaves a valid prefix of the chain.
        self.tgt_conn.execute('DELETE FROM paper_decisions')
        self.tgt_conn.commit()
        with mock.patch.dict(dds.PLAN['paper_decisions'],
                             {'cap': 6}), \
                mock.patch.object(dds, 'PAGE_ROWS', 4, create=True):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        self.assertTrue(rep['tables']['paper_decisions']['capped'])
        got = [r[0] for r in self.tgt_conn.execute(
            'SELECT seq FROM paper_decisions ORDER BY seq')]
        self.assertEqual(got, [1, 2, 3, 4, 5, 6])

    # -- 10: dropped-row regression (ids at/below zero) ---------------------
    # Grok's review run: 42,000 paper_quote_audit rows seeded with
    # ids 0..41999 copied only 41,999. The first page bound the
    # keyset cursor at rowid > 0, so the id=0 row (and any
    # negative-rowid row) was never read. Main's whole-window
    # query had no such bound.
    def _seed_quote_audit(self, ids):
        self.src_conn.executemany(
            'INSERT INTO paper_quote_audit(id,namespace,symbol,'
            'observed_at,quote_at,price,accepted,reason,source)'
            ' VALUES(?,?,?,?,?,?,?,?,?)',
            [(i, 'paper_v2', 'SYM%06d' % i, '2026-12-11T09:15:00',
              '2026-12-11T09:15:00', 100.0, 1, 'ok', 'FYERS_QUOTES')
             for i in ids])
        self.src_conn.commit()

    def _quote_ids(self, conn):
        return {r[0] for r in conn.execute(
            'SELECT id FROM paper_quote_audit')}

    def test_dropped_row_regression_id_zero_42000(self):
        self._require_paging()
        self._seed_quote_audit(range(42000))  # ids 0..41999
        rep = dds.sync_target(
            self.source, dds.WriteOnlyStore(self.target), NOW,
            dry_run=False)
        entry = rep['tables']['paper_quote_audit']
        self.assertEqual(entry['read'], 42000)
        self.assertEqual(entry['written'], 42000)
        self.assertEqual(self._tgt_count('paper_quote_audit'), 42000)
        self.assertEqual(self._quote_ids(self.tgt_conn),
                         set(range(42000)))

    def test_negative_and_zero_rowids_copied(self):
        self._require_paging()
        ids = list(range(-5, 16))  # -5..15, page 7 crosses zero
        self._seed_quote_audit(ids)
        with mock.patch.object(dds, 'PAGE_ROWS', 7):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        self.assertEqual(
            rep['tables']['paper_quote_audit']['written'], len(ids))
        self.assertEqual(self._quote_ids(self.tgt_conn), set(ids))

    # -- 11: parity at page-boundary row counts ------------------------------
    def test_parity_page_boundary_counts(self):
        self._require_paging()
        page = 7
        for n in (3 * page - 1, 3 * page, 3 * page + 1,
                  page - 1, page, page + 1, 1):
            with self.subTest(n=n):
                self.src_conn.execute(
                    'DELETE FROM paper_quote_audit')
                self.tgt_conn.execute(
                    'DELETE FROM paper_quote_audit')
                self.src_conn.commit()
                self.tgt_conn.commit()
                ids = list(range(n))  # includes id 0
                self._seed_quote_audit(ids)
                with mock.patch.object(dds, 'PAGE_ROWS', page):
                    rep = dds.sync_target(
                        self.source,
                        dds.WriteOnlyStore(self.target), NOW,
                        dry_run=False)
                entry = rep['tables']['paper_quote_audit']
                self.assertEqual(entry['read'], n)
                self.assertEqual(entry['written'], n)
                self.assertFalse(entry['capped'])
                self.assertEqual(self._quote_ids(self.tgt_conn),
                                 set(ids))
                src_rows = sorted(
                    tuple(r) for r in self.src_conn.execute(
                        'SELECT * FROM paper_quote_audit'))
                tgt_rows = sorted(
                    tuple(r) for r in self.tgt_conn.execute(
                        'SELECT * FROM paper_quote_audit'))
                self.assertEqual(tgt_rows, src_rows)

    # -- 12: ties across a page boundary, incl. first row id 0 ---------------
    def test_ties_across_page_boundary_with_id_zero(self):
        self._require_paging()
        # Rowid-paged table: every row shares one observed_at, ids
        # start at 0, page 4 -> ties straddle every boundary.
        self._seed_quote_audit(range(25))
        # Col-paged tables: same trade_date ties (existing shape).
        self.src_conn.executemany(
            'INSERT INTO paper_price_bands(symbol,trade_date,'
            'upper_price,lower_price,source) VALUES(?,?,?,?,?)',
            [('SYM%02d' % i, '2026-12-10', 110.0, 90.0, 'test')
             for i in range(25)])
        self.src_conn.executemany(
            'INSERT INTO daily_ohlcv(trade_date,symbol,close)'
            ' VALUES(?,?,?)',
            [('2026-12-10', 'SYM%02d' % i, 100.0) for i in range(25)])
        self.src_conn.commit()
        with mock.patch.object(dds, 'PAGE_ROWS', 4):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        self.assertEqual(rep['status'], 'ok', rep['failed'])
        self.assertEqual(self._quote_ids(self.tgt_conn),
                         set(range(25)))
        for table in ('paper_price_bands', 'daily_ohlcv'):
            self.assertEqual(self._tgt_count(table), 25, table)
            self.assertEqual(rep['tables'][table]['written'], 25,
                             table)

    # -- 13: cap / total cap keep the FIRST cap rows, incl. id 0 -------------
    def test_cap_writes_first_cap_rows_including_id_zero(self):
        self._require_paging()
        self._seed_quote_audit(range(30))  # ids 0..29
        with mock.patch.dict(dds.PLAN['paper_quote_audit'],
                             {'cap': 10}), \
                mock.patch.object(dds, 'PAGE_ROWS', 3):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False)
        entry = rep['tables']['paper_quote_audit']
        self.assertTrue(entry['capped'])
        self.assertEqual(entry['read'], 11)
        self.assertEqual(entry['written'], 10)
        self.assertEqual(self._quote_ids(self.tgt_conn),
                         set(range(10)))

    def test_total_cap_writes_first_rows_including_id_zero(self):
        self._require_paging()
        # paper_quote_audit is planned after paper_runs etc., all
        # empty here, so a total cap of 10 truncates it mid-page:
        # exactly ids 0..9 written, total_cap_hit reported.
        self._seed_quote_audit(range(30))
        with mock.patch.object(dds, 'PAGE_ROWS', 4):
            rep = dds.sync_target(
                self.source, dds.WriteOnlyStore(self.target), NOW,
                dry_run=False, total_cap=10)
        self.assertTrue(rep['total_cap_hit'])
        self.assertEqual(rep['written'], 10)
        self.assertEqual(self._quote_ids(self.tgt_conn),
                         set(range(10)))


if __name__ == '__main__':
    unittest.main()
