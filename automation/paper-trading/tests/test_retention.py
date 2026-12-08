"""Retention of paper_quote_audit and paper_runs (item 8, approved 30 Nov
2026 20:51 IST).

Pins: only namespace paper_v2 is ever touched; rows older than 60 days are
written to a gzipped JSONL archive, which is closed, fsynced and re-read
before any row is deleted; deletes go by primary key in batches of at most
batch_size, and each run is bounded by max_batches; the reads are index
seeks; dry-run counts and deletes nothing; protected rows are never
deleted (latest run per kind, latest accepted quote per symbol, every
quote of a symbol with an open position); no other table is touched; a
second run is a no-op; the job is weekly, after hours, and an ephemeral
archive directory on Render downgrades the run to a dry run.

Local SQLite only: no Turso, no network, no credentials.
"""
import gzip
import json
import os
import sqlite3
import sys
import tempfile
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import read_budget_indexes as rbi
import retention as rt
import engine

IST = ZoneInfo('Asia/Kolkata')
NOW = datetime(2026, 12, 5, 18, 40, tzinfo=IST)      # Saturday, after hours
CUTOFF = '2026-10-06'                                 # NOW - 60 days
LEDGER = ('paper_positions', 'paper_fills', 'paper_signals', 'paper_decisions',
          'paper_events', 'paper_cash', 'paper_job_runs', 'paper_charges',
          'paper_shadow_signals')


class DB:
    """The engine db interface (query/batch) over sqlite, recording SQL."""
    def __init__(self, conn):
        self.c = conn
        self.sql = []

    def query(self, sql, args=()):
        self.sql.append((sql, tuple(args)))
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def batch(self, stm):
        for sql, args in stm:
            self.sql.append((sql, tuple(args)))
            self.c.execute(sql, args)


def conn():
    c = sqlite3.connect(':memory:')
    c.row_factory = sqlite3.Row
    c.executescript((ROOT / 'schema.sql').read_text())
    c.executescript((ROOT / 'render_schema.sql').read_text())
    for _name, sql in rbi.READ_BUDGET_INDEXES:
        if _name == 'daily_ohlcv_symbol_trade_date_idx':
            # daily_ohlcv is not created by either schema file
            # (sync/cutover path); the index is created by migrate().
            continue
        c.execute(sql)
    return c


def ts(day, hm='10:00:00'):
    return '%sT%s+05:30' % (day, hm)


def seed(c):
    q = ('INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,'
         'price,accepted,reason) VALUES(?,?,?,?,?,?,?)')
    r = ('INSERT INTO paper_runs(namespace,kind,at,status,details_json)'
         ' VALUES(?,?,?,?,?)')
    old_days = ['2026-08-%02d' % d for d in range(3, 13)]   # 10 old days
    for ns in ('paper_v2', 'paper_v1', 'paper_render_trial_v1'):
        for d in old_days:
            for sym in ('AAA', 'BBB', 'HELD'):
                c.execute(q, (ns, sym, ts(d), ts(d), 10.0, 1, 'ok'))
                c.execute(q, (ns, sym, ts(d, '10:01:00'), None, None, 0,
                              'stale'))
            c.execute(r, (ns, 'monitor', ts(d), 'ok', '{}'))
            c.execute(r, (ns, 'scan', ts(d), 'ok', '{}'))
        # OLDONLY: its last accepted quote is old -> keep that one row.
        c.execute(q, (ns, 'OLDONLY', ts('2026-08-01'), ts('2026-08-01'),
                      5.0, 1, 'ok'))
        c.execute(q, (ns, 'OLDONLY', ts('2026-08-02'), ts('2026-08-02'),
                      5.5, 1, 'ok'))
        # A kind that last ran long ago: its latest row stays.
        c.execute(r, (ns, 'repair-history', ts('2026-08-01'), 'ok', '{}'))
        c.execute(r, (ns, 'repair-history', ts('2026-08-02'), 'ok', '{}'))
        # Recent rows: kept. The cutoff day itself is kept.
        for d in (CUTOFF, '2026-12-04'):
            for sym in ('AAA', 'BBB', 'HELD'):
                c.execute(q, (ns, sym, ts(d), ts(d), 11.0, 1, 'ok'))
            c.execute(r, (ns, 'monitor', ts(d), 'ok', '{}'))
            c.execute(r, (ns, 'scan', ts(d), 'ok', '{}'))
        c.execute('INSERT INTO paper_positions(namespace,strategy,symbol,qty,'
                  'entry_price,entry_at,high_water,updated_at) VALUES'
                  '(?,?,?,?,?,?,?,?)', (ns, 1, 'HELD', 5, 10.0,
                                        ts('2026-08-03'), 10.0,
                                        ts('2026-12-04')))
        c.execute('INSERT INTO paper_positions(namespace,strategy,symbol,qty,'
                  'entry_price,entry_at,high_water,updated_at) VALUES'
                  '(?,?,?,?,?,?,?,?)', (ns, 2, 'BBB', 0, 10.0,
                                        ts('2026-08-03'), 10.0,
                                        ts('2026-09-04')))
    c.commit()


