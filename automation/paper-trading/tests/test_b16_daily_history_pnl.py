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


class B16ReworkTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)
    setUp = B16DailyHistoryPnl.setUp
    seed_adv = B16DailyHistoryPnl.seed_adv
    signal = B16DailyHistoryPnl.signal
    quote = B16DailyHistoryPnl.quote
    pnl_rows = B16DailyHistoryPnl.pnl_rows
    """Review rework: (a) EOD must not overwrite worker snapshot,
    (b) realized from closed trades that session_day,
    (c) backfill defaults paper_v2, refuses paper_v1, dry-run."""

    def test_eod_keeps_existing_worker_snapshot_untouched(self):
        day = str(T.date())
        worker = {'namespace': e.NS, 'day': day, 'source': 'worker',
                  'daily_mark_to_market_pnl_INR': 123.45}
        self.db.batch([(
            'INSERT INTO paper_pnl(namespace,day,as_of,report_json)'
            ' VALUES(?,?,?,?)',
            (e.NS, day, T.replace(hour=15, minute=35).isoformat(),
             json.dumps(worker)))])
        e.fill(self.db, self.signal(), self.quote(2500), T)
        self.db.batch([(
            'UPDATE paper_positions SET mark_price=2510,mark_at=?'
            ' WHERE namespace=?',
            (T.replace(hour=15, minute=29).isoformat(), e.NS))])
        e.now = lambda: T.replace(hour=16, minute=10)
        a.eod(e, self.db)
        rows = self.pnl_rows()
        self.assertEqual(len(rows), 1)
        self.assertEqual(json.loads(rows[0]['report_json']), worker)
        self.assertEqual(rows[0]['as_of'],
                         T.replace(hour=15, minute=35).isoformat())

    def test_realized_matches_worker_from_fills_ist_day(self):
        # Gross full-book realized from paper_fills on the IST
        # day, exactly engine.pnl(); capped+shadow closed-trade
        # net rows must not double count. Other namespace/day
        # excluded; UTC-evening fill counts on its IST day.
        day = str(T.date())  # 2026-11-09 IST
        def fill(ns, sid, side, realized, filled_at):
            self.db.batch([(
                'INSERT INTO paper_fills(namespace,signal_id,'
                'strategy,symbol,side,qty,price,quote_at,filled_at,'
                'reason,realized_pnl,cashflow)'
                ' VALUES(?,?,?,?,?,?,?,?,?,?,?,?)',
                (ns, sid, 1, 'ABC-EQ', side, 10, 100,
                 filled_at, filled_at, 'fixture', realized, 0))])
        fill(e.NS, 'b1', 'BUY', 0, day + 'T10:00:00+05:30')
        fill(e.NS, 's1', 'SELL', 250.5, day + 'T14:00:00+05:30')
        # 2026-11-08T19:00Z = 2026-11-09 00:30 IST
        fill(e.NS, 's2', 'SELL', 49.5, '2026-11-08T19:00:00+00:00')
        fill(e.NS, 's0', 'SELL', 999, '2026-11-07T10:00:00+05:30')
        fill('other_ns', 'sx', 'SELL', 777,
             day + 'T10:00:00+05:30')
        for book, net in (('capped', 20000), ('shadow', 18000)):
            self.db.batch([(
                'INSERT INTO paper_closed_trades(namespace,book,'
                'strategy,trade_id,net_pnl_paise,closed_at)'
                ' VALUES(?,?,?,?,?,?)',
                (e.NS, book, 1, 's1', net,
                 day + 'T14:00:00+05:30'))])
        e.now = lambda: T.replace(hour=16, minute=10)
        worker = e.pnl(self.db)['realized_on_closures_today_INR']
        self.assertEqual(worker, 300.0)
        a.eod(e, self.db)
        report = json.loads(self.pnl_rows()[0]['report_json'])
        self.assertEqual(
            report['realized_on_closures_today_INR'], worker)
        # Backfill dry-run and apply give the same value.
        self.db.batch([(
            'DELETE FROM paper_pnl WHERE namespace=? AND day=?',
            (e.NS, day))])
        dry = bf.backfill(self.db, e.NS, day, apply=False)
        self.assertEqual(
            dry['report']['realized_on_closures_today_INR'],
            worker)
        done = bf.backfill(self.db, e.NS, day, apply=True)
        self.assertEqual(
            done['report']['realized_on_closures_today_INR'],
            worker)
        report = json.loads(self.pnl_rows()[0]['report_json'])
        self.assertEqual(
            report['realized_on_closures_today_INR'], worker)

    def test_backfill_refuses_paper_v1_and_defaults_paper_v2(self):
        with self.assertRaises(ValueError):
            bf.backfill(self.db, 'paper_v1', '2026-12-31',
                        apply=True)
        import inspect
        src = inspect.getsource(bf.main)
        self.assertIn("default='paper_v2'", src)
        self.assertNotIn("default='paper_v1'", src)
