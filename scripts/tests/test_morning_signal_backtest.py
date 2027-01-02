"""SM-W54-4 tests: primary/failover morning runner.

Offline: temp SQLite store + local warehouse fixtures, mocked by
injection.  No Turso, no network.
"""
import importlib.util
import math
import sys
import unittest
from datetime import date, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.adjuster import rebuild_adjusted
from research.backtest_lab.bhavcopy_parsers import Bar
from research.backtest_lab.publisher import SqliteStore, ensure_schema, \
    publish_snapshots

_spec = importlib.util.spec_from_file_location(
    'morning_signal_backtest', ROOT / 'scripts'
    / 'morning_signal_backtest.py')
runner = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(runner)

TRADE_DATE = '2026-12-21'
NOW = runner.datetime(2026, 12, 21, 8, 52, tzinfo=runner.IST)


def seed_local(conn, symbol='ACME', isin='INE000A01001', days=500,
               wave=True):
    bars = []
    day = date(2024, 1, 1)
    added = 0
    i = 0
    while added < days:
        if day.weekday() < 5:
            price = 100.0 + (25.0 * math.sin(i / 22.0) if wave else 0.0) \
                + i * 0.02
            bars.append(Bar(day.isoformat(), symbol, 'EQ', isin,
                            price, price * 1.01, price * 0.99, price,
                            price, 10000, price * 10000))
            added += 1
            i += 1
        day += timedelta(days=1)
    warehouse.upsert_bars(conn, bars)
    rebuild_adjusted(conn, isin=isin)
    return bars[-1].trade_date


def make_store(candidates=(('sig-1', 1, 'ACME-EQ'),)):
    store = SqliteStore()
    ensure_schema(store)
    store.batch([{'sql': 'CREATE TABLE paper_signals '
                         '(namespace TEXT, id TEXT, strategy INTEGER, '
                         'symbol TEXT, eligible_date TEXT, side TEXT)',
                  'args': []}])
    for signal_id, strategy, symbol in candidates:
        store.batch([{
            'sql': 'INSERT INTO paper_signals VALUES (?, ?, ?, ?, ?, ?)',
            'args': ['paper_v2', signal_id, strategy, symbol,
                     TRADE_DATE, 'BUY']}])
    return store


