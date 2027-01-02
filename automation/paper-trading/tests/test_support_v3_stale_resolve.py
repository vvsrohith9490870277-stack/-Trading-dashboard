"""Task F: stale v3 scan_missed/monitor_staleness auto-resolve.

Historical prior-day OPEN findings resolve only on fresh evidence
from a later trading day (scan on time / full-session monitor
clean), never on age alone; ACK untouched; idempotent.
Local in-memory sqlite only.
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


class V3StaleResolve(unittest.TestCase):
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

    def ev(self, at, event_type):
        self.n += 1
        self.tdb.batch([(
            'INSERT INTO paper_events(namespace,event_id,run_id,session_day,source_at,recorded_at,event_type,severity,outcome,data_json) VALUES(?,?,?,?,?,?,?,?,?,?)',
            (NS, f'e{self.n:05d}', 'r', DAY, at, at, event_type, 'INFO', 'ok', '{}'),
        )])

    def seed_old(self, detector, day=OLD, status='OPEN', details=None):
        res = sa.append_finding(
            self.store, NS, detector, f'{detector}:{day}',
            f'{day}T09:15:00+05:30', day, severity='SEV1',
            details=details or {})
        if status != 'OPEN':
            sa.transition_finding(self.store, NS, res['finding_id'], status,
                                  recorded_at=f'{day}T17:00:00+05:30')
        return res['finding_id']

    def status_of(self, finding_id):
        rows = self.store.query(
            'SELECT status,details_json FROM support_findings'
            ' WHERE namespace=? AND finding_id=?'
            ' ORDER BY status_seq DESC LIMIT 1', (NS, finding_id))
        return rows[0]['status'], json.loads(rows[0]['details_json'])

    def clean_day(self):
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

    def test_fresh_clean_day_resolves_stale_with_audit_ack_untouched(self):
        scan_id = self.seed_old('scan_missed')
        mon_id = self.seed_old('monitor_staleness')
        ack_id = self.seed_old('scan_missed', day='2026-11-03',
                               status='ACKNOWLEDGED')
        self.clean_day()
        out = self.run_det()
        self.assertEqual(out.get('resolved_stale_v3', 0), 2)
        for fid, basis in (
                (scan_id, 'scan_completed_on_time_fresh_day'),
                (mon_id, 'monitor_coverage_clean_full_session')):
            status, details = self.status_of(fid)
            self.assertEqual(status, 'RESOLVED')
            self.assertTrue(details['stale_auto_resolved'])
            ev = details['cleared_evidence']
            self.assertEqual(ev['basis'], basis)
            self.assertEqual(ev['evidence_day'], DAY)
        self.assertEqual(self.status_of(ack_id)[0], 'ACKNOWLEDGED')
        # Idempotent rerun: nothing left to resolve, no new rows.
        before = self.store.query(
            'SELECT COUNT(*) AS n FROM support_findings')[0]['n']
        out2 = self.run_det()
        self.assertEqual(out2.get('resolved_stale_v3', 0), 0)
        after = self.store.query(
            'SELECT COUNT(*) AS n FROM support_findings')[0]['n']
        self.assertEqual(before, after)

    def test_no_fresh_evidence_age_alone_never_resolves(self):
        scan_id = self.seed_old('scan_missed')
        mon_id = self.seed_old('monitor_staleness')
        # Today also bad: no scan, one late monitor check only.
        # B15: today's own monitor_staleness supersedes the old one
        # (fresh evidence, not age), so it resolves; scan_missed has
        # no cleared evidence and stays OPEN.
        self.ev(f'{DAY}T12:00:00+05:30', 'monitor_completed')
        out = self.run_det()
        self.assertEqual(out.get('resolved_stale_v3', 0), 1)
        self.assertEqual(self.status_of(scan_id)[0], 'OPEN')
        self.assertEqual(self.status_of(mon_id)[0], 'RESOLVED')

    def test_partial_day_monitor_clean_is_not_enough(self):
        scan_id = self.seed_old('scan_missed')
        mon_id = self.seed_old('monitor_staleness')
        self.clean_day()
        # Mid-session: scan evidence is definitive, monitor is not
        # (full session not yet observed) -> fail closed for monitor.
        out = self.run_det(f'{DAY}T11:15:00+05:30')
        self.assertEqual(out.get('resolved_stale_v3', 0), 1)
        self.assertEqual(self.status_of(scan_id)[0], 'RESOLVED')
        self.assertEqual(self.status_of(mon_id)[0], 'OPEN')

    def test_yesterday_unnotified_stays_notified_resolves(self):
        unnotified = self.seed_old('scan_missed', day='2026-11-10')
        notified = self.seed_old(
            'monitor_staleness', day='2026-11-10',
            details={'i22_notified_at': '2026-11-10T17:00:00+05:30'})
        self.clean_day()
        out = self.run_det()
        self.assertEqual(out.get('resolved_stale_v3', 0), 1)
        self.assertEqual(self.status_of(unnotified)[0], 'OPEN')
        self.assertEqual(self.status_of(notified)[0], 'RESOLVED')


if __name__ == '__main__':
    unittest.main()
