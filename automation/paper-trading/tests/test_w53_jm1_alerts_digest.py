"""W53 JM-1: sell-alert qty labelling + journal suppression,
multi-line morning digest, dedupe split, freshness/completeness
guard, dynamic limit, SIGNAL_DIGEST_SEND gate, ntfy priority +
ALERT_CHANNELS=ntfy isolation + delivery-status persistence,
18:15 evening_action_digest + delivery window.

No real alerts: transports are injected fakes, DBs are in-memory.
"""
import io
import json
import sys
import unittest
import unittest.mock
import urllib.error
import urllib.request
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import i22_alert
import position_alerts
import signal_digest as sd
import support_agent as sa
import support_agent_render as sar

IST = ZoneInfo('Asia/Kolkata')
NS = 'paper_v2'
DAY = '2026-12-15'
NOW = '2026-12-15T10:15:00+05:30'
NTFY_ENV = {'ALERT_CHANNELS': 'ntfy', 'NTFY_TOPIC': 'test-topic',
            'RESEND_API_KEY': 'fake-resend-key-1234',
            'RESEND_TO': 'owner@example.com',
            'TELEGRAM_BOT_TOKEN': 'fake-token',
            'TELEGRAM_CHAT_ID': 'fake-chat'}


class FakeClock:
    def __init__(self):
        self.t = 1000.0

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.t += seconds


class Transport:
    def __init__(self, error=None):
        self.calls = []
        self.error = error

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target)))
        if self.error is not None:
            raise self.error
        return True


def pick(strategy=7, state='FINAL', **kw):
    row = {'strategy': strategy, 'symbol': 'AAA-EQ', 'state': state,
           'label': 'TOP_PICK', 'bar_date': '2026-12-15',
           'ref_close': 1000.0, 'shares_at_limit': 15,
           'indicative_stop': {'level': 900.0,
                               'basis': '10% below entry reference'},
           'sleeve_status': 'sleeve 1 open',
           'finalized_at': '2026-12-16T09:10:00+05:30'}
    row.update(kw)
    return row


def full_picks(**kw):
    return [pick(s, **kw) for s in range(1, 8)]


MORNING = datetime(2026, 12, 16, 9, 15, tzinfo=IST)


class SellAlertQtyTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.db.batch([
            ("CREATE TABLE paper_fills(id INTEGER PRIMARY KEY,"
             "namespace TEXT,strategy INTEGER,symbol TEXT,side TEXT,"
             "qty INTEGER,price REAL,filled_at TEXT,reason TEXT,"
             "signal_id TEXT)", ()),
            ("CREATE TABLE paper_positions(namespace TEXT,"
             "strategy INTEGER,symbol TEXT,qty INTEGER,"
             "entry_price REAL,mark_price REAL,pending_exit INTEGER,"
             "pending_exit_since TEXT)", ()),
            ("CREATE TABLE paper_signals(namespace TEXT,id TEXT,"
             "strategy INTEGER,symbol TEXT,bar_date TEXT,side TEXT,"
             "status TEXT,reason TEXT,created_at TEXT,"
             "eligible_date TEXT)", ()),
        ])
        self.clock = FakeClock()
        self.transport = Transport()

    def tearDown(self):
        self.db.close()

    def _fill(self, symbol='ICIL-EQ', qty=84, price=692.65,
              signal_id='sig-1'):
        self.db.batch([(
            "INSERT INTO paper_fills(namespace,strategy,symbol,side,"
            "qty,price,filled_at,reason,signal_id)"
            " VALUES(?,7,?,'SELL',?,?,'2026-12-15T09:20:00',"
            "'trail_touch',?)", (NS, symbol, qty, price, signal_id))])

    def _deliver(self, now=NOW, **kw):
        return position_alerts.deliver_sell_alerts(
            self.db, NS, DAY, env=NTFY_ENV,
            transport=self.transport, now=now,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock,
            **kw)

    def test_paper_qty_labelled_manual_estimate_shown(self):
        self._fill()
        results = self._deliver()
        self.assertTrue(results[0]['delivered'])
        # ntfy only, high priority, despite email/telegram creds.
        self.assertEqual([c[0] for c in self.transport.calls],
                         ['ntfy'])
        self.assertEqual(self.transport.calls[0][2]['priority'],
                         'high')
        message = self.transport.calls[0][1]
        self.assertIn('(paper ₹50k ref: 84 sh)', message)
        self.assertIn('manual estimate ~7 sh', message)
        self.assertNotIn(' qty 84', message)

    def test_journal_exact_qty_and_suppression(self):
        self._fill()
        self._fill(symbol='DLF-EQ', qty=62, price=798.0,
                   signal_id='sig-2')
        results = self._deliver(holdings={'ICIL': 3})
        by_symbol = {r['symbol']: r for r in results}
        self.assertTrue(by_symbol['ICIL-EQ']['delivered'])
        self.assertEqual(by_symbol['ICIL-EQ']['manual_qty'], 3)
        self.assertEqual(by_symbol['DLF-EQ']['status'],
                         'suppressed_not_held')
        message = self.transport.calls[0][1]
        self.assertIn('manual qty: 3 sh (from journal)', message)
        self.assertNotIn('DLF-EQ', message)

    def test_journal_table_drives_suppression_empty_journal_safe(self):
        self._fill()
        self.db.batch([
            ("CREATE TABLE manual_trade_journal(id INTEGER PRIMARY"
             " KEY,trade_date TEXT,symbol TEXT,side TEXT,"
             "fill_price REAL,qty INTEGER,broker TEXT)", ()),
        ])
        # Empty journal (paper-only phase): nothing suppressed.
        results = self._deliver()
        self.assertTrue(results[0]['delivered'])
        # Journal gains an unrelated entry: unbought pick suppressed.
        i22_alert._reset_delivery_state()
        self.db.batch([
            ("DELETE FROM support_alert_deliveries", ()),
            ("INSERT INTO manual_trade_journal(trade_date,symbol,"
             "side,fill_price,qty,broker) VALUES('2026-12-14',"
             "'OTHER-EQ','BUY',100,5,'groww')", ()),
        ])
        self.transport.calls.clear()
        results = self._deliver(now='2026-12-15T11:15:00+05:30')
        self.assertEqual(results[0]['status'], 'suppressed_not_held')
        self.assertEqual(self.transport.calls, [])

    def test_journal_filter_env_off_overrides(self):
        self.assertFalse(position_alerts.journal_filter_active(
            {'SELL_ALERT_JOURNAL_FILTER': 'off'}, has_entries=True))
        self.assertTrue(position_alerts.journal_filter_active(
            {'SELL_ALERT_JOURNAL_FILTER': 'on'}, has_entries=False))
        self.assertFalse(position_alerts.journal_filter_active(
            {}, has_entries=False))
        self.assertTrue(position_alerts.journal_filter_active(
            {}, has_entries=True))


