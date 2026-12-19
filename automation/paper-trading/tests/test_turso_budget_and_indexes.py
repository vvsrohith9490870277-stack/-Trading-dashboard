"""SM-7 (W53): Turso read-budget guard + deferred 1-Jan index pack.

Local SQLite fixtures only: no Turso, no network, no credentials.
Cap in most tests is a round 1000 so percentages are exact.
"""
import contextlib
import importlib.util
import io
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import turso_budget_guard as guard

_spec = importlib.util.spec_from_file_location(
    'apply_turso_indexes_jan1',
    ROOT.parents[1] / 'scripts' / 'apply_turso_indexes_jan1.py')
indexes = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(indexes)

CAP = 1000


def conn_with_jobs(rows, with_rows_read=True):
    conn = sqlite3.connect(':memory:')
    extra = ', rows_read INTEGER' if with_rows_read else ''
    conn.execute(
        'CREATE TABLE render_job_runs(namespace TEXT, job TEXT, '
        'trade_date TEXT, status TEXT, started_at TEXT%s)' % extra)
    if with_rows_read:
        conn.executemany(
            'INSERT INTO render_job_runs VALUES(?,?,?,?,?,?)',
            [('paper_v2', job, day, 'ok', day + 'T08:00:00', reads)
             for job, day, reads in rows])
    conn.commit()
    return conn


class BudgetStatusTests(unittest.TestCase):
    def test_ok_within_budget(self):
        # 15 Dec, 300/1000 used, projected 300/15*31=620 -> 62% projected.
        conn = conn_with_jobs([('scan', '2026-12-10', 300)])
        verdict = guard.budget_status(conn, as_of='2026-12-15', cap=CAP)
        self.assertEqual(verdict['status'], 'OK')
        self.assertEqual(verdict['month_to_date_reads'], 300)
        self.assertEqual(verdict['projected_month_end_reads'], 620)
        self.assertEqual(verdict['used_pct'], 30.0)
        self.assertEqual(verdict['projected_pct'], 62.0)

    def test_warn_on_projection(self):
        # 10 Dec, 250 used (25%), projected 250/10*31=775 -> 77.5% WARN.
        conn = conn_with_jobs([('scan', '2026-12-05', 250)])
        verdict = guard.budget_status(conn, as_of='2026-12-10', cap=CAP)
        self.assertEqual(verdict['status'], 'WARN')
        self.assertEqual(verdict['reason'], 'projected_ge_70pct_of_cap')

    def test_warn_on_used_even_if_projection_low(self):
        # 30 Dec, 650 used (65%), projected ~672 (67%) -> WARN via used leg.
        conn = conn_with_jobs([('scan', '2026-12-05', 650)])
        verdict = guard.budget_status(conn, as_of='2026-12-30', cap=CAP)
        self.assertEqual(verdict['status'], 'WARN')
        self.assertEqual(verdict['reason'], 'used_ge_60pct_of_cap')

    def test_critical_on_projection(self):
        # 10 Dec, 300 used, projected 930 -> 93% CRITICAL.
        conn = conn_with_jobs([('scan', '2026-12-05', 300)])
        verdict = guard.budget_status(conn, as_of='2026-12-10', cap=CAP)
        self.assertEqual(verdict['status'], 'CRITICAL')

    def test_critical_on_used(self):
        conn = conn_with_jobs([('scan', '2026-12-05', 850)])
        verdict = guard.budget_status(conn, as_of='2026-12-31', cap=CAP)
        self.assertEqual(verdict['status'], 'CRITICAL')
        self.assertEqual(verdict['reason'], 'used_ge_80pct_of_cap')

    def test_day_one_projection_math(self):
        # Day 1: projected = month_to_date * days_in_month.
        conn = conn_with_jobs([('scan', '2027-01-01', 10)])
        verdict = guard.budget_status(conn, as_of='2027-01-01', cap=CAP)
        self.assertEqual(verdict['projected_month_end_reads'], 310)
        self.assertEqual(verdict['days_in_month'], 31)
        self.assertEqual(verdict['status'], 'OK')

    def test_month_boundary_excludes_other_months(self):
        conn = conn_with_jobs([('scan', '2026-11-30', 900),
                               ('scan', '2026-12-01', 10),
                               ('eod', '2027-01-01', 900)])
        verdict = guard.budget_status(conn, as_of='2026-12-31', cap=CAP)
        self.assertEqual(verdict['month_to_date_reads'], 10)
        self.assertEqual(verdict['status'], 'OK')

    def test_top5_job_ranking_and_summing(self):
        rows = [('job%d' % i, '2026-12-05', i * 10) for i in range(1, 8)]
        rows.append(('job7', '2026-12-06', 5))  # job7 total 75, still top
        conn = conn_with_jobs(rows)
        verdict = guard.budget_status(conn, as_of='2026-12-31', cap=10 ** 9)
        self.assertEqual([j['job'] for j in verdict['top_jobs']],
                         ['job7', 'job6', 'job5', 'job4', 'job3'])
        self.assertEqual(verdict['top_jobs'][0]['rows_read'], 75)

    def test_empty_table_is_ok_zero(self):
        verdict = guard.budget_status(conn_with_jobs([]),
                                      as_of='2026-12-15', cap=CAP)
        self.assertEqual(verdict['status'], 'OK')
        self.assertEqual(verdict['month_to_date_reads'], 0)
        self.assertEqual(verdict['top_jobs'], [])

    def test_missing_table_is_unknown_not_ok(self):
        verdict = guard.budget_status(sqlite3.connect(':memory:'),
                                      as_of='2026-12-15', cap=CAP)
        self.assertEqual(verdict['status'], 'UNKNOWN')
        self.assertFalse(verdict['data_available'])

    def test_missing_rows_read_column_is_unknown(self):
        conn = conn_with_jobs([], with_rows_read=False)
        verdict = guard.budget_status(conn, as_of='2026-12-15', cap=CAP)
        self.assertEqual(verdict['status'], 'UNKNOWN')
        self.assertEqual(verdict['reason'], 'rows_read_column_missing')

    def test_null_rows_read_counts_as_zero(self):
        conn = conn_with_jobs([('scan', '2026-12-05', None),
                               ('eod', '2026-12-05', 40)])
        verdict = guard.budget_status(conn, as_of='2026-12-31', cap=CAP)
        self.assertEqual(verdict['month_to_date_reads'], 40)

    def test_cap_env_parsing(self):
        self.assertEqual(guard.monthly_read_cap({}), 400_000_000)
        self.assertEqual(
            guard.monthly_read_cap({'TURSO_MONTHLY_READ_CAP': '123'}),
            123)
        self.assertEqual(
            guard.monthly_read_cap({'TURSO_MONTHLY_READ_CAP': 'junk'}),
            400_000_000)
        self.assertEqual(
            guard.monthly_read_cap({'TURSO_MONTHLY_READ_CAP': '-5'}),
            400_000_000)


