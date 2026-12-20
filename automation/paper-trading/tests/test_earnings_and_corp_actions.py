"""SM-5 (W53): earnings-week guard + corporate-action jump guard.

Local SQLite fixtures and injected fetchers only: no network, no Turso.
Ratio convention under test: ratio_num/ratio_den = shares after per share
before, so a 1->2 split and a 1:1 bonus are both 2/1.
"""
import sqlite3
import sys
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import corp_actions as ca
import earnings_calendar as ec

AS_OF = '2026-12-21'  # Monday
FRESH = '2026-12-20T18:00:00+05:30'


def conn_with_earnings(rows, fetched_at=FRESH):
    conn = sqlite3.connect(':memory:')
    ec.ensure_earnings_cache(conn)
    conn.executemany(
        'INSERT INTO earnings_calendar_cache VALUES(?,?,?,?)',
        [(s, d, 'test', fetched_at) for s, d in rows])
    conn.commit()
    return conn


class EarningsWindowTests(unittest.TestCase):
    def test_results_within_5_days_blocks(self):
        conn = conn_with_earnings([('RELIANCE', '2026-12-24')])
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)
        self.assertTrue(verdict['blocked'])
        self.assertEqual(verdict['results_date'], '2026-12-24')
        self.assertFalse(verdict['cache_stale'])

    def test_results_yesterday_still_blocks(self):
        conn = conn_with_earnings([('RELIANCE', '2026-12-20')])
        self.assertTrue(
            ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)['blocked'])

    def test_results_10_days_away_allows(self):
        conn = conn_with_earnings([('RELIANCE', '2026-12-31')])
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)
        self.assertFalse(verdict['blocked'])
        self.assertIsNone(verdict['results_date'])

    def test_fresh_cache_no_row_for_symbol_allows(self):
        conn = conn_with_earnings([('TCS', '2026-12-24')])
        self.assertFalse(
            ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)['blocked'])

    def test_empty_cache_fails_closed_by_default(self):
        conn = sqlite3.connect(':memory:')
        ec.ensure_earnings_cache(conn)
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)
        self.assertTrue(verdict['blocked'])
        self.assertTrue(verdict['cache_stale'])

    def test_missing_cache_table_fails_closed(self):
        conn = sqlite3.connect(':memory:')
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)
        self.assertTrue(verdict['blocked'])
        self.assertTrue(verdict['cache_stale'])

    def test_stale_cache_fails_closed_unless_allow_stale(self):
        conn = conn_with_earnings([('TCS', '2027-01-15')],
                                  fetched_at='2026-12-01T18:00:00+05:30')
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)
        self.assertTrue(verdict['blocked'])
        self.assertTrue(verdict['cache_stale'])
        allowed = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF,
                                           allow_stale=True)
        self.assertFalse(allowed['blocked'])
        self.assertTrue(allowed['cache_stale'])

    def test_known_earnings_block_even_when_stale_allowed(self):
        conn = conn_with_earnings([('RELIANCE', '2026-12-23')],
                                  fetched_at='2026-12-01T18:00:00+05:30')
        verdict = ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF,
                                           allow_stale=True)
        self.assertTrue(verdict['blocked'])
        self.assertEqual(verdict['results_date'], '2026-12-23')


class EarningsRefreshTests(unittest.TestCase):
    def test_mock_nse_json_parsing_skips_malformed_rows(self):
        payload = {'data': [
            {'symbol': 'RELIANCE', 'meetingDate': '24-Dec-2026',
             'purpose': 'Financial Results'},
            {'symbol': 'TCS', 'meetingDate': '2026-12-28',
             'purpose': 'Quarterly Results and Dividend'},
            {'symbol': '', 'meetingDate': '2026-12-24'},          # malformed
            {'symbol': 'INFY', 'meetingDate': 'not-a-date'},      # malformed
            {'symbol': 'SBIN', 'meetingDate': '2026-12-24',
             'purpose': 'Fund Raising'},                          # not results
            'garbage-row',                                        # malformed
            {'symbol': 'WIPRO', 'meetingDate': '2026-12-24',
             'purpose': 'Financial Results'},                     # out of universe
        ]}
        conn = sqlite3.connect(':memory:')
        summary = ec.refresh_earnings_calendar(
            conn, ['RELIANCE', 'TCS', 'INFY', 'SBIN'],
            fetcher=lambda symbols, timeout: payload,
            fetched_at=FRESH)
        self.assertTrue(summary['ok'])
        self.assertEqual(summary['inserted'], 2)
        self.assertEqual(summary['skipped'], 5)
        self.assertTrue(
            ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)['blocked'])

    def test_csv_fallback_import(self):
        conn = sqlite3.connect(':memory:')
        summary = ec.refresh_earnings_calendar(
            conn, ['RELIANCE'],
            fetcher=lambda symbols, timeout:
                'symbol,results_date\nRELIANCE,2026-12-25\nBAD,\n',
            fetched_at=FRESH)
        self.assertTrue(summary['ok'])
        self.assertEqual(summary['inserted'], 1)
        self.assertEqual(summary['source'], 'csv')

    def test_no_fetcher_makes_no_network_call_and_stays_fail_closed(self):
        conn = sqlite3.connect(':memory:')
        summary = ec.refresh_earnings_calendar(conn, ['RELIANCE'])
        self.assertFalse(summary['ok'])
        self.assertEqual(summary['reason'], 'no_fetcher_configured')
        self.assertTrue(
            ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)['blocked'])

    def test_fetcher_failure_writes_nothing(self):
        conn = sqlite3.connect(':memory:')

        def boom(symbols, timeout):
            raise TimeoutError('feed down')

        summary = ec.refresh_earnings_calendar(conn, ['RELIANCE'],
                                               fetcher=boom)
        self.assertFalse(summary['ok'])
        self.assertIn('fetcher_failed', summary['reason'])
        self.assertTrue(
            ec.is_in_earnings_window(conn, 'RELIANCE', AS_OF)['blocked'])