class MorningRunnerTests(unittest.TestCase):
    def setUp(self):
        self.conn = warehouse.connect(':memory:')
        seed_local(self.conn)
        seed_local(self.conn, 'NEWCO', 'INE000C01003', days=80,
                   wave=False)
        self.logs = []

    def tearDown(self):
        self.conn.close()

    def run_main(self, store, *extra):
        return runner.main(
            ['--trade-date', TRADE_DATE, *extra],
            store=store, conn=self.conn, log=self.logs.append, now=NOW)

    def snapshots(self, store):
        return store.query(
            'SELECT * FROM signal_backtest_snapshots '
            'ORDER BY symbol, strategy_id')

    def test_primary_publish_succeeds(self):
        store = make_store()
        code = self.run_main(store, '--runner-id', 'junior-muse')
        self.assertEqual(code, 0)
        rows = self.snapshots(store)
        self.assertEqual(len(rows), 1)
        row = rows[0]
        self.assertEqual(row['symbol'], 'ACME')
        self.assertEqual(row['strategy_id'], '1')
        self.assertEqual(row['runner_id'], 'junior-muse')
        self.assertGreaterEqual(row['stock_trades_n'], 1)
        self.assertEqual(row['stock_listing_year'], 2024)
        self.assertTrue(any('published rows=1' in m
                            for m in self.logs))

    def test_failover_if_missing_skips_when_primary_published(self):
        store = make_store()
        self.assertEqual(
            self.run_main(store, '--runner-id', 'junior-muse'), 0)
        self.logs.clear()
        code = self.run_main(store, '--runner-id', 'grok',
                             '--if-missing')
        self.assertEqual(code, 0)
        self.assertIn('already_published_by=junior-muse', self.logs)
        self.assertEqual(len(self.snapshots(store)), 1)

    def test_failover_publishes_when_primary_missed(self):
        store = make_store()
        code = self.run_main(store, '--runner-id', 'grok',
                             '--if-missing')
        self.assertEqual(code, 0)
        rows = self.snapshots(store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['runner_id'], 'grok')

    def test_only_new_symbols_processes_delta_only(self):
        store = make_store()
        self.assertEqual(
            self.run_main(store, '--runner-id', 'junior-muse'), 0)
        # 09:10 scan_finalise adds NEWCO for S2.
        store.batch([{
            'sql': 'INSERT INTO paper_signals VALUES (?, ?, ?, ?, ?, ?)',
            'args': ['paper_v2', 'sig-2', 2, 'NEWCO-EQ', TRADE_DATE,
                     'BUY']}])
        code = self.run_main(store, '--runner-id', 'junior-muse',
                             '--only-new-symbols')
        self.assertEqual(code, 0)
        rows = self.snapshots(store)
        self.assertEqual(len(rows), 2)
        self.assertEqual({r['symbol'] for r in rows},
                         {'ACME', 'NEWCO'})
        # Rerun: nothing new, still 2 rows.
        self.assertEqual(
            self.run_main(store, '--runner-id', 'grok',
                          '--only-new-symbols'), 0)
        self.assertEqual(len(self.snapshots(store)), 2)

    def test_low_sample_flag_when_n_under_5(self):
        store = make_store((('sig-9', 3, 'NEWCO-EQ'),))
        self.assertEqual(
            self.run_main(store, '--runner-id', 'junior-muse'), 0)
        row = self.snapshots(store)[0]
        self.assertLess(row['stock_trades_n'], 5)
        self.assertEqual(row['low_sample_flag'], 1)

    def test_conflict_nonzero_exit_rows_unchanged(self):
        store = make_store()
        candidates = runner.fetch_candidates(store, TRADE_DATE)
        scan = runner.scan_hash(candidates, TRADE_DATE)
        publish_snapshots(store, [{
            'trade_date': TRADE_DATE, 'symbol': 'ACME',
            'isin': 'INE000A01001', 'strategy_id': '1',
            'scan_hash': scan, 'runner_id': 'grok',
            'strategy_run_id': 'different-run-id',
            'stock_trades_n': 9, 'stock_win_pct': 50.0,
            'stock_avg_r': 0.1, 'stock_net_pnl_inr': 100.0,
            'stock_max_dd_inr': -50.0, 'stock_listing_year': 2024,
            'low_sample_flag': 0,
            'computed_at': '2026-12-21T09:02:00+05:30'}])
        code = self.run_main(store, '--runner-id', 'junior-muse')
        self.assertEqual(code, 3)
        rows = self.snapshots(store)
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['strategy_run_id'],
                         'different-run-id')
        self.assertTrue(any(m.startswith('conflict:')
                            for m in self.logs))

    def test_missing_isin_fails_closed_exit_2(self):
        store = make_store((('sig-x', 1, 'UNKNOWN-EQ'),))
        code = self.run_main(store, '--runner-id', 'junior-muse')
        self.assertEqual(code, 2)
        self.assertEqual(self.snapshots(store), [])

    def test_publish_lab_populates_snapshots_and_runs(self):
        store = make_store()
        code = self.run_main(store, '--runner-id', 'junior-muse',
                             '--publish-lab', '--broker', 'groww')
        self.assertEqual(code, 0)
        self.assertEqual(len(self.snapshots(store)), 1)
        runs = store.query(
            'SELECT strategy_id, charges_model FROM backtest_runs '
            'ORDER BY strategy_id')
        self.assertEqual([r['strategy_id'] for r in runs],
                         [str(i) for i in range(1, 8)])
        self.assertEqual({r['charges_model'] for r in runs},
                         {'groww'})
        windows = store.query(
            'SELECT COUNT(*) AS n FROM backtest_windows')[0]['n']
        self.assertEqual(windows, 7 * 6)

    def test_failover_publish_lab_zero_writes_when_primary_ran(self):
        # W55 guard: --if-missing --publish-lab after Primary must
        # perform zero DB2 writes (lab publish skipped too).
        store = make_store()
        self.assertEqual(
            self.run_main(store, '--runner-id', 'junior-muse'), 0)
        changes = store.conn.total_changes
        self.logs.clear()
        code = self.run_main(store, '--runner-id', 'grok',
                             '--if-missing', '--publish-lab',
                             '--all-brokers')
        self.assertEqual(code, 0)
        self.assertIn('already_published_by=junior-muse', self.logs)
        self.assertEqual(store.conn.total_changes, changes)
        self.assertEqual(
            store.query('SELECT COUNT(*) AS n FROM backtest_runs')
            [0]['n'], 0)
        self.assertEqual(len(self.snapshots(store)), 1)

    def test_failover_force_lab_overrides_guard(self):
        store = make_store()
        self.assertEqual(
            self.run_main(store, '--runner-id', 'junior-muse'), 0)
        code = self.run_main(store, '--runner-id', 'grok',
                             '--if-missing', '--publish-lab',
                             '--force-lab')
        self.assertEqual(code, 0)
        runs = store.query('SELECT COUNT(*) AS n FROM backtest_runs')
        self.assertEqual(runs[0]['n'], 7)

    def test_b22_dry_run_writes_nothing(self):
        store = make_store()
        changes = store.conn.total_changes
        code = self.run_main(store, '--runner-id', 'junior-muse',
                             '--dry-run', '--publish-lab')
        self.assertEqual(code, 0)
        self.assertEqual(store.conn.total_changes, changes)
        self.assertEqual(self.snapshots(store), [])
        self.assertEqual(
            store.query('SELECT COUNT(*) AS n FROM backtest_runs')
            [0]['n'], 0)
        self.assertTrue(any(
            m.startswith('dry_run rows=1') for m in self.logs))
        self.assertTrue(any(
            m.startswith('dry_run run_id=') for m in self.logs))

    def test_b22_dry_run_without_schema_writes_no_ddl(self):
        # No summary tables at all: dry run must not create them.
        store = SqliteStore()
        store.batch([{'sql': 'CREATE TABLE paper_signals '
                             '(namespace TEXT, id TEXT, '
                             'strategy INTEGER, symbol TEXT, '
                             'eligible_date TEXT, side TEXT)',
                      'args': []}])
        store.batch([{
            'sql': 'INSERT INTO paper_signals VALUES (?, ?, ?, ?, ?, ?)',
            'args': ['paper_v2', 'sig-1', 1, 'ACME-EQ',
                     TRADE_DATE, 'BUY']}])
        changes = store.conn.total_changes
        code = self.run_main(store, '--runner-id', 'junior-muse',
                             '--dry-run', '--if-missing')
        self.assertEqual(code, 0)
        self.assertEqual(store.conn.total_changes, changes)
        names = {r['name'] for r in store.query(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        self.assertNotIn('signal_backtest_snapshots', names)
        self.assertNotIn('backtest_runs', names)

    def test_b22_missing_warehouse_refused_not_created(self):
        import os
        import tempfile
        store = make_store()
        with tempfile.TemporaryDirectory() as tmp:
            missing = os.path.join(tmp, 'absent', 'warehouse.sqlite')
            code = runner.main(
                ['--trade-date', TRADE_DATE,
                 '--runner-id', 'junior-muse',
                 '--local-db', missing],
                store=store, log=self.logs.append, now=NOW)
            self.assertEqual(code, 2)
            self.assertFalse(os.path.exists(missing))
        self.assertEqual(self.snapshots(store), [])
        self.assertTrue(any(
            'local warehouse not found' in m for m in self.logs))

    def test_normalize_symbol(self):
        self.assertEqual(runner.normalize_symbol('RELIANCE-EQ'),
                         'RELIANCE')
        self.assertEqual(runner.normalize_symbol('M&M-EQ'), 'M&M')
        self.assertEqual(runner.normalize_symbol('TCS'), 'TCS')


if __name__ == '__main__':
    unittest.main()