def count(c, table, where='1', args=()):
    return c.execute('SELECT COUNT(*) FROM %s WHERE %s' % (table, where),
                     args).fetchone()[0]


def snapshot_other_tables(c):
    out = {}
    for (name,) in c.execute("SELECT name FROM sqlite_master WHERE type="
                             "'table' AND name NOT IN ('paper_quote_audit',"
                             "'paper_runs') AND name NOT LIKE 'sqlite_%'"):
        out[name] = [tuple(r) for r in c.execute('SELECT * FROM %s' % name)]
    return out


def read_archive(path):
    with gzip.open(path, 'rt') as f:
        return [json.loads(line) for line in f if line.strip()]


class Base(unittest.TestCase):
    def setUp(self):
        self.c = conn()
        seed(self.c)
        self.db = DB(self.c)
        self.tmp = tempfile.TemporaryDirectory()
        self.out = Path(self.tmp.name)

    def tearDown(self):
        self.c.close()
        self.tmp.cleanup()

    def run_rt(self, **kw):
        args = dict(db=self.db, namespace='paper_v2', out_dir=self.out,
                    now=NOW)
        args.update(kw)
        return rt.run(**args)


class CutoffTests(Base):
    def test_keep_days_is_60_and_cutoff_is_ist_day(self):
        self.assertEqual(rt.KEEP_DAYS, 60)
        self.assertEqual(rt.cutoff_day(NOW), CUTOFF)
        utc = datetime(2026, 12, 4, 20, 0, tzinfo=ZoneInfo('UTC'))  # 01:30 IST 5 Dec
        self.assertEqual(rt.cutoff_day(utc), CUTOFF)

    def test_tables_are_only_quote_audit_and_runs(self):
        self.assertEqual(set(rt.TABLES), {'paper_quote_audit', 'paper_runs'})
        for t in LEDGER:
            self.assertNotIn(t, rt.TABLES)


class NamespaceGuardTests(Base):
    def test_only_paper_v2_is_allowed(self):
        self.assertEqual(rt.ALLOWED_NAMESPACES, frozenset({'paper_v2'}))

    def test_other_namespaces_are_refused_and_nothing_changes(self):
        before_q = count(self.c, 'paper_quote_audit')
        before_r = count(self.c, 'paper_runs')
        for ns in ('paper_v1', 'paper_render_trial_v1', 'test_x', '',
                   'paper_v2 ', 'PAPER_V2', None):
            rep = self.run_rt(namespace=ns)
            self.assertEqual(rep['status'], 'refused', ns)
            self.assertEqual(rep['reason'], 'namespace_not_allowed')
        self.assertEqual(count(self.c, 'paper_quote_audit'), before_q)
        self.assertEqual(count(self.c, 'paper_runs'), before_r)
        self.assertEqual(list(self.out.rglob('*')), [])
        # no statement was even sent
        self.assertEqual(self.db.sql, [])

    def test_paper_v2_run_never_touches_other_namespaces(self):
        def others():
            return [[tuple(r) for r in self.c.execute(
                "SELECT * FROM %s WHERE namespace!='paper_v2' ORDER BY id" % t)]
                for t in ('paper_quote_audit', 'paper_runs')]
        before = others()
        self.run_rt()
        self.assertEqual(others(), before)
        for sql, args in self.db.sql:
            if sql.lstrip().upper().startswith('DELETE'):
                self.assertIn('namespace=?', sql)
                self.assertEqual(args[0], 'paper_v2')


