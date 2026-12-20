"""SM-W54-3 tests: compact publisher, hash conflict, denylist,
zero-trade-table guard, db_sync registration.  Temp SQLite only."""
import sys
import unittest
from pathlib import Path

from research.backtest_lab import local_warehouse as warehouse
from research.backtest_lab.config import WINDOWS
from research.backtest_lab.engine import Trade
from research.backtest_lab.publisher import (
    PublishError, SqliteStore, SummaryHashConflict, ensure_schema,
    export_trades_csv, publish_run, publish_snapshots, schema_present,
    store_trades_local)

ROOT = Path(__file__).resolve().parents[3]
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))


def run_row(summary_hash='hash-1'):
    return {
        'run_id': 'run-1', 'strategy_id': 'S1', 'config_hash': 'cfg',
        'code_sha': 'abc123', 'data_snapshot_date': '2026-12-19',
        'universe': 'NIFTY500', 'start_date': '2008-01-01',
        'end_date': '2026-12-19', 'initial_capital': 500000.0,
        'charges_model': 'groww_delivery', 'slippage_bps': 5.0,
        'created_at': '2026-12-20T08:52:00+05:30',
        'host_role': 'junior-muse', 'summary_hash': summary_hash,
        'pit_confidence_note': 'PIT universe indicative only'}


def window_rows():
    return [{'window': w, 'net_pnl': 1000.0, 'gross_profit': 1500.0,
             'gross_loss': -500.0, 'profit_factor': 3.0,
             'closed_trades': 10, 'win_pct': 60.0, 'expectancy': 100.0,
             'avg_win': 250.0, 'avg_loss': -125.0, 'largest_win': 900.0,
             'largest_loss': -300.0, 'max_dd_close': -0.1,
             'max_dd_intra': -0.12, 'max_dd_peak_date': '2020-01-01',
             'max_dd_trough_date': '2020-03-01', 'cagr': 0.1,
             'sharpe': 1.0, 'sharpe_rf0': 1.1, 'sortino': 1.4,
             'calmar': 1.0, 'exposure_pct': 50.0, 'avg_bars_held': 20.0,
             'charges_total': 100.0, 'benchmark_return': 0.05,
             'alpha': 0.02, 'regime_json': '{}', 'yearly_json': '{}'}
            for w in WINDOWS]


