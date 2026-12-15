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
