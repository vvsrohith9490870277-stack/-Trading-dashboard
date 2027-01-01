"""sync_history morning-recovery date bug (1 Jan 2027).

Fri 1 Jan 2027 08:18 IST: a manual morning recovery sync_history loaded
the missing 31 Dec bars but was recorded as a sync_history ok run for
trade_date 2027-01-01. So (a) the 1 Jan 17:30 evening sync never ran
(and the manual trigger refused already_ran / 1-per-day), and (b) on
Mon 4 Jan the morning recovery check saw the 1 Jan ok row and refused
to recover, so the 08:45 scan would read 31 Dec bars.

Local SqliteStore, fake clock, fake runner: no Fyers, no Turso, no
network.
"""
import json
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import manual_trigger as mt
import render_app as ra
import render_full_schedule as rfs
import render_schedule as rsch
from test_manual_trigger import _ManualMixin, _at

IST = ZoneInfo('Asia/Kolkata')
FRI = datetime(2027, 1, 1, tzinfo=IST)   # trading day
MON = datetime(2027, 1, 4, tzinfo=IST)   # next trading day
NS = 'paper_v2'


def _utc(day, hour, minute):
    return datetime(day.year, day.month, day.day, hour, minute,
                    tzinfo=IST).astimezone(timezone.utc).strftime(
                        '%Y-%m-%dT%H:%M:%S')


