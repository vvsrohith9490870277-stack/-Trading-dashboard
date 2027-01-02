"""WP-52.4 (S3): protected_counts must count protected namespaces with
one GROUP BY per namespace table only -- no whole-table totals, no
counts for tables without a namespace column -- while the guard still
trips on any protected-row change (including from zero).

Offline: local in-memory SQLite fake, statement counting. No Turso.
"""
import sqlite3
import sys
import unittest
from pathlib import Path

HERE = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(HERE))
sys.path.insert(0, str(HERE.parent / 'automation' / 'paper-trading'))

import adaptive_runner as ar


class CountingRO:
    """Read-only fake over sqlite3 speaking query()/many(), counting
    every statement dispatched."""

    def __init__(self, conn):
        self.conn = conn
        self.statements = []

    def query(self, sql, args=()):
        self.statements.append(sql)
        cur = self.conn.execute(sql, tuple(args))
        cols = [d[0] for d in cur.description]
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def many(self, queries):
        return [self.query(sql, args) for sql, args in queries]


def build_conn():
    conn = sqlite3.connect(':memory:')
    conn.executescript(
        """
        CREATE TABLE paper_fills(namespace TEXT, id INTEGER);
        CREATE TABLE paper_positions(namespace TEXT, symbol TEXT);
        CREATE TABLE adaptive_tracks(namespace TEXT, strategy INTEGER);
        CREATE TABLE daily_ohlcv(trade_date TEXT, symbol TEXT);
        CREATE TABLE weird(namespace_x TEXT, note TEXT);
        INSERT INTO paper_fills VALUES ('paper_v2', 1), ('paper_v2', 2),
                                       ('adaptive_v1', 3);
        INSERT INTO paper_positions VALUES ('paper_v1', 'TCS');
        INSERT INTO adaptive_tracks VALUES ('adaptive_v1', 101);
        INSERT INTO daily_ohlcv VALUES ('2026-12-16', 'TCS');
        INSERT INTO weird VALUES ('paper_v2', 'not a namespace column');
        """)
    conn.commit()
    return conn


