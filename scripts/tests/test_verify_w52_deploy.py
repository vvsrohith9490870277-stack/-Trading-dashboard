"""N4 tests: W52 deploy smoke verifier. Mocked transport, zero network."""
import contextlib
import hashlib
import io
import json
import sys
import tempfile
import unittest
from pathlib import Path
from urllib.parse import parse_qs, urlparse

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE.parent))

import verify_w52_deploy as verifier


def good_payloads():
    return {
        "/health": (200, {"ok": True, "status": "ok"}),
        "overview:paper_v2": (200, {
            "namespace": "paper_v2", "book": "paper_v2",
            "performance": [{"strategy": i} for i in range(1, 8)]}),
        "regime": (200, {"rows": [{"trade_date": "2026-12-18", "regime": "risk_on"}]}),
        "regime:top_picks": (200, {"rows": [{"trade_date": "2026-12-18",
                                              "regime": "risk_on"}]}),
        "overview:adaptive:live_shadow": (200, {
            "book": "adaptive", "evidence": "live_shadow",
            "rows": [{"strategy": 101, "evidence": "live_shadow"}]}),
        "overview:adaptive:replay": (200, {
            "book": "adaptive", "evidence": "replay",
            "rows": [{"strategy": 201, "evidence": "replay"}]}),
        "adaptive-toppicks:adaptive": (200, {
            "book": "adaptive", "cash_gate": "green",
            "rows": [{"strategy": 101, "symbol": "RELIANCE-EQ"}]}),
    }


class FakeTransport:
    """Records (method, url); serves canned payloads keyed by view/book."""

    def __init__(self, payloads):
        self.payloads = payloads
        self.calls = []

    def __call__(self, url, method="GET"):
        self.calls.append((method, url))
        parsed = urlparse(url)
        if parsed.path.endswith("/health"):
            return self.payloads["/health"]
        q = {k: v[0] for k, v in parse_qs(parsed.query).items()}
        key = q.get("view", "")
        if q.get("book"):
            key += ":" + q["book"]
        if q.get("evidence"):
            key += ":" + q["evidence"]
        if key not in self.payloads:
            return 404, {"error": "not found", "key": key}
        return self.payloads[key]


def statuses(report):
    return {c["name"]: c["status"] for c in report["checks"]}


class HttpCheckTests(unittest.TestCase):
    def test_all_pass_and_get_only(self):
        transport = FakeTransport(good_payloads())
        report = verifier.verify_http("https://example.invalid", transport)
        self.assertTrue(report["ok"], report)
        self.assertTrue(all(s == "PASS" for s in statuses(report).values()))
        self.assertTrue(transport.calls)
        self.assertEqual({m for m, _ in transport.calls}, {"GET"})

    def test_missing_regime_fails_only_regime(self):
        payloads = good_payloads()
        payloads["regime"] = (404, {"error": "nope"})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertFalse(report["ok"])
        self.assertEqual(statuses(report)["regime"], "FAIL")
        self.assertEqual(statuses(report)["health"], "PASS")

    def test_malformed_regime_rows_fail(self):
        payloads = good_payloads()
        payloads["regime"] = (200, {"rows": "not-a-list"})
        payloads["regime:top_picks"] = (200, {"rows": "not-a-list"})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["regime"], "FAIL")

    def test_regime_book_param_must_be_ignored(self):
        payloads = good_payloads()
        payloads["regime:top_picks"] = (200, {"rows": []})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["regime_ignores_book"], "FAIL")

    def test_mixed_evidence_fails(self):
        payloads = good_payloads()
        payloads["overview:adaptive:live_shadow"] = (200, {
            "book": "adaptive", "evidence": "live_shadow",
            "rows": [{"strategy": 101, "evidence": "live_shadow"},
                     {"strategy": 201, "evidence": "replay"}]})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["adaptive_live_shadow"], "FAIL")
        self.assertEqual(statuses(report)["adaptive_replay"], "PASS")

    def test_evidence_envelope_mismatch_fails(self):
        payloads = good_payloads()
        payloads["overview:adaptive:replay"] = (200, {
            "book": "adaptive", "evidence": "live_shadow", "rows": []})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["adaptive_replay"], "FAIL")

    def test_non_200_and_wrong_strategy_count_fail(self):
        payloads = good_payloads()
        payloads["/health"] = (503, {"ok": False})
        payloads["overview:paper_v2"] = (200, {
            "namespace": "paper_v2",
            "performance": [{"strategy": i} for i in range(1, 7)]})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["health"], "FAIL")
        self.assertEqual(statuses(report)["overview_paper_v2"], "FAIL")

    def test_toppicks_requires_cash_gate(self):
        payloads = good_payloads()
        payloads["adaptive-toppicks:adaptive"] = (200, {"book": "adaptive", "rows": []})
        report = verifier.verify_http("https://example.invalid",
                                      FakeTransport(payloads))
        self.assertEqual(statuses(report)["adaptive_toppicks"], "FAIL")

    def test_transport_error_is_fail_not_exception(self):
        def boom(url, method="GET"):
            raise OSError("connection refused")
        report = verifier.verify_http("https://example.invalid", boom)
        self.assertFalse(report["ok"])
        self.assertTrue(all(s == "FAIL" for s in statuses(report).values()))


