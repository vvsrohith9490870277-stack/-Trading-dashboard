"""WP-52.9a Adaptive Top Picks backend (contracts C5/C6), local only."""
import math
import os
import sqlite3
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
sys.path.insert(0, str(Path(__file__).resolve().parents[2]
                       / 'automation' / 'paper-trading'))
import adaptive_top_picks as atp  # noqa: E402
import top_picks as tp  # noqa: E402


def frame(close=100.0, volume=100000.0, days=30, bar='2026-12-17'):
    import pandas as pd
    dates = pd.bdate_range(end=bar, periods=days).strftime('%Y-%m-%d')
    return pd.DataFrame({
        'trade_date': list(dates), 'open': close, 'high': close * 1.01,
        'low': close * 0.99, 'close': close, 'volume': volume})


class FakeDb:
    def __init__(self):
        self.statements = []
        self.conn = sqlite3.connect(':memory:')

    def batch(self, statements):
        self.statements.extend(statements)
        for sql, args in statements:
            self.conn.execute(sql, args)
        self.conn.commit()

    def query(self, sql, args=()):
        cur = self.conn.execute(sql, args)
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, r)) for r in cur.fetchall()]


SIGNALS = {101: [
    {'symbol': 'AAA-EQ', 'strength': 2.0, 'gate': {'relative63': 0.10}},
    {'symbol': 'BBB-EQ', 'strength': 1.0, 'gate': {'relative63': 0.20}},
    {'symbol': 'CCC-EQ', 'strength': 3.0, 'gate': {'relative63': 0.05}},
]}
FRAMES = {'AAA-EQ': frame(100), 'BBB-EQ': frame(200), 'CCC-EQ': frame(20000)}


class BuildPicksTest(unittest.TestCase):
    def test_ranking_uses_imported_top_picks_functions(self):
        with mock.patch.object(tp, 'compute_inputs',
                               wraps=tp.compute_inputs) as ci, \
             mock.patch.object(tp, 'apply_filters',
                               wraps=tp.apply_filters) as af, \
             mock.patch.object(tp, 'rank_candidates',
                               wraps=tp.rank_candidates) as rc, \
             mock.patch.object(tp, 'adv_check', wraps=tp.adv_check) as adv, \
             mock.patch.object(tp, 'display_values',
                               wraps=tp.display_values) as dv:
            out = atp.build_picks(SIGNALS, FRAMES, '2026-12-17',
                                  adv_floor_inr=1_000_000)
        self.assertTrue(ci.called and af.called and rc.called)
        self.assertTrue(adv.called and dv.called)
        self.assertEqual(out['cash_gate'], 'unknown')
        rows = out['rows']
        self.assertEqual([r['rank'] for r in rows], [1, 2, 3])
        self.assertTrue(all(r['strategy'] == 101 for r in rows))
        self.assertTrue(all(r['regime'] == 'unclassified' for r in rows))
        self.assertTrue(all(r['fitness'] == 'unclassified' for r in rows))

    def test_shares_at_15000_and_not_fillable_case(self):
        out = atp.build_picks(SIGNALS, FRAMES, '2026-12-17',
                              adv_floor_inr=1_000_000)
        by_symbol = {r['symbol']: r for r in out['rows']}
        self.assertEqual(by_symbol['AAA-EQ']['shares_at_limit'], 150)
        self.assertEqual(by_symbol['AAA-EQ']['fillable'], 1)
        # One share above the Rs15,000 limit: zero shares, not fillable.
        self.assertEqual(by_symbol['CCC-EQ']['shares_at_limit'], 0)
        self.assertEqual(by_symbol['CCC-EQ']['fillable'], 0)
        self.assertIn('not fillable', by_symbol['CCC-EQ']['fill_note'])

    def test_a8_red_zero_picks_cash_gate_red(self):
        out = atp.build_picks(SIGNALS, FRAMES, '2026-12-17',
                              adv_floor_inr=1_000_000, cash_gate='red')
        self.assertEqual(out['rows'], [])
        self.assertEqual(out['cash_gate'], 'red')

    def test_a_pack_ranked_unknown_strategy_not(self):
        # All 17 live from Mon 2027-01-04: 205 ranks like 101;
        # a frozen-seven id is still never ranked here.
        signals = {205: SIGNALS[101], 7: SIGNALS[101]}
        out = atp.build_picks(signals, FRAMES, '2026-12-17',
                              adv_floor_inr=1_000_000)
        self.assertEqual([r['strategy'] for r in out['rows']],
                         [205, 205, 205])