class ProtectedCountsW52(unittest.TestCase):
    def setUp(self):
        self.conn = build_conn()
        self.ro = CountingRO(self.conn)
        self.protected = list(ar.CFG['protected_namespaces'])

    def tearDown(self):
        self.conn.close()

    def test_only_namespace_tables_and_protected_namespaces(self):
        counts = ar.protected_counts(self.ro)
        expected = {
            '%s|%s' % (table, ns): 0
            for table in ('paper_fills', 'paper_positions',
                          'adaptive_tracks')
            for ns in self.protected
        }
        expected['paper_fills|paper_v2'] = 2
        expected['paper_positions|paper_v1'] = 1
        # adaptive_v1 rows are not protected and never counted; tables
        # without a namespace column (daily_ohlcv, weird.namespace_x)
        # and whole-table totals (|*) are gone.
        self.assertEqual(counts, expected)

    def test_statement_count_bounded_by_namespace_tables(self):
        ar.protected_counts(self.ro)
        namespace_tables = 3
        # 1 sqlite_master discovery + 1 GROUP BY per namespace table.
        self.assertLessEqual(len(self.ro.statements),
                             namespace_tables * 2)
        self.assertEqual(len(self.ro.statements), namespace_tables + 1)
        group_bys = [s for s in self.ro.statements
                     if 'GROUP BY' in s.upper()]
        self.assertEqual(len(group_bys), namespace_tables)
        for sql in self.ro.statements:
            self.assertNotIn('daily_ohlcv', sql.split('sqlite_master')[0]
                             if 'sqlite_master' not in sql else '')
            if 'sqlite_master' not in sql:
                self.assertNotIn('weird', sql)
                self.assertNotIn('daily_ohlcv', sql)

    def test_guard_trips_on_protected_change_including_from_zero(self):
        before = ar.protected_counts(self.ro)
        self.conn.execute(
            "INSERT INTO paper_positions VALUES ('paper_demo_v1', 'INFY')")
        self.conn.execute(
            "INSERT INTO paper_fills VALUES ('paper_v2', 4)")
        self.conn.commit()
        after = ar.protected_counts(self.ro)
        changed = ar.protected_changed(before, after)
        self.assertEqual(changed['paper_positions|paper_demo_v1'], (0, 1))
        self.assertEqual(changed['paper_fills|paper_v2'], (2, 3))

    def test_b27_append_only_tables_not_counted_mutable_still_guarded(self):
        # B27 read burn: counting protected rows in append-only
        # audit/history tables scans 100K+ rows per call. They are
        # excluded; mutable book/state tables and unclassified new
        # tables are still counted (fail-closed).
        self.conn.executescript(
            """
            CREATE TABLE paper_events(namespace TEXT, event_id TEXT);
            CREATE TABLE paper_quote_audit(namespace TEXT, id INTEGER);
            CREATE TABLE paper_qualifier_states(namespace TEXT,
                                                bar_date TEXT);
            CREATE TABLE brand_new_table(namespace TEXT, id INTEGER);
            INSERT INTO paper_events VALUES ('paper_v2', 'e1');
            INSERT INTO paper_quote_audit VALUES ('paper_v2', 1);
            INSERT INTO paper_qualifier_states
                VALUES ('paper_v2', '2026-12-16');
            INSERT INTO brand_new_table VALUES ('paper_v2', 1);
            """)
        self.conn.commit()
        counts = ar.protected_counts(self.ro)
        for table in ('paper_events', 'paper_quote_audit',
                      'paper_qualifier_states'):
            self.assertFalse(
                any(k.startswith(table + '|') for k in counts), table)
            self.assertTrue(
                all(table not in sql for sql in self.ro.statements
                    if 'sqlite_master' not in sql), table)
        self.assertEqual(counts['brand_new_table|paper_v2'], 1)
        self.assertEqual(counts['paper_fills|paper_v2'], 2)
        self.assertEqual(counts['paper_positions|paper_v1'], 1)
        # A protected append-only insert does not trip the guard; a
        # protected mutable-book insert still does.
        self.conn.execute(
            "INSERT INTO paper_events VALUES ('paper_v2', 'e2')")
        self.conn.commit()
        self.assertEqual(
            ar.protected_changed(counts, ar.protected_counts(self.ro)),
            {})
        self.conn.execute(
            "INSERT INTO paper_positions VALUES ('paper_v2', 'INFY')")
        self.conn.commit()
        changed = ar.protected_changed(
            counts, ar.protected_counts(self.ro))
        self.assertEqual(changed['paper_positions|paper_v2'], (0, 1))

    def test_b27_money_ledger_tables_restored_and_cheap(self):
        # B27 rework: closed trades / fill costs / cash credits /
        # equity closes / DP debits move paper money, so they stay
        # in protected_counts. Cheap because each PRIMARY KEY starts
        # with namespace: the count is a PK-prefix seek, no SCAN.
        money = {
            'paper_closed_trades':
                'CREATE TABLE paper_closed_trades(namespace TEXT NOT NULL,'
                ' book TEXT NOT NULL, strategy INTEGER NOT NULL,'
                ' trade_id TEXT NOT NULL, net_pnl_paise INTEGER NOT NULL,'
                ' closed_at TEXT NOT NULL,'
                ' PRIMARY KEY(namespace,book,trade_id))',
            'paper_fill_costs':
                'CREATE TABLE paper_fill_costs(namespace TEXT NOT NULL,'
                ' fill_id INTEGER NOT NULL, day TEXT NOT NULL,'
                ' PRIMARY KEY(namespace,fill_id))',
            'paper_cash_credits':
                'CREATE TABLE paper_cash_credits(namespace TEXT NOT NULL,'
                ' strategy INTEGER NOT NULL, symbol TEXT NOT NULL,'
                ' ex_date TEXT NOT NULL, kind TEXT NOT NULL,'
                ' PRIMARY KEY(namespace,strategy,symbol,ex_date,kind))',
            'paper_equity_closes':
                'CREATE TABLE paper_equity_closes(namespace TEXT NOT NULL,'
                ' book TEXT NOT NULL, strategy INTEGER NOT NULL,'
                ' day TEXT NOT NULL,'
                ' PRIMARY KEY(namespace,book,strategy,day))',
            'paper_dp_debits':
                'CREATE TABLE paper_dp_debits(namespace TEXT NOT NULL,'
                ' day TEXT NOT NULL, isin TEXT NOT NULL,'
                ' PRIMARY KEY(namespace,day,isin))',
        }
        for ddl in money.values():
            self.conn.execute(ddl)
        self.conn.execute(
            "INSERT INTO paper_fill_costs VALUES ('paper_v2', 1,"
            " '2027-01-02')")
        self.conn.commit()
        for table in money:
            self.assertNotIn(table, ar.APPEND_ONLY_TABLES)
        counts = ar.protected_counts(self.ro)
        for table in money:
            for ns in self.protected:
                self.assertIn('%s|%s' % (table, ns), counts)
        self.assertEqual(counts['paper_fill_costs|paper_v2'], 1)
        # EQP: each money count seeks the namespace PK prefix.
        placeholders = ','.join('?' * len(self.protected))
        for table in money:
            sql = ('SELECT namespace, COUNT(*) AS n FROM "%s" '
                   'WHERE namespace IN (%s) GROUP BY namespace'
                   % (table, placeholders))
            lines = [r[3] for r in self.conn.execute(
                'EXPLAIN QUERY PLAN ' + sql, tuple(self.protected))]
            self.assertTrue(
                any(l.startswith('SEARCH %s' % table) for l in lines),
                (table, lines))
            self.assertFalse(
                any(l.startswith('SCAN %s' % table) for l in lines),
                (table, lines))
        # A protected money-ledger insert trips the guard.
        self.conn.execute(
            "INSERT INTO paper_cash_credits VALUES ('paper_v2', 1,"
            " 'ABB-EQ', '2027-01-02', 'dividend')")
        self.conn.commit()
        changed = ar.protected_changed(
            counts, ar.protected_counts(self.ro))
        self.assertEqual(changed['paper_cash_credits|paper_v2'], (0, 1))

    def test_guard_quiet_on_adaptive_and_unprotected_changes(self):
        before = ar.protected_counts(self.ro)
        self.conn.execute(
            "INSERT INTO adaptive_tracks VALUES ('adaptive_v1', 102)")
        self.conn.execute(
            "INSERT INTO paper_fills VALUES ('adaptive_v1', 5)")
        self.conn.execute(
            "INSERT INTO daily_ohlcv VALUES ('2026-12-17', 'TCS')")
        self.conn.commit()
        after = ar.protected_counts(self.ro)
        self.assertEqual(ar.protected_changed(before, after), {})


if __name__ == '__main__':
    unittest.main()