class RecoveryDateTests(_ManualMixin, unittest.TestCase):
    def _trigger(self, sup, routine, at, **kw):
        res = mt.trigger(sup, routine, reason='test recovery',
                         caller='tester', now=at, **kw)
        self._last_thread = res.get('thread')
        self._join(res.get('thread'))
        return res

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.store = self._store()
        self.store.execute(
            'CREATE TABLE IF NOT EXISTS daily_ohlcv('
            'trade_date TEXT NOT NULL, symbol TEXT NOT NULL,'
            ' open REAL, high REAL, low REAL, close REAL,'
            ' volume INTEGER, turnover REAL, source TEXT,'
            ' loaded_at TEXT, PRIMARY KEY(trade_date, symbol))')
        self.sup = self._sup(self.store)

    def _bars(self, last_day):
        self.store.execute(
            'INSERT OR IGNORE INTO daily_ohlcv(trade_date, symbol,'
            ' open, high, low, close, volume) VALUES(?, ?, 1, 1, 1, 1, 1)',
            (last_day, 'NSE:TEST'))

    def _legacy_morning_row(self, day='2027-01-01'):
        """The 1 Jan 08:18 recovery as recorded by 31b6b33: ok rows
        stamped on the trigger day, finished 08:38 IST."""
        d = datetime.strptime(day, '%Y-%m-%d')
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            " status, started_at, finished_at) VALUES(?, 'sync_history',"
            " ?, 'ok', ?, ?)",
            (NS, day, _utc(d, 8, 18), _utc(d, 8, 38)))
        self.store.execute(
            'INSERT INTO paper_job_runs(namespace, job, session_day,'
            ' attempt, status, owner_id, claimed_unix, lease_until_unix,'
            " started_at, finished_at, exit_code) VALUES(?, 'sync_history',"
            " ?, 1, 'ok', 'render:h:1:1', 0, 0, ?, ?, 0)",
            (NS, day, _utc(d, 8, 18), _utc(d, 8, 38)))

    def _legacy_morning_audit(self, day='2027-01-01'):
        d = datetime.strptime(day, '%Y-%m-%d')
        self.store.execute(
            'INSERT INTO paper_manual_trigger_audit(namespace, routine,'
            ' trigger_day, run_id, triggered_at, reason, caller, result,'
            " detail_json) VALUES(?, 'sync_history', ?, ?, ?, 'morning"
            " recovery', 'grok', 'ok', ?)",
            (NS, day, 'manual-sync_history-%s-9b92c3d4' % day.replace('-', ''),
             _utc(d, 8, 18), json.dumps({'reason': 'missed'})))

    def _rows(self, day):
        return self.store.execute(
            'SELECT trade_date, status FROM render_job_runs'
            " WHERE namespace=? AND job='sync_history' AND trade_date=?",
            (NS, day))

    def _evening_due(self, now):
        sched = rsch.load_schedule(mode='live')
        completed = rfs.completed_jobs_today(self.store, NS,
                                             now.date().isoformat())
        due = rfs.catch_up_due_jobs(sched, now, completed,
                                    self.sup.config)
        normal = rsch.due_jobs(sched, now=now, last_run={})
        names = {j['name'] for j in due} | {j['name'] for j in normal}
        return 'sync_history' in names and 'sync_history' not in completed

    # -- new behaviour: recorded against the recovered day ----------

    def test_morning_recovery_recorded_on_previous_trading_day(self):
        self._seed_ok('sync_history', '2026-12-30')  # irrelevant day
        self._bars('2026-12-30')
        # Thu 31 Dec evening sync missing.
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 8, 18))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(self.calls, ['sync_history'])
        self.assertEqual([r['status'] for r in self._rows('2026-12-31')],
                         ['ok'])
        self.assertEqual(self._rows('2027-01-01'), [])
        paper = self.store.execute(
            "SELECT session_day, status FROM paper_job_runs"
            " WHERE job='sync_history' AND session_day='2027-01-01'")
        self.assertEqual(paper, [])

    # -- (a) evening slot of the same day ---------------------------

    def test_a_evening_sync_runs_after_morning_recovery(self):
        self._bars('2026-12-30')
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 8, 18))
        self.assertEqual(res['http_status'], 202, res)
        self.assertTrue(self._evening_due(_at(FRI, 17, 30)))
        self.assertTrue(self._evening_due(_at(FRI, 18, 30)))
        self.assertTrue(rfs.record_job_start(
            self.store, NS, 'sync_history', '2027-01-01'))

    def test_a_legacy_morning_row_does_not_block_evening(self):
        self._legacy_morning_row()
        self._legacy_morning_audit()
        self.assertTrue(self._evening_due(_at(FRI, 17, 30)))
        self.assertTrue(rfs.record_job_start(
            self.store, NS, 'sync_history', '2027-01-01'))

    def test_a_legacy_manual_evening_trigger_allowed(self):
        self._legacy_morning_row()
        self._legacy_morning_audit()
        d = mt.decide(self.sup, 'sync_history', now=_at(FRI, 18, 30))
        self.assertTrue(d['ok'], d)

    def test_a_evening_manual_trigger_after_new_morning_recovery(self):
        self._bars('2026-12-30')
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 8, 18))
        self.assertEqual(res['http_status'], 202, res)
        d = mt.decide(self.sup, 'sync_history', now=_at(FRI, 18, 30))
        self.assertTrue(d['ok'], d)

    def test_a_health_next_run_is_today_1730_after_legacy_morning(self):
        self._legacy_morning_row()
        sched = rsch.load_schedule(mode='live')
        st = rfs.schedule_state(self.store, NS, '2027-01-01', sched,
                                self.sup.config, now=_at(FRI, 12, 0))
        self.assertEqual(st['jobs']['sync_history']['next_run_at'],
                         _at(FRI, 17, 30).isoformat())

    # -- (b) Monday morning recovery --------------------------------

    def test_b_monday_recovery_after_new_friday_morning_recovery(self):
        self._bars('2026-12-30')
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 8, 18))
        self.assertEqual(res['http_status'], 202, res)
        # Friday evening sync also missed: 1 Jan bars never stored.
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 18))
        self.assertTrue(d['ok'], d)
        self.assertTrue(d['detail'].get('morning_recovery_sync'))
        self.assertEqual(d['detail'].get('recovery_day'), '2027-01-01')

    def test_b_monday_legacy_morning_row_allows_recovery(self):
        # 31b6b33 stamped Fri 08:18 recovery ok on 2027-01-01.
        self._legacy_morning_row()
        self._bars('2026-12-31')
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 18))
        self.assertTrue(d['ok'], d)
        self.assertEqual(d['detail'].get('recovery_day'), '2027-01-01')

    def test_b_monday_fallback_prev_evening_ok_but_bars_stale(self):
        # Previous day's sync recorded ok in the evening, yet the
        # stored bars stop before that day: recovery must be allowed.
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            " status, started_at, finished_at) VALUES(?, 'sync_history',"
            " '2027-01-01', 'ok', ?, ?)",
            (NS, _utc(FRI, 17, 30), _utc(FRI, 17, 50)))
        self._bars('2026-12-31')
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 18))
        self.assertTrue(d['ok'], d)
        self.assertTrue(d['detail'].get('stale_bars_fallback'))
        res = self._trigger(self.sup, 'sync_history', _at(MON, 8, 18))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(self.calls, ['sync_history'])
        self.assertEqual([r['status'] for r in self._rows('2027-01-01')],
                         ['ok'])
        self.assertEqual(self._rows('2027-01-04'), [])

    # -- guards unchanged -------------------------------------------

    def test_monday_no_recovery_when_friday_evening_sync_ok(self):
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            " status, started_at, finished_at) VALUES(?, 'sync_history',"
            " '2027-01-01', 'ok', ?, ?)",
            (NS, _utc(FRI, 17, 30), _utc(FRI, 17, 50)))
        self._bars('2027-01-01')
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 18))
        self.assertFalse(d['ok'], d)

    def test_evening_sync_ok_still_already_ran(self):
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            " status, started_at, finished_at) VALUES(?, 'sync_history',"
            " '2027-01-01', 'ok', ?, ?)",
            (NS, _utc(FRI, 17, 30), _utc(FRI, 17, 50)))
        d = mt.decide(self.sup, 'sync_history', now=_at(FRI, 18, 30))
        self.assertFalse(d['ok'], d)
        self.assertEqual(d['reason'], 'already_ran')
        self.assertFalse(self._evening_due(_at(FRI, 17, 45)))

    def test_evening_one_per_day_limit_still_applies(self):
        self._legacy_morning_audit()
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 18, 30))
        self.assertEqual(res['http_status'], 202, res)
        # Make the evening run not-ok so already_ran does not mask
        # the audit limit.
        for t, c in (('render_job_runs', 'trade_date'),
                     ('paper_job_runs', 'session_day')):
            self.store.execute(
                "UPDATE %s SET status='error' WHERE job='sync_history'"
                " AND %s='2027-01-01'" % (t, c))
        d = mt.decide(self.sup, 'sync_history', now=_at(FRI, 18, 50))
        self.assertFalse(d['ok'], d)
        self.assertEqual(d['reason'], 'already_triggered_today')

    def test_morning_guards_market_lease_turso(self):
        self._legacy_morning_row()
        self._bars('2026-12-31')
        self.sup.lease_held = False
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 18))
        self.assertEqual(d['reason'], 'no_lease')
        self.sup.lease_held = True
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 8, 30))
        self.assertEqual(d['reason'], 'token_refresh_window')
        d = mt.decide(self.sup, 'sync_history', now=_at(MON, 10, 0))
        self.assertEqual(d['reason'], 'market_hours')