def equity_rows(months=24):
    return [{'month': '%04d-%02d' % (2025 + i // 12, i % 12 + 1),
             'equity': 500000.0 + i * 1000, 'drawdown': -0.01,
             'benchmark': None} for i in range(months)]


def snapshot_row(strategy_run_id='srun-1'):
    return {'trade_date': '2026-12-21', 'symbol': 'RELIANCE',
            'isin': 'INE002A01018', 'strategy_id': 'S1',
            'scan_hash': 'scan-1', 'runner_id': 'junior-muse',
            'strategy_run_id': strategy_run_id, 'stock_trades_n': 12,
            'stock_win_pct': 58.3, 'stock_avg_r': 0.4,
            'stock_net_pnl_inr': 12345.0, 'stock_max_dd_inr': -3000.0,
            'stock_listing_year': 1995, 'low_sample_flag': 0,
            'computed_at': '2026-12-21T08:52:00+05:30'}


class PublisherTests(unittest.TestCase):
    def setUp(self):
        self.store = SqliteStore()
        ensure_schema(self.store)

    def count(self, table):
        return self.store.query(
            'SELECT COUNT(*) AS n FROM %s' % table)[0]['n']

    def test_schema_present_and_idempotent(self):
        self.assertTrue(schema_present(self.store))
        ensure_schema(self.store)
        self.assertTrue(schema_present(self.store))

    def test_double_publish_zero_duplicates(self):
        first = publish_run(self.store, run_row(), window_rows(),
                            equity_rows())
        self.assertEqual(first['rows_written'], 1 + 6 + 24)
        second = publish_run(self.store, run_row(), window_rows(),
                             equity_rows())
        self.assertTrue(second['already_present'])
        self.assertEqual(self.count('backtest_runs'), 1)
        self.assertEqual(self.count('backtest_windows'), 6)
        self.assertEqual(self.count('backtest_equity_monthly'), 24)

    def test_summary_hash_conflict_rejected_nothing_written(self):
        publish_run(self.store, run_row('hash-1'), window_rows(),
                    equity_rows())
        with self.assertRaises(SummaryHashConflict):
            publish_run(self.store, run_row('hash-2'), window_rows(),
                        equity_rows())
        rows = self.store.query(
            'SELECT summary_hash FROM backtest_runs')
        self.assertEqual(rows[0]['summary_hash'], 'hash-1')

    def test_zero_trade_table_write_guard(self):
        publish_run(self.store, run_row(), window_rows(), equity_rows())
        tables = {r['name'] for r in self.store.query(
            "SELECT name FROM sqlite_master WHERE type = 'table'")}
        self.assertNotIn('backtest_trades', tables)
        self.assertEqual(tables, {'backtest_runs', 'backtest_windows',
                                  'backtest_equity_monthly',
                                  'signal_backtest_snapshots'})
        # Trades go to local warehouse / CSV only.
        conn = warehouse.connect(':memory:')
        trade = Trade(isin='INE002A01018', symbol='RELIANCE',
                      entry_date='2020-01-01', entry_price=100.0,
                      qty=10, exit_date='2020-02-01', exit_price=110.0,
                      exit_reason='target', gross_pnl=100.0,
                      charges=5.0, net_pnl=95.0)
        self.assertEqual(store_trades_local(conn, 'run-1', [trade]), 1)
        import tempfile
        with tempfile.TemporaryDirectory() as tmp:
            path = export_trades_csv([trade], Path(tmp) / 't.csv')
            self.assertIn('RELIANCE', Path(path).read_text())

    def test_denylist_aborts_forbidden_db(self):
        for url in ('libsql://tradinghistory-rohithvvs.turso.io',
                    'libsql://paper_v1.example'):
            with self.assertRaises(ValueError):
                publish_run(self.store, run_row(), window_rows(),
                            equity_rows(), db_url=url)
            with self.assertRaises(ValueError):
                publish_snapshots(self.store, [snapshot_row()],
                                  db_url=url)
        self.assertEqual(self.count('backtest_runs'), 0)

    def test_row_cap_and_window_contract(self):
        with self.assertRaises(PublishError):
            publish_run(self.store, run_row(), window_rows(),
                        equity_rows(months=300))
        with self.assertRaises(PublishError):
            publish_run(self.store, run_row(), window_rows()[:5],
                        equity_rows())

    def test_non_finite_rejected(self):
        rows = window_rows()
        rows[0]['profit_factor'] = float('inf')
        with self.assertRaises(PublishError):
            publish_run(self.store, run_row(), rows, equity_rows())

    def test_snapshot_idempotent_and_conflict(self):
        publish_snapshots(self.store, [snapshot_row()])
        publish_snapshots(self.store, [snapshot_row()])
        self.assertEqual(self.count('signal_backtest_snapshots'), 1)
        with self.assertRaises(SummaryHashConflict):
            publish_snapshots(self.store, [snapshot_row('srun-2')])
        rows = self.store.query(
            'SELECT strategy_run_id FROM signal_backtest_snapshots')
        self.assertEqual(rows[0]['strategy_run_id'], 'srun-1')

    def test_schema_sql_additive_in_paper_schema(self):
        schema = (ROOT / 'automation' / 'paper-trading'
                  / 'schema.sql').read_text(encoding='utf-8')
        for table in ('backtest_runs', 'backtest_windows',
                      'backtest_equity_monthly',
                      'signal_backtest_snapshots'):
            self.assertIn('CREATE TABLE IF NOT EXISTS %s' % table,
                          schema)


class DbSyncRegistrationTests(unittest.TestCase):
    def test_four_tables_registered_optional_bounded(self):
        import daily_db_sync
        for table in ('backtest_runs', 'backtest_windows',
                      'backtest_equity_monthly',
                      'signal_backtest_snapshots'):
            self.assertIn(table, daily_db_sync.PLAN)
            entry = daily_db_sync.PLAN[table]
            self.assertIn(entry['mode'], ('window', 'small'))
            self.assertGreater(entry['cap'], 0)
            self.assertTrue(entry.get('optional'))
        self.assertEqual(
            daily_db_sync.PLAN['signal_backtest_snapshots']['col'],
            'trade_date')
        self.assertEqual(daily_db_sync.PLAN['backtest_runs']['col'],
                         'created_at')


if __name__ == '__main__':
    unittest.main()
