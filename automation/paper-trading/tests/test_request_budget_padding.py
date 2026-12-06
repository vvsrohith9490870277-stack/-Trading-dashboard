"""RequestBudget restart-safety padding cap (F-04).

Grok's settled decision (2026-12-04 22:10): the +20 phantom
restart-safety requests added per cold start may total at most 100
per IST day. The cap is tracked per day in the budget store
(`restart_safety_added`) and resets at the IST day boundary. A
stored counter already inflated by phantom from before the cap is
reconciled on load (only the first 100 counts), so a day inflated
by repeated cold starts does not eat the session monitor's reserve.
The 5-second restart-safety latch still applies on every cold start,
even once the cap is reached.
"""
import copy
import unittest
from datetime import datetime, timedelta
from pathlib import Path
import sys

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import engine as e

IST = e.IST
DAY = '2026-12-04'
T0 = datetime(2026, 12, 4, 9, 0, tzinfo=IST)


class FakeBudgetStore:
    """Dict-backed stand-in for TokenStore.get/put_budget."""

    def __init__(self, state=None):
        self.state = copy.deepcopy(state) if state is not None else None

    def get_budget(self, trial=False):
        return copy.deepcopy(self.state) if self.state is not None else None

    def put_budget(self, state, trial=False):
        self.state = copy.deepcopy(state)


class PaddingCapTests(unittest.TestCase):
    def _budget(self, seed=None, now=None):
        store = FakeBudgetStore(seed)
        clock = {'t': now or T0}
        b = e.RequestBudget(token_store=store,
                            clock=lambda: clock['t'])
        return b, store, clock

    def _cold_load(self, store, clock, advance=120):
        """A cold start: new RequestBudget, clock advanced so the
        stored state is stale (> 10 s). Flushes the previous
        instance's state first, as the SIGTERM/record path does."""
        clock['t'] += timedelta(seconds=advance)
        return e.RequestBudget(token_store=store,
                               clock=lambda: clock['t'])

    def _seed(self, requests, by_route, updated_at):
        return {'day': DAY, 'requests': requests, 'by_route': by_route,
                'times': [], 'updated_at': updated_at}

    def test_twenty_restarts_add_exactly_100(self):
        """20 cold starts add exactly 100 phantom, then no more."""
        b, store, clock = self._budget(self._seed(
            0, {}, '2026-12-04T08:00:00+05:30'))
        b.flush()
        for _ in range(19):
            b = self._cold_load(store, clock)
            b.flush()
        snap = b.snapshot()
        self.assertEqual(snap['requests'], 100)
        self.assertEqual(store.state.get('restart_safety_added'), 100)

    def test_next_ist_day_starts_from_zero(self):
        """The cap resets at the IST day boundary."""
        b, store, clock = self._budget(self._seed(
            0, {}, '2026-12-04T08:00:00+05:30'))
        b.flush()
        for _ in range(19):
            b = self._cold_load(store, clock)
            b.flush()
        self.assertEqual(b.snapshot()['requests'], 100)
        clock['t'] = datetime(2026, 12, 5, 9, 0, tzinfo=IST)
        b2 = e.RequestBudget(token_store=store,
                             clock=lambda: clock['t'])
        snap = b2.snapshot()
        self.assertEqual(snap['day'], '2026-12-05')
        self.assertEqual(snap['requests'], 0)
        self.assertEqual(
            (store.state or {}).get('restart_safety_added', 0), 100,
            'yesterday\'s stored state is untouched until it is loaded')

    def test_real_usage_counted_fully(self):
        """Real requests are still counted fully alongside the
        capped phantom."""
        b, store, clock = self._budget(self._seed(
            0, {}, '2026-12-04T08:00:00+05:30'))
        for _ in range(5):
            clock['t'] += timedelta(seconds=10)
            b.check('quotes', purpose='monitor')
            b.record('quotes')
        b.flush()
        for _ in range(20):
            b = self._cold_load(store, clock)
            clock['t'] += timedelta(seconds=10)
            b.flush()
        snap = b.snapshot()
        self.assertEqual(snap['by_route']['quotes'], 5)
        self.assertEqual(snap['requests'], 105)  # 5 real + 100 phantom

    def test_preexisting_phantom_clamped(self):
        """S5b's seed: day_used 2700 with only ~150 real. The stored
        counter is reconciled on load (150 real + 100 capped phantom),
        so sync_history is not refused for the reserve."""
        b, store, clock = self._budget(self._seed(
            2700, {'quotes': 150}, '2026-12-04T17:29:55+05:30'),
            now=datetime(2026, 12, 4, 17, 30, 0, tzinfo=IST))
        snap = b.snapshot()
        self.assertEqual(snap['requests'], 250)
        b.check('history')  # must not raise reserve

    def test_single_cold_start_adds_20(self):
        """One cold start still adds exactly RESTART_SAFETY_REQUESTS."""
        b, store, clock = self._budget(self._seed(
            800, {'quotes': 800}, '2026-12-04T02:00:00+05:30'))
        self.assertEqual(b.snapshot()['requests'], 820)

    def test_no_padding_when_state_fresh(self):
        """A load within 10 s of the last write adds nothing and does
        not latch."""
        b, store, clock = self._budget(self._seed(
            800, {'quotes': 800}, '2026-12-04T08:59:55+05:30'))
        self.assertEqual(b.snapshot()['requests'], 800)
        b.check('history')  # no restart-safety latch

    def test_latch_still_applies_when_cap_reached(self):
        """Once the cap is reached, a cold start adds 0 requests but
        the 5-second restart-safety latch still applies (the wait is
        never weakened)."""
        b, store, clock = self._budget(self._seed(
            0, {}, '2026-12-04T08:00:00+05:30'))
        b.flush()
        for _ in range(19):
            b = self._cold_load(store, clock)
            b.flush()
        self.assertEqual(b.snapshot()['requests'], 100)
        b2 = self._cold_load(store, clock)
        self.assertEqual(b2.snapshot()['requests'], 100)
        with self.assertRaisesRegex(
                RuntimeError, 'market_data_budget_restart_safety'):
            b2.check('quotes', purpose='monitor')
        clock['t'] += timedelta(seconds=10)
        b2.check('quotes', purpose='monitor')


if __name__ == '__main__':
    unittest.main()
