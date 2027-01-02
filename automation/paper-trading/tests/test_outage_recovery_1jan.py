"""Tests for 1 Jan 2027 outage recovery fixes (fix/outage-recovery-1jan)."""
import json
import sqlite3
import sys
import unittest
from datetime import datetime, timedelta
from pathlib import Path
from unittest import mock
from zoneinfo import ZoneInfo

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

import engine as e
import i22_alert
import render_app as ra
import render_full_schedule as rfs
import render_lease as rl
import support_agent as sa

IST = ZoneInfo("Asia/Kolkata")


class _MemDB:
    def __init__(self):
        self.c = sqlite3.connect(":memory:")
        self.c.row_factory = sqlite3.Row
        self.c.executescript(sa.EXTENDED_SUPPORT_SCHEMA)
        self.c.execute(i22_alert.DELIVERIES_SCHEMA)
        self.c.commit()

    def query(self, sql, params=()):
        return [dict(r) for r in self.c.execute(sql, params).fetchall()]

    def batch(self, statements):
        for sql, params in statements:
            self.c.execute(sql, params)
        self.c.commit()


class _FakeTransport:
    def __init__(self):
        self.calls = []

    def __call__(self, channel, message, target):
        self.calls.append((channel, message))
        return True


class OutageRecovery1JanTests(unittest.TestCase):
    def setUp(self):
        i22_alert._reset_delivery_state()

    # Item 5: Telegram one-delivery-per-finding-per-day dedupe
    def test_telegram_dedupe_once_per_finding_per_day_default(self):
        db = _MemDB()
        tr = _FakeTransport()
        env = {"TELEGRAM_BOT_TOKEN": "tok", "TELEGRAM_CHAT_ID": "123"}
        finding = {
            "finding_id": "f1",
            "detector": "worker_down",
            "severity": "SEV1",
            "session_day": "2027-01-01",
            "correlation_id": "worker_down:2027-01-01",
            "status": "OPEN",
            "details": {"reason": "test"},
        }
        r1 = i22_alert.send_alert(db, "paper_v2", finding, env=env, transport=tr, now="2027-01-01T08:20:00+05:30")
        self.assertTrue(r1["delivered"])
        # 2h+ later and 4h+ later on same session day must NOT re-send by default
        r2 = i22_alert.send_alert(db, "paper_v2", finding, env=env, transport=tr, now="2027-01-01T10:21:00+05:30")
        r3 = i22_alert.send_alert(db, "paper_v2", finding, env=env, transport=tr, now="2027-01-01T12:43:00+05:30")
        self.assertEqual(r2["status"], "already_delivered")
        self.assertEqual(r3["status"], "already_delivered")
        self.assertEqual(len(tr.calls), 1)
        # Even after process restart (memory cleared), DB table blocks repeat same day
        i22_alert._reset_delivery_state()
        r4 = i22_alert.send_alert(db, "paper_v2", finding, env=env, transport=tr, now="2027-01-01T14:50:00+05:30")
        self.assertEqual(r4["status"], "already_delivered")
        self.assertEqual(len(tr.calls), 1)
        # Batch deliver_findings also dedupes once per day
        batch = i22_alert.deliver_open_findings(db, "paper_v2", "2027-01-01", [finding], env=env, transport=tr, now="2027-01-01T15:10:00+05:30")
        self.assertEqual(batch[0]["status"], "already_delivered")
        self.assertEqual(len(tr.calls), 1)

    # Item 6: surveillance_snapshot reports failure when evening_snapshot.written is false
    def test_surveillance_snapshot_fails_when_not_written(self):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup._child_env = lambda: {}
        job = {"name": "surveillance_snapshot", "command": "surveillance-snapshot"}
        runner = sup._job_runner(job)
        fake_not_written = {"exit_code": 0, "stdout_tail": json.dumps({"evening_snapshot": {"written": False, "reason": "source_failed"}}), "stderr_tail": ""}
        with mock.patch.object(ra, "run_job_streaming", return_value=fake_not_written):
            res = runner("surveillance_snapshot")
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(res["report_error"], "source_failed")

    def test_surveillance_snapshot_truncated_tail_keeps_reason(self):
        # B08: the full report (flagged-symbol lists) exceeds the
        # 2000-char stdout tail, so only the tail survives; the
        # recorded error must still name why no snapshot was written
        # instead of the generic evening_snapshot_not_written.
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup._child_env = lambda: {}
        job = {"name": "surveillance_snapshot", "command": "surveillance-snapshot"}
        runner = sup._job_runner(job)
        tail = ('"flagged_symbols": ["AAA", "BBB"], '
                '"evening_snapshot": {"written": false, '
                '"reason": "source_not_live_ok_asm"}}')
        fake = {"exit_code": 0, "stdout_tail": tail, "stderr_tail": ""}
        with mock.patch.object(ra, "run_job_streaming", return_value=fake):
            res = runner("surveillance_snapshot")
        self.assertEqual(res["exit_code"], 1)
        self.assertEqual(res["report_error"], "source_not_live_ok_asm")

    def test_surveillance_snapshot_ok_when_written_true(self):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup._child_env = lambda: {}
        job = {"name": "surveillance_snapshot", "command": "surveillance-snapshot"}
        runner = sup._job_runner(job)
        fake_ok = {"exit_code": 0, "stdout_tail": json.dumps({"evening_snapshot": {"written": True, "next_day": "2027-01-04"}}), "stderr_tail": ""}
        with mock.patch.object(ra, "run_job_streaming", return_value=fake_ok):
            res = runner("surveillance_snapshot")
        self.assertEqual(res["exit_code"], 0)
        self.assertNotIn("report_error", res)

    # Item 2: adaptive_eod dispatches directly to live/adaptive_runner.py (no idle engine.py parent)
    def test_adaptive_eod_dispatches_directly_to_adaptive_runner(self):
        sup = ra.Supervisor.__new__(ra.Supervisor)
        sup._child_env = lambda: {}
        job = {"name": "adaptive_eod", "command": "adaptive-eod", "rss_cap_mb": 407, "timeout_s": 1200}
        runner = sup._job_runner(job)
        captured = {}
        def fake_stream(cmd, env, timeout=1800, rss_cap_mb=None):
            captured["cmd"] = cmd
            captured["rss_cap_mb"] = rss_cap_mb
            return {"exit_code": 0, "stdout_tail": json.dumps({"status": "OK", "simulation_status": "SIMULATED"}), "stderr_tail": ""}
        with mock.patch.object(ra, "run_job_streaming", side_effect=fake_stream):
            res = runner("adaptive_eod")
        self.assertEqual(res["exit_code"], 0)
        self.assertTrue(captured["cmd"][1].endswith("live/adaptive_runner.py"))
        self.assertEqual(captured["cmd"][2], "eod")
        self.assertEqual(captured["cmd"][3], "--session")
        self.assertEqual(captured["rss_cap_mb"], 407)

    # Item 4: scan catch-up retries capped at 4 attempts & lease renew frequency lowered
    def test_scan_catch_up_capped_at_max_attempts(self):
        sched = {"jobs": [{"name": "scan", "time": "08:45", "command": "scan", "enabled": True}]}
        now = datetime(2027, 1, 1, 11, 0, tzinfo=IST)
        last_att = {"scan": now - timedelta(minutes=20)}
        due_under = rfs.catch_up_due_jobs(sched, now, set(), e.CFG, last_attempt=last_att, last_outcome={"scan": {"status": "partial", "attempt": 3}})
        self.assertEqual([j["name"] for j in due_under], ["scan"])
        due_at_cap = rfs.catch_up_due_jobs(sched, now, set(), e.CFG, last_attempt=last_att, last_outcome={"scan": {"status": "partial", "attempt": 4}})
        self.assertEqual(due_at_cap, [])

    def test_lease_renew_interval_reduced_safely(self):
        self.assertEqual(rl.LEASE_RENEW_SECONDS, 45)
        self.assertEqual(rl.LEASE_TTL_SECONDS, 150)
        self.assertGreater(rl.LEASE_TTL_SECONDS, rl.LEASE_RENEW_SECONDS * 3)

    # Item 7: quotes_waiting_out_restart_latch handles restart safety on first monitor poll
    def test_quotes_waiting_out_restart_latch_recovers_on_first_poll(self):
        calls = {"n": 0}
        slept = []
        class _Api:
            def quotes(self, syms):
                calls["n"] += 1
                if calls["n"] == 1:
                    raise RuntimeError("market_data_budget_restart_safety")
                return {s: {"price": 100.0} for s in syms}
        out = e.quotes_waiting_out_restart_latch(_Api(), ["DLF-EQ"], sleep=slept.append)
        self.assertEqual(out["DLF-EQ"]["price"], 100.0)
        self.assertEqual(calls["n"], 2)
        self.assertEqual(len(slept), 1)


if __name__ == "__main__":
    unittest.main()
