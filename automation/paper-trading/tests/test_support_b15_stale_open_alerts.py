"""B15: stale OPEN lock_blocked_gap / monitor_staleness pile-up.

lock_blocked_gap had no stale resolver at all; monitor_staleness
resolved only on a later full-session clean day, so older findings
stayed OPEN forever behind a newer one. Fix: lock_blocked_gap
resolves on fresh evidence (later day, checks flowing, no lock gap
that day); older monitor_staleness resolves when superseded by a
newer OPEN monitor_staleness. Age alone never resolves; ACK and
yesterday-unnotified guards unchanged. In-memory sqlite only.
"""
import json, sqlite3, sys, unittest
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import support_agent as sa

DAY = '2026-11-11'
OLD = '2026-11-02'
NS = 'paper_v1'


class MemDB:
    def __init__(self):
        self.c = sqlite3.connect(':memory:')
        self.c.row_factory = sqlite3.Row

    def batch(self, stm):
        with self.c:
            for sql, args in stm:
                self.c.execute(sql, args)

    def query(self, sql, args=()):
        return [dict(r) for r in self.c.execute(sql, args).fetchall()]


class B15StaleOpenAlerts(unittest.TestCase):
    def setUp(self):
        self.tdb = MemDB()
        for sql in (sa.ROOT / 'schema.sql').read_text(encoding='utf8').split(';'):
            if sql.strip():
                self.tdb.batch([(sql.strip(), ())])
        self.store = sa.SupportStore(':memory:')
        self.n = 0

    def tearDown(self):
        self.store.close()
        self.tdb.c.close()

    def ev(self, at, event_type, data='{}'):
        self.n += 1
        self.tdb.batch([(
            'INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (NS, f'e{self.n:05d}', 'r', DAY, at, at, event_type, 'INFO', 'ok', data),
        )])

    def seed(self, detector, day=OLD, severity='SEV1', status='OPEN',
             correlation=None, details=None):
        res = sa.append_finding(
            self.store, NS, detector,
            correlation or f'{detector}:{day}',
            f'{day}T09:15:00+05:30', day, severity=severity,
            details=details or {})
        if status != 'OPEN':
            sa.transition_finding(self.store, NS, res['finding_id'], status,
                                  recorded_at=f'{day}T17:00:00+05:30')
        return res['finding_id']

    def seed_lock(self, day=OLD, severity='SEV2'):
        return self.seed(
            'lock_blocked_gap', day=day, severity=severity,
            correlation=f'episode:{day}:scan_lock_contention',
            details={'gap_seconds': 900, 'episode_status': 'OPEN'})

    def status_of(self, finding_id):
        rows = self.store.query(
            'SELECT status,details_json FROM support_findings'
            ' WHERE namespace=? AND finding_id=?'
            ' ORDER BY status_seq DESC LIMIT 1', (NS, finding_id))
        return rows[0]['status'], json.loads(rows[0]['details_json'])

    def clean_checks_day(self):
        self.ev(f'{DAY}T08:50:00+05:30', 'scan_started')
        self.ev(f'{DAY}T08:55:00+05:30', 'scan_completed')
        t = datetime(2026, 11, 11, 9, 15, 30)
        end = datetime(2026, 11, 11, 15, 29, 30)
        while t <= end:
            self.ev(t.strftime('%Y-%m-%dT%H:%M:%S+05:30'), 'monitor_completed')
            t += timedelta(seconds=60)

    def run_det(self, now=f'{DAY}T16:45:00+05:30'):
        return sa.run_v3_production_detectors(
            self.store, NS, DAY, now_at=now, trading_db=self.tdb,
            observation_only=True)

    def test_lock_gap_resolves_on_later_checks_flowing_no_gap(self):
        lock_id = self.seed_lock()
        self.clean_checks_day()
        out = self.run_det()
        self.assertGreaterEqual(out.get('resolved_stale_v3', 0), 1)
        status, details = self.status_of(lock_id)
        self.assertEqual(status, 'RESOLVED')
        ev = details['cleared_evidence']
        self.assertEqual(ev['basis'], 'lock_contention_absent_checks_flowing')
        self.assertEqual(ev['evidence_day'], DAY)

    def test_lock_gap_sev3_also_resolves(self):
        lock_id = self.seed_lock(severity='SEV3')
        self.clean_checks_day()
        self.run_det()
        self.assertEqual(self.status_of(lock_id)[0], 'RESOLVED')

    def test_lock_gap_stays_when_no_checks_today(self):
        lock_id = self.seed_lock()
        out = self.run_det()
        self.assertEqual(self.status_of(lock_id)[0], 'OPEN')

    def test_lock_gap_stays_when_gap_recurs_today(self):
        lock_id = self.seed_lock()
        self.clean_checks_day()
        self.ev(f'{DAY}T10:00:00+05:30', 'lock_blocked_gap',
                data='{"gap_seconds": 900}')
        self.run_det()
        self.assertEqual(self.status_of(lock_id)[0], 'OPEN')

    def test_older_monitor_staleness_superseded_by_newer_open(self):
        old1 = self.seed('monitor_staleness', day='2026-11-02')
        old2 = self.seed('monitor_staleness', day='2026-11-03')
        # Today also bad: one late check -> today emits its own
        # monitor_staleness, superseding both older OPEN findings.
        self.ev(f'{DAY}T12:00:00+05:30', 'monitor_completed')
        out = self.run_det()
        self.assertEqual(self.status_of(old1)[0], 'RESOLVED')
        self.assertEqual(self.status_of(old2)[0], 'RESOLVED')
        _, details = self.status_of(old1)
        ev = details['cleared_evidence']
        self.assertEqual(ev['basis'], 'superseded_by_newer_monitor_staleness')
        self.assertEqual(ev['superseded_by_day'], DAY)
        # Today's own finding stays OPEN (the live alert).
        rows = self.store.query(
            "SELECT status FROM support_findings WHERE namespace=?"
            " AND detector='monitor_staleness' AND session_day=?"
            ' ORDER BY status_seq DESC LIMIT 1', (NS, DAY))
        self.assertTrue(rows)
        self.assertEqual(rows[0]['status'], 'OPEN')

    def test_supersede_keeps_ack_and_yesterday_unnotified(self):
        ack_id = self.seed('monitor_staleness', day='2026-11-02',
                           status='ACKNOWLEDGED')
        yday = self.seed('monitor_staleness', day='2026-11-10')
        self.ev(f'{DAY}T12:00:00+05:30', 'monitor_completed')
        self.run_det()
        self.assertEqual(self.status_of(ack_id)[0], 'ACKNOWLEDGED')
        self.assertEqual(self.status_of(yday)[0], 'OPEN')

    def test_single_old_monitor_no_newer_no_clean_day_stays(self):
        # No monitor events at all today: no newer finding, no clean
        # evidence -> age alone must not resolve.
        mon_id = self.seed('monitor_staleness')
        self.run_det()
        self.assertEqual(self.status_of(mon_id)[0], 'OPEN')


if __name__ == '__main__':
    unittest.main()