def real_schema_conn(path=':memory:'):
    conn = sqlite3.connect(path)
    conn.executescript(
        'CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT);'
        'CREATE TABLE paper_signals(namespace TEXT, bar_date TEXT, '
        'status TEXT);'
        'CREATE TABLE support_findings(namespace TEXT, status TEXT, '
        'recorded_at TEXT);'
        'CREATE TABLE render_job_runs(namespace TEXT, job TEXT, '
        'trade_date TEXT, started_at TEXT);')
    conn.commit()
    return conn


class IndexPackTests(unittest.TestCase):
    def test_dry_run_default_executes_nothing(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'local.sqlite')
            real_schema_conn(db).close()
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = indexes.main(['--db', db])
            self.assertEqual(code, 0)
            self.assertIn('DRY RUN', out.getvalue())
            self.assertIn('CREATE INDEX IF NOT EXISTS', out.getvalue())
            conn = sqlite3.connect(db)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            conn.close()
            self.assertEqual(names, set())

    def test_apply_requires_both_flags(self):
        with tempfile.TemporaryDirectory() as tmp:
            db = str(Path(tmp) / 'local.sqlite')
            real_schema_conn(db).close()
            with contextlib.redirect_stderr(io.StringIO()), \
                    contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(indexes.main(['--db', db, '--apply']), 2)
                self.assertEqual(
                    indexes.main(['--db', db, '--confirm-jan1-quota']), 0)
            conn = sqlite3.connect(db)
            names = {r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='index'")}
            conn.close()
            self.assertEqual(names, set())  # confirm alone is still dry-run

    def test_idempotent_apply_on_local_sqlite_skips_missing(self):
        conn = real_schema_conn()
        first = indexes.apply_indexes(conn)
        second = indexes.apply_indexes(conn)  # IF NOT EXISTS: no error
        self.assertEqual(first['applied'], second['applied'])
        self.assertIn('daily_ohlcv_symbol_trade_date_idx', first['applied'])
        self.assertIn('paper_signals_bar_date_status_idx', first['applied'])
        self.assertIn('support_findings_status_recorded_idx',
                      first['applied'])
        self.assertIn('render_job_runs_started_at_idx', first['applied'])
        # Brief-named tables that do not exist are skipped, not errors.
        self.assertEqual(
            first['skipped']['daily_bars_symbol_bar_date_idx'],
            'missing_table:daily_bars')
        self.assertEqual(
            first['skipped']['market_regime_daily_regime_date_idx'],
            'missing_table:market_regime_daily')
        self.assertEqual(
            first['skipped']['support_findings_status_detected_idx'],
            'missing_columns:detected_at')
        names = {r[0] for r in conn.execute(
            "SELECT name FROM sqlite_master WHERE type='index'")}
        self.assertTrue(set(first['applied']) <= names)

    def test_denylist_aborts_with_exit_2(self):
        for target in ('libsql://trading-paper-v1.example',
                       'libsql://paper_v1.example',
                       'libsql://tradinghistory-rohithvvs.example'):
            with contextlib.redirect_stderr(io.StringIO()):
                self.assertEqual(
                    indexes.main(['--target-url', target]), 2, target)
                self.assertEqual(
                    indexes.main(['--target-url', target, '--apply',
                                  '--confirm-jan1-quota',
                                  '--db', '/tmp/x.sqlite']), 2, target)

    def test_remote_apply_refused(self):
        with contextlib.redirect_stderr(io.StringIO()):
            code = indexes.main(
                ['--target-url', 'libsql://trading-paper-v2-copy.example',
                 '--apply', '--confirm-jan1-quota'])
        self.assertEqual(code, 2)

    def test_plan_ddl_shape(self):
        plan = indexes.build_index_plan()
        self.assertTrue(all(
            e['ddl'].startswith('CREATE INDEX IF NOT EXISTS ')
            for e in plan))
        tables = {e['table'] for e in plan}
        self.assertTrue({'daily_bars', 'signals', 'support_findings',
                         'market_regime_daily', 'render_job_runs'}
                        <= tables)


if __name__ == '__main__':
    unittest.main()
