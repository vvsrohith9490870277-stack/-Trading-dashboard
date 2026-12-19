"""D12 Option A symbol/series override tests (N1, W52).

HINDWAREAP excluded effective 2026-12-11 (suspended/delisted);
RAYMOND quote symbol NSE:RAYMOND-EQ -> NSE:RAYMOND-BE effective
2026-12-11, new entries blocked while in BE series, existing
position exits/valuation still allowed. Pure functions: no DB,
no network.
"""
import sys
import unittest
from datetime import date
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

import symbol_series as ss

BEFORE = '2026-12-10'
ON = '2026-12-11'
AFTER = '2026-12-18'


class TestHindwareapExclusion(unittest.TestCase):
    def test_not_excluded_before_effective_date(self):
        excluded, _ = ss.is_excluded('HINDWAREAP', BEFORE)
        self.assertFalse(excluded)

    def test_excluded_on_effective_date(self):
        excluded, reason = ss.is_excluded('HINDWAREAP', ON)
        self.assertTrue(excluded)
        self.assertIn('HINDWAREAP', reason)
        self.assertIn('2026-12-11', reason)

    def test_excluded_after_effective_date_all_symbol_forms(self):
        for symbol in ('HINDWAREAP', 'NSE:HINDWAREAP-EQ', 'hindwareap'):
            excluded, _ = ss.is_excluded(symbol, AFTER)
            self.assertTrue(excluded, symbol)

    def test_excluded_symbol_new_entry_blocked(self):
        blocked, reason = ss.is_new_entry_blocked('HINDWAREAP', AFTER)
        self.assertTrue(blocked)
        self.assertIn('HINDWAREAP', reason)

    def test_excluded_symbol_entry_allowed_before(self):
        blocked, _ = ss.is_new_entry_blocked('HINDWAREAP', BEFORE)
        self.assertFalse(blocked)


class TestRaymondBeSeries(unittest.TestCase):
    def test_quote_symbol_unchanged_before_effective_date(self):
        self.assertEqual(ss.resolve_quote_symbol('NSE:RAYMOND-EQ', BEFORE),
                         'NSE:RAYMOND-EQ')
        self.assertEqual(ss.resolve_quote_symbol('RAYMOND', BEFORE),
                         'RAYMOND')

    def test_quote_symbol_maps_to_be_on_and_after(self):
        for day in (ON, AFTER):
            self.assertEqual(
                ss.resolve_quote_symbol('NSE:RAYMOND-EQ', day),
                'NSE:RAYMOND-BE')
            self.assertEqual(ss.resolve_quote_symbol('RAYMOND', day),
                             'NSE:RAYMOND-BE')
            self.assertEqual(
                ss.resolve_quote_symbol('NSE:RAYMOND-BE', day),
                'NSE:RAYMOND-BE')

    def test_new_entry_blocked_while_in_be(self):
        blocked, reason = ss.is_new_entry_blocked('RAYMOND', AFTER)
        self.assertTrue(blocked)
        self.assertIn('BE', reason)
        blocked, _ = ss.is_new_entry_blocked('NSE:RAYMOND-EQ', ON)
        self.assertTrue(blocked)

    def test_new_entry_allowed_before_be(self):
        blocked, _ = ss.is_new_entry_blocked('RAYMOND', BEFORE)
        self.assertFalse(blocked)

    def test_exit_and_valuation_still_permitted(self):
        # Not excluded, and the quote symbol still resolves, so an
        # existing position can be valued and exited.
        excluded, _ = ss.is_excluded('RAYMOND', AFTER)
        self.assertFalse(excluded)
        self.assertEqual(ss.resolve_quote_symbol('RAYMOND', AFTER),
                         'NSE:RAYMOND-BE')


class TestNormalSymbolsUntouched(unittest.TestCase):
    def test_normal_eq_symbol(self):
        for day in (BEFORE, ON, AFTER):
            self.assertEqual(
                ss.resolve_quote_symbol('NSE:RELIANCE-EQ', day),
                'NSE:RELIANCE-EQ')
            self.assertFalse(ss.is_excluded('RELIANCE', day)[0])
            self.assertFalse(ss.is_new_entry_blocked('RELIANCE', day)[0])

    def test_hyphenated_symbol_base_not_mangled(self):
        self.assertEqual(
            ss.resolve_quote_symbol('NSE:BAJAJ-AUTO-EQ', AFTER),
            'NSE:BAJAJ-AUTO-EQ')
        self.assertFalse(ss.is_excluded('BAJAJ-AUTO', AFTER)[0])


class TestDateHandling(unittest.TestCase):
    def test_date_object_accepted(self):
        self.assertTrue(ss.is_excluded('HINDWAREAP', date(2026, 12, 11))[0])
        self.assertFalse(ss.is_excluded('HINDWAREAP', date(2026, 12, 10))[0])

    def test_malformed_date_fails_closed(self):
        for bad in ('11-12-2026', 'not-a-date', '', None, 20261211):
            self.assertTrue(ss.is_excluded('RELIANCE', bad)[0], repr(bad))
            self.assertTrue(
                ss.is_new_entry_blocked('RELIANCE', bad)[0], repr(bad))
            # Quote resolution never invents a mapping on a bad date.
            self.assertEqual(
                ss.resolve_quote_symbol('NSE:RAYMOND-EQ', bad),
                'NSE:RAYMOND-EQ', repr(bad))

    def test_empty_symbol_fails_closed(self):
        for bad in ('', None, '   '):
            self.assertTrue(ss.is_excluded(bad, AFTER)[0], repr(bad))
            self.assertTrue(ss.is_new_entry_blocked(bad, AFTER)[0],
                            repr(bad))


if __name__ == '__main__':
    unittest.main()
