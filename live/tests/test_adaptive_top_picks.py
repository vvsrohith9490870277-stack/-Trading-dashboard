"""WP-52.9a Adaptive Top Picks backend (contracts C5/C6), local only."""
import sqlite3
import sys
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

    def test_only_live_shadow_strategies_ranked(self):
        signals = {205: SIGNALS[101], 7: SIGNALS[101]}
        out = atp.build_picks(signals, FRAMES, '2026-12-17',
                              adv_floor_inr=1_000_000)
        self.assertEqual(out['rows'], [])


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
    def test_a_pack_all_replay_only_in_w52(self):
        self.assertEqual(atp.live_shadow_pack_ids(), [])
        for sid in range(201, 209):
            self.assertEqual(atp.REGISTRY[sid]['status'], 'replay_only')
        for sid in range(101, 110):
            self.assertEqual(atp.REGISTRY[sid]['status'], 'live_shadow')


class RunnerStepsTest(unittest.TestCase):
    def test_pack_child_not_started_when_all_replay_only(self):
        import adaptive_runner as ar
        started = []
        out = ar.pack_step('2026-12-17',
                           runner_fn=lambda ids: started.append(ids))
        self.assertEqual(started, [])
        self.assertEqual(out['status'], 'SKIPPED')
        self.assertEqual(out['reason'], 'a_pack_replay_only_w52')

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


if __name__ == '__main__':
    unittest.main()