class DryRunTests(Base):
    def test_dry_run_counts_and_changes_nothing(self):
        before = (count(self.c, 'paper_quote_audit'),
                  count(self.c, 'paper_runs'))
        rep = self.run_rt(dry_run=True)
        self.assertEqual(rep['status'], 'dry_run')
        self.assertEqual(rep['cutoff'], CUTOFF)
        q = rep['tables']['paper_quote_audit']
        r = rep['tables']['paper_runs']
        # old paper_v2 quotes: 10 days x 3 symbols x 2 + 2 OLDONLY = 62;
        # protected: HELD's 20 old rows + OLDONLY's latest accepted = 21.
        self.assertEqual(q['older_than_cutoff'], 62)
        self.assertEqual(q['would_delete'], 41)
        self.assertEqual(q['protected'], 21)
        # old runs: 10 x 2 + 2 repair-history = 22; protected: latest
        # repair-history (monitor/scan have newer rows) = 1.
        self.assertEqual(r['older_than_cutoff'], 22)
        self.assertEqual(r['would_delete'], 21)
        self.assertEqual(r['protected'], 1)
        self.assertEqual((count(self.c, 'paper_quote_audit'),
                          count(self.c, 'paper_runs')), before)
        self.assertEqual(list(self.out.rglob('*.gz')), [])
        for sql, _ in self.db.sql:
            self.assertFalse(sql.lstrip().upper().startswith(
                ('DELETE', 'INSERT', 'UPDATE')), sql)


class ExportBeforeDeleteTests(Base):
    def test_archive_holds_exactly_the_deleted_rows(self):
        old = {r['id']: dict(r) for r in self.c.execute(
            "SELECT * FROM paper_quote_audit WHERE namespace='paper_v2'"
            " AND observed_at<?", (CUTOFF,))}
        rep = self.run_rt()
        self.assertEqual(rep['status'], 'ok')
        q = rep['tables']['paper_quote_audit']
        self.assertEqual(q['deleted'], 41)
        path = Path(q['archive'])
        self.assertTrue(path.exists())
        self.assertEqual(path.parent, self.out / 'retention')
        self.assertTrue(path.name.endswith('.jsonl.gz'))
        self.assertIn('paper_quote_audit', path.name)
        self.assertIn('paper_v2', path.name)
        self.assertEqual(oct(path.stat().st_mode & 0o777), '0o600')
        rows = read_archive(path)
        self.assertEqual(len(rows), 41)
        for row in rows:
            self.assertEqual(row, old[row['id']])      # full row, unchanged
        left = {r[0] for r in self.c.execute(
            "SELECT id FROM paper_quote_audit WHERE namespace='paper_v2'"
            " AND observed_at<?", (CUTOFF,))}
        self.assertEqual(left & {r['id'] for r in rows}, set())
        self.assertEqual(len(left), 21)
        runs = read_archive(rep['tables']['paper_runs']['archive'])
        self.assertEqual(len(runs), 21)

    def test_every_delete_comes_after_the_archive_is_complete(self):
        events = []
        real_write = rt._finish_archive

        def finish(*a, **k):
            events.append('archive_done')
            return real_write(*a, **k)

        orig_batch = self.db.batch

        def batch(stm):
            for sql, _ in stm:
                if sql.lstrip().upper().startswith('DELETE'):
                    events.append('delete')
            return orig_batch(stm)

        self.db.batch = batch
        with mock.patch.object(rt, '_finish_archive', side_effect=finish):
            self.run_rt()
        # per table: archive_done first, then its deletes
        self.assertEqual(events[0], 'archive_done')
        i = events.index('archive_done', 1)
        self.assertNotIn('archive_done', events[1:i])
        self.assertTrue(all(e == 'delete' for e in events[1:i]))
        self.assertTrue(all(e == 'delete' for e in events[i + 1:]))
        self.assertGreater(len(events), 2)

    def test_archive_failure_deletes_nothing(self):
        before = (count(self.c, 'paper_quote_audit'),
                  count(self.c, 'paper_runs'))
        with mock.patch.object(rt, '_finish_archive',
                               side_effect=OSError('disk full')):
            rep = self.run_rt()
        self.assertEqual(rep['status'], 'failed')
        self.assertEqual((count(self.c, 'paper_quote_audit'),
                          count(self.c, 'paper_runs')), before)
        self.assertEqual(list(self.out.rglob('*.gz')), [])
        self.assertEqual(list(self.out.rglob('*.tmp')), [])

    def test_archive_verification_mismatch_deletes_nothing(self):
        before = count(self.c, 'paper_quote_audit')
        with mock.patch.object(rt, '_verify_archive', return_value=False):
            rep = self.run_rt()
        self.assertEqual(rep['status'], 'failed')
        self.assertEqual(rep['tables']['paper_quote_audit']['reason'],
                         'archive_verification_failed')
        self.assertEqual(count(self.c, 'paper_quote_audit'), before)


