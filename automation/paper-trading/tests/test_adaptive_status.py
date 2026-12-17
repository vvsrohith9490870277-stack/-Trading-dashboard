"""WP-A: archive_coverage known-blocked truthfulness (SM-9).

Junior Muse's fix/adaptive-blocked-visibility-w51 records a
BLOCKED adaptive_eod run as blocked and alerts SEV1. The missing
piece: while the bhavcopy backfill is known-incomplete (archive
max date far behind, e.g. 2024-11-12), archive_coverage must not
raise a fresh SEV1 every evening. It reports one stable SEV2
known-blocked finding naming the archive max date. A truly empty
archive stays SEV1, and a stall after recent coverage (regression)
stays SEV1.
"""
import sqlite3
import sys
import unittest
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))
sys.path.insert(0, str(HERE))

import read_budget
import support_agent as sa
from test_support_phase2 import ARCHIVE_SCHEMA, CONFIG, DAY, MemDB

IST = ZoneInfo('Asia/Kolkata')
EVENING = datetime(2026, 11, 23, 18, 15, tzinfo=IST)
NEXT_EVENING = datetime(2026, 11, 25, 18, 15, tzinfo=IST)


class ArchiveKnownBlockedTests(unittest.TestCase):
    def setUp(self):
        self.db = MemDB()
        sa.init(self.db, include_extended=True)
        self.db.batch([(s.strip(), ()) for s in ARCHIVE_SCHEMA.split(';')
                       if s.strip()])

    def _fill(self, dates):
        for d in dates:
            self.db.batch([(
                'INSERT INTO bhavcopy_series_archive(trade_date,symbol,'
                'series,open,high,low,close,volume,turnover,isin,source,'
                'data_hash,recorded_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?)',
                (d, 'SYM0-EQ', 'EQ', 100, 101, 99, 100, 1000, 100000.0,
                 None, 'TEST', 'hash', d + 'T18:00:00+05:30'))])

    def test_backfill_incomplete_one_stable_sev2(self):
        # Archive exists but stops in 2024: known backfill gap.
        self._fill(['2024-11-11', '2024-11-12'])
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, EVENING, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        f = findings[0]
        self.assertEqual(f['severity'], 'SEV2')
        self.assertEqual(f['details']['reason'],
                         'archive_backfill_incomplete')
        self.assertEqual(f['details']['archive_max_date'], '2024-11-12')
        self.assertTrue(f['details']['known_blocked'])
        # Stable correlation: next evening is the same finding,
        # not a fresh SEV1.
        again = sa._detect_archive_coverage(
            self.db, CONFIG, '2026-11-25', NEXT_EVENING,
            read_budget.PostSyncBudget())
        self.assertEqual(len(again), 1)
        self.assertEqual(again[0]['correlation_id'], f['correlation_id'])
        self.assertEqual(again[0]['severity'], 'SEV2')

    def test_truly_empty_archive_stays_sev1(self):
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, EVENING, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'], 'archive_empty')

    def test_stall_after_recent_coverage_stays_sev1(self):
        # Regression: recent dates present, latest missing.
        self._fill(['2026-11-20', '2026-11-19', '2026-11-18',
                    '2026-11-17'])
        findings = sa._detect_archive_coverage(
            self.db, CONFIG, DAY, EVENING, read_budget.PostSyncBudget())
        self.assertEqual(len(findings), 1)
        self.assertEqual(findings[0]['severity'], 'SEV1')
        self.assertEqual(findings[0]['details']['reason'],
                         'archive_stalled')

    def test_complete_archive_quiet(self):
        self._fill(['2026-11-23', '2026-11-20', '2026-11-19',
                    '2026-11-18', '2026-11-17'])
        self.assertEqual(
            sa._detect_archive_coverage(
                self.db, CONFIG, DAY, EVENING,
                read_budget.PostSyncBudget()), [])


if __name__ == '__main__':
    unittest.main()
