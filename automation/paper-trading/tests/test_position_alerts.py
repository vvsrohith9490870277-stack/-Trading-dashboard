"""Tests for WP-1 sell messages (Sprint W51, 15 Dec 2026).

When the paper book records an exit (SELL fill) or an exit condition
fires for a held position (pending_exit), one aggregated "consider
selling" message naming the stock, the rule and the price goes to
VVS, once per exit, never repeated. Message only; no orders. No real
HTTP: transport, clock and sleep are injected fakes.
"""
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parent
import sys
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import support_agent as sa
import i22_alert
import position_alerts

NS = 'paper_v2'
DAY = '2026-12-15'
NOW = '2026-12-15T10:15:00+05:30'

TELEGRAM_ENV = {
    'ALERT_CHANNEL': 'telegram',
    'TELEGRAM_BOT_TOKEN': 'fake-token',
    'TELEGRAM_CHAT_ID': 'fake-chat',
    'RESEND_API_KEY': 'fake-resend-key-1234',
    'RESEND_TO': 'owner@example.com',
}


class FakeClock:
    def __init__(self):
        self.t = 1000.0
        self.sleeps = []

    def clock(self):
        return self.t

    def sleep(self, seconds):
        self.sleeps.append(seconds)
        self.t += seconds


class TimedTransport:
    def __init__(self, clock):
        self.calls = []
        self.clock = clock

    def __call__(self, channel, message, target):
        self.calls.append((channel, message, dict(target),
                           self.clock.clock()))
        return True


