"""Weekend catch-up trigger (Sat 2 Jan 2027, W1-W3).

Under the env-guarded one-day override ONLY sync_history,
adaptive_archive and adaptive_eod may run on a non-trading day, in
sequence; everything else stays refused. Adaptive dispatch on a
non-trading day is catch-up through the last completed session.
Engine sync waits out a provider 429 (bounded) instead of stopping
partial when wait_budget is on.
"""
import os
import sys
import tempfile
import unittest
from datetime import date
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import engine as eng
import manual_trigger as mt
import render_app as ra
import render_full_schedule as rfs
import render_jobs as rj
from test_manual_trigger_override_30dec import _OverrideMixin, _at

SAT_2 = date(2027, 1, 2)
ENV = {'MANUAL_TRIGGER_OVERRIDE_DATE': '2027-01-02',
       'MANUAL_TRIGGER_OVERRIDE_ROUTINES':
           'sync_history,adaptive_archive,adaptive_eod'}


class WeekendCatchupTests(_OverrideMixin, unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()

    def tearDown(self):
        try:
            self.store.close()
        except Exception:
            pass
        self.tmp.cleanup()

    def test_sequence_sync_archive_adaptive_on_saturday(self):
        sup = self._sup(self.store)
        with mock.patch.dict(os.environ, ENV, clear=False), \
                mock.patch.object(mt, '_wait_for_engine_lock_free',
                                  return_value=True):
            # Archive/adaptive before sync: refused, named dependency.
            for routine in ('adaptive_archive', 'adaptive_eod'):
                d = mt.decide(sup, routine, now=_at(SAT_2, 10, 0))
                self.assertFalse(d['ok'], (routine, d))
                self.assertEqual(d['reason'], 'missing_dependency')
                self.assertEqual(d['detail']['missing_dependency'],
                                 'sync_history_not_settled_today')
            d = mt.decide(sup, 'sync_history', now=_at(SAT_2, 10, 0))
            self.assertTrue(d['ok'], d)
            self.assertTrue(d['detail']['weekend_catchup'])
            self.assertEqual(d['detail']['catchup_through'],
                             '2027-01-01')
            for routine in ('sync_history', 'adaptive_archive',
                            'adaptive_eod'):
                res = self._run(sup, routine, _at(SAT_2, 10, 0))
                self.assertEqual(res['http_status'], 202,
                                 (routine, res))
            self.assertEqual([c[0] for c in self.calls],
                             ['sync_history', 'adaptive_archive',
                              'adaptive_eod'])

    def test_other_routines_still_refused_on_saturday(self):
        sup = self._sup(self.store)
        env = dict(ENV)
        env['MANUAL_TRIGGER_OVERRIDE_ROUTINES'] = (
            'sync_history,scan,eod,preflight,retention')
        with mock.patch.dict(os.environ, env, clear=False):
            for routine in ('scan', 'eod', 'preflight'):
                d = mt.decide(sup, routine, now=_at(SAT_2, 10, 0))
                self.assertFalse(d['ok'], (routine, d))
                self.assertEqual(d['reason'], 'non_trading_day')
            d = mt.decide(sup, 'retention', now=_at(SAT_2, 10, 0))
            self.assertEqual(d['reason'], 'routine_not_allowed')

    def test_no_override_env_refuses_saturday(self):
        sup = self._sup(self.store)
        clean = {k: v for k, v in os.environ.items()
                 if k not in (mt.OVERRIDE_DATE_ENV,
                              mt.OVERRIDE_ROUTINES_ENV)}
        with mock.patch.dict(os.environ, clean, clear=True):
            d = mt.decide(sup, 'sync_history', now=_at(SAT_2, 10, 0))
            self.assertFalse(d['ok'], d)
            self.assertEqual(d['reason'], 'non_trading_day')

    def test_partial_sync_settles_sequence_gate(self):
        sup = self._sup(self.store)
        rfs.record_job_start(self.store, 'paper_v2', 'sync_history',
                             '2027-01-02')
        rfs.record_job_finish(self.store, 'paper_v2', 'sync_history',
                              '2027-01-02', 'partial',
                              'market_data_rate_limit')
        with mock.patch.dict(os.environ, ENV, clear=False):
            d = mt.decide(sup, 'adaptive_archive', now=_at(SAT_2, 12, 0))
            self.assertTrue(d['ok'], d)

    def test_adaptive_argv_weekend_catchup_and_weekday_single(self):
        config = ra.repo_config()
        argv = rj.adaptive_eod_argv('py', '/x/adaptive_runner.py',
                                    SAT_2, config)
        self.assertEqual(argv, ['py', '/x/adaptive_runner.py', 'eod',
                                '--catch-up', '--from', '2026-12-29',
                                '--session', '2027-01-01'])
        argv = rj.adaptive_eod_argv('py', '/x/adaptive_runner.py',
                                    date(2027, 1, 4), config)
        self.assertEqual(argv, ['py', '/x/adaptive_runner.py', 'eod',
                                '--session', '2027-01-04'])

    def test_sync_waits_out_rate_limit_when_wait_budget(self):
        # Fake DB/API: first history call 429s, second succeeds.
        class _DB:
            def batch(self, statements):
                self.statements = statements
        import history_repair as hr
        calls = {'n': 0}

        class _API:
            def history(self, sym, start, target):
                calls['n'] += 1
                if calls['n'] == 1:
                    raise RuntimeError('market_data_rate_limit')
                ts = int(_at(date(2027, 1, 1), 9, 15).timestamp())
                return [[ts, 100.0, 101.0, 99.0, 100.5, 1000]]
        sleeps = []
        with mock.patch.object(
                hr, 'coverage_extremes',
                return_value={'INFY-EQ': '2026-12-31'}):
            rep = eng.sync(_DB(), _API(), date(2027, 1, 1),
                           ['INFY-EQ'], sleep=sleeps.append,
                           wait_budget=True)
        self.assertEqual(calls['n'], 2)
        self.assertTrue(sleeps)
        self.assertIsNone(rep['stopped'])
        self.assertEqual(rep['deferred'], 0)


if __name__ == '__main__':
    unittest.main()
