"""WP-B (Sprint W51, SM-9): daily Bhavcopy archive top-up + fill budget estimate.

The archive (bhavcopy_series_archive) has no daily top-up today: after the
one-time backfill it would go stale again within a day, and the adaptive
coverage gate (live/adaptive_daily.evaluate_freshness) requires an official
Bhavcopy row for the session day itself. This tool adds the latest missing
session(s) after sync_history. It is a tool, not a scheduled job yet: the
render_schedule.json entry is proposed in the WP-B report and must land
with render_app dispatch wiring (Junior Muse's fix/scan-finalise-w51 owns
those files this sprint).

Safety shape (mirrors bhavcopy_backfill / daily_db_sync conventions):
  - Dry-run by default: prints the plan (missing dates + budget estimate),
    fetches nothing, writes nothing. Writing needs an explicit --live.
  - Market hours 09:15-15:30 IST are refused (exit 4), live or dry-run.
  - Bounded: at most --max-dates sessions per run (default 5, hard cap 10),
    at most --max-rows-per-date rows ingested per date (default 6000), a
    date with fewer than --min-rows-per-date parsed rows is refused as a
    partial file, and a whole-run row cap stops the run.
  - Idempotent: dates already in the archive are skipped (one skip-scan
    query, no per-date COUNT); the ingest itself is an upsert on
    (trade_date, symbol), so a re-run converges to the same rows.
  - A date NSE has not published yet (404 on every form) is reported as
    not_yet_published and is NOT recorded as no_session here: the same
    evening it may still appear. Exit 2 tells the caller to retry later.
  - No credentials are read or printed by this module. --db turso reuses
    bhavcopy_backfill.open_turso_db (fails fast, names only).

Exit codes: 0 done / nothing missing / dry-run plan ok; 2 incomplete
(some date not yet published or fetch-failed, retry later); 3 every
attempted date fetch-failed (NSE refusing, back off); 4 market-hours
refusal. The printed JSON carries the same decision in 'exit_code'.

Usage:
  archive_topup.py                       # dry-run plan for recent sessions
  archive_topup.py --live --db turso     # fetch + ingest missing sessions
  archive_topup.py --estimate --from 2024-07-08 --to 2026-12-18 \
      --filled-dates 79                  # full-fill budget, no DB, no fetch
"""
import argparse, json, os, sys, time, urllib.error, urllib.parse, urllib.request
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(LIB)); sys.path.insert(0, str(HERE))
import bhavcopy_backfill as bb            # noqa: E402
import pit_archive as pit                 # noqa: E402

IST = ZoneInfo('Asia/Kolkata')
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)
MAX_DATES_HARD_CAP = 10
# Measured on the partial fill: 172,986 rows / 79 dates = 2,190 rows/date
# (2024 era). The ~1.89M rows / ~630 dates planning target implies
# ~3,000 rows/date for recent sessions. Estimates carry both ends.
ROWS_PER_DATE_LOW = 2190
ROWS_PER_DATE_HIGH = 3000
# Archive row + (trade_date,symbol) PK index + (trade_date,series,symbol)
# index, measured-order estimate; verify against a probe date before a
# real fill (see WP-B runbook).
BYTES_PER_ROW_LOW = 250
BYTES_PER_ROW_HIGH = 450
# daily_db_sync copies the archive by recorded_at window: per-table cap
# 160,000 rows/run, total cap 400,000, 3-day window (daily_db_sync.py).
SYNC_ARCHIVE_CAP_PER_RUN = 160000
TURSO_FREE_WRITES_PER_MONTH = 10_000_000


def in_market_hours(now_ist):
    t = now_ist.timetz().replace(tzinfo=None)
    return MARKET_OPEN <= t < MARKET_CLOSE


def recent_session_days(today, lookback_days=10):
    """Session days in [today-lookback, today] per the backfill calendar."""
    frm = (today - timedelta(days=lookback_days)).isoformat()
    return bb.session_days(frm, today.isoformat())


def plan_topup(days, filled, known_no_session=()):
    """Split candidate days into missing / already_filled / known_no_session."""
    filled = set(filled or ())
    known = set(known_no_session or ())
    return {
        'missing': [d for d in days if d not in filled and d not in known],
        'already_filled': [d for d in days if d in filled],
        'known_no_session': [d for d in days if d in known and d not in filled],
    }


