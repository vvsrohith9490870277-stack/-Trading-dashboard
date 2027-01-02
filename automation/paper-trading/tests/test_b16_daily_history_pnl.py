"""B16: overview dailyHistory skips a day when the worker crash-loops.

paper_pnl (dailyHistory source, server/data.mjs) was written only
by the worker's periodic engine.pnl(); EOD/revalue wrote paper_eod
only, so a day the worker never ran (31 Dec crash loop) has no
paper_pnl row and no backfill path restored it. Fix: EOD and
revalue also write the paper_pnl snapshot for their day (insert-
only for a past day), plus an idempotent backfill script with
dry-run that rebuilds a missing paper_pnl row from paper_eod.
Local fixtures only; no live DB.
"""
import json, sys, unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
from unittest.mock import patch
import automation as a
import backfill_paper_pnl as bf
import engine as e
import test_engine as fixtures

T = fixtures.T


class B16DailyHistoryPnl(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    def setUp(self):
        fixtures.PaperTests.setUp(self)
        self._oc = patch.object(
            a.oc, 'closes_for',
            return_value={'status': 'unavailable',
                          'reason': 'test_default_no_network',
                          'closes': {}, 'source': None})
        self._oc.start()
        self.addCleanup(self._oc.stop)

    seed_adv = fixtures.PaperTests.seed_adv
    signal = fixtures.PaperTests.signal
    quote = fixtures.PaperTests.quote

    def pnl_rows(self):
        return self.db.query(
            'SELECT day,as_of,report_json FROM paper_pnl'
            ' WHERE namespace=? ORDER BY day', (e.NS,))

    def test_eod_writes_paper_pnl_row_for_the_day(self):
        e.fill(self.db, self.signal(), self.quote(2500), T)
        self.db.batch([(
            'UPDATE paper_positions SET mark_price=2510,mark_at=?'
            ' WHERE namespace=?',
            (T.replace(hour=15, minute=29).isoformat(), e.NS))])
        e.now = lambda: T.replace(hour=16, minute=10)
        a.eod(e, self.db)
        rows = self.pnl_rows()
        self.assertEqual([r['day'] for r in rows], [str(T.date())])
        report = json.loads(rows[0]['report_json'])
        self.assertIsNotNone(report['daily_mark_to_market_pnl_INR'])
        self.assertIsNotNone(report['latest_known_total_pnl_INR'])
        # Idempotent: second EOD still one row.
        a.eod(e, self.db)
        self.assertEqual(len(self.pnl_rows()), 1)

    def test_backfill_dry_run_writes_nothing_then_apply_idempotent(self):
        # Simulate 31 Dec: paper_eod exists, paper_pnl missing.
        e.fill(self.db, self.signal(), self.quote(2500), T)
        self.db.batch([(
            'UPDATE paper_positions SET mark_price=2510,mark_at=?'
            ' WHERE namespace=?',
            (T.replace(hour=15, minute=29).isoformat(), e.NS))])
        e.now = lambda: T.replace(hour=16, minute=10)
        a.eod(e, self.db)
        self.db.batch([(
            'DELETE FROM paper_pnl WHERE namespace=? AND day=?',
            (e.NS, str(T.date())))])
        self.assertEqual(self.pnl_rows(), [])
        dry = bf.backfill(self.db, e.NS, str(T.date()), apply=False)
        self.assertEqual(dry['status'], 'dry_run')
        self.assertTrue(dry['would_write'])
        self.assertEqual(self.pnl_rows(), [])
        done = bf.backfill(self.db, e.NS, str(T.date()), apply=True)
        self.assertEqual(done['status'], 'written')
        rows = self.pnl_rows()
        self.assertEqual([r['day'] for r in rows], [str(T.date())])
        report = json.loads(rows[0]['report_json'])
        self.assertEqual(report['backfilled_from'], 'paper_eod')
        again = bf.backfill(self.db, e.NS, str(T.date()), apply=True)
        self.assertEqual(again['status'], 'already_present')
        self.assertEqual(len(self.pnl_rows()), 1)

    def test_backfill_refuses_without_paper_eod(self):
        out = bf.backfill(self.db, e.NS, '2026-12-31', apply=True)
        self.assertEqual(out['status'], 'paper_eod_missing')
        self.assertFalse(out['written'])
        self.assertEqual(self.pnl_rows(), [])


if __name__ == '__main__':
    unittest.main()
