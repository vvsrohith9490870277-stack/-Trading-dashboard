"""B07: pending signal passed over in monitor with no skip record.

Monitor loop `if key in used: continue` (engine.py) silently
drops a second pending signal for a strategy+symbol that filled
earlier in the same poll: it stays pending, no paper_decisions
SKIP row, so GOKEX/M&M-style pending signals have no recorded
reason. Fix: one SKIP decision per passed-over signal per
session (same pattern as _note_full_sleeve), also for sticky
session skips. Fixtures only.
"""
import sys, unittest
from pathlib import Path
sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import test_engine as fixtures
T = fixtures.T


class B07PendingSkipRecord(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    def setUp(self):
        fixtures.PaperTests.setUp(self)
        e._SESSION_SKIPS.clear()
        e._FULL_SLEEVES.clear()
        e._FULL_NOTED.clear()
        if hasattr(e, '_PASS_NOTED'):
            e._PASS_NOTED.clear()

    signal = fixtures.PaperTests.signal
    seed_adv = fixtures.PaperTests.seed_adv

    def decisions(self, signal_id):
        return self.db.query(
            'SELECT decision_type,cause FROM paper_decisions'
            ' WHERE namespace=? AND signal_id=?', (e.NS, signal_id))

    def test_duplicate_pending_gets_skip_record(self):
        first = self.signal(symbol='GOKEX-EQ', strategy=1)
        second = self.signal(symbol='GOKEX-EQ', strategy=1)

        class Feed:
            def quotes(_, requested):
                return {sym: {'symbol': sym, 'price': 100,
                              'quote_at': T.isoformat(),
                              'provider_status': 'ok'}
                        for sym in requested}
        report = e.monitor(self.db, Feed())
        self.assertEqual(report['fills'], 1)
        pending = [s for s in (first, second) if self.db.query(
            'SELECT status FROM paper_signals WHERE namespace=?'
            ' AND id=?', (e.NS, s['id']))[0]['status'] == 'pending']
        self.assertEqual(len(pending), 1)
        rows = self.decisions(pending[0]['id'])
        self.assertTrue(
            any(r['decision_type'] == 'SKIP' for r in rows),
            'passed-over pending signal has no SKIP record: %r'
            % (rows,))


if __name__ == '__main__':
    unittest.main()
