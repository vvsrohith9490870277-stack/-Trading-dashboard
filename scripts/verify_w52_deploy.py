#!/usr/bin/env python3
"""N4: one-go W51+W52 post-deploy smoke verifier (read-only, GET-only).

HTTP mode (``--render-url`` / ``--vercel-url``, or legacy
``--base-url URL`` for both) checks, with GET requests only (never
POST/PUT/DELETE, never any Turso write):

* ``/health`` reachable (HTTP 200).
* ``view=overview&book=paper_v2`` returns exactly the 7 frozen strategies
  (``performance`` or ``strategies`` array of length 7).
* ``view=regime`` returns HTTP 200 ``{rows: [...]}`` and the same rows
  when ``&book=top_picks`` is added (the book param must be ignored).
* ``view=overview&book=adaptive`` with ``evidence=live_shadow`` and with
  ``evidence=replay`` each return a valid envelope for exactly that
  evidence; a row or envelope naming the other evidence is a FAIL
  (evidence is never mixed or summed).
* ``view=adaptive-toppicks&book=adaptive`` returns a valid envelope with
  a top-level ``cash_gate``.

Local mode (``--check-local [--root DIR]``) checks the checkout itself:
``freeze_lock.json`` digests match the policy files (canonical-JSON
sha256, same bytes capital.py/db.mjs compute), 2027 calendar coverage
when present (SKIP, loudly, when coverage still ends in 2026), and the
``adaptive_archive`` schedule job still defaults to ``dry_run: true``.

Exit codes: 0 = all checks PASS (SKIP allowed), 1 = any FAIL,
2 = usage error. Tests inject a mocked transport; zero network in tests.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
import urllib.request
from pathlib import Path

# Row-level evidence labels accepted per requested evidence. Stored modes
# are 'shadow' (live_shadow) and 'replay'; envelopes echo the query label.
_EVIDENCE_ROW_LABELS = {
    "live_shadow": {"live_shadow", "shadow"},
    "replay": {"replay", "replay_only"},
}


def _check(name, ok, detail=""):
    return {"name": name, "status": "PASS" if ok else "FAIL", "detail": detail}


def _default_transport(url, method="GET"):
    if method != "GET":
        raise ValueError(f"GET-only verifier refused method {method}")
    request = urllib.request.Request(url, method="GET")
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            return response.status, response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        return exc.code, exc.read().decode("utf-8", "replace")


def _get(transport, url):
    """Return (status, parsed_json_or_None, error_detail)."""
    try:
        status, body = transport(url, method="GET")
    except Exception as exc:  # transport failure is a FAIL, not a crash
        return None, None, f"transport error: {exc}"
    if isinstance(body, (dict, list)):
        return status, body, ""
    try:
        return status, json.loads(body), ""
    except (TypeError, ValueError):
        return status, None, "body is not JSON"


def verify_http(base_url=None, transport=None, render_url=None,
                vercel_url=None) -> dict:
    """GET-only HTTP checks. --render-url serves /health,
    --vercel-url serves /api/dashboard; legacy base_url fills
    whichever side is not given explicitly. Only-render runs
    just /health; only-vercel runs just the dashboard checks."""
    transport = transport or _default_transport
    render = (render_url or base_url or "").rstrip("/")
    vercel = (vercel_url or base_url or "").rstrip("/")
    api = vercel + "/api/dashboard"
    checks = []

    if render:
        status, body, err = _get(transport, render + "/health")
        ok = status == 200 and not (
            isinstance(body, dict) and body.get("ok") is False)
        checks.append(_check("health", ok, err or f"HTTP {status}"))
    if not vercel:
        return {"ok": all(c["status"] != "FAIL" for c in checks),
                "checks": checks}

    status, body, err = _get(transport, api + "?view=overview&book=paper_v2")
    strategies = None
    if isinstance(body, dict):
        for key in ("performance", "strategies"):
            if isinstance(body.get(key), list):
                strategies = body[key]
                break
    ok = (status == 200 and strategies is not None and len(strategies) == 7
          and body.get("namespace", "paper_v2") == "paper_v2"
          and body.get("book", "paper_v2") == "paper_v2")
    checks.append(_check(
        "overview_paper_v2", ok,
        err or f"HTTP {status}, strategies="
               f"{None if strategies is None else len(strategies)} (want 7)"))

    status, body, err = _get(transport, api + "?view=regime")
    regime_rows = body.get("rows") if isinstance(body, dict) else None
    checks.append(_check(
        "regime", status == 200 and isinstance(regime_rows, list),
        err or f"HTTP {status}, rows="
               f"{len(regime_rows) if isinstance(regime_rows, list) else 'missing'}"))

    status2, body2, err2 = _get(transport, api + "?view=regime&book=top_picks")
    rows2 = body2.get("rows") if isinstance(body2, dict) else None
    checks.append(_check(
        "regime_ignores_book",
        status2 == 200 and isinstance(rows2, list) and rows2 == regime_rows,
        err2 or f"HTTP {status2}, rows match plain regime: {rows2 == regime_rows}"))

    for evidence in ("live_shadow", "replay"):
        status, body, err = _get(
            transport,
            api + f"?view=overview&book=adaptive&evidence={evidence}")
        detail = err or f"HTTP {status}"
        ok = status == 200 and isinstance(body, dict)
        if ok and body.get("book", "adaptive") != "adaptive":
            ok, detail = False, f"book={body.get('book')!r} (want adaptive)"
        if ok and body.get("evidence", evidence) != evidence:
            ok, detail = False, (f"envelope evidence={body.get('evidence')!r} "
                                 f"(want {evidence!r}); evidence mixed")
        if ok:
            rows = body.get("rows")
            if rows is not None and not isinstance(rows, list):
                ok, detail = False, "rows is not a list"
            elif isinstance(rows, list):
                allowed = _EVIDENCE_ROW_LABELS[evidence]
                bad = [r for r in rows if isinstance(r, dict)
                       and (r.get("evidence") or r.get("mode")) is not None
                       and (r.get("evidence") or r.get("mode")) not in allowed]
                if bad:
                    ok, detail = False, (f"{len(bad)} row(s) carry other "
                                         f"evidence; evidence mixed")
            elif not any(k in body for k in ("performance", "strategies", "totals")):
                ok, detail = False, "envelope has no rows/performance/totals"
        checks.append(_check(f"adaptive_{evidence}", ok, detail))

    status, body, err = _get(
        transport, api + "?view=adaptive-toppicks&book=adaptive")
    ok = (status == 200 and isinstance(body, dict)
          and isinstance(body.get("cash_gate"), str) and bool(body["cash_gate"])
          and body.get("book", "adaptive") == "adaptive"
          and (body.get("rows") is None or isinstance(body.get("rows"), list)))
    checks.append(_check(
        "adaptive_toppicks", ok,
        err or f"HTTP {status}, cash_gate="
               f"{body.get('cash_gate') if isinstance(body, dict) else None!r}"))

    return {"ok": all(c["status"] != "FAIL" for c in checks), "checks": checks}


def _canonical_digest(obj) -> str:
    text = json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def check_local(root: str = ".") -> dict:
    base = Path(root) / "automation" / "paper-trading"
    checks = []

    try:
        lock = json.loads((base / "freeze_lock.json").read_text())
        files = lock.get("files") or {}
        mismatched = []
        for name, digest in files.items():
            try:
                actual = _canonical_digest(
                    json.loads((base / name).read_text()))
            except (OSError, ValueError):
                actual = None
            if actual != digest:
                mismatched.append(name)
        checks.append(_check(
            "freeze_lock", bool(files) and not mismatched,
            f"{len(files)} locked file(s)"
            + (f", mismatch: {', '.join(mismatched)}" if mismatched else "")))
    except (OSError, ValueError) as exc:
        checks.append(_check("freeze_lock", False, f"unreadable: {exc}"))

    coverage = None
    for name, key in (("session_input_policy.json", "coverage_through"),
                      ("capital_policy.json", "valid_through"),
                      ("charge_policy.json", "valid_through")):
        try:
            value = json.loads((base / name).read_text()).get(key)
        except (OSError, ValueError):
            value = None
        if isinstance(value, str) and (coverage is None or value > coverage):
            coverage = value
    if coverage is not None and coverage >= "2027-01-01":
        checks.append(_check("calendar_2027", True,
                             f"coverage/validity through {coverage}"))
    else:
        checks.append({"name": "calendar_2027", "status": "SKIP",
                       "detail": f"2027 coverage not present "
                                 f"(latest through {coverage}); WP-2 renewal "
                                 f"must land before 2027-01-01"})

    try:
        schedule = json.loads((base / "render_schedule.json").read_text())
        job = next((j for j in schedule.get("jobs", [])
                    if j.get("name") == "adaptive_archive"), None)
        checks.append(_check(
            "adaptive_archive_dry_run",
            job is not None and job.get("dry_run") is True,
            "adaptive_archive dry_run="
            f"{None if job is None else job.get('dry_run')} (want true)"))
    except (OSError, ValueError) as exc:
        checks.append(_check("adaptive_archive_dry_run", False,
                             f"unreadable schedule: {exc}"))

    return {"ok": all(c["status"] != "FAIL" for c in checks), "checks": checks}


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--base-url",
                        help="legacy single-host base URL (both checks)")
    parser.add_argument("--render-url",
                        help="Render base URL (/health check)")
    parser.add_argument("--vercel-url",
                        help="Vercel base URL (/api/dashboard checks)")
    parser.add_argument("--check-local", action="store_true")
    parser.add_argument("--root", default=".")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    if not (args.base_url or args.render_url or args.vercel_url) \
            and not args.check_local:
        parser.error("give --render-url/--vercel-url/--base-url "
                     "and/or --check-local")
    checks = []
    if args.check_local:
        checks += check_local(args.root)["checks"]
    if args.base_url or args.render_url or args.vercel_url:
        checks += verify_http(args.base_url, render_url=args.render_url,
                              vercel_url=args.vercel_url)["checks"]
    report = {"ok": all(c["status"] != "FAIL" for c in checks),
              "checks": checks}
    if args.json:
        print(json.dumps(report, indent=2, sort_keys=True))
    else:
        for c in checks:
            print(f"{c['status']:<4} {c['name']:<28} {c['detail']}")
        print("PASS" if report["ok"] else "FAIL")
    return 0 if report["ok"] else 1


if __name__ == "__main__":
    sys.exit(main())