class PublishTest(unittest.TestCase):
    def test_fake_db_asserts_table_names_never_paper_tables(self):
        db = FakeDb()
        out = atp.build_picks(SIGNALS, FRAMES, '2026-12-17',
                              adv_floor_inr=1_000_000)
        result = atp.publish_picks(db, out['rows'], '2026-12-17',
                                   computed_at='2026-12-17T12:00:00Z')
        self.assertEqual(result['written'], 3)
        sql = ' '.join(s for s, _ in db.statements)
        self.assertIn('adaptive_top_picks', sql)
        self.assertNotIn('paper_top_picks', sql)
        self.assertNotIn('paper_signals', sql)
        rows = db.query('SELECT * FROM adaptive_top_picks ORDER BY rank')
        self.assertEqual(len(rows), 3)
        self.assertEqual(rows[0]['namespace'], 'adaptive_v1')
        # Idempotent re-publish replaces, never duplicates.
        atp.publish_picks(db, out['rows'], '2026-12-17',
                          computed_at='2026-12-17T13:00:00Z')
        self.assertEqual(len(db.query('SELECT * FROM adaptive_top_picks')), 3)


class RegistryTest(unittest.TestCase):
    def test_all_17_live_shadow_from_4jan(self):
        self.assertEqual(atp.live_shadow_pack_ids(),
                         list(range(201, 209)))
        for sid in list(range(101, 110)) + list(range(201, 209)):
            self.assertEqual(atp.REGISTRY[sid]['status'], 'live_shadow')


class RunnerStepsTest(unittest.TestCase):
    def test_pack_child_starts_201_208_when_simulated(self):
        import adaptive_runner as ar
        started = []
        out = ar.pack_step(
            '2027-01-04', runner_fn=lambda ids: started.append(ids),
            daily_report={'simulation_status': 'SIMULATED'})
        self.assertEqual(started, [list(range(201, 209))])
        self.assertEqual(out['status'], 'OK')
        self.assertEqual(out['started'], list(range(201, 209)))

    def test_pack_child_skipped_on_blocked_stale_input(self):
        import adaptive_runner as ar
        started = []
        out = ar.pack_step(
            '2027-01-04', runner_fn=lambda ids: started.append(ids),
            daily_report={'simulation_status': 'BLOCKED_STALE_INPUT'})
        self.assertEqual(started, [])
        self.assertEqual(out['status'], 'SKIPPED')
        self.assertEqual(out['reason'], 'daily_not_simulated')

    def test_one_step_failing_does_not_fail_adaptive_eod(self):
        import adaptive_runner as ar
        def boom(day):
            raise RuntimeError('publisher_down')
        out = ar.fail_soft_step('adaptive_top_picks', boom, '2026-12-17')
        self.assertEqual(out['status'], 'failed')
        # eod status depends on daily+shadow only, never these steps.
        self.assertEqual(ar.eod_run_status(0, {}, {'status': 'OK'}), 'OK')

    def test_picks_and_summary_steps_gate_g1_default_off(self):
        import adaptive_runner as ar
        with mock.patch.dict('os.environ', {}, clear=False):
            import os
            os.environ.pop('ADAPTIVE_GATE_G1_LIVE', None)
            self.assertEqual(ar.top_picks_step('2026-12-17')['status'],
                             'SKIPPED')
            self.assertEqual(ar.summary_step('2026-12-17')['status'],
                             'SKIPPED')


def make_market_db(state_dir, symbols, days, end='2026-12-17'):
    """Synthetic market.sqlite: `symbols` x `days` business-day bars."""
    import pandas as pd
    dates = pd.bdate_range(end=end, periods=days).strftime('%Y-%m-%d')
    dates = list(dates)
    conn = sqlite3.connect(str(Path(state_dir) / 'market.sqlite'))
    conn.execute('CREATE TABLE daily_ohlcv (symbol TEXT, trade_date TEXT,'
                 ' open REAL, high REAL, low REAL, close REAL,'
                 ' volume REAL)')
    rows = []
    for si, symbol in enumerate(symbols):
        base = 50.0 + si * 7.0
        for di, day in enumerate(dates):
            close = base * (1.0 + 0.0004 * di
                            + 0.02 * math.sin(di / 9.0 + si))
            rows.append((symbol, day, close, close * 1.01,
                         close * 0.99, close, 100000.0 + di))
    conn.executemany('INSERT INTO daily_ohlcv VALUES (?,?,?,?,?,?,?)',
                     rows)
    conn.commit()
    conn.close()
    return dates