def estimate_budget(missing_dates, rows_per_date_low=ROWS_PER_DATE_LOW,
                    rows_per_date_high=ROWS_PER_DATE_HIGH, with_bands=False,
                    requests_per_minute=20):
    """Read/write/storage budget for filling `missing_dates` archive dates.

    Pure arithmetic on stated assumptions (no DB, no fetch) so the Sat
    fill decision (D7) can be made before anything runs. Writes count
    archive rows on the live DB; the nightly db_sync then copies the
    same rows to DB1 and DB3 (archive table only — the price-band
    table is not in the sync plan, SM-19), subject to its per-run cap
    and 3-day recorded_at window. Reads are the filled-set skip-scan
    (~1 row/date) plus upsert index probes (~1 row/row written; Turso
    row-read accounting for ON CONFLICT probes is an assumption to
    verify on the first tranche, not a measured fact).
    """
    n = int(missing_dates)
    rows_low, rows_high = n * rows_per_date_low, n * rows_per_date_high
    band_rows_low = rows_low if with_bands else 0
    band_rows_high = rows_high if with_bands else 0
    requests = n * (2 if with_bands else 1)  # UDiFF zip (+ sec_list)
    return {
        'missing_dates': n,
        'rows_per_date_assumed': [rows_per_date_low, rows_per_date_high],
        'archive_rows': [rows_low, rows_high],
        'band_rows_if_with_bands': [band_rows_low, band_rows_high],
        'live_db_writes': [rows_low + band_rows_low, rows_high + band_rows_high],
        'live_db_writes_pct_of_free_month': [
            round(100.0 * (rows_low + band_rows_low) / TURSO_FREE_WRITES_PER_MONTH, 1),
            round(100.0 * (rows_high + band_rows_high) / TURSO_FREE_WRITES_PER_MONTH, 1)],
        'sync_copy_writes_each_target_db': [rows_low, rows_high],
        'sync_runs_needed_at_archive_cap': [
            -(-rows_low // SYNC_ARCHIVE_CAP_PER_RUN),
            -(-rows_high // SYNC_ARCHIVE_CAP_PER_RUN)],
        'reads_skip_scan_plus_upsert_probes': [n + rows_low, n + rows_high],
        'storage_bytes_archive': [rows_low * BYTES_PER_ROW_LOW,
                                  rows_high * BYTES_PER_ROW_HIGH],
        'nse_requests_minimum': requests,
        'nse_minutes_at_rate_cap': round(requests / max(1, requests_per_minute), 1),
        'assumptions': [
            'rows/date from measured partial fill (low) and planning target (high)',
            'one Turso row-write per archive row; upsert re-ingest rewrites every row',
            'db_sync archive cap 160k rows/run, 3-day recorded_at window, 2 target DBs',
            'band rows estimated at archive rows/date when with_bands (unmeasured)',
        ],
    }


PROXY_SECRET_HEADER = 'x-nse-bhavcopy-secret'


def fetch_via_proxy(day, raw_dir, proxy_url=None, secret=None, opener=None,
                    timeout=None, max_bytes=None):
    """Fetch one session file through the Vercel egress proxy (B10).

    Direct NSE archive fetches from Render get HTTP 403 (Akamai); the
    proxy only serves allowlisted official forms for ?date=YYYY-MM-DD.
    Fail closed: no proxy URL or no secret -> fetch_failed, never an
    unauthenticated or unbounded request. The downloaded file still
    goes through parse_official_file, so its TradDt must match `day`.
    """
    cfg = bb.BF
    proxy_url = proxy_url or os.environ.get('NSE_BHAVCOPY_PROXY_URL') or cfg.get('vercel_bhavcopy_url')
    if not proxy_url:
        return {'status': 'fetch_failed', 'error': 'bhavcopy_proxy_not_configured',
                'attempts': [{'form': 'proxy', 'http_status': None, 'outcome': 'not_configured'}]}
    if secret is None:
        env_name = cfg.get('vercel_bhavcopy_secret_env') or 'NSE_BHAVCOPY_SECRET'
        secret = os.environ.get(env_name) or os.environ.get('NSE_SURVEILLANCE_SECRET') or ''
    if not secret:
        return {'status': 'fetch_failed', 'error': 'bhavcopy_proxy_secret_unset',
                'attempts': [{'form': 'proxy', 'http_status': None, 'outcome': 'secret_unset'}]}
    timeout = int(timeout or cfg.get('vercel_bhavcopy_timeout_seconds') or 30)
    max_bytes = int(max_bytes or cfg.get('vercel_bhavcopy_max_bytes') or 5_000_000)
    url = proxy_url + ('&' if '?' in proxy_url else '?') + urllib.parse.urlencode({'date': day})
    req = urllib.request.Request(url, headers={PROXY_SECRET_HEADER: secret,
                                                'accept': 'application/zip,text/csv'})
    open_fn = opener or urllib.request.urlopen
    try:
        with open_fn(req, timeout=timeout) as resp:
            raw = resp.read(max_bytes + 1)
            form = (resp.headers.get('x-bhavcopy-form') or 'udiff').strip()
    except urllib.error.HTTPError as e:
        status = 'no_session' if e.code == 404 else 'fetch_failed'
        return {'status': status, 'error': f'bhavcopy_proxy_http_{e.code}',
                'attempts': [{'form': 'proxy', 'http_status': e.code,
                              'outcome': f'http_{e.code}'}]}
    except Exception as e:
        return {'status': 'fetch_failed',
                'error': f'bhavcopy_proxy_{type(e).__name__}'[:160],
                'attempts': [{'form': 'proxy', 'http_status': None, 'outcome': 'error'}]}
    if not raw or len(raw) > max_bytes:
        return {'status': 'fetch_failed', 'error': 'bhavcopy_proxy_bad_size',
                'attempts': [{'form': 'proxy', 'http_status': 200, 'outcome': 'bad_size'}]}
    names = {f: n for f, _u, n in bb.official_archive_candidates(day)}
    name = names.get(form) or names['udiff']
    raw_dir = Path(raw_dir); raw_dir.mkdir(parents=True, exist_ok=True)
    dest = raw_dir / name
    dest.write_bytes(raw)
    try:
        rows, raw_n, form2, source = bb.parse_official_file(dest, day)
    except ValueError as e:
        if 'mismatch' not in str(e) and dest.exists():
            dest.unlink()
        status = 'no_session' if 'mismatch' in str(e) else 'fetch_failed'
        return {'status': status, 'error': str(e)[:160],
                'attempts': [{'form': 'proxy', 'http_status': 200,
                              'outcome': 'parse_error', 'error': str(e)[:160]}]}
    return {'status': 'ok', 'form': form2, 'source': source, 'path': str(dest),
            'rows': rows, 'rows_kept': len(rows), 'raw_rows': raw_n,
            'from_cache': False, 'via_proxy': True,
            'attempts': [{'form': 'proxy', 'http_status': 200, 'outcome': 'success'}]}


def with_proxy_fallback(direct_fetch, proxy_fetch):
    """Direct NSE first; proxy only when direct was refused (403/429).

    404/no_session (not yet published) and successes never hit the
    proxy, so publication honesty and request counts stay unchanged.
    """
    def fetch(day):
        got = direct_fetch(day)
        refused = got.get('status') == 'fetch_failed' and any(
            a.get('http_status') in (403, 429) for a in got.get('attempts') or [])
        if not refused:
            return got
        proxied = proxy_fetch(day)
        proxied['attempts'] = list(got.get('attempts') or []) + list(proxied.get('attempts') or [])
        return proxied
    return fetch


def run_topup(db, days, live=False, fetch=None, ingest=None, now_ist=None,
              max_dates=5, max_rows_per_date=6000, min_rows_per_date=100,
              max_total_rows=20000, raw_dir=None, gap=3.0, sleep=time.sleep):
    """Plan (dry-run) or execute (live) a bounded top-up. Fetch/ingest are
    injectable so tests never touch NSE or a real DB.

    fetch(day) -> obtain_session_file-shaped dict; ingest(db, rows, day,
    source) -> {'ingested': n}. Defaults reuse the backfill machinery.
    """
    now_ist = now_ist or datetime.now(IST)
    if in_market_hours(now_ist):
        return {'status': 'refused_market_hours', 'exit_code': 4,
                'exit_reason': 'market_hours_0915_1530_ist', 'live': bool(live),
                'detail': []}
    max_dates = max(1, min(int(max_dates), MAX_DATES_HARD_CAP))
    filled = bb.filled_trade_dates(db, start=min(days) if days else None,
                                   end=max(days) if days else None) if db is not None else None
    plan = plan_topup(days, filled or ())
    todo = plan['missing'][-max_dates:]  # latest sessions first priority
    deferred = plan['missing'][:-max_dates] if len(plan['missing']) > max_dates else []
    result = {'status': 'dry_run' if not live else 'live', 'live': bool(live),
              'candidate_days': list(days), 'plan': plan,
              'todo': todo, 'deferred_beyond_max_dates': deferred,
              'filled_set_known': filled is not None, 'detail': []}
    if not live:
        if filled is None:
            result['note'] = ('filled set unknown (no DB opened in dry-run): '
                              'todo is an upper bound, live run skips filled dates')
        result['estimate'] = estimate_budget(len(todo))
        result['exit_code'] = 0
        result['exit_reason'] = 'dry_run_plan' if todo else 'nothing_missing'
        return result
    if db is None:
        raise ValueError('live_topup_needs_db')
    if fetch is None:
        session = bb.NseBrowserSession(timeout=bb.BF['request_timeout_seconds'])
        session.warmup()
        raw = Path(raw_dir) if raw_dir else HERE.parent / bb.BF['raw_dir']
        direct = lambda d: bb.obtain_session_file(  # noqa: E731
            d, raw, session=session, timeout=bb.BF['request_timeout_seconds'],
            retries=int(bb.BF.get('fetch_retries') or 3), gap=gap)
        fetch = with_proxy_fallback(direct, lambda d: fetch_via_proxy(d, raw))
    if ingest is None:
        ingest = lambda db_, rows, d, source: pit.ingest_bhavcopy_series(  # noqa: E731
            db_, rows, trade_date=d, source=source)
    total_rows = 0
    for d in todo:
        got = fetch(d)
        status = got.get('status')
        if status == 'no_session':
            result['detail'].append({'date': d, 'status': 'not_yet_published'})
            sleep(gap); continue
        if status != 'ok':
            result['detail'].append({'date': d, 'status': 'fetch_failed',
                                     'error': str(got.get('error') or status)[:160]})
            sleep(gap); continue
        rows = got.get('rows') or []
        if len(rows) < min_rows_per_date or len(rows) > max_rows_per_date:
            result['detail'].append({'date': d, 'status': 'refused_row_count',
                                     'rows': len(rows),
                                     'bounds': [min_rows_per_date, max_rows_per_date]})
            sleep(gap); continue
        if total_rows + len(rows) > max_total_rows:
            result['detail'].append({'date': d, 'status': 'deferred_total_row_cap',
                                     'rows': len(rows)})
            continue
        res = ingest(db, rows, d, got.get('source') or 'NSE_BHAVCOPY_UDIFF')
        total_rows += int(res.get('ingested') or 0)
        result['detail'].append({'date': d, 'status': 'ingested',
                                 'ingested': int(res.get('ingested') or 0),
                                 'source': got.get('source')})
        sleep(gap)
    result['total_rows_ingested'] = total_rows
    attempted = [x for x in result['detail']]
    done = [x for x in attempted if x['status'] == 'ingested']
    if not todo:
        result['exit_code'], result['exit_reason'] = 0, 'nothing_missing'
    elif len(done) == len(todo) and not deferred:
        result['exit_code'], result['exit_reason'] = 0, 'complete'
    elif attempted and all(x['status'] == 'fetch_failed' for x in attempted):
        result['exit_code'], result['exit_reason'] = 3, 'all_fetch_failed'
    else:
        result['exit_code'], result['exit_reason'] = 2, 'incomplete_retry_later'
    return result


def main(argv=None):
    a = argparse.ArgumentParser()
    a.add_argument('--live', action='store_true',
                   help='fetch and ingest (default is a dry-run plan: no fetch, no writes)')
    a.add_argument('--db', choices=['local', 'turso'], default='turso',
                   help='live DB for --live / filled-set read (default turso)')
    a.add_argument('--lookback-days', type=int, default=10)
    a.add_argument('--max-dates', type=int, default=5)
    a.add_argument('--estimate', action='store_true',
                   help='budget estimate only: no DB, no fetch, no writes')
    a.add_argument('--from', dest='frm', default=None)
    a.add_argument('--to', default=None)
    a.add_argument('--filled-dates', type=int, default=0,
                   help='dates already in the archive inside --from..--to (estimate mode)')
    a.add_argument('--with-bands', action='store_true',
                   help='estimate mode: include price-band rows/writes')
    args = a.parse_args(argv)

    if args.estimate:
        if not (args.frm and args.to):
            raise SystemExit('--estimate needs --from and --to')
        days = bb.session_days(args.frm, args.to)
        missing = max(0, len(days) - int(args.filled_dates))
        out = {'mode': 'estimate', 'from': args.frm, 'to': args.to,
               'session_days_in_range': len(days),
               'filled_dates_assumed': int(args.filled_dates),
               'note': 'session_days includes unknown-calendar holidays; '
                       'real missing sessions are fewer (see WP-B report)',
               'budget': estimate_budget(missing, with_bands=args.with_bands),
               'exit_code': 0}
        print(json.dumps(out, indent=1, default=str))
        return out

    now_ist = datetime.now(IST)
    days = recent_session_days(now_ist.date(), lookback_days=args.lookback_days)
    db = None
    if args.live:
        db = bb.open_turso_db() if args.db == 'turso' else bb.ad.open_adaptive_db()
    result = run_topup(db, days, live=args.live, now_ist=now_ist,
                       max_dates=args.max_dates)
    print(json.dumps(result, indent=1, default=str))
    return result


if __name__ == '__main__':
    sys.exit(main().get('exit_code', 0))
