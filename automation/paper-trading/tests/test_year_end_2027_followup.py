"""W52 year-end 2027 follow-up tests (fix/year-end-2027-followup-w52).

VVS approved 18 Dec 2026: renew validity dates ONLY in the frozen
capital_policy.json and session_input_policy.json (zero rule/cap/
parameter changes; freeze_lock hashes refreshed by the existing
mechanism) and extend the server dashboard calendar into 2027
matching the provisional calendar on fix/year-end-2027-w52
(1f82940). Charge policy/rates are NOT touched here (that branch
owns them; duplicating them would conflict on merge).

session_input_policy version bumps v1 -> v2 because the policy is
stored immutably by version (session_inputs.init raises
immutable_input_policy_changed if the JSON under an existing
version changes); the same reason charge_policy bumped v2 -> v3.
capital_policy has no immutable store, so its version stays
freeze_capital_v2 and only valid_through + the lock digest move.

Every test here fails on origin/main (5967c75) behaviourally.
Read-only: no DB writes, no alerts.
"""
import json
import sys
import unittest
from datetime import date, time
from pathlib import Path

HERE = Path(__file__).resolve().parent
ROOT = HERE.parent
sys.path.insert(0, str(ROOT))

import capital  # noqa: E402
import engine  # noqa: E402
import session_inputs as si  # noqa: E402

REGULAR = (time(9, 15), time(15, 30))
OFFICIAL_2027_HOLIDAYS = (
    '2027-01-26', '2027-03-10', '2027-03-22', '2027-03-26',
    '2027-04-14', '2027-04-15', '2027-04-19', '2027-05-17',
    '2027-06-16', '2027-10-29',
)


class CapitalPolicyRenewalTests(unittest.TestCase):
    def test_valid_through_2027_version_and_caps_unchanged(self):
        policy = json.loads((ROOT / 'capital_policy.json').read_text())
        self.assertEqual(policy['valid_through'], '2027-12-31')
        self.assertEqual(policy['effective_from'], '2026-11-09')
        self.assertEqual(policy['version'], 'freeze_capital_v2')
        # Frozen capital: zero cap/parameter changes in this renewal.
        self.assertEqual(policy['master_capital_inr'], 3500000)
        self.assertEqual(policy['sleeve_capital_inr'], 500000)
        self.assertEqual(policy['strategy_count'], 7)
        self.assertEqual(policy['target_notional_inr'], 50000)
        self.assertEqual(policy['max_positions_per_sleeve'], 9)
        self.assertEqual(policy['max_strategies_per_isin'], 3)

    def test_freeze_lock_digests_match_files(self):
        lock = json.loads((ROOT / 'freeze_lock.json').read_text())
        self.assertEqual(lock['files'], capital.current_lock())
        self.assertEqual(lock['capital_policy_version'],
                         'freeze_capital_v2')
        capital.assert_freeze()  # engine start check, must not raise


class SessionInputRenewalTests(unittest.TestCase):
    def test_coverage_through_2027_rules_unchanged(self):
        policy = json.loads(
            (ROOT / 'session_input_policy.json').read_text())
        self.assertEqual(policy['coverage_through'], '2027-12-31')
        self.assertEqual(policy['coverage_from'], '2025-10-30')
        self.assertEqual(policy['version'], 'verified_live_inputs_v2')
        # Zero rule changes: the evidenced closed-date set is exactly
        # the v1 set (21 dates, none in 2027; adding provisional 2027
        # closures is a separate decision, not this renewal).
        self.assertEqual(len(policy['closed_dates']), 21)
        self.assertTrue(all(d < '2027-01-01'
                            for d in policy['closed_dates']))
        self.assertIn('2026-12-25', policy['closed_dates'])
        self.assertEqual(
            sorted(policy['special_sessions_preserved']),
            ['2026-02-01', '2026-11-08'])

    def test_init_survives_existing_v1_row_in_live_db(self):
        # The live DB already holds verified_live_inputs_v1 with the
        # old JSON. init must insert v2 alongside it, never raise
        # immutable_input_policy_changed (the v1-coverage-only edit
        # would raise here and stop the engine on deploy).
        old = dict(si.POLICY, version='verified_live_inputs_v1',
                   coverage_through='2026-12-31')
        store = {
            'verified_live_inputs_v1': json.dumps(
                old, sort_keys=True, separators=(',', ':')),
        }
        evidence = json.dumps(si.EVIDENCE, sort_keys=True,
                              separators=(',', ':'))

        class DB:
            def query(self, sql, args=()):
                if sql.startswith('INSERT OR IGNORE INTO '
                                   'paper_input_policies'):
                    store.setdefault(args[0], args[1])
                    return []
                if sql.startswith('SELECT policy_json'):
                    return [{'policy_json': store[args[0]]}]
                if sql.startswith('SELECT evidence_json'):
                    return [{'evidence_json': evidence}]
                return []

        si.init(DB())  # must not raise
        self.assertIn('verified_live_inputs_v2', store)


class OfficialCalendar2027Tests(unittest.TestCase):
    def test_config_calendar_matches_official_circular(self):
        self.assertEqual(engine.CFG['calendar_valid_from'],
                         '2026-11-01')
        self.assertEqual(engine.CFG['calendar_valid_through'],
                         '2027-12-31')
        for holiday in OFFICIAL_2027_HOLIDAYS:
            self.assertIn(holiday, engine.CFG['holidays'], holiday)
        self.assertEqual(
            engine.CFG['special_sessions']['2027-10-29'],
            ['14:20', '15:15'])
        # NSE/CMTR/78111: 2027-11-01 not a holiday, note official.
        self.assertNotIn('2027-11-01', engine.CFG['holidays'])
        self.assertEqual(engine.session(date(2027, 11, 1)), REGULAR)
        self.assertNotIn('PROVISIONAL',
                         engine.CFG['special_session_note'])
        self.assertIn('NSE/CMTR/78111',
                      engine.CFG['special_session_note'])

    def test_2027_sessions_resolve_and_2028_fails_closed(self):
        self.assertEqual(engine.session(date(2027, 1, 1)), REGULAR)
        self.assertEqual(engine.session(date(2027, 1, 26)), ())
        self.assertEqual(engine.session(date(2026, 12, 25)), ())
        self.assertIsNone(engine.session(date(2028, 1, 3)))
        self.assertEqual(engine.next_session(date(2026, 12, 31)),
                         date(2027, 1, 1))


if __name__ == '__main__':
    unittest.main()
