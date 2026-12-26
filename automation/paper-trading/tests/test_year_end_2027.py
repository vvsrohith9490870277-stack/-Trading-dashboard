"""WP-2 year-end 2027 renewal tests (fix/year-end-2027-w51).

VVS approved 16 Dec 2026: ship the provisional 2027 NSE calendar
(official circular unpublished then; disputed Holi/Muharram/
Balipratipada dates corrected by a follow-up edit) and edit the
frozen calendar/charge files as planned in
wp2-year-end-renewal-prep-2026-12-16.md. Charge rates unchanged
(rechecked vs FYERS 16 Dec 2026); validity/version bump only.

Every test here fails on origin/main behaviourally (2027 sessions
unverified/None, calendar_expiry findings firing, old policy
version), using only APIs that exist on main. Read-only: no DB,
no writes, no alerts.
"""
import json
import sys
import unittest
from datetime import date, datetime, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import capital  # noqa: E402
import engine  # noqa: E402
import support_agent as sa  # noqa: E402

REGULAR = (time(9, 15), time(15, 30))


class Calendar2027Tests(unittest.TestCase):
    def test_2027_new_year_and_first_monday_are_regular(self):
        # 1 Jan 2027 is a Friday and not an NSE holiday.
        self.assertEqual(engine.session(date(2027, 1, 1)), REGULAR)
        self.assertEqual(engine.session(date(2027, 1, 4)), REGULAR)

    def test_2027_republic_day_is_holiday(self):
        self.assertEqual(engine.session(date(2027, 1, 26)), ())

    def test_2026_christmas_still_holiday(self):
        # Window keeps valid_from 2026-11-01 so a deploy any day
        # before 31 Dec 2026 covers both years with no gap.
        self.assertEqual(engine.session(date(2026, 12, 25)), ())

    def test_next_session_across_year_end(self):
        self.assertEqual(engine.next_session(date(2026, 12, 31)),
                         date(2027, 1, 1))

    def test_calendar_valid_through_2027(self):
        self.assertEqual(engine.CFG['calendar_valid_from'], '2026-11-01')
        self.assertEqual(engine.CFG['calendar_valid_through'],
                         '2027-12-31')
        for holiday in ('2027-01-26', '2027-03-10', '2027-03-22',
                        '2027-03-26', '2027-04-14', '2027-04-15',
                        '2027-04-19', '2027-05-17', '2027-06-16',
                        '2027-10-29'):
            self.assertIn(holiday, engine.CFG['holidays'], holiday)
        # Official circular NSE/CMTR/78111: Balipratipada
        # 2027-11-01 (Monday) is NOT a holiday; regular session.
        self.assertNotIn('2027-11-01', engine.CFG['holidays'])
        self.assertEqual(engine.session(date(2027, 11, 1)), REGULAR)
        self.assertIn('CMTR78111',
                      ' '.join(engine.CFG['calendar_sources']))
        self.assertNotIn('PROVISIONAL',
                         engine.CFG['special_session_note'])


class ChargePolicy2027Tests(unittest.TestCase):
    def test_policy_version_and_validity_bumped_rates_unchanged(self):
        policy = json.loads((ROOT / 'charge_policy.json').read_text())
        rates = json.loads((ROOT / 'charge_rates.json').read_text())
        self.assertEqual(
            policy['version'],
            'FYERS_STANDARD_NSE_DELIVERY_ESTIMATE_2026_12_16_v3')
        # effective_from stays 2026-11-07: db.mjs refuses fills
        # outside [effective_from, valid_through], so a 2027 start
        # would expire Dec 2026 fills on deploy (gate loop 1).
        self.assertEqual(policy['effective_from'], '2026-11-07')
        self.assertEqual(policy['valid_through'], '2027-12-31')
        self.assertEqual(rates['charge_policy_version'],
                         policy['version'])
        # Numeric fractions identical to the v2 policy (rates were
        # rechecked unchanged vs FYERS on 16 Dec 2026).
        self.assertEqual(rates['brokerage'],
                         {'num': 3, 'den': 1000, 'cap_paise': 2000,
                          'source_text':
                          'min(20 INR,0.3% per executed order)'})
        self.assertEqual(rates['exchange']['num'], 30699)
        self.assertEqual(rates['exchange']['den'], 1000000000)
        self.assertEqual(rates['stt']['num'], 1)
        self.assertEqual(rates['stt']['den'], 1000)
        self.assertEqual(rates['dp']['charge_paise'], 1250)

    def test_freeze_lock_digests_match_files(self):
        lock = json.loads((ROOT / 'freeze_lock.json').read_text())
        self.assertEqual(lock['files'], capital.current_lock())
        capital.assert_freeze()  # engine start check, must not raise


class CalendarExpiryWarningTests(unittest.TestCase):
    def test_i13_warning_clears_in_dec_2026(self):
        # Real config + real charge_policy.json: neither item may
        # warn once both valid_through dates reach 2027-12-31.
        now = datetime(2026, 12, 20, 10, 30, tzinfo=sa.IST)
        findings = sa._detect_calendar_expiry(
            dict(engine.CFG), '2026-12-20', now)
        self.assertEqual(findings, [])


if __name__ == '__main__':
    unittest.main()