class CorpActionJumpTests(unittest.TestCase):
    SPLIT_1_TO_2 = {'action_type': 'SPLIT', 'ratio_num': 2, 'ratio_den': 1}
    BONUS_1_TO_1 = {'action_type': 'BONUS', 'ratio_num': 2, 'ratio_den': 1}

    def test_split_jump_detected_and_reference_adjusted(self):
        verdict = ca.detect_unadjusted_price_jump(1000.0, 505.0,
                                                  self.SPLIT_1_TO_2)
        self.assertTrue(verdict['is_corp_action_jump'])
        self.assertEqual(verdict['adjusted_reference_price'], 500.0)

    def test_bonus_jump_detected(self):
        verdict = ca.detect_unadjusted_price_jump(600.0, 298.0,
                                                  self.BONUS_1_TO_1)
        self.assertTrue(verdict['is_corp_action_jump'])
        self.assertEqual(verdict['adjusted_reference_price'], 300.0)

    def test_small_ratio_match_below_25pct_drop_detected(self):
        # 5 shares after per 4 before: -20% step, only the ratio match flags it.
        action = {'action_type': 'BONUS', 'ratio_num': 5, 'ratio_den': 4}
        verdict = ca.detect_unadjusted_price_jump(1000.0, 805.0, action)
        self.assertTrue(verdict['is_corp_action_jump'])

    def test_unexplained_drop_over_25pct_flagged_without_record(self):
        verdict = ca.detect_unadjusted_price_jump(1000.0, 700.0)
        self.assertTrue(verdict['is_corp_action_jump'])
        self.assertEqual(verdict['adjusted_reference_price'], 700.0)

    def test_ordinary_8pct_gap_down_not_flagged(self):
        verdict = ca.detect_unadjusted_price_jump(1000.0, 920.0)
        self.assertFalse(verdict['is_corp_action_jump'])
        self.assertEqual(verdict['adjusted_reference_price'], 1000.0)
        # Nor when an unrelated action record exists but does not match.
        verdict = ca.detect_unadjusted_price_jump(1000.0, 920.0,
                                                  self.SPLIT_1_TO_2)
        self.assertFalse(verdict['is_corp_action_jump'])

    def test_large_dividend_step_detected(self):
        action = {'action_type': 'DIVIDEND', 'dividend_inr': 80.0}
        verdict = ca.detect_unadjusted_price_jump(1000.0, 922.0, action)
        self.assertTrue(verdict['is_corp_action_jump'])
        self.assertEqual(verdict['adjusted_reference_price'], 920.0)

    def test_invalid_prices_not_flagged(self):
        self.assertFalse(
            ca.detect_unadjusted_price_jump(0, 100)['is_corp_action_jump'])
        self.assertFalse(
            ca.detect_unadjusted_price_jump(None, 100)['is_corp_action_jump'])


class CorpActionAdjustTests(unittest.TestCase):
    def test_split_stop_and_qty(self):
        stop, qty = ca.adjust_stop_for_corp_action(
            900.0, 10, {'action_type': 'SPLIT', 'ratio_num': 2,
                        'ratio_den': 1})
        self.assertEqual((stop, qty), (450.0, 20))

    def test_bonus_stop_and_qty_fraction_floors(self):
        stop, qty = ca.adjust_stop_for_corp_action(
            900.0, 7, {'action_type': 'BONUS', 'ratio_num': 3,
                       'ratio_den': 2})
        self.assertEqual(stop, 600.0)
        self.assertEqual(qty, 10)  # floor(7 * 1.5)

    def test_dividend_stop_reduced_qty_unchanged(self):
        stop, qty = ca.adjust_stop_for_corp_action(
            900.0, 10, {'action_type': 'DIVIDEND', 'dividend_inr': 25.0})
        self.assertEqual((stop, qty), (875.0, 10))

    def test_rights_and_missing_action_unchanged(self):
        self.assertEqual(
            ca.adjust_stop_for_corp_action(900.0, 10,
                                           {'action_type': 'RIGHTS'}),
            (900.0, 10))
        self.assertEqual(ca.adjust_stop_for_corp_action(900.0, 10, None),
                         (900.0, 10))

    def test_cache_round_trip_and_bad_type_rejected(self):
        conn = sqlite3.connect(':memory:')
        ca.upsert_corp_action(conn, 'reliance', '2026-12-22', 'SPLIT',
                              ratio_num=2, ratio_den=1, fetched_at=FRESH)
        rows = ca.get_corp_actions(conn, 'RELIANCE', '2026-12-22')
        self.assertEqual(len(rows), 1)
        self.assertEqual(rows[0]['ratio_num'], 2)
        with self.assertRaises(ValueError):
            ca.upsert_corp_action(conn, 'RELIANCE', '2026-12-22', 'MERGER')


if __name__ == '__main__':
    unittest.main()
