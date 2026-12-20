"""WP-4 morning picks digest: FINAL digest, provisional not-final
message, same-day dedupe, fake sender only (no real send)."""
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import signal_digest as sd

IST = ZoneInfo('Asia/Kolkata')


def pick(strategy=7, state='FINAL', **kw):
    row = {'strategy': strategy, 'symbol': 'AAA-EQ', 'state': state,
           'label': 'TOP_PICK', 'bar_date': '2026-12-15',
           'ref_close': 1000.0, 'shares_at_limit': 15,
           'indicative_stop': {'level': 900.0,
                               'basis': '10% below entry reference'},
           'sleeve_status': 'sleeve 3 of 9 open',
           'finalized_at': '2026-12-16T09:10:00+05:30'}
    row.update(kw)
    return row


def full_picks(**kw):
    # W53 JM-1 completeness guard: FINAL needs all 7 strategies.
    return [pick(s, **kw) for s in range(1, 8)]


class DigestTests(unittest.TestCase):
    def test_final_digest_lists_pick_fields(self):
        picks = full_picks()
        picks[0] = pick(1, symbol='BBB-EQ', ref_close=500.0,
                        shares_at_limit=30,
                        indicative_stop={'level': 470.0,
                                         'basis': 'close below prior 10-day low'})
        kind, msg = sd.build_digest(
            picks, now=datetime(2026, 12, 16, 9, 12, tzinfo=IST))
        self.assertEqual(kind, 'final')
        for text in ('AAA', 'entry reference ₹1,000.00',
                     'recheck live price', 'indicative stop ₹900.00',
                     '15 shares within ₹15,000', 'sleeve 3 of 9 open',
                     'BBB', '30 shares'):
            self.assertIn(text, msg)

    def test_no_signal_listed_with_reason(self):
        picks = full_picks()
        picks[6] = pick(label='NO_SIGNAL', symbol=None,
                        no_signal_reason='no_fillable_candidate')
        kind, msg = sd.build_digest(
            picks, now=datetime(2026, 12, 16, 9, 12, tzinfo=IST))
        self.assertEqual(kind, 'final')
        self.assertIn('no signal (no fillable candidate)', msg)

    def test_provisional_at_0915_not_final_yet(self):
        kind, msg = sd.build_digest(
            [pick(state='PROVISIONAL')],
            now=datetime(2026, 12, 16, 9, 15, tzinfo=IST))
        self.assertEqual(kind, 'not_final')
        self.assertIn('not final yet', msg)

    def test_provisional_before_0915_sends_nothing(self):
        kind, msg = sd.build_digest(
            [pick(state='PROVISIONAL')],
            now=datetime(2026, 12, 16, 9, 5, tzinfo=IST))
        self.assertIsNone(kind)
        self.assertIsNone(msg)

    def test_second_call_same_day_no_second_message(self):
        sent = []
        sender = sd.DigestSender(lambda m: sent.append(m) or True)
        now = datetime(2026, 12, 16, 9, 12, tzinfo=IST)
        first = sender.send(full_picks(), now=now)
        second = sender.send(full_picks(), now=now)
        self.assertEqual(first['status'], 'sent')
        self.assertEqual(second['status'], 'already_sent')
        self.assertEqual(len(sent), 1)

    def test_late_label_after_cutoff_not_at_0910(self):
        self.assertFalse(sd.is_late('2026-12-16T09:10:00+05:30'))
        self.assertTrue(sd.is_late('2026-12-16T14:00:00+05:30'))
        kind, msg = sd.build_digest(
            full_picks(finalized_at='2026-12-16T14:00:00+05:30'),
            now=datetime(2026, 12, 16, 14, 5, tzinfo=IST))
        self.assertIn('late, paper only', msg)


if __name__ == '__main__':
    unittest.main()


class DigestJobTests(unittest.TestCase):
    """WP-4 digest schedule wiring: dry-run by default, no real
    send unless an explicit flag is passed (the schedule never
    passes it)."""

    def fake_query(self, rows):
        def query(sql, args=()):
            if 'paper_positions' in sql:
                return [{'strategy': 7, 'n': 3}]
            return rows
        return query

    def rows(self, state='FINAL'):
        return [self.row(state, strategy=s) for s in range(1, 8)]

    def row(self, state='FINAL', strategy=7):
        import json as _json
        return {'strategy': strategy, 'symbol': 'AAA-EQ', 'state': state,
                'label': 'TOP_PICK', 'bar_date': '2026-12-15',
                'ref_close': 1000.0, 'shares_at_limit': 15,
                'finalized_at': '2026-12-16T09:10:00+05:30',
                'components_json': _json.dumps(
                    {'indicative_stop': {
                        'level': 900.0,
                        'basis': '10% below entry reference'}})}

    def test_digest_job_dry_run_does_not_send(self):
        sent = []
        out = sd.run_digest_job(
            self.fake_query(self.rows()), 'paper_v2',
            now=datetime(2026, 12, 16, 9, 15, tzinfo=IST),
            sender=lambda m: sent.append(m) or True, env={})
        self.assertEqual(out['status'], 'dry_run')
        self.assertEqual(out['kind'], 'final')
        self.assertFalse(out['sent'])
        self.assertEqual(sent, [])
        self.assertIn('AAA', out['message'])
        # The schedule carries the job, dry-run (no send flag).
        import json as _json
        schedule = _json.loads(
            (Path(sd.__file__).parent / 'render_schedule.json')
            .read_text())
        jobs = [j for j in schedule['jobs']
                if j['name'] == 'signal_digest']
        self.assertEqual(len(jobs), 1)
        self.assertEqual(jobs[0]['command'], 'signal-digest')
        self.assertEqual(jobs[0]['time'], '09:15')
        self.assertNotIn('--send-digest', jobs[0].get('args') or [])

    def test_digest_not_final_message_at_0915(self):
        sent = []
        out = sd.run_digest_job(
            self.fake_query(self.rows(state='PROVISIONAL')),
            'paper_v2',
            now=datetime(2026, 12, 16, 9, 15, tzinfo=IST),
            sender=lambda m: sent.append(m) or True, env={})
        self.assertEqual(out['kind'], 'not_final')
        self.assertIn('not final yet', out['message'])
        self.assertFalse(out['sent'])
        self.assertEqual(sent, [])