class ProtectionTests(Base):
    def test_protected_rows_survive(self):
        self.run_rt()
        # open position HELD: every quote kept, old ones too
        self.assertEqual(count(self.c, 'paper_quote_audit',
                               "namespace='paper_v2' AND symbol='HELD'"), 22)
        # closed position (qty 0) BBB is not protected
        self.assertEqual(count(self.c, 'paper_quote_audit',
                               "namespace='paper_v2' AND symbol='BBB' AND "
                               "observed_at<?", (CUTOFF,)), 0)
        # OLDONLY keeps only its latest accepted quote
        rows = self.c.execute(
            "SELECT observed_at FROM paper_quote_audit WHERE namespace="
            "'paper_v2' AND symbol='OLDONLY'").fetchall()
        self.assertEqual([r[0] for r in rows], [ts('2026-08-02')])
        # the latest run of a kind that has not run for 60 days is kept
        rows = self.c.execute(
            "SELECT at FROM paper_runs WHERE namespace='paper_v2' AND "
            "kind='repair-history'").fetchall()
        self.assertEqual([r[0] for r in rows], [ts('2026-08-02')])
        # the cutoff day and later are untouched
        self.assertEqual(count(self.c, 'paper_runs',
                               "namespace='paper_v2' AND at>=?", (CUTOFF,)),
                         4)

    def test_no_other_table_is_touched(self):
        before = snapshot_other_tables(self.c)
        self.run_rt()
        self.assertEqual(snapshot_other_tables(self.c), before)
        for sql, _ in self.db.sql:
            if sql.lstrip().upper().startswith(('DELETE', 'INSERT',
                                                'UPDATE')):
                self.assertRegex(sql, r'^\s*DELETE FROM (paper_quote_audit|'
                                      r'paper_runs) WHERE namespace=\? AND '
                                      r'id IN \(')


class BatchBoundTests(Base):
    def test_selects_and_deletes_are_bounded(self):
        rep = self.run_rt(batch_size=4, max_batches=1000)
        self.assertEqual(rep['tables']['paper_quote_audit']['deleted'], 41)
        for sql, args in self.db.sql:
            up = sql.lstrip().upper()
            if up.startswith('DELETE'):
                self.assertLessEqual(len(args) - 1, 4)
            if 'FROM PAPER_QUOTE_AUDIT' in up and 'ORDER BY' in up and \
                    'JSON_EACH' not in up:
                self.assertIn('LIMIT ?', sql)
                self.assertLessEqual(args[-1], 4)

    def test_max_batches_bounds_a_run_and_the_next_run_continues(self):
        rep = self.run_rt(batch_size=5, max_batches=2)
        q = rep['tables']['paper_quote_audit']
        self.assertTrue(q['more_remaining'])
        self.assertLessEqual(q['deleted'], 10)
        total = q['deleted']
        for _ in range(20):
            rep = self.run_rt(batch_size=5, max_batches=2)
            total += rep['tables']['paper_quote_audit']['deleted']
            if not rep['tables']['paper_quote_audit']['more_remaining']:
                break
        self.assertEqual(total, 41)
        archived = sum(len(read_archive(p)) for p in
                       self.out.glob('retention/*paper_quote_audit*.gz'))
        self.assertEqual(archived, 41)

    def test_reads_use_the_indexes(self):
        self.run_rt(batch_size=4)
        seen = set()
        for sql, args in self.db.sql:
            up = sql.lstrip().upper()
            if not up.startswith('SELECT'):
                continue
            seen.add(sql)
            plan = [r[3] for r in self.c.execute('EXPLAIN QUERY PLAN ' + sql,
                                                 args)]
            for line in plan:
                for t in ('paper_quote_audit', 'paper_runs'):
                    self.assertFalse(line.startswith('SCAN ' + t),
                                     (sql, plan))
        self.assertTrue(seen)


class IdempotentTests(Base):
    def test_second_run_is_a_no_op(self):
        self.run_rt()
        files = sorted(self.out.rglob('*.gz'))
        state = (count(self.c, 'paper_quote_audit'), count(self.c, 'paper_runs'))
        rep = self.run_rt()
        self.assertEqual(rep['status'], 'ok')
        self.assertEqual(rep['tables']['paper_quote_audit']['deleted'], 0)
        self.assertEqual(rep['tables']['paper_runs']['deleted'], 0)
        self.assertIsNone(rep['tables']['paper_quote_audit']['archive'])
        self.assertEqual(sorted(self.out.rglob('*.gz')), files)
        self.assertEqual((count(self.c, 'paper_quote_audit'),
                          count(self.c, 'paper_runs')), state)


