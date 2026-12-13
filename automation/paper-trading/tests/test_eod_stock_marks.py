"""Per-stock EOD mark snapshot (feat/eod-stock-marks-snapshot).

Every paper_eod snapshot must store, per open position, the exact mark price,
quantity, entry price and unrealized P&L in mark_observations, alongside the
original strategy/symbol/mark_at/source keys. Missing marks stay None, never
a guessed price. The 18:00 official-close revaluation (revalue_eod) must
persist the Bhavcopy close values with source NSE_BHAVCOPY_UDIFF.

Local SQLite test DB only: no Turso, no NSE download, no credentials.
"""
import json
import sys
import unittest
from decimal import Decimal
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import automation as a
import test_engine as fixtures

T = fixtures.T
EXPECTED_KEYS = {
    'strategy', 'symbol', 'mark_at', 'source',
    'qty', 'entry_at', 'entry_price', 'entry_paise',
    'mark_price', 'mark_paise', 'unrealized_paise',
}
UNAVAILABLE = {'status': 'unavailable', 'reason': 'official_close_http_404',
               'closes': {}, 'source': None}


class EodStockMarksTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    def setUp(self):
        fixtures.PaperTests.setUp(self)

    seed_adv = fixtures.PaperTests.seed_adv
    signal = fixtures.PaperTests.signal
    quote = fixtures.PaperTests.quote

    def _fill(self, strategy=1):
        buy = e.fill(self.db, self.signal(strategy=strategy), self.quote(100), T)
        self.assertTrue(buy['filled'], buy)
        return buy

    def _position(self, strategy=1):
        rows = self.db.query(
            'SELECT * FROM paper_positions WHERE namespace=? AND strategy=?',
            (e.NS, strategy))
        self.assertEqual(len(rows), 1)
        return rows[0]

    def _set_mark(self, price, at, strategy=1):
        self.db.batch([(
            'UPDATE paper_positions SET mark_price=?,mark_at=? '
            'WHERE namespace=? AND strategy=?',
            (price, at, e.NS, strategy))])

    def _stored_report(self):
        rows = self.db.query(
            'SELECT report_json FROM paper_eod WHERE namespace=? AND day=?',
            (e.NS, str(T.date())))
        self.assertEqual(len(rows), 1)
        return json.loads(rows[0]['report_json'])

    def test_normal_eod_snapshot_stores_per_stock_marks_and_reconciles(self):
        self._fill()
        pos = self._position()
        # Fresh near-close live mark (15:29 IST, inside the 300s window),
        # so the 16:10 EOD keeps live marks and applies no official overlay.
        mark_at = T.replace(hour=15, minute=29).isoformat()
        self._set_mark(110.50, mark_at)
        e.now = lambda: T.replace(hour=16, minute=10)
        r = a.eod(e, self.db)
        self.assertFalse(r['official_close'])
        self.assertEqual(r['missing_marks'], [])
        obs = r['mark_observations']
        self.assertEqual(len(obs), 1)
        o = obs[0]
        self.assertEqual(set(o), EXPECTED_KEYS)
        self.assertEqual(o['strategy'], pos['strategy'])
        self.assertEqual(o['symbol'], 'RELIANCE-EQ')
        self.assertEqual(o['mark_at'], mark_at)
        self.assertIn('FYERS_QUOTES', o['source'])
        self.assertEqual(o['qty'], pos['qty'])
        self.assertEqual(o['entry_at'], pos['entry_at'])
        self.assertEqual(o['entry_price'], pos['entry_price'])
        self.assertEqual(o['entry_paise'], a.cents(pos['entry_price']))
        self.assertEqual(o['mark_price'], 110.50)
        self.assertEqual(o['mark_paise'], 11050)
        self.assertEqual(o['unrealized_paise'],
                         (11050 - a.cents(pos['entry_price'])) * pos['qty'])
        self.assertEqual(sum(x['unrealized_paise'] for x in obs),
                         r['gross_unrealized_paise'])
        # The persisted paper_eod snapshot carries the same per-stock marks.
        stored = self._stored_report()
        self.assertEqual(stored['mark_observations'], obs)
        self.assertEqual(
            sum(x['unrealized_paise'] for x in stored['mark_observations']),
            stored['gross_unrealized_paise'])

    def test_missing_mark_stores_none_never_a_guess(self):
        self._fill()
        pos = self._position()
        self._set_mark(None, None)
        e.now = lambda: T.replace(hour=16, minute=10)
        with patch.object(a.oc, 'closes_for', return_value=dict(UNAVAILABLE)):
            r = a.eod(e, self.db)
        self.assertEqual(r['missing_marks'], ['RELIANCE-EQ'])
        self.assertIsNone(r['gross_unrealized_paise'])
        o = r['mark_observations'][0]
        self.assertEqual(set(o), EXPECTED_KEYS)
        self.assertIsNone(o['mark_price'])
        self.assertIsNone(o['mark_paise'])
        self.assertIsNone(o['unrealized_paise'])
        # Entry facts are still recorded exactly; nothing is estimated.
        self.assertEqual(o['qty'], pos['qty'])
        self.assertEqual(o['entry_at'], pos['entry_at'])
        self.assertEqual(o['entry_price'], pos['entry_price'])
        self.assertEqual(o['entry_paise'], a.cents(pos['entry_price']))
        stored = self._stored_report()
        self.assertIsNone(stored['mark_observations'][0]['mark_price'])
        self.assertIsNone(stored['mark_observations'][0]['mark_paise'])
        self.assertIsNone(stored['mark_observations'][0]['unrealized_paise'])

    def test_revalue_eod_persists_official_close_marks(self):
        self._fill()
        pos = self._position()
        # 16:10 EOD with a stale mark and no Bhavcopy: incomplete snapshot.
        e.now = lambda: T.replace(hour=16, minute=10)
        with patch.object(a.oc, 'closes_for', return_value=dict(UNAVAILABLE)):
            r = a.eod(e, self.db)
        self.assertFalse(r['closing_valuation_complete'])
        # 18:00 revaluation from the official NSE close.
        e.now = lambda: T.replace(hour=18, minute=0)

        def fetch(e_, d, symbols):
            self.assertEqual(symbols, ['RELIANCE-EQ'])
            return {'status': 'ok',
                    'closes': {'RELIANCE-EQ': Decimal('112.25')},
                    'source': 'NSE_BHAVCOPY_UDIFF', 'reason': None}

        out = a.revalue_eod(e, self.db, str(T.date()), fetch=fetch)
        self.assertEqual(out['status'], 'written', out)
        stored = self._stored_report()
        self.assertTrue(stored['official_close'])
        self.assertEqual(stored['missing_marks'], [])
        o = stored['mark_observations'][0]
        self.assertEqual(set(o), EXPECTED_KEYS)
        self.assertEqual(o['source'], 'NSE_BHAVCOPY_UDIFF')
        self.assertEqual(o['mark_price'], 112.25)
        self.assertEqual(o['mark_paise'], 11225)
        self.assertEqual(o['qty'], pos['qty'])
        self.assertEqual(o['entry_at'], pos['entry_at'])
        self.assertEqual(o['entry_price'], pos['entry_price'])
        self.assertEqual(o['entry_paise'], a.cents(pos['entry_price']))
        self.assertEqual(o['unrealized_paise'],
                         (11225 - a.cents(pos['entry_price'])) * pos['qty'])
        self.assertEqual(
            sum(x['unrealized_paise'] for x in stored['mark_observations']),
            stored['gross_unrealized_paise'])

    def test_multi_position_unrealized_sum_reconciles(self):
        # Two strategies on one symbol: one winner, one loser.
        self._fill(strategy=1)
        self._fill(strategy=2)
        mark_at = T.replace(hour=15, minute=29).isoformat()
        self._set_mark(110.50, mark_at, strategy=1)
        self._set_mark(95.25, mark_at, strategy=2)
        e.now = lambda: T.replace(hour=16, minute=10)
        r = a.finance(e, self.db)
        self.assertEqual(r['missing_marks'], [])
        self.assertEqual(len(r['mark_observations']), 2)
        for o in r['mark_observations']:
            self.assertEqual(set(o), EXPECTED_KEYS)
            self.assertEqual(o['unrealized_paise'],
                             (o['mark_paise'] - o['entry_paise']) * o['qty'])
        self.assertEqual(
            sum(x['unrealized_paise'] for x in r['mark_observations']),
            r['gross_unrealized_paise'])


if __name__ == '__main__':
    unittest.main()
