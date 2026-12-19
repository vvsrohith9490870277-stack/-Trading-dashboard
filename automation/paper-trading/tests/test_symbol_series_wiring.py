"""SM-3 (W53): D12 symbol_series wired into engine quote/entry paths.

RAYMOND-EQ (DB symbol) must be quoted as NSE:RAYMOND-BE on/after
2026-12-11 while the returned quote stays keyed by RAYMOND-EQ, so
held positions keep their mark/exit quote. HINDWAREAP-EQ (excluded)
and RAYMOND-EQ (BE series) must never fill as new BUYs; SELL exits
of existing positions stay allowed. Normal EQ symbols are untouched.
"""
import json
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e
import test_engine as fixtures

# Mon 2026-12-14: first full session week after the 2026-12-11
# D12 effective date. Thu 2026-12-10 is the day before it.
AFTER = datetime(2026, 12, 14, 10, 0, tzinfo=e.IST)
BEFORE = datetime(2026, 12, 10, 10, 0, tzinfo=e.IST)


def quote_row(wire_symbol, when, price=100.0):
    stamp = int((when - timedelta(seconds=5)).timestamp())
    return {'n': wire_symbol, 's': 'ok',
            'v': {'lp': price, 'ltt': stamp, 'open_price': price,
                  'high_price': price, 'low_price': price,
                  'ask': price + 0.1, 'bid': price - 0.1}}


class QuoteResolutionTests(unittest.TestCase):
    def api(self, handler):
        api = e.MarketData.__new__(e.MarketData)
        api.calls = []

        def get(route, params):
            api.calls.append((route, params))
            return handler(route, params)

        api.get = get
        return api

    def test_raymond_batch_quote_resolves_to_be_and_keys_by_db_symbol(self):
        def handler(route, params):
            self.assertEqual(route, 'quotes')
            return {'s': 'ok', 'd': [
                quote_row('NSE:RAYMOND-BE', AFTER, 210.0),
                quote_row('NSE:RELIANCE-EQ', AFTER, 1300.0),
                quote_row('NSE:HINDWAREAP-EQ', AFTER, 50.0)]}

        api = self.api(handler)
        with patch.object(e, 'now', return_value=AFTER), \
                patch.dict(e.MD, {'quotes_batch_first': True,
                                  'depth_when': []}):
            out = api.quotes(['RAYMOND-EQ', 'RELIANCE-EQ', 'HINDWAREAP-EQ'])
        # Wire request: RAYMOND in BE series, others unchanged.
        self.assertEqual(api.calls[0][1]['symbols'],
                         'NSE:RAYMOND-BE,NSE:RELIANCE-EQ,NSE:HINDWAREAP-EQ')
        # Response keyed by DB symbol, never by the BE wire symbol.
        self.assertEqual(sorted(out),
                         ['HINDWAREAP-EQ', 'RAYMOND-EQ', 'RELIANCE-EQ'])
        ray = out['RAYMOND-EQ']
        self.assertEqual(ray['symbol'], 'RAYMOND-EQ')
        self.assertEqual(ray['quote_symbol'], 'NSE:RAYMOND-BE')
        self.assertEqual(ray['price'], 210.0)
        self.assertTrue(e.valid_quote(ray, AFTER)[0])
        # Normal EQ symbol completely unaffected.
        rel = out['RELIANCE-EQ']
        self.assertEqual(rel['symbol'], 'RELIANCE-EQ')
        self.assertNotIn('quote_symbol', rel)
        self.assertEqual(rel['price'], 1300.0)

    def test_raymond_quote_unchanged_before_effective_date(self):
        def handler(route, params):
            return {'s': 'ok', 'd': [quote_row('NSE:RAYMOND-EQ', BEFORE)]}

        api = self.api(handler)
        with patch.object(e, 'now', return_value=BEFORE), \
                patch.dict(e.MD, {'quotes_batch_first': True,
                                  'depth_when': []}):
            out = api.quotes(['RAYMOND-EQ'])
        self.assertEqual(api.calls[0][1]['symbols'], 'NSE:RAYMOND-EQ')
        self.assertEqual(out['RAYMOND-EQ']['price'], 100.0)
        self.assertNotIn('quote_symbol', out['RAYMOND-EQ'])

    def test_raymond_depth_fallback_resolves_to_be(self):
        stamp = int((AFTER - timedelta(seconds=3)).timestamp())
        depth = {'ltp': 210.0, 'ltt': stamp, 'o': 208.0, 'h': 211.0,
                 'l': 207.0, 'upper_ckt': 230.0, 'lower_ckt': 190.0,
                 'bids': [{'price': 209.9}], 'ask': [{'price': 210.1}]}

        def handler(route, params):
            self.assertEqual(route, 'depth')
            return {'s': 'ok', 'd': {params['symbol']: depth}}

        api = self.api(handler)
        with patch.object(e, 'now', return_value=AFTER), \
                patch.dict(e.MD, {'quotes_batch_first': False}):
            out = api.quotes(['RAYMOND-EQ'])
        self.assertEqual(api.calls[0][1]['symbol'], 'NSE:RAYMOND-BE')
        ray = out['RAYMOND-EQ']
        self.assertEqual(ray['symbol'], 'RAYMOND-EQ')
        self.assertEqual(ray['quote_symbol'], 'NSE:RAYMOND-BE')
        self.assertEqual((ray['price'], ray['open']), (210.0, 208.0))
        self.assertEqual((ray['upper_band'], ray['lower_band']),
                         (230.0, 190.0))
        self.assertTrue(e.valid_quote(ray, AFTER)[0])

    def test_confirm_circuit_band_depth_resolves_to_be(self):
        stamp = int((AFTER - timedelta(seconds=3)).timestamp())
        depth = {'ltp': 210.0, 'ltt': stamp, 'upper_ckt': 230.0,
                 'lower_ckt': 190.0}

        def handler(route, params):
            return {'s': 'ok', 'd': {params['symbol']: depth}}

        api = self.api(handler)
        q = {'symbol': 'RAYMOND-EQ', 'price': 210.0, 'bid': 209.9,
             'ask': 0}
        with patch.object(e, 'now', return_value=AFTER):
            e._confirm_circuit_band(api, 'RAYMOND-EQ', q)
        self.assertEqual(api.calls[0][1]['symbol'], 'NSE:RAYMOND-BE')
        self.assertEqual((q['upper_band'], q['lower_band']),
                         (230.0, 190.0))


class EntryGuardTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp
    seed_adv = fixtures.PaperTests.seed_adv
    signal = fixtures.PaperTests.signal

    def quote_at(self, symbol, when, price=100.0):
        return {'symbol': symbol, 'price': price,
                'quote_at': when.isoformat(), 'provider_status': 'ok'}

    def decision(self, signal_id):
        rows = self.db.query(
            'SELECT cause,rule,payload_json FROM paper_decisions '
            'WHERE namespace=? AND correlation_id=?',
            (e.NS, signal_id))
        self.assertEqual(len(rows), 1)
        return rows[0]

    def assert_blocked_buy(self, symbol, cause, reason_text):
        buy = self.signal(symbol=symbol, eligible='2026-12-14')
        r = e.fill(self.db, buy, self.quote_at(symbol, AFTER), AFTER)
        self.assertFalse(r['filled'])
        self.assertEqual(r['reason'], cause)
        self.assertFalse(self.db.query(
            'SELECT * FROM paper_fills WHERE namespace=? AND symbol=?',
            (e.NS, symbol)))
        self.assertEqual(self.db.query(
            'SELECT status FROM paper_signals WHERE namespace=? AND id=?',
            (e.NS, buy['id']))[0]['status'], 'pending')
        decision = self.decision(buy['id'])
        self.assertEqual(decision['cause'], cause)
        self.assertEqual(decision['rule'],
                         'd12_symbol_series_blocks_new_entries')
        self.assertIn(reason_text,
                      json.loads(decision['payload_json'])['d12_reason'])

    def test_hindwareap_buy_blocked_after_exclusion(self):
        self.assert_blocked_buy('HINDWAREAP-EQ', 'SYMBOL_EXCLUDED_D12',
                                'HINDWAREAP excluded')

    def test_raymond_buy_blocked_while_in_be_series(self):
        self.assert_blocked_buy('RAYMOND-EQ',
                                'SYMBOL_SERIES_ENTRY_BLOCKED_D12', 'BE')

    def test_exits_still_allowed_for_blocked_symbols(self):
        # Buy both before the D12 effective date (fixture day
        # 2026-11-09), then exit after it: SELLs skip the D12 guard.
        for strategy, symbol in ((1, 'HINDWAREAP-EQ'),
                                 (2, 'RAYMOND-EQ')):
            buy = self.signal(symbol=symbol, strategy=strategy)
            r = e.fill(self.db, buy,
                       self.quote_at(symbol, fixtures.T), fixtures.T)
            self.assertTrue(r['filled'], (symbol, r))
        for strategy, symbol in ((1, 'HINDWAREAP-EQ'),
                                 (2, 'RAYMOND-EQ')):
            sell = self.signal('SELL', symbol=symbol, strategy=strategy,
                               eligible='2026-12-14')
            r = e.fill(self.db, sell,
                       self.quote_at(symbol, AFTER, 110.0), AFTER)
            self.assertTrue(r['filled'], (symbol, r))
        self.assertEqual(self.db.positions(), [])

    def test_normal_eq_buy_unaffected_after_effective_date(self):
        buy = self.signal(symbol='RELIANCE-EQ', eligible='2026-12-14')
        # signal() seeds November ADV rows; replace them with history
        # up to the December session so the lagged ADV floor reads
        # the same shape as the November fixture.
        self.db.batch([('DELETE FROM daily_ohlcv WHERE symbol=?',
                        ('RELIANCE-EQ',))])
        self.db.batch([(
            'INSERT INTO daily_ohlcv(symbol,trade_date,close,turnover) '
            'VALUES(?,?,?,?)',
            ('RELIANCE-EQ',
             (AFTER.date() - timedelta(days=i)).isoformat(),
             100, 200000000)) for i in range(1, 41)])
        r = e.fill(self.db, buy, self.quote_at('RELIANCE-EQ', AFTER),
                   AFTER)
        self.assertTrue(r['filled'], r)
        self.assertEqual(len(self.db.positions()), 1)


if __name__ == '__main__':
    unittest.main()