class DigestGuardTests(unittest.TestCase):
    def test_partial_1_of_7_never_final(self):
        kind, msg = sd.build_digest([pick()], now=MORNING)
        self.assertEqual(kind, 'incomplete')
        self.assertIn('NOT sent as FINAL', msg)
        self.assertIn('missing strategies', msg)

    def test_stale_bar_date_never_final(self):
        kind, msg = sd.build_digest(
            full_picks(bar_date='2026-12-14'), now=MORNING)
        self.assertEqual(kind, 'stale')
        self.assertIn('previous trading day', msg)

    def test_finalised_yesterday_never_final(self):
        kind, _msg = sd.build_digest(
            full_picks(finalized_at='2026-12-15T09:10:00+05:30'),
            now=MORNING)
        self.assertEqual(kind, 'stale')

    def test_weekend_and_holiday_expected_bar(self):
        # Mon 2026-12-28: Fri 25th is a holiday, so Thu 24th.
        self.assertEqual(
            sd.expected_bar_date(datetime(2026, 12, 28).date()),
            datetime(2026, 12, 24).date())
        kind, _msg = sd.build_digest(
            full_picks(bar_date='2026-12-24',
                       finalized_at='2026-12-28T09:10:00+05:30'),
            now=datetime(2026, 12, 28, 9, 15, tzinfo=IST))
        self.assertEqual(kind, 'final')

    def test_dynamic_limit_label_and_shares_zero(self):
        line = sd.pick_line(
            pick(shares_at_limit=None, ref_close=500.0),
            env={'TOP_PICK_REAL_MONEY_LIMIT_INR': '20000'})
        self.assertIn('40 shares within ₹20,000', line)
        self.assertNotIn('₹15,000', line)
        line = sd.pick_line(pick(shares_at_limit=0, ref_close=20000.0),
                            env={})
        self.assertIn('0 shares within ₹15,000', line)
        self.assertIn('price exceeds ticket cap', line)
        # Stored limit wins over env (shares were computed from it).
        line = sd.pick_line(
            pick(shares_at_limit=10, limit_inr_used=10000),
            env={'TOP_PICK_REAL_MONEY_LIMIT_INR': '20000'})
        self.assertIn('10 shares within ₹10,000', line)

    def test_pick_line_chase_gtt_manual_qty(self):
        line = sd.pick_line(pick(), env={})
        self.assertIn('max chase ₹1,015.00 (+1.5%', line)
        self.assertIn('skip if gap >1.5%', line)
        self.assertIn('GTT limit ₹895.50 (stop -0.5%)', line)
        self.assertIn('manual qty ~2 sh (₹200 risk', line)

    def test_provisional_dedupe_never_blocks_final(self):
        sent = []
        sender = sd.DigestSender(
            lambda m, kind: sent.append((kind, m)) or True)
        prov = sender.send(full_picks(state='PROVISIONAL'),
                           now=MORNING)
        final = sender.send(full_picks(), now=MORNING)
        again = sender.send(full_picks(), now=MORNING)
        self.assertEqual(prov['kind'], 'not_final')
        self.assertEqual(final['status'], 'sent')
        self.assertEqual(again['status'], 'already_sent')
        self.assertEqual([k for k, _m in sent],
                         ['not_final', 'final'])
        self.assertEqual(sd.correlation_for_kind('not_final'),
                         'morning_picks:provisional')
        self.assertEqual(sd.correlation_for_kind('final'),
                         'morning_picks:final')


class DigestSendTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.clock = FakeClock()
        self.transport = Transport()

    def tearDown(self):
        self.db.close()

    def _sender(self):
        return sd.i22_sender(
            self.db, NS, env=NTFY_ENV, transport=self.transport,
            now=MORNING, sleep_fn=self.clock.sleep,
            clock_fn=self.clock.clock)

    def test_full_multiline_delivery_not_header_only(self):
        kind, message = sd.build_digest(full_picks(), now=MORNING)
        self.assertEqual(kind, 'final')
        self.assertTrue(self._sender()(message, kind))
        self.assertEqual(len(self.transport.calls), 1)
        channel, sent, target = self.transport.calls[0]
        self.assertEqual(channel, 'ntfy')
        self.assertEqual(target['priority'], 'default')
        self.assertEqual(sent, message)
        self.assertIn('S7 AAA', sent)
        self.assertLess(len(sent.encode('utf-8')), 4096)
        # Same kind same day: deduped in DB/memory, no second send.
        self.assertFalse(self._sender()(message, kind))
        self.assertEqual(len(self.transport.calls), 1)
        # Provisional kind is a different dedupe key.
        self.assertTrue(self._sender()('not final yet', 'not_final'))
        self.assertEqual(len(self.transport.calls), 2)
        rows = self.db.query(
            'SELECT dedupe_key FROM support_alert_deliveries'
            ' ORDER BY id', ())
        self.assertIn('morning_picks:final', rows[0]['dedupe_key'])
        self.assertIn('morning_picks:provisional',
                      rows[1]['dedupe_key'])

    def test_signal_digest_send_env_default_off(self):
        self.assertFalse(sd.digest_send_enabled({}))
        self.assertFalse(sd.digest_send_enabled(
            {'SIGNAL_DIGEST_SEND': '0'}))
        self.assertTrue(sd.digest_send_enabled(
            {'SIGNAL_DIGEST_SEND': '1'}))

        def query(sql, args=()):
            if 'paper_top_picks' in sql:
                return [{'strategy': s, 'symbol': 'AAA-EQ',
                         'state': 'FINAL', 'label': 'TOP_PICK',
                         'bar_date': '2026-12-15', 'ref_close': 1000.0,
                         'shares_at_limit': 15,
                         'finalized_at': '2026-12-16T09:10:00+05:30',
                         'components_json': json.dumps(
                             {'indicative_stop': {'level': 900.0}})}
                        for s in range(1, 8)]
            raise RuntimeError('no table')

        sent = []
        out = sd.run_digest_job(
            query, NS, now=MORNING, env={},
            sender=lambda m, kind: sent.append(m) or True)
        self.assertEqual(out['status'], 'dry_run')
        self.assertEqual(sent, [])
        out = sd.run_digest_job(
            query, NS, now=MORNING,
            env={'SIGNAL_DIGEST_SEND': '1'},
            sender=lambda m, kind: sent.append(m) or True)
        self.assertEqual(out['status'], 'sent')
        self.assertEqual(len(sent), 1)
        self.assertIn('S7 AAA', sent[0])


class NtfyHardeningTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()
        self.db = sa.SupportStore(':memory:')
        self.clock = FakeClock()

    def tearDown(self):
        self.db.close()

    def test_alert_channels_ntfy_isolation(self):
        self.assertEqual(i22_alert.resolve_channels(NTFY_ENV),
                         ['ntfy'])
        self.assertEqual(i22_alert.resolve_channels(
            {**NTFY_ENV, 'ALERT_CHANNELS': 'ntfy,resend'}),
            ['ntfy', 'resend'])
        self.assertEqual(i22_alert.resolve_channels(
            {**NTFY_ENV, 'ALERT_CHANNELS': 'off'}), [])
        self.assertEqual(i22_alert.resolve_channels(
            {**NTFY_ENV, 'ALERT_CHANNELS': 'smoke-signal'}), [])
        # Legacy behaviour unchanged when ALERT_CHANNELS unset.
        legacy = {k: v for k, v in NTFY_ENV.items()
                  if k != 'ALERT_CHANNELS'}
        self.assertEqual(i22_alert.resolve_channels(legacy),
                         ['telegram', 'resend'])

    def test_priority_mapping_and_header(self):
        self.assertEqual(i22_alert.ntfy_priority('SEV1'), 'urgent')
        self.assertEqual(i22_alert.ntfy_priority('SEV2'), 'high')
        self.assertEqual(i22_alert.ntfy_priority(
            'SEV2', explicit='default'), 'default')
        captured = {}

        class _Resp:
            def __enter__(self):
                return self

            def __exit__(self, *exc):
                return False

            def read(self):
                return b'{}'

        def fake_urlopen(req, timeout=None):
            captured['headers'] = dict(req.header_items())
            captured['body'] = req.data.decode('utf-8')
            return _Resp()

        with unittest.mock.patch.object(
                urllib.request, 'urlopen', fake_urlopen):
            i22_alert._default_transport(
                'ntfy', 'line1\nline2',
                {'topic': 'test-topic', 'url': 'https://ntfy.sh',
                 'priority': 'urgent', 'title': 'Signal Atlas'})
        self.assertEqual(captured['headers'].get('Priority'),
                         'urgent')
        self.assertEqual(captured['body'], 'line1\nline2')

    def test_429_delivery_status_persisted(self):
        error = urllib.error.HTTPError(
            'https://ntfy.sh/test-topic', 429, 'Too Many', 
            {'Retry-After': '120'}, io.BytesIO(b'{"code":42901}'))
        transport = Transport(error=error)
        result = i22_alert.send_message(
            self.db, NS, 'digest body', detector='signal_digest',
            correlation_id='morning_picks:final',
            session_day='2026-12-16', env=NTFY_ENV,
            transport=transport, now=MORNING,
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(result['status'], 'failed')
        self.assertEqual(len(transport.calls), 1)  # no 4xx retry
        status = i22_alert.last_delivery_status(
            self.db, NS, channel='ntfy')
        self.assertEqual(status['status'], 'failed')
        self.assertEqual(status['http_code'], 429)
        self.assertFalse(status['healthy'])
        self.assertIn('429', status['error'])
        # In-process mirror agrees (health reader).
        self.assertEqual(
            i22_alert.last_delivery_status(channel='ntfy')['status'],
            'failed')


class EveningDigestTests(unittest.TestCase):
    def test_evening_formatting(self):
        evening = datetime(2026, 12, 16, 18, 15, tzinfo=IST)
        picks = full_picks(bar_date='2026-12-16', state='PROVISIONAL',
                           finalized_at=None)
        exits = [{'symbol': 'ICIL-EQ', 'strategy': 7, 'qty': 84,
                  'mark_price': 692.65, 'pending_exit': 1}]
        kind, msg = sd.build_evening_digest(
            picks, exits=exits,
            journal={'available': True, 'entries_today': 0},
            now=evening, env={})
        self.assertEqual(kind, 'evening')
        self.assertIn('evening action sheet 2026-12-16', msg)
        self.assertIn('Tomorrow pending picks', msg)
        self.assertIn('S7 AAA', msg)
        self.assertIn('Exits/GTT updates needed', msg)
        self.assertIn('(paper ₹50k ref: 84 sh)', msg)
        self.assertIn('Missing evening journal entry?', msg)

    def test_evening_stale_picks_labelled(self):
        kind, msg = sd.build_evening_digest(
            full_picks(bar_date='2026-12-15'), exits=[],
            journal={'available': False, 'entries_today': 0},
            now=datetime(2026, 12, 16, 18, 15, tzinfo=IST), env={})
        self.assertIn('STALE', msg)
        self.assertIn('Manual journal: not available yet', msg)

    def test_evening_job_schedule_and_window(self):
        schedule = json.loads(
            (HERE.parent / 'render_schedule.json').read_text())
        for jobs in (schedule['jobs'],
                     schedule['modes']['trial']['jobs']):
            evening = [j for j in jobs
                       if j['name'] == 'evening_action_digest']
            self.assertEqual(len(evening), 1)
            self.assertEqual(evening[0]['time'], '18:15')
            self.assertEqual(evening[0]['command'], 'evening-digest')
            self.assertTrue(evening[0]['enabled'])
            self.assertNotIn('--send-digest',
                             evening[0].get('args') or [])
        # Delivery window past 18:00 IST, weekdays only.
        self.assertTrue(sar.in_evening_delivery_window(
            datetime(2026, 12, 16, 18, 15, tzinfo=IST)))
        self.assertTrue(sar.in_evening_delivery_window(
            datetime(2026, 12, 16, 18, 44, tzinfo=IST)))
        self.assertFalse(sar.in_evening_delivery_window(
            datetime(2026, 12, 16, 18, 45, tzinfo=IST)))
        self.assertFalse(sar.in_evening_delivery_window(
            datetime(2026, 12, 19, 18, 15, tzinfo=IST)))  # Saturday

    def test_evening_job_dry_run_default(self):
        def query(sql, args=()):
            raise RuntimeError('no table')

        out = sd.run_evening_digest_job(
            query, NS, now=datetime(2026, 12, 16, 18, 15, tzinfo=IST),
            env={}, sender=lambda m, kind: True)
        self.assertEqual(out['status'], 'dry_run')
        self.assertEqual(out['kind'], 'evening')
        self.assertFalse(out['sent'])


if __name__ == '__main__':
    unittest.main()
