"""WP-52.2 Track A replay harness tests (fixture archive only).

No Turso, no Fyers, no network: every test runs on a synthetic local
SQLite archive built in a temp dir, and the DB/network guard test
patches the live DB entry points to raise and asserts zero calls.
"""
import ast
import hashlib
import json
import sqlite3
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(ROOT / 'automation' / 'paper-trading'))

import numpy as np
import pandas as pd

from research import replay_track_a as rt


def build_archive(path, n=340, sentinel_after=None):
    """Synthetic archive: strong uptrend, sharp drop in the last 30
    sessions so entered trades exit. AAA ~Rs100s, CCC ~Rs500s and
    BBB >Rs15,000 (too costly for the manual limit)."""
    days = pd.bdate_range('2024-01-01', periods=n).strftime('%Y-%m-%d').tolist()
    rng = np.random.default_rng(7)
    idx_ret = 0.0006 + rng.normal(0, 0.004, n)
    if n > 310:  # fixed drop window so a truncated archive is a true prefix
        idx_ret[310:340] = -0.012 + rng.normal(0, 0.004, min(30, n - 310))
    conn = sqlite3.connect(path)
    conn.execute('CREATE TABLE daily_ohlcv(symbol TEXT, trade_date TEXT,'
                 ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    conn.execute('CREATE TABLE index_ohlcv(symbol TEXT, trade_date TEXT,'
                 ' open REAL, high REAL, low REAL, close REAL, volume REAL)')
    idx_close = 20000.0
    for i, day in enumerate(days):
        o = idx_close
        idx_close = o * (1 + idx_ret[i])
        conn.execute('INSERT INTO index_ohlcv VALUES(?,?,?,?,?,?,?)',
                     ('NIFTY50-INDEX', day, round(o, 2),
                      round(max(o, idx_close) * 1.002, 2),
                      round(min(o, idx_close) * 0.998, 2),
                      round(idx_close, 2), 1000000))
    for k, (symbol, start) in enumerate((('AAA-EQ', 100.0), ('CCC-EQ', 500.0),
                                         ('DDD-EQ', 150.0), ('EEE-EQ', 800.0),
                                         ('BBB-EQ', 20000.0))):
        close = start
        for i, day in enumerate(days):
            o = close
            # beta ~1.5 vs index plus drift, so the live prefilter can
            # PASS; a per-symbol sine gives EMA/MACD/supertrend crosses
            close = o * (1 + 1.5 * idx_ret[i] + 0.0018
                         + 0.006 * np.sin(i / 7.0 + k * 1.7))
            conn.execute('INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?)',
                         (symbol, day, round(o, 2),
                          round(max(o, close) * 1.003, 2),
                          round(min(o, close) * 0.997, 2),
                          round(close, 2), 5000000))
    if sentinel_after:
        extra = pd.bdate_range(pd.Timestamp(sentinel_after) + pd.Timedelta(days=1),
                               periods=5).strftime('%Y-%m-%d')
        for day in extra:
            conn.execute('INSERT INTO index_ohlcv VALUES(?,?,?,?,?,?,?)',
                         ('NIFTY50-INDEX', day, 1e7, 1e7, 1.0, 1e7, 10 ** 12))
            for symbol in ('AAA-EQ', 'CCC-EQ', 'DDD-EQ', 'EEE-EQ', 'BBB-EQ'):
                conn.execute('INSERT INTO daily_ohlcv VALUES(?,?,?,?,?,?,?)',
                             (symbol, day, 1e7, 1e7, 1.0, 1e7, 10 ** 12))
    conn.commit()
    conn.close()
    return days


class FixtureReplayTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.tmp = tempfile.TemporaryDirectory()
        cls.archive = str(Path(cls.tmp.name) / 'market.sqlite')
        cls.days = build_archive(cls.archive)
        cls.result = rt.run_replay(cls.archive, warmup_sessions=280)

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_determinism_sha256_twice(self):
        again = rt.run_replay(self.archive, warmup_sessions=280)
        h1 = hashlib.sha256(rt.canonical_json(self.result).encode()).hexdigest()
        h2 = hashlib.sha256(rt.canonical_json(again).encode()).hexdigest()
        self.assertEqual(h1, h2)
        self.assertEqual(self.result['result_sha256'], h1)

    def test_fixture_produces_picks_and_closed_trades(self):
        self.assertGreater(len(self.result['picks']), 0)
        closed = [t for t in self.result['trades'] if t['exit_date']]
        self.assertGreater(len(closed), 0, self.result['counts'])
        for pick in self.result['picks']:
            if pick['symbol'] is not None:
                self.assertLessEqual(pick['ref_close'], 15000)

    def test_entry_is_next_session_open(self):
        conn = sqlite3.connect(self.archive)
        sessions = [r[0] for r in conn.execute(
            'SELECT trade_date FROM index_ohlcv ORDER BY trade_date')]
        for trade in self.result['trades']:
            nxt = sessions[sessions.index(trade['signal_date']) + 1]
            self.assertEqual(trade['entry_date'], nxt)
            row = conn.execute(
                'SELECT open FROM daily_ohlcv WHERE symbol=? AND trade_date=?',
                (trade['symbol'], nxt)).fetchone()
            self.assertEqual(trade['entry_price'], row[0])
        conn.close()

    def test_truncation_no_lookahead(self):
        cut = self.days[-45]
        trunc_path = str(Path(self.tmp.name) / 'trunc.sqlite')
        build_archive(trunc_path, n=self.days.index(cut) + 1)
        truncated = rt.run_replay(trunc_path, warmup_sessions=280, end=cut)
        sentinel_path = str(Path(self.tmp.name) / 'sentinel.sqlite')
        build_archive(sentinel_path, sentinel_after=cut)
        with_sentinel = rt.run_replay(sentinel_path, warmup_sessions=280,
                                      end=cut)
        # Future sentinel bars after the cut change nothing at all.
        self.assertEqual(truncated['result_sha256'],
                         with_sentinel['result_sha256'])
        # Picks up to the cut match the full-archive run exactly.
        full_picks = [p for p in self.result['picks']
                      if p['signal_date'] <= cut]
        self.assertEqual(full_picks, truncated['picks'])

    def test_windows_regime_and_gaps_present(self):
        for window in ('whole', 'third_1', 'third_2', 'third_3',
                       'last_3m', 'prior_6m'):
            self.assertIn(window, self.result['windows'])
            self.assertIn('15000', self.result['windows'][window]['by_strategy']['1'])
        self.assertTrue(self.result['regime_split'])
        gaps = ' '.join(self.result['gaps']).lower()
        for needle in ('slippage', 'corporate', 'archive'):
            self.assertIn(needle, gaps)
        self.assertIn('provisional until VVS approves Gate G1',
                      json.dumps(self.result['survival']))

    def test_freeze_lock_hashes(self):
        lock = json.loads((ROOT / 'automation' / 'paper-trading'
                           / 'freeze_lock.json').read_text())
        self.assertEqual(self.result['provenance']['freeze_lock_files'],
                         lock['files'])
        live = rt._load_live()
        self.assertEqual(live.capital.current_lock(), lock['files'])
        live.capital.assert_freeze()

    def test_no_db_or_network_calls(self):
        live = rt._load_live()
        engine = live.engine
        with mock.patch.object(engine.DB, 'call',
                               side_effect=AssertionError('db call')) as db_call, \
                mock.patch.object(engine.dbh, 'Helper',
                                  side_effect=AssertionError('helper')) as helper, \
                mock.patch('socket.create_connection',
                           side_effect=AssertionError('socket')) as sock:
            rt.run_replay(self.archive, warmup_sessions=280)
        self.assertEqual(db_call.call_count, 0)
        self.assertEqual(helper.call_count, 0)
        self.assertEqual(sock.call_count, 0)

    def test_regime_matches_j1_regime_daily(self):
        import importlib.util
        spec = importlib.util.spec_from_file_location(
            'regime_daily', ROOT / 'live' / 'regime_daily.py')
        regime_daily = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(regime_daily)
        policy = json.loads((ROOT / 'automation' / 'paper-trading'
                             / 'regime_policy.json').read_text())
        day = self.days[-1]
        conn = sqlite3.connect(self.archive)
        status, raw, regime, _ = regime_daily.compute(conn, day, policy)
        conn.close()
        self.assertEqual(status, 'ok')
        mine = {r['trade_date']: r for r in self.result['regime_series']}
        self.assertEqual(mine[day]['regime_raw'], raw)
        self.assertEqual(mine[day]['regime'], regime)


class HandTradeTests(unittest.TestCase):
    def test_15k_recost_hand_trade(self):
        import adaptive_engine as ae
        cost = rt.cost_trade(entry_price=100.0, exit_price=110.0,
                             notional_inr=15000)
        self.assertEqual(cost['qty'], 150)
        buy = ae.fill_charges_paise(150 * 10000, 'BUY')['total']
        sell = ae.fill_charges_paise(150 * 11000, 'SELL',
                                     overnight_dp=True)['total']
        self.assertEqual(cost['buy_charges_paise'], buy)
        self.assertEqual(cost['sell_charges_paise'], sell)
        self.assertEqual(cost['net_paise'], 150 * 1000 - buy - sell)
        parity = rt.cost_trade(entry_price=100.0, exit_price=110.0,
                               notional_inr=50000)
        self.assertEqual(parity['qty'], 500)
        self.assertEqual(parity['net_paise'],
                         500 * 1000
                         - ae.fill_charges_paise(500 * 10000, 'BUY')['total']
                         - ae.fill_charges_paise(500 * 11000, 'SELL',
                                                 overnight_dp=True)['total'])

    def test_zero_shares_at_limit(self):
        cost = rt.cost_trade(entry_price=20000.0, exit_price=21000.0,
                             notional_inr=15000)
        self.assertEqual(cost['qty'], 0)
        self.assertIsNone(cost['net_paise'])

    def test_stop_vs_target_same_day_stop_wins(self):
        bars = [
            {'trade_date': '2026-01-05', 'open': 100.0, 'high': 104.0,
             'low': 99.0, 'close': 103.0},
            # both stop (95) and target (110) touched on the same bar
            {'trade_date': '2026-01-06', 'open': 103.0, 'high': 111.0,
             'low': 94.0, 'close': 108.0},
            {'trade_date': '2026-01-07', 'open': 108.0, 'high': 112.0,
             'low': 107.0, 'close': 111.0},
        ]
        out = rt.simulate_exit_levels(bars, stop_level=95.0,
                                      target_level=110.0)
        self.assertEqual(out['reason'], 'stop_before_target')
        self.assertEqual(out['exit_date'], '2026-01-06')
        self.assertEqual(out['exit_price'], 95.0)
        target_only = rt.simulate_exit_levels(bars[2:], stop_level=95.0,
                                              target_level=110.0)
        self.assertEqual(target_only['reason'], 'target')
        self.assertEqual(target_only['exit_price'], 110.0)
        gap = rt.simulate_exit_levels(
            [{'trade_date': '2026-01-06', 'open': 90.0, 'high': 92.0,
              'low': 89.0, 'close': 91.0}],
            stop_level=95.0, target_level=110.0)
        self.assertEqual((gap['reason'], gap['exit_price']), ('stop', 90.0))

    def test_rank1_demotes_unfillable(self):
        ranked = [
            {'symbol': 'BBB-EQ', 'ref_close': 20000.0, 'score': 99.0},
            {'symbol': 'AAA-EQ', 'ref_close': 100.0, 'score': 50.0},
        ]
        pick, skipped = rt.pick_rank1(ranked, limit_inr=15000)
        self.assertEqual(pick['symbol'], 'AAA-EQ')
        self.assertEqual(skipped[0]['symbol'], 'BBB-EQ')
        self.assertEqual(skipped[0]['reason'], 'too_costly')
        pick, skipped = rt.pick_rank1(ranked[:1], limit_inr=15000)
        self.assertIsNone(pick)
        self.assertEqual(len(skipped), 1)


class GuardAndCliTests(unittest.TestCase):
    def test_no_top_level_db_imports(self):
        tree = ast.parse(Path(rt.__file__).read_text())
        imported = set()
        for node in tree.body:  # top level only; live import is lazy+guarded
            if isinstance(node, ast.Import):
                imported.update(a.name.split('.')[0] for a in node.names)
            elif isinstance(node, ast.ImportFrom) and node.module:
                imported.add(node.module.split('.')[0])
        for forbidden in ('engine', 'db_helper', 'requests', 'support_agent',
                          'fyers_apiv3', 'libsql_client'):
            self.assertNotIn(forbidden, imported)

    def test_survival_rules_provisional(self):
        rules = json.loads((ROOT / 'research'
                            / 'survival_rules.json').read_text())
        self.assertIn('provisional until VVS approves Gate G1',
                      json.dumps(rules))

    def test_missing_archive_cli(self):
        with tempfile.TemporaryDirectory() as tmp:
            out = Path(tmp) / 'out.json'
            rc = rt.main(['--market-sqlite', str(Path(tmp) / 'nope.sqlite'),
                          '--out-json', str(out)])
            self.assertEqual(rc, 2)
            payload = json.loads(out.read_text())
            self.assertEqual(payload['status'], 'archive_missing')
            self.assertTrue(payload['full_run_pending'])


if __name__ == '__main__':
    unittest.main()