def canonical_digest(obj):
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode()).hexdigest()


def make_local_root(root, *, freeze_ok=True, coverage="2027-12-31",
                    dry_run=True):
    base = Path(root) / "automation" / "paper-trading"
    base.mkdir(parents=True)
    policy = {"valid_through": coverage}
    (base / "capital_policy.json").write_text(json.dumps(policy))
    digest = canonical_digest(policy if freeze_ok else {"valid_through": "x"})
    (base / "freeze_lock.json").write_text(json.dumps(
        {"files": {"capital_policy.json": digest}}))
    (base / "session_input_policy.json").write_text(json.dumps(
        {"coverage_through": coverage}))
    (base / "render_schedule.json").write_text(json.dumps({"jobs": [
        {"name": "adaptive_archive", "dry_run": dry_run, "enabled": True}]}))
    return str(root)


class SplitUrlTests(unittest.TestCase):
    def test_render_and_vercel_urls_hit_their_own_hosts(self):
        transport = FakeTransport(good_payloads())
        report = verifier.verify_http(
            transport=transport,
            render_url="https://render.invalid",
            vercel_url="https://vercel.invalid")
        self.assertTrue(report["ok"], report)
        urls = [u for _, u in transport.calls]
        self.assertIn("https://render.invalid/health", urls)
        self.assertTrue(all(u.startswith("https://vercel.invalid/api/dashboard")
                            for u in urls if "/api/dashboard" in u))
        self.assertFalse(any(u.startswith("https://render.invalid/api")
                             for u in urls))
        self.assertEqual({m for m, _ in transport.calls}, {"GET"})

    def test_vercel_url_alone_skips_health(self):
        transport = FakeTransport(good_payloads())
        report = verifier.verify_http(
            transport=transport, vercel_url="https://vercel.invalid")
        self.assertTrue(report["ok"], report)
        self.assertNotIn("health", statuses(report))
        self.assertEqual(len(report["checks"]), 6)
        self.assertFalse(any(u.endswith("/health")
                             for _, u in transport.calls))

    def test_render_url_alone_skips_dashboard(self):
        transport = FakeTransport(good_payloads())
        report = verifier.verify_http(
            transport=transport, render_url="https://render.invalid")
        self.assertTrue(report["ok"], report)
        self.assertEqual([c["name"] for c in report["checks"]], ["health"])
        self.assertFalse(any("/api/dashboard" in u
                             for _, u in transport.calls))

    def test_legacy_base_url_still_works(self):
        transport = FakeTransport(good_payloads())
        report = verifier.verify_http("https://example.invalid", transport)
        self.assertTrue(report["ok"], report)
        self.assertEqual(len(report["checks"]), 7)
        self.assertTrue(all(u.startswith("https://example.invalid/")
                            for _, u in transport.calls))


class LocalCheckTests(unittest.TestCase):
    def test_check_local_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = verifier.check_local(make_local_root(tmp))
            self.assertTrue(report["ok"], report)
            self.assertTrue(all(s == "PASS" for s in statuses(report).values()))

    def test_check_local_freeze_mismatch_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = verifier.check_local(make_local_root(tmp, freeze_ok=False))
            self.assertFalse(report["ok"])
            self.assertEqual(statuses(report)["freeze_lock"], "FAIL")

    def test_check_local_archive_not_dry_run_fails(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = verifier.check_local(make_local_root(tmp, dry_run=False))
            self.assertEqual(statuses(report)["adaptive_archive_dry_run"], "FAIL")

    def test_check_local_2027_calendar_absent_is_skip_not_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            report = verifier.check_local(make_local_root(tmp, coverage="2026-12-31"))
            self.assertEqual(statuses(report)["calendar_2027"], "SKIP")

    def test_main_check_local_json_exit_codes(self):
        with tempfile.TemporaryDirectory() as tmp:
            make_local_root(tmp)
            out = io.StringIO()
            with contextlib.redirect_stdout(out):
                code = verifier.main(["--check-local", "--root", tmp, "--json"])
            self.assertEqual(code, 0)
            self.assertTrue(json.loads(out.getvalue())["ok"])


if __name__ == "__main__":
    unittest.main()