class TopPickInputsTest(unittest.TestCase):
    """Task 2A: registry-driven loop + bounded lookback/memory."""

    def _inputs(self, state_dir, day):
        import adaptive_runner as ar
        with mock.patch.object(ar, 'STATE', Path(state_dir)):
            return ar._top_pick_inputs(day)

    def test_all_17_evaluated_for_top_picks(self):
        import pandas as pd
        import adaptive_candidates as ac
        called = []

        def stub(sid, frame, universe=None, sector_map=None):
            called.append(sid)
            return {'entry_condition': pd.Series([True] * len(frame))}

        with tempfile.TemporaryDirectory() as td:
            dates = make_market_db(td, ['AAA-EQ', 'BBB-EQ'], 40)
            with mock.patch.object(ac, 'candidate_signals', stub):
                signals, _ = self._inputs(td, dates[-1])
                # All 17 live from Mon 2027-01-04: every strategy
                # is evaluated for top picks.
                self.assertEqual(
                    sorted(set(called)),
                    list(range(101, 110)) + list(range(201, 209)))
                self.assertEqual(
                    sorted(signals),
                    list(range(101, 110)) + list(range(201, 209)))
                # A future replay_only entry would be skipped again.
                called.clear()
                with mock.patch.dict(atp.REGISTRY[205],
                                     {'status': 'replay_only'}):
                    signals, _ = self._inputs(td, dates[-1])
                self.assertNotIn(205, called)
                self.assertNotIn(205, signals)

    def test_lookback_window_drops_old_bars(self):
        import adaptive_candidates as ac
        import adaptive_runner as ar
        with tempfile.TemporaryDirectory() as td:
            dates = make_market_db(td, [f'S{i}-EQ' for i in range(5)], 900)
            with mock.patch.object(
                    ac, 'candidate_signals',
                    lambda sid, frame, universe=None, sector_map=None:
                    {'entry_condition': frame['close'] > 0}):
                _, frames = self._inputs(td, dates[-1])
            self.assertEqual(len(frames), 5)
            for frame in frames.values():
                self.assertLessEqual(
                    len(frame), ar._TOP_PICK_LOOKBACK_SESSIONS)
                self.assertEqual(str(frame['trade_date'].iloc[0]),
                                 dates[-ar._TOP_PICK_LOOKBACK_SESSIONS])
                self.assertEqual(str(frame['trade_date'].iloc[-1]),
                                 dates[-1])

    def test_signal_parity_with_full_history(self):
        # Entry on `day` from the bounded window == entry computed on
        # the full unbounded history, for every live-shadow candidate.
        import pandas as pd
        import adaptive_candidates as ac
        symbols = ['AAA-EQ', 'BBB-EQ', 'CCC-EQ']
        with tempfile.TemporaryDirectory() as td:
            dates = make_market_db(td, symbols, 620, end='2026-12-01')
            day = dates[-1]
            signals, _ = self._inputs(td, day)
            conn = sqlite3.connect(str(Path(td) / 'market.sqlite'))
            bars = pd.read_sql(
                'SELECT symbol,trade_date,open,high,low,close,volume '
                'FROM daily_ohlcv WHERE trade_date<=? ORDER BY symbol,'
                'trade_date', conn, params=(day,))
            conn.close()
            expected = {}
            for sid in list(range(101, 110)) + list(range(201, 209)):
                picked = []
                for symbol, frame in bars.groupby('symbol'):
                    frame = frame.reset_index(drop=True)
                    out = ac.candidate_signals(sid, frame, universe=bars)
                    if bool(out['entry_condition'].iloc[-1]):
                        picked.append(symbol)
                if picked:
                    expected[sid] = picked
            got = {sid: [p['symbol'] for p in picked]
                   for sid, picked in signals.items()}
            self.assertEqual(got, expected)

    def test_memory_bound_692_symbol_archive(self):
        # Child process so ru_maxrss is the loader's own peak. The
        # evaluator is stubbed: this bounds input loading (window
        # query + frames + universe), the unbounded part before 2A.
        symbols = [f'S{i:03d}-EQ' for i in range(692)]
        with tempfile.TemporaryDirectory() as td:
            dates = make_market_db(td, symbols, 900)
            here = Path(__file__).resolve().parent.parent
            lib = here.parent / 'automation' / 'paper-trading'
            child = (
                'import resource, sys\n'
                'from pathlib import Path\n'
                'import adaptive_candidates as ac\n'
                'ac.candidate_signals = lambda sid, frame, universe=None, sector_map=None:'
                " {'entry_condition': frame['close'] > 0}\n"
                'import adaptive_runner as ar\n'
                f'ar.STATE = Path({td!r})\n'
                f'signals, frames = ar._top_pick_inputs({dates[-1]!r})\n'
                'print(resource.getrusage(resource.RUSAGE_SELF)'
                '.ru_maxrss)\n'
                'print(len(frames), max(len(f) for f in frames.values()),'
                ' sum(len(f) for f in frames.values()))\n')
            env = dict(os.environ, PYTHONPATH=os.pathsep.join(
                [str(here), str(lib)]))
            out = subprocess.run([sys.executable, '-c', child],
                                 capture_output=True, text=True,
                                 env=env, timeout=300)
            self.assertEqual(out.returncode, 0, out.stderr[-2000:])
            rss_kb, shape = out.stdout.strip().splitlines()[-2:]
            rss_mb = int(rss_kb) / 1024.0
            n_frames, max_len, total = (int(x) for x in shape.split())
            print(f'\n[top-pick-inputs] 692x900 fixture peak RSS '
                  f'{rss_mb:.1f} MB, frames={n_frames} '
                  f'max_len={max_len} rows={total}')
            self.assertEqual(n_frames, 692)
            self.assertLessEqual(max_len, 504)
            # Render cap is 407 MB; keep a wide margin under it.
            self.assertLess(rss_mb, 320.0)


if __name__ == '__main__':
    unittest.main()