class ScheduleTests(Base):
    def test_weekly_due(self):
        self.assertTrue(rt.is_due(self.db, 'paper_v2', NOW))
        self.c.execute("INSERT INTO paper_runs(namespace,kind,at,status,"
                       "details_json) VALUES('paper_v2','retention',?,'ok',"
                       "'{}')", ((NOW - timedelta(days=3)).isoformat(),))
        self.assertFalse(rt.is_due(self.db, 'paper_v2', NOW))
        self.assertTrue(rt.is_due(self.db, 'paper_v2', NOW + timedelta(days=4)))

    def test_refuses_to_delete_in_market_hours(self):
        before = count(self.c, 'paper_quote_audit')
        mkt = datetime(2026, 12, 4, 11, 0, tzinfo=IST)   # Friday 11:00
        rep = rt.run(self.db, 'paper_v2', self.out, now=mkt,
                     trading_day=lambda d: True)
        self.assertEqual(rep['status'], 'refused')
        self.assertEqual(rep['reason'], 'market_hours')
        self.assertEqual(count(self.c, 'paper_quote_audit'), before)
        rep = rt.run(self.db, 'paper_v2', self.out, now=mkt, dry_run=True,
                     trading_day=lambda d: True)
        self.assertEqual(rep['status'], 'dry_run')

    def test_render_schedule_has_an_after_hours_retention_job(self):
        sched = json.loads((ROOT / 'render_schedule.json').read_text())
        jobs = {j['name']: j for j in sched['jobs']}
        job = jobs['retention']
        self.assertEqual(job['command'], 'retention')
        self.assertTrue(job['enabled'])
        self.assertGreaterEqual(job['time'], '18:30')
        trial = {j['name']: j for j in sched['modes']['trial']['jobs']}
        self.assertFalse(trial['retention']['enabled'])

    def test_engine_cli_has_the_command_as_mutating(self):
        src = (ROOT / 'engine.py').read_text()
        self.assertIn("'retention'", src)
        import re
        m = re.search(r'MUTATING_COMMANDS = \(([^)]*)\)', src, re.S)
        self.assertIn("'retention'", m.group(1))


class ArchiveDirTests(unittest.TestCase):
    def test_env_override(self):
        with mock.patch.dict(os.environ, {'PAPER_RETENTION_ARCHIVE_DIR':
                                          '/srv/keep'}):
            self.assertEqual(rt.archive_dir(Path('/x/out')), Path('/srv/keep'))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertEqual(rt.archive_dir(Path('/x/out')),
                             Path('/x/out/retention'))

    def test_ephemeral_dir_on_render_downgrades_to_dry_run(self):
        env = {'PAPER_RUNTIME': 'render'}
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertEqual(rt.durability_block(Path('/tmp/paper-state/out')),
                             'archive_dir_not_durable')
        env['PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE'] = '1'
        with mock.patch.dict(os.environ, env, clear=True):
            self.assertIsNone(rt.durability_block(Path('/tmp/paper-state/out')))
        with mock.patch.dict(os.environ, {}, clear=True):
            self.assertIsNone(rt.durability_block(Path('/tmp/x')))
        with mock.patch.dict(os.environ, {'PAPER_RUNTIME': 'render',
                                          'PAPER_RETENTION_ARCHIVE_DIR':
                                          '/var/data/ret'}, clear=True):
            self.assertIsNone(rt.durability_block(Path('/var/data/ret')))


