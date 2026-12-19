"""SM-1 (W53) tests: dry-run-by-default stale-finding resolver CLI.

Local temp SQLite only; no network, no live database. The fixture is
built with support_agent.append_finding / transition_finding so the
rows carry the real append-only hash chain the CLI must preserve.
"""
import contextlib
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE.parent.parent / 'automation' / 'paper-trading'))

import resolve_stale_findings as rsf
import support_agent as sa

NS = 'paper_v2'


class FileDB:
    """query/batch adapter over a local SQLite file (support_agent shape)."""

    def __init__(self, path):
        self.c = sqlite3.connect(path)
        self.c.row_factory = sqlite3.Row

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]

    def close(self):
        self.c.close()


def seed(path):
    """Two OPEN rows sharing one correlation_id (different days), one
    already-RESOLVED row, and one unrequested OPEN row."""
    db = FileDB(path)
    sa.init(db, include_extended=True)
    for day in ('2026-12-15', '2026-12-16'):
        sa.append_finding(
            db, NS, 'archive_coverage', 'archive_coverage:stale',
            f'{day}T18:10:00+05:30', day, severity='SEV1',
            status='OPEN', details={'reason': 'seeded'},
            recorded_at=f'{day}T18:10:00+05:30')
    done = sa.append_finding(
        db, NS, 'archive_coverage', 'archive_coverage:done',
        '2026-12-15T18:10:00+05:30', '2026-12-15', severity='SEV1',
        status='OPEN', details={'reason': 'seeded'},
        recorded_at='2026-12-15T18:10:00+05:30')
    sa.transition_finding(db, NS, done['finding_id'], 'RESOLVED',
                          note='already_fixed',
                          recorded_at='2026-12-16T18:10:00+05:30')
    sa.append_finding(
        db, NS, 'daily_bars_present', 'daily_bars_present:keep',
        '2026-12-16T18:10:00+05:30', '2026-12-16', severity='SEV2',
        status='OPEN', details={'reason': 'seeded'},
        recorded_at='2026-12-16T18:10:00+05:30')
    db.close()


def rows(path):
    conn = sqlite3.connect(path)
    conn.row_factory = sqlite3.Row
    out = [dict(r) for r in conn.execute(
        'SELECT finding_id, correlation_id, status, status_seq,'
        ' session_day, details_json FROM support_findings'
        ' ORDER BY correlation_id, session_day, status_seq')]
    conn.close()
    return out


def latest(path, correlation_id):
    mine = [r for r in rows(path)
            if r['correlation_id'] == correlation_id]
    return mine[-1] if mine else None


class ResolveStaleFindingsTests(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = str(Path(self.tmp.name) / 'support.db')
        seed(self.db_path)

    def tearDown(self):
        self.tmp.cleanup()

    def run_main(self, *args):
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), \
                contextlib.redirect_stderr(err):
            code = rsf.main(list(args))
        return code, out.getvalue(), err.getvalue()

    def base_args(self, *extra):
        return ('--db', self.db_path, '--namespace', NS,
                '--correlation-id', 'archive_coverage:stale',
                '--correlation-id', 'archive_coverage:done',
                '--reason', 'superseded_pre_w51', *extra)

    def test_dry_run_default_makes_zero_writes(self):
        before = rows(self.db_path)
        code, out, _ = self.run_main(*self.base_args())
        self.assertEqual(code, 0)
        self.assertIn('DRY-RUN', out)
        self.assertIn('archive_coverage:stale', out)
        self.assertEqual(rows(self.db_path), before)

    def test_apply_transitions_only_requested_open_append_only(self):
        before = rows(self.db_path)
        code, out, _ = self.run_main(*self.base_args('--apply'))
        self.assertEqual(code, 0)
        after = rows(self.db_path)
        # Exactly two new rows: both OPEN stale rows (one per day).
        self.assertEqual(len(after), len(before) + 2)
        stale = [r for r in after
                 if r['correlation_id'] == 'archive_coverage:stale']
        self.assertEqual(
            [(r['session_day'], r['status_seq'], r['status'])
             for r in stale],
            [('2026-12-15', 1, 'OPEN'), ('2026-12-15', 2, 'RESOLVED'),
             ('2026-12-16', 1, 'OPEN'), ('2026-12-16', 2, 'RESOLVED')])
        self.assertIn('superseded_pre_w51', stale[1]['details_json'])
        # Already-RESOLVED row skipped: no new row for it.
        done = [r for r in after
                if r['correlation_id'] == 'archive_coverage:done']
        self.assertEqual(len(done), 2)
        self.assertEqual(done[-1]['status'], 'RESOLVED')
        # Unrequested OPEN row untouched.
        keep = latest(self.db_path, 'daily_bars_present:keep')
        self.assertEqual(keep['status'], 'OPEN')
        self.assertEqual(keep['status_seq'], 1)

    def test_apply_is_idempotent_second_run_writes_nothing(self):
        code, _, _ = self.run_main(*self.base_args('--apply'))
        self.assertEqual(code, 0)
        before = rows(self.db_path)
        code, out, _ = self.run_main(*self.base_args('--apply'))
        self.assertEqual(code, 0)
        self.assertEqual(rows(self.db_path), before)

    def test_paper_v1_namespace_refused(self):
        before = rows(self.db_path)
        code, _, err = self.run_main(
            '--db', self.db_path, '--namespace', 'paper_v1',
            '--correlation-id', 'archive_coverage:stale',
            '--reason', 'superseded_pre_w51', '--apply')
        self.assertEqual(code, 2)
        self.assertIn('paper_v1', err)
        self.assertEqual(rows(self.db_path), before)

    def test_frozen_archive_db_name_refused(self):
        code, _, err = self.run_main(
            '--db', str(Path(self.tmp.name)
                        / 'tradinghistory-rohithvvs.db'),
            '--namespace', NS,
            '--correlation-id', 'archive_coverage:stale',
            '--reason', 'superseded_pre_w51', '--apply')
        self.assertEqual(code, 2)
        self.assertIn('tradinghistory-rohithvvs', err)

    def test_remote_db_spec_refused(self):
        code, _, err = self.run_main(
            '--db', 'libsql://example.invalid/db',
            '--namespace', NS,
            '--correlation-id', 'archive_coverage:stale',
            '--reason', 'superseded_pre_w51', '--apply')
        self.assertEqual(code, 2)
        self.assertIn('remote', err.lower())

    def test_reason_and_correlation_id_required(self):
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                rsf.main(['--db', self.db_path, '--namespace', NS,
                          '--correlation-id', 'archive_coverage:stale'])
        with self.assertRaises(SystemExit):
            with contextlib.redirect_stderr(io.StringIO()):
                rsf.main(['--db', self.db_path, '--namespace', NS,
                          '--reason', 'superseded_pre_w51'])


if __name__ == '__main__':
    unittest.main()
