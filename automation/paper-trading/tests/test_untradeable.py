"""C6 untradeable stock handling (Grok Decision 2, approved by VVS).

N = 2 sessions. After 1 session with no accepted quote, warning only.
After 2 sessions with no accepted quote, flag the stock 'untradeable',
freeze its mark at the last real price, alert for review. The flag blocks
new entries until the stock quotes cleanly again. Never assume an exit
fill. A missing mark shows as 'stale' on that one position and never
blanks total P&L: the frozen mark is the last real price.

The fixture week: Mon 2026-11-09 is the fill day; Tue 2026-11-10 is a
holiday in config.json, so the two missing sessions are Wed 2026-11-11
and Thu 2026-11-12.
"""
import json
import unittest
import sys
from datetime import date
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import automation as a
import engine as e
import test_engine as fixtures
import untradeable as ut

WED = fixtures.T.replace(day=11, hour=10)
WED_EOD = fixtures.T.replace(day=11, hour=16, minute=10)
THU = fixtures.T.replace(day=12, hour=10)
THU_EOD = fixtures.T.replace(day=12, hour=16, minute=10)
# Companion symbols that quote cleanly. The monitor only fetches the
# held symbol, so these accepted audit rows are seeded directly: they
# prove the feed was alive that session, which is what the outage
# guard (Grok C6 review, 2026-12-01) checks. Companions are not
# positions or signals, so they never affect fills, marks or P&L.
COMPANIONS = ('TCS-EQ', 'INFY-EQ', 'HDFCBANK-EQ')


class UntradeablePolicyTests(unittest.TestCase):
    def test_policy_file_matches_module(self):
        policy = json.loads((Path(ut.__file__).parent / 'untradeable_policy_v1.json').read_text())
        self.assertEqual(policy['version'], ut.VERSION)
        self.assertEqual(policy['version'], 'untradeable_2_sessions_2026_12_01_v1')
        self.assertTrue(policy['live'])
        self.assertEqual(policy['missing_sessions_to_warn'], 1)
        self.assertEqual(policy['missing_sessions_to_flag'], 2)
        self.assertEqual(ut.WARN_AFTER, 1)
        self.assertEqual(ut.FLAG_AFTER, 2)


class UntradeableSessionTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        fixtures.PaperTests.setUpClass.__func__(cls)

    @classmethod
    def tearDownClass(cls):
        fixtures.PaperTests.tearDownClass.__func__(cls)

    setUp = fixtures.PaperTests.setUp
    seed_adv = fixtures.PaperTests.seed_adv
    signal = fixtures.PaperTests.signal
    quote = fixtures.PaperTests.quote

    def held_position(self, strategy=1):
        self.assertTrue(e.fill(self.db, self.signal(strategy=strategy), self.quote(), fixtures.T)['filled'])
        pos = self.db.positions()
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]['qty'], 500)
        # Fill price for a 100 quote is 100.09 (slippage); that is the
        # last real price the mark freezes at.
        self.assertEqual(pos[0]['mark_price'], 100.09)
        return pos[0]

    def no_quote(self):
        return {'symbol': 'RELIANCE-EQ', 'price': None, 'quote_at': None, 'provider_status': 'missing'}

    def clean_quote(self, when, price=100.):
        return {'symbol': 'RELIANCE-EQ', 'price': price, 'quote_at': when.isoformat(), 'provider_status': 'ok'}

    class Feed:
        def __init__(self, quotes):
            self._quotes = quotes

        def quotes(self, symbols):
            return {sym: self._quotes[sym] for sym in symbols if sym in self._quotes}

    def seed_companion_quotes(self, day):
        """Accepted audit rows for the companion symbols on a session day,
        so the session is usable (the feed was alive). Called by
        run_monitor unless companions=False (an outage session)."""
        stamp = day.isoformat() + 'T10:00:00+05:30'
        self.db.batch([('INSERT INTO paper_quote_audit(namespace,symbol,observed_at,quote_at,price,accepted,reason) VALUES(?,?,?,?,?,?,?)',
                        (e.NS, sym, stamp, stamp, 100.0, 1, 'fresh')) for sym in COMPANIONS])

    def run_monitor(self, when, quotes, companions=True):
        if companions:
            self.seed_companion_quotes(when.date())
        with patch.object(e, 'now', return_value=when):
            return e.monitor(self.db, self.Feed(quotes))

    def evaluate(self, day, when):
        with patch.object(e, 'now', return_value=when):
            return ut.evaluate_session(e, self.db, day, when)

    def flag_row(self):
        rows = self.db.query('SELECT * FROM paper_untradeable_flags WHERE namespace=?', (e.NS,))
        return rows[0] if rows else None

    def events(self, kind):
        return self.db.query('SELECT * FROM paper_events WHERE namespace=? AND event_type=?', (e.NS, kind))

    def test_warning_after_one_missing_session(self):
        self.held_position()
        r = self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.assertEqual(r['fills'], 0)
        # The mark is frozen at the last real price: no update without a
        # valid quote.
        self.assertEqual(self.db.positions()[0]['mark_price'], 100.09)
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['status'], 'ok')
        self.assertEqual(rep['sessions_evaluated'], ['2026-11-11'])
        self.assertEqual(rep['warnings'], ['RELIANCE-EQ'])
        self.assertEqual(rep['flagged'], [])
        row = self.flag_row()
        self.assertIsNotNone(row)
        self.assertEqual(row['status'], 'warning')
        self.assertEqual(row['missing_sessions'], 1)
        self.assertEqual(row['first_missing_session'], '2026-11-11')
        self.assertEqual(row['last_missing_session'], '2026-11-11')
        self.assertEqual(row['last_real_price'], 100.09)
        ev = self.events('stock_quote_missing')
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['severity'], 'WARNING')
        data = json.loads(ev[0]['data_json'])
        self.assertEqual(data['missing_sessions'], 1)
        self.assertEqual(data['reason'], 'quote_missing_session')
        self.assertEqual(self.events('stock_untradeable'), [])
        # Still tradeable: a warning alone blocks nothing.
        self.assertIsNone(ut.blocked(e, self.db, 'RELIANCE-EQ', self.no_quote(), WED))

    def test_untradeable_after_two_missing_sessions(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 11), WED_EOD)
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(rep['sessions_evaluated'], ['2026-11-12'])
        self.assertEqual(rep['warnings'], [])
        self.assertEqual(rep['flagged'], ['RELIANCE-EQ'])
        row = self.flag_row()
        self.assertEqual(row['status'], 'untradeable')
        self.assertEqual(row['missing_sessions'], 2)
        self.assertEqual(row['first_missing_session'], '2026-11-11')
        self.assertEqual(row['last_missing_session'], '2026-11-12')
        self.assertEqual(row['last_real_price'], 100.09)
        self.assertIsNotNone(row['flagged_at'])
        ev = self.events('stock_untradeable')
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['severity'], 'ERROR')
        data = json.loads(ev[0]['data_json'])
        self.assertEqual(data['missing_sessions'], 2)
        self.assertEqual(data['reason'], 'untradeable_stock')
        self.assertEqual(data['last_real_price'], 100.09)
        # The mark is still frozen at the last real price.
        self.assertEqual(self.db.positions()[0]['mark_price'], 100.09)
        # A third missing session updates the count but does not re-alert.
        fri = fixtures.T.replace(day=13, hour=10)
        fri_eod = fixtures.T.replace(day=13, hour=16, minute=10)
        self.run_monitor(fri, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 13), fri_eod)
        self.assertEqual(rep['flagged'], [])
        self.assertEqual(self.flag_row()['missing_sessions'], 3)
        self.assertEqual(len(self.events('stock_untradeable')), 1)

    def test_evaluation_is_idempotent_per_session(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['warnings'], ['RELIANCE-EQ'])
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['status'], 'already_evaluated')
        self.assertEqual(rep['warnings'], [])
        self.assertEqual(self.flag_row()['missing_sessions'], 1)
        self.assertEqual(len(self.events('stock_quote_missing')), 1)

    def test_session_without_monitor_run_is_never_counted(self):
        # No monitor ran on Wed (no quote_audit rows at all): the session
        # is skipped, not counted, and the watermark still advances past it.
        self.held_position()
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['sessions_evaluated'], ['2026-11-11'])
        self.assertEqual(rep['warnings'], [])
        self.assertIsNone(self.flag_row())
        self.assertEqual(self.events('stock_quote_missing'), [])

    def test_new_entries_blocked_while_flagged(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 11), WED_EOD)
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(self.flag_row()['status'], 'untradeable')
        buy = self.signal(strategy=2, eligible='2026-11-12')
        r = e.fill(self.db, buy, self.no_quote(), THU)
        self.assertFalse(r['filled'])
        self.assertEqual(r['reason'], 'UNTRADEABLE_STOCK')
        self.assertEqual(self.db.query('SELECT status FROM paper_signals WHERE namespace=? AND id=?', (e.NS, buy['id']))[0]['status'], 'pending')
        self.assertFalse(self.db.query('SELECT * FROM paper_fills WHERE namespace=? AND strategy=2', (e.NS,)))
        decision = self.db.query('SELECT cause,rule FROM paper_decisions WHERE namespace=? AND correlation_id=?', (e.NS, buy['id']))[0]
        self.assertEqual(decision['cause'], 'UNTRADEABLE_STOCK')
        self.assertEqual(decision['rule'], 'untradeable_stock_blocks_new_entries')
        # The monitor also fills nothing for the flagged stock.
        with patch.object(e, 'now', return_value=THU):
            rep = e.monitor(self.db, self.Feed({'RELIANCE-EQ': self.no_quote()}))
        self.assertEqual(rep['fills'], 0)

    def test_no_exit_fill_is_assumed_for_flagged_stock(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 11), WED_EOD)
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 12), THU_EOD)
        sell = self.signal('SELL', strategy=1)
        r = e.fill(self.db, sell, self.no_quote(), THU)
        self.assertFalse(r['filled'])
        # The position is still open, untouched: no assumed exit.
        pos = self.db.positions()
        self.assertEqual(len(pos), 1)
        self.assertEqual(pos[0]['qty'], 500)
        self.assertFalse(self.db.query("SELECT * FROM paper_fills WHERE namespace=? AND side='SELL'", (e.NS,)))

    def test_clean_quote_clears_flag_and_unblocks_entries(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 11), WED_EOD)
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(self.flag_row()['status'], 'untradeable')
        buy = self.signal(strategy=2, eligible='2026-11-12')
        # A clean quote in the monitor clears the flag before the fill
        # loop, so the pending BUY fills in the same poll.
        rep = self.run_monitor(THU, {'RELIANCE-EQ': self.clean_quote(THU)})
        self.assertEqual(rep['fills'], 1)
        self.assertIsNone(self.flag_row())
        ev = self.events('stock_tradeable_again')
        self.assertEqual(len(ev), 1)
        self.assertEqual(ev[0]['severity'], 'INFO')
        self.assertEqual(json.loads(ev[0]['data_json'])['missing_sessions'], 2)
        pos = self.db.query('SELECT strategy FROM paper_positions WHERE namespace=? AND symbol=? AND qty>0', (e.NS, 'RELIANCE-EQ'))
        self.assertEqual(sorted(p['strategy'] for p in pos), [1, 2])
        self.assertEqual(self.db.query('SELECT status FROM paper_signals WHERE namespace=? AND id=?', (e.NS, buy['id']))[0]['status'], 'filled')

    def test_stale_mark_does_not_blank_total_pnl(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 11), WED_EOD)
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()})
        self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(self.flag_row()['status'], 'untradeable')
        # The daily P&L needs a close bar on the completed session
        # (Wed 2026-11-11) as its prior-close basis.
        self.db.batch([('INSERT INTO daily_ohlcv(symbol,trade_date,close) VALUES(?,?,?)', ('RELIANCE-EQ', '2026-11-11', 100))])
        with patch.object(e, 'now', return_value=THU):
            p = e.pnl(self.db)
        # The frozen mark is the last real price, so the total is still
        # computed; the position shows as stale, not missing.
        self.assertIsNotNone(p['latest_known_total_pnl_INR'])
        self.assertEqual(p['latest_known_total_pnl_INR'], (100.09 - 100.09) * 500)
        self.assertEqual(p['missing_marks'], [])
        self.assertEqual(p['stale_mark_symbols'], ['RELIANCE-EQ'])
        self.assertEqual(p['daily_mark_to_market_pnl_INR'], 500 * 100.09 - 500 * 100)
        with patch.object(e, 'now', return_value=THU):
            fin = a.finance(e, self.db)
        self.assertIsNotNone(fin['gross_total_paise'])
        self.assertEqual(fin['missing_marks'], [])
        self.assertEqual(fin['stale_mark_symbols'], ['RELIANCE-EQ'])

    def test_eod_hook_evaluates_the_session(self):
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        with patch.object(e, 'now', return_value=WED_EOD), patch.object(a.oc, 'closes_for', return_value={'status': 'unavailable', 'reason': 'test_no_bhavcopy'}):
            r = a._eod(e, self.db)
        self.assertEqual(r['untradeable']['warnings'], ['RELIANCE-EQ'])
        self.assertEqual(self.flag_row()['status'], 'warning')
        stored = self.db.query('SELECT report_json FROM paper_eod WHERE namespace=? AND day=?', (e.NS, '2026-11-11'))
        self.assertEqual(len(stored), 1)
        self.assertEqual(json.loads(stored[0]['report_json'])['untradeable']['warnings'], ['RELIANCE-EQ'])


    def test_all_missing_is_outage_no_count_no_warning(self):
        # (a) Grok C6 review: a feed outage must not count. Every
        # watched symbol missing (no accepted quote from anyone) means
        # the session is an outage: no count, no warning, no flag.
        self.held_position()
        r = self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()}, companions=False)
        self.assertEqual(r['fills'], 0)
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['status'], 'ok')
        self.assertEqual(rep['sessions_evaluated'], ['2026-11-11'])
        self.assertEqual(rep.get('outage_sessions'), ['2026-11-11'])
        self.assertEqual(rep['warnings'], [])
        self.assertEqual(rep['flagged'], [])
        self.assertIsNone(self.flag_row())
        self.assertEqual(self.events('stock_quote_missing'), [])
        self.assertEqual(self.events('stock_untradeable'), [])

    def test_one_missing_while_others_quoted_counts(self):
        # (b) Only one symbol missing while the others quoted: the
        # session is usable and the missing symbol counts.
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep.get('outage_sessions'), [])
        self.assertEqual(rep['warnings'], ['RELIANCE-EQ'])
        self.assertEqual(self.flag_row()['missing_sessions'], 1)

    def test_two_all_missing_sessions_still_no_flag(self):
        # (c) Two all-missing sessions in a row: still no flag, because
        # neither session counted.
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()}, companions=False)
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['warnings'], [])
        self.assertIsNone(self.flag_row())
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()}, companions=False)
        rep = self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(rep['warnings'], [])
        self.assertEqual(rep['flagged'], [])
        self.assertIsNone(self.flag_row())
        self.assertEqual(self.events('stock_quote_missing'), [])
        self.assertEqual(self.events('stock_untradeable'), [])

    def test_outage_mid_streak_neither_increments_nor_clears(self):
        # (d) An outage session in the middle of a streak neither
        # increments nor clears the count: Wed counts (1, warning),
        # Thu is an outage (still 1), Fri counts (2, flagged).
        self.held_position()
        self.run_monitor(WED, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 11), WED_EOD)
        self.assertEqual(rep['warnings'], ['RELIANCE-EQ'])
        self.assertEqual(self.flag_row()['missing_sessions'], 1)
        self.assertEqual(self.flag_row()['status'], 'warning')
        # Thu: outage — all missing, no accepted quote from anyone.
        self.run_monitor(THU, {'RELIANCE-EQ': self.no_quote()}, companions=False)
        rep = self.evaluate(date(2026, 11, 12), THU_EOD)
        self.assertEqual(rep.get('outage_sessions'), ['2026-11-12'])
        self.assertEqual(rep['warnings'], [])
        self.assertEqual(rep['flagged'], [])
        # The count is unchanged and the warning is not re-emitted.
        self.assertEqual(self.flag_row()['missing_sessions'], 1)
        self.assertEqual(self.flag_row()['status'], 'warning')
        self.assertEqual(len(self.events('stock_quote_missing')), 1)
        # Fri: missing again while the others quoted — counts to 2.
        fri = fixtures.T.replace(day=13, hour=10)
        fri_eod = fixtures.T.replace(day=13, hour=16, minute=10)
        self.run_monitor(fri, {'RELIANCE-EQ': self.no_quote()})
        rep = self.evaluate(date(2026, 11, 13), fri_eod)
        self.assertEqual(rep['flagged'], ['RELIANCE-EQ'])
        row = self.flag_row()
        self.assertEqual(row['status'], 'untradeable')
        self.assertEqual(row['missing_sessions'], 2)
        self.assertEqual(row['first_missing_session'], '2026-11-11')
        self.assertEqual(row['last_missing_session'], '2026-11-13')


    def test_ensure_runs_create_table_once_per_process(self):
        # Grok C6 review should-fix 1: ensure() must not run CREATE
        # TABLE on every call. Three calls issue the DDL exactly once.
        try:
            delattr(self.db, '_untradeable_table_ensured')
        except AttributeError:
            pass
        calls = []
        orig_batch = self.db.batch

        def counting_batch(statements):
            calls.append(statements)
            return orig_batch(statements)

        with patch.object(self.db, 'batch', side_effect=counting_batch):
            ut.ensure(self.db)
            ut.ensure(self.db)
            ut.ensure(self.db)
        ddl = [s for stmts in calls for (s, _a) in stmts if 'paper_untradeable_flags' in s]
        self.assertEqual(len(ddl), 1)

    def test_migrate_creates_untradeable_flags_table(self):
        # Grok C6 review should-fix 1: Render's migrate path must
        # create the flags table, so a deployed C6 gets it at startup.
        # Simulate a pre-C6 database: drop the table, run migrate, and
        # confirm it is back — without relying on ensure().
        self.db.batch([('DROP TABLE IF EXISTS paper_untradeable_flags', ())])
        try:
            delattr(self.db, '_untradeable_table_ensured')
        except AttributeError:
            pass
        e.migrate(self.db)
        rows = self.db.query("SELECT name FROM sqlite_master WHERE type='table' AND name='paper_untradeable_flags'")
        self.assertEqual(len(rows), 1)
        # And ensure() now works against the recreated table.
        self.assertIsNone(ut.is_flagged(e, self.db, 'RELIANCE-EQ'))


if __name__ == '__main__':
    unittest.main()