class RealTriggerClaimTests(unittest.TestCase):
    """Drive the real trigger(), including the atomic claim."""
    setUp = RecoveryDateTests.setUp
    tearDown = RecoveryDateTests.tearDown
    _store = RecoveryDateTests._store
    _sup = RecoveryDateTests._sup
    _join = RecoveryDateTests._join
    _bars = RecoveryDateTests._bars
    _legacy_morning_row = RecoveryDateTests._legacy_morning_row
    _legacy_morning_audit = RecoveryDateTests._legacy_morning_audit
    _rows = RecoveryDateTests._rows
    _trigger = RecoveryDateTests._trigger

    def _capture_claim(self):
        original = self.sup._job_runner
        self.claimed = None

        def runner(job):
            run = original(job)
            def wrapped(name):
                self.claimed = [
                    (r['trade_date'], r['status'])
                    for r in self._rows('2027-01-01')]
                return run(name)
            return wrapped
        self.sup._job_runner = runner

    def _set_render(self, status, started, finished=None):
        self.store.execute(
            "DELETE FROM render_job_runs WHERE namespace=? AND"
            " job='sync_history' AND trade_date='2027-01-01'", (NS,))
        self.store.execute(
            'INSERT INTO render_job_runs(namespace, job, trade_date,'
            " status, started_at, finished_at) VALUES(?, 'sync_history',"
            " '2027-01-01', ?, ?, ?)",
            (NS, status, started, finished))

    def _accepted_audits(self):
        return [r for r in self.store.execute(
            "SELECT * FROM paper_manual_trigger_audit"
            " WHERE routine='sync_history'")
            if r['result'] != 'dry_run'
            and not str(r['result']).startswith('refused')]

    def _assert_refused(self, res, reason):
        self.assertEqual(res['http_status'], 409, res)
        self.assertEqual(res['payload']['reason'], reason, res)
        self.assertEqual(self.calls, [])
        self.assertFalse(mt.JOB_LOCK.locked())

    def test_a_evening_trigger_overrides_legacy_morning_row(self):
        self._legacy_morning_row()
        self._legacy_morning_audit()
        self._capture_claim()
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 19, 40))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(self.claimed, [('2027-01-01', 'running')])
        self.assertEqual(self.calls, ['sync_history'])
        self.assertEqual([r['status'] for r in self._rows('2027-01-01')],
                         ['ok'])
        self.assertTrue(rfs.sync_history_done_for_day(
            self.store, NS, '2027-01-01'))
        self.assertEqual(len(self._accepted_audits()), 2)

    def test_b_monday_trigger_recovers_over_legacy_friday_row(self):
        self._legacy_morning_row()
        self._legacy_morning_audit()
        self._bars('2026-12-31')
        self._capture_claim()
        res = self._trigger(self.sup, 'sync_history', _at(MON, 8, 15))
        self.assertEqual(res['http_status'], 202, res)
        self.assertEqual(self.claimed, [('2027-01-01', 'running')])
        self.assertEqual(self.calls, ['sync_history'])
        self.assertEqual([r['status'] for r in self._rows('2027-01-01')],
                         ['ok'])
        self.assertEqual(self._rows('2027-01-04'), [])

    def test_c_running_row_is_still_refused(self):
        for at in (_at(FRI, 19, 40), _at(MON, 8, 15)):
            with self.subTest(at=at.isoformat()):
                self._set_render(
                    'running',
                    (at - timedelta(minutes=2)).astimezone(
                        timezone.utc).strftime('%Y-%m-%dT%H:%M:%S'))
                res = self._trigger(self.sup, 'sync_history', at)
                # Monday's recovery claims Friday's row; the atomic
                # claim refuses that row if it is still running.
                self._assert_refused(
                    res, 'already_running' if at.date() == FRI.date()
                    else 'claim_failed')
                self.assertEqual(
                    [r['status'] for r in self._rows('2027-01-01')],
                    ['running'])

    def test_d_genuine_evening_ok_row_is_still_refused(self):
        self._set_render('ok', _utc(FRI, 17, 30), _utc(FRI, 17, 50))
        self._bars('2027-01-01')
        res = self._trigger(self.sup, 'sync_history', _at(FRI, 19, 40))
        self._assert_refused(res, 'already_ran')
        claimed, _ = mt.claim_slot(
            self.store, NS, 'sync_history', '2027-01-01',
            _at(FRI, 19, 40))
        self.assertFalse(claimed)
        mon = self._trigger(self.sup, 'sync_history', _at(MON, 8, 15))
        self.assertEqual(mon['http_status'], 409, mon)
        self.assertEqual(self.calls, [])
        self.assertEqual([r['status'] for r in self._rows('2027-01-01')],
                         ['ok'])

    def test_e_evening_audit_limit_applies_after_legacy_recovery(self):
        self._legacy_morning_row()
        self._legacy_morning_audit()
        first = self._trigger(self.sup, 'sync_history', _at(FRI, 19, 40))
        self.assertEqual(first['http_status'], 202, first)
        for table, col in (('render_job_runs', 'trade_date'),
                           ('paper_job_runs', 'session_day')):
            self.store.execute(
                "UPDATE %s SET status='error' WHERE job='sync_history'"
                " AND %s='2027-01-01'" % (table, col))
        self.calls.clear()
        second = self._trigger(self.sup, 'sync_history',
                               _at(FRI, 19, 50))
        self._assert_refused(second, 'already_triggered_today')
        self.assertEqual(len(self._accepted_audits()), 2)


if __name__ == '__main__':
    unittest.main()