class EngineCliTests(unittest.TestCase):
    """engine.py retention end to end in render mode on a local test DB.

    Drives engine.main in-process with engine.now pinned, so the CLI uses
    the same frozen clock as the unit tests (test-only: no production
    change). The render-mode env and the runner guard are still exercised:
    PAPER_RUNTIME=render, RENDER_MODE=live, PAPER_TEST_DATABASE and the
    active_runner flag are set exactly as the old subprocess version did.
    """

    def _make_db(self):
        import render_state as rs
        db = ROOT / 'tests' / 'test_retention_cli.sqlite'
        db.unlink(missing_ok=True)
        c = sqlite3.connect(db)
        c.row_factory = sqlite3.Row
        c.executescript((ROOT / 'schema.sql').read_text())
        seed(c)
        c.close()
        store = rs.SqliteStore(db)
        rs.migrate(store)
        store.execute(
            'INSERT INTO paper_runtime_kv(scope, key, value, updated_at)'
            ' VALUES(?, ?, ?, ?) ON CONFLICT(scope, key) DO UPDATE SET'
            ' value=excluded.value',
            ('paper_v2', 'active_runner', 'render', '2026-11-19T00:00:00'))
        store.close()
        return db

    def _del_db(self, db):
        for suffix in ('', '-wal', '-shm', '-journal'):
            Path(str(db) + suffix).unlink(missing_ok=True)

    def _run(self, db, tmp, *args, allow=False, now=NOW):
        import contextlib
        import io
        env = {k: v for k, v in os.environ.items()
               if not k.startswith(('TURSO_', 'PAPER_', 'RENDER_'))}
        env.update({'PAPER_RUNTIME': 'render', 'RENDER_MODE': 'live',
                    'PAPER_TEST_DATABASE': str(db), 'PAPER_STATE_DIR': tmp,
                    'PAPER_SESSIOND_DISABLE': '1'})
        if allow:
            env['PAPER_RETENTION_ALLOW_EPHEMERAL_ARCHIVE'] = '1'
        buf = io.StringIO()
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, 'argv',
                                  ['engine.py', 'retention', *args]), \
                mock.patch.object(engine, 'now', return_value=now), \
                mock.patch.object(engine, 'NS', 'paper_v2'), \
                contextlib.redirect_stdout(buf):
            try:
                engine.main()
            except SystemExit as ex:
                self.assertEqual(ex.code, 0, buf.getvalue())
        return json.loads(buf.getvalue().strip().splitlines()[-1])

    def test_cli_dry_run_then_guarded_delete(self):
        db = self._make_db()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                out = self._run(db, tmp, '--dry-run')
                self.assertEqual(out['status'], 'dry_run', out)
                self.assertEqual(out['namespace'], 'paper_v2')
                self.assertEqual(out['cutoff'], CUTOFF)
                c = sqlite3.connect(db)
                expect = c.execute(
                    "SELECT COUNT(*) FROM paper_quote_audit WHERE namespace="
                    "'paper_v2' AND observed_at<?", (out['cutoff'],)).fetchone()[0]
                c.close()
                self.assertGreaterEqual(expect, 62)
                self.assertEqual(
                    out['tables']['paper_quote_audit']['older_than_cutoff'],
                    expect)
                out = self._run(db, tmp)
                self.assertEqual(out['status'], 'refused', out)
                self.assertEqual(out['reason'], 'archive_dir_not_durable')
                out = self._run(db, tmp, allow=True)
                c = sqlite3.connect(db)
                left = c.execute("SELECT COUNT(*) FROM paper_quote_audit WHERE"
                                 " namespace='paper_v2' AND observed_at<'2026-09-01'"
                                 ).fetchone()[0]
                v1 = c.execute("SELECT COUNT(*) FROM paper_quote_audit WHERE"
                               " namespace='paper_v1'").fetchone()[0]
                c.close()
                self.assertEqual(v1, 68)
                # NOW is 18:40 IST, after hours, so the market-hours branch
                # must not trigger; the run takes the 'ok' path.
                self.assertEqual(out['status'], 'ok', out)
                self.assertEqual(left, 21)
                arch = Path(out['tables']['paper_quote_audit']['archive'])
                self.assertTrue(str(arch).startswith(tmp))
                self.assertEqual(len(read_archive(arch)), 41)
                again = self._run(db, tmp, allow=True)
                self.assertEqual(again['status'], 'not_due', again)
        finally:
            self._del_db(db)

    def test_different_frozen_now_moves_cutoff(self):
        """The CLI cutoff follows the injected clock, not the wall clock."""
        db = self._make_db()
        try:
            with tempfile.TemporaryDirectory() as tmp:
                other = datetime(2026, 12, 20, 18, 40, tzinfo=IST)
                out = self._run(db, tmp, '--dry-run', now=other)
                self.assertEqual(out['status'], 'dry_run', out)
                self.assertEqual(out['cutoff'], '2026-10-21')
                # The 2026-10-06 rows are old under the new cutoff too:
                # 62 old rows + 3 cutoff-day quotes = 65.
                self.assertEqual(
                    out['tables']['paper_quote_audit']['older_than_cutoff'],
                    65)
        finally:
            self._del_db(db)


if __name__ == '__main__':
    unittest.main()