class SellAlertTests(unittest.TestCase):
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
        self.transport = TimedTransport(self.clock)

    def tearDown(self):
        self.db.close()

    def _sell_fill(self, symbol='ICIL-EQ', price=692.65,
                   reason='trail_touch', filled_at='2026-12-15T09:20:00',
                   strategy=7, qty=84, signal_id='sig-sell-1'):
        self.db.batch([(
            "INSERT INTO paper_fills(namespace,strategy,symbol,side,"
            "qty,price,filled_at,reason,signal_id)"
            " VALUES(?,?,?,'SELL',?,?,?,?,?)",
            (NS, strategy, symbol, qty, price, filled_at, reason,
             signal_id))])

    def _position(self, symbol='ICIL-EQ', strategy=7, qty=84,
                  mark_price=692.65, pending_exit=0,
                  pending_exit_since=None):
        self.db.batch([(
            "INSERT INTO paper_positions(namespace,strategy,symbol,"
            "qty,entry_price,mark_price,pending_exit,"
            "pending_exit_since) VALUES(?,?,?,?,588.91,?,?,?)",
            (NS, strategy, symbol, qty, mark_price, pending_exit,
             pending_exit_since))])

    def _sell_signal(self, symbol='ICIL-EQ', strategy=7,
                     signal_id='sig-exit-1',
                     reason='missed_trail_touch', status='pending',
                     created_at='2026-12-15T08:50:00',
                     eligible_date='2026-12-16'):
        self.db.batch([(
            "INSERT INTO paper_signals(namespace,id,strategy,symbol,"
            "bar_date,side,status,reason,created_at,eligible_date)"
            " VALUES(?,?,?,?,'2026-12-14','SELL',?,?,?,?)",
            (NS, signal_id, strategy, symbol, status, reason,
             created_at, eligible_date))])

    def _deliver(self, env=TELEGRAM_ENV, now=NOW):
        return position_alerts.deliver_sell_alerts(
            self.db, NS, DAY, env=env, transport=self.transport,
            now=now, sleep_fn=self.clock.sleep,
            clock_fn=self.clock.clock)

    def test_sell_fill_one_aggregated_message_never_repeated(self):
        self._sell_fill()
        results = self._deliver()
        # One aggregated message, telegram + email, paced >= 5 s.
        self.assertEqual(len(self.transport.calls), 2)
        self.assertEqual([c[0] for c in self.transport.calls],
                         ['telegram', 'resend'])
        self.assertGreaterEqual(
            self.transport.calls[1][3] - self.transport.calls[0][3],
            5.0)
        message = self.transport.calls[0][1]
        self.assertIn('ICIL-EQ', message)
        self.assertIn('trail_touch', message)
        self.assertIn('692.65', message)
        self.assertIn('consider selling', message.lower())
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['delivered'])
        # Next cycle: never repeated.
        results = self._deliver(now='2026-12-15T10:45:00+05:30')
        self.assertEqual(len(self.transport.calls), 2)
        self.assertFalse(any(r['delivered'] for r in results))

    def test_pending_exit_position_message(self):
        self.db.batch([(
            "INSERT INTO paper_positions(namespace,strategy,symbol,"
            "qty,entry_price,mark_price,pending_exit,"
            "pending_exit_since) VALUES(?,7,'DLF-EQ',62,797.40,"
            "798.00,1,'2026-12-15T09:15:00')", (NS,))])
        results = self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        message = self.transport.calls[0][1]
        self.assertIn('DLF-EQ', message)
        self.assertIn('798', message)
        self.assertTrue(results[0]['delivered'])
        results = self._deliver(now='2026-12-15T10:45:00+05:30')
        self.assertEqual(len(self.transport.calls), 2)

    def test_multiple_exits_one_message(self):
        self._sell_fill()
        self._sell_fill(symbol='SANSERA-EQ', price=5371.00,
                        reason='trail_gap', signal_id='sig-sell-2',
                        qty=10)
        results = self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        message = self.transport.calls[0][1]
        self.assertIn('ICIL-EQ', message)
        self.assertIn('SANSERA-EQ', message)
        self.assertEqual(len(results), 2)
        self.assertTrue(all(r['delivered'] for r in results))

    def test_buy_and_old_sell_ignored(self):
        self.db.batch([(
            "INSERT INTO paper_fills(namespace,strategy,symbol,side,"
            "qty,price,filled_at,reason,signal_id)"
            " VALUES(?,7,'ICIL-EQ','BUY',84,588.91,"
            "'2026-12-15T09:16:00','qualified','sig-buy-1')", (NS,))])
        self._sell_fill(symbol='OLD-EQ', filled_at='2026-12-10T09:20:00',
                        signal_id='sig-sell-old')
        results = self._deliver()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(results, [])

    def test_unconfigured_no_send_then_sends_when_configured(self):
        self._sell_fill()
        results = self._deliver(env={})
        self.assertEqual(self.transport.calls, [])
        self.assertFalse(any(r['delivered'] for r in results))
        # No delivery row was burned: once VVS sets the env, the
        # same exit is messaged.
        results = self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        self.assertTrue(results[0]['delivered'])

    def test_pending_sell_signal_held_position_one_message(self):
        # Normal exit queued, not yet filled: the message goes out
        # now, naming the exact rule from the signal reason.
        self._position()
        self._sell_signal()
        results = self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        message = self.transport.calls[0][1]
        self.assertIn('ICIL-EQ', message)
        self.assertIn('missed_trail_touch', message)
        self.assertIn('692.65', message)
        self.assertIn('consider selling', message.lower())
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['delivered'])
        # Second cycle: never repeated.
        results = self._deliver(now='2026-12-15T10:45:00+05:30')
        self.assertEqual(len(self.transport.calls), 2)
        self.assertFalse(any(r['delivered'] for r in results))
        # Restart (in-memory dedupe cleared): delivery row still
        # suppresses a repeat.
        i22_alert._reset_delivery_state()
        results = self._deliver(now='2026-12-15T11:15:00+05:30')
        self.assertEqual(len(self.transport.calls), 2)
        self.assertFalse(any(r['delivered'] for r in results))

    def test_later_fill_of_same_signal_no_second_message(self):
        self._position()
        self._sell_signal()
        self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        # Next open: the exit fills, signal flips to filled, the
        # position closes. Same signal_id: no second message.
        self.db.batch([
            ("UPDATE paper_signals SET status='filled'"
             " WHERE namespace=? AND id='sig-exit-1'", (NS,)),
            ("UPDATE paper_positions SET qty=0 WHERE namespace=?",
             (NS,)),
        ])
        self._sell_fill(signal_id='sig-exit-1',
                        filled_at='2026-12-16T09:16:00')
        results = position_alerts.deliver_sell_alerts(
            self.db, NS, '2026-12-16', env=TELEGRAM_ENV,
            transport=self.transport,
            now='2026-12-16T10:15:00+05:30',
            sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
        self.assertEqual(len(self.transport.calls), 2)
        self.assertFalse(any(r['delivered'] for r in results))

    def test_filled_or_ignored_signal_no_position_no_message(self):
        self._sell_signal(signal_id='sig-exit-filled',
                          status='filled')
        self._sell_signal(symbol='DLF-EQ', signal_id='sig-exit-ign',
                          status='ignored_state',
                          reason='daily_exit:2026-11-25T09:16:00')
        # Pending but nothing held: no message either.
        self._sell_signal(symbol='BSE-EQ', signal_id='sig-exit-nopos')
        results = self._deliver()
        self.assertEqual(self.transport.calls, [])
        self.assertEqual(results, [])

    def test_pending_exit_deduped_against_pending_signal(self):
        # Lower-circuit pending_exit plus the queued SELL signal for
        # the same position: one message, exact rule named.
        self._position(pending_exit=1,
                       pending_exit_since='2026-12-15T09:15:00')
        self._sell_signal(reason='stale_held_exit:2026-11-25')
        results = self._deliver()
        self.assertEqual(len(self.transport.calls), 2)
        message = self.transport.calls[0][1]
        self.assertIn('stale_held_exit:2026-11-25', message)
        self.assertEqual(message.count('ICIL-EQ'), 1)
        self.assertEqual(len(results), 1)
        self.assertTrue(results[0]['delivered'])

    def test_missing_paper_tables_no_exception(self):
        db = sa.SupportStore(':memory:')
        try:
            results = position_alerts.deliver_sell_alerts(
                db, NS, DAY, env=TELEGRAM_ENV,
                transport=self.transport, now=NOW,
                sleep_fn=self.clock.sleep, clock_fn=self.clock.clock)
            self.assertEqual(results, [])
            self.assertEqual(self.transport.calls, [])
        finally:
            db.close()


if __name__ == '__main__':
    unittest.main()
