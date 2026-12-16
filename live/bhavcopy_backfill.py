"""P1: NSE UDiFF CM Bhavcopy -> local archive (or a scratch dir). Paper-only, local only.

Guards (all fail closed unless --probe/--no-ingest/--offline-dir):
  Track A EOD for backfill.not_before_session reconciled, adaptive_policy backfill window,
  stop file before every request, rate cap backfill_max_requests_per_minute,
  stop after max_consecutive_failures. Only the UDiFF era (>= udiff_first_session) is supported.

Fetcher: curl --http2 with a browser User-Agent and Referer (urllib HTTP/1.1 is often HTTP 403
from this host). 403/429 are retried with backoff; 404 is a no-session day (not a consecutive
failure). The TradDt inside the zip must match the requested session (a holiday URL can return
the previous session's file).

Database (--db, default local): the archive is written to the local SQLite file
(state/adaptive.sqlite) unless --db turso is given, in which case it is written
straight to Turso with the engine's DB wrapper (same .batch()/.query() interface
as the local file, persistent helper connection). --db turso needs
TURSO_DATABASE_URL + TURSO_AUTH_TOKEN (RW token) where db.mjs reads them; it
fails fast with a clear error when they are missing. The local file is NOT
filled in turso mode. No credential value is ever printed.

Usage:
  bhavcopy_backfill.py --from YYYY-MM-DD --to YYYY-MM-DD
  bhavcopy_backfill.py --probe --dates 2026-11-06,2026-11-09 --scratch-dir DIR --no-ingest
  bhavcopy_backfill.py --from YYYY-MM-DD --to YYYY-MM-DD --offline-dir DIR --no-ingest
  bhavcopy_backfill.py --from YYYY-MM-DD --to YYYY-MM-DD --db turso

Exit codes (the printed JSON result carries the same decision in
'exit_code', plus 'exit_reason'):
  0 = complete (coverage over real sessions — no_session holidays
      excluded — meets archive_min_coverage, with at least one date
      ingested) or nothing was requested (no dates missing under
      --retry-missing). A run that ingests 0 dates never exits 0.
  2 = incomplete: the run finished the requested days below coverage
      (a resume loop retries soon).
  3 = aborted on consecutive fetch failures (e.g. NSE 403 on every
      request): the loop must back off (30-60 min) with a max-attempts
      cap per night, not retry at once.
  4 = stopped by the stop file: a human stopped the run; the loop
      stops at once, no retry. (0 would also stop a loop, but it
      would falsely report completion.)
The resume loop script itself is not in this repo; it must log each
exit code and cap attempts per night.
"""
import argparse, csv, io, json, os, shutil, subprocess, sys, tempfile, time, urllib.error, urllib.request, zipfile
from datetime import date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
LIB = HERE.parent / 'automation' / 'paper-trading'
sys.path.insert(0, str(LIB)); sys.path.insert(0, str(HERE))
import adaptive_guard as ag, adaptive_policy as apol, pit_archive as pit   # noqa: E402
import adaptive_daily as ad                                                # noqa: E402
import circuit_bands as cb                                                 # noqa: E402

IST = ZoneInfo('Asia/Kolkata')
CFG = json.loads((HERE / 'adaptive_live_config.json').read_text()); BF = CFG['backfill']; AP = apol.POLICY
ENGINE_CFG = apol.read_json('config.json')
UA = BF.get('user_agent') or 'Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36'
REFERER = BF.get('referer') or 'https://www.nseindia.com/'
CURL = shutil.which('curl')

import no_session_record as nsr  # noqa: E402 — R9 record (state/, never Turso)
# Re-exported so existing callers/tests can keep using the bb namespace.
NO_SESSION_RECORD = nsr.NO_SESSION_RECORD
load_no_session_dates = nsr.load_no_session_dates
record_no_session_dates = nsr.record_no_session_dates


def session_days(frm, to):
    """Weekdays minus config holidays minus indicator-excluded sessions (Muhurat).

    Holidays outside calendar_valid_from..through may be missing from config; those dates
    are still requested and then classified as no_session on HTTP 404 or a TradDt mismatch.
    """
    holidays = set(ENGINE_CFG.get('holidays') or [])
    excluded = set(ad.EXCLUDED)
    d0, d1 = date.fromisoformat(frm), date.fromisoformat(to)
    out, d = [], d0
    while d <= d1:
        iso = d.isoformat()
        if d.weekday() < 5 and iso not in holidays and iso not in excluded:
            out.append(iso)
        d += timedelta(days=1)
    return out


def parse_udiff(raw_zip_bytes, trade_date):
    with zipfile.ZipFile(io.BytesIO(raw_zip_bytes)) as z:
        names = [n for n in z.namelist() if n.lower().endswith('.csv')]
        if not names:
            raise ValueError('udiff_zip_has_no_csv')
        rows = list(csv.DictReader(io.TextIOWrapper(z.open(names[0]), encoding='utf8')))
    keep = BF['series_keep_in_priority']; best = {}
    for r in rows:
        if str(r.get('FinInstrmTp', '')).strip() != BF['instrument_type']:
            continue
        ser = str(r.get('SctySrs', '')).strip().upper()
        if ser not in keep:
            continue
        trad = str(r.get('TradDt', '')).strip()
        if trad != trade_date:
            raise ValueError(f'udiff_trade_date_mismatch:{trad}!={trade_date}')
        sym = pit.canonical_symbol(r.get('TckrSymb'))
        if sym not in best or keep.index(ser) < keep.index(best[sym]['SctySrs'].strip().upper()):
            best[sym] = r
    return list(best.values()), len(rows)


def gate_open(day_list):
    eods = sorted(p.name for p in (HERE.parent / 'state').glob('track_a_eod-*.json'))
    ok = any(n[len('track_a_eod-'):-5] >= BF['not_before_session'] and json.loads((HERE.parent / 'state' / n).read_text()).get('ledger_reconciled') for n in eods)
    if not ok:
        raise RuntimeError('backfill_blocked_until_track_a_eod_reconciled:' + BF['not_before_session'])
    if not ag.can_run_backfill():
        raise RuntimeError('backfill_outside_policy_window')
    if day_list and min(day_list) < BF['udiff_first_session']:
        raise RuntimeError('pre_udiff_era_not_supported')


def _turso_env_file():
    """The env file db.mjs would read (PAPER_ENV_FILE or the box default)."""
    return Path(os.environ.get('PAPER_ENV_FILE') or '/workspace/sahil-fyers-turso/.env')


def _read_env_file(path):
    """KEY=VALUE lines from an env file (db.mjs parsing: # comments skipped, quotes stripped)."""
    found = {}
    try:
        text = path.read_text()
    except OSError:
        return found
    for line in text.split('\n'):
        if line.startswith('#'):
            continue
        p = line.find('=')
        if p > 0:
            found[line[:p].strip()] = line[p + 1:].strip().strip('\'"')
    return found


def _turso_env_present():
    """True when db.mjs can find TURSO_DATABASE_URL + TURSO_AUTH_TOKEN.

    Mirrors db.mjs exactly: when the env file exists it wins and process
    env is ignored; otherwise process env is used. A file that lacks the
    keys therefore does NOT fall back to process env."""
    ef = _turso_env_file()
    if ef.exists():
        found = _read_env_file(ef)
        return bool(found.get('TURSO_DATABASE_URL') and found.get('TURSO_AUTH_TOKEN'))
    return bool(os.environ.get('TURSO_DATABASE_URL') and os.environ.get('TURSO_AUTH_TOKEN'))


def _make_engine_db():
    """Engine DB wrapper (imported lazily so local-mode runs never import engine)."""
    from engine import DB
    return DB()


def open_turso_db():
    """Open the Turso DB with the engine's DB wrapper (same .batch()/.query()
    interface as LocalDB, persistent helper connection). Fails fast with a
    clear error when credentials are missing or Turso is unreachable.
    Creates the archive tables (IF NOT EXISTS). Never prints credential values."""
    if not _turso_env_present():
        raise RuntimeError('turso_credentials_missing: set TURSO_DATABASE_URL and TURSO_AUTH_TOKEN (RW token) in the environment or PAPER_ENV_FILE')
    db = _make_engine_db()
    db.enable_helper()
    try:
        db.query('SELECT 1 AS ok')
    except Exception as ex:
        raise RuntimeError('turso_unavailable: Turso probe failed; check TURSO_DATABASE_URL and TURSO_AUTH_TOKEN') from ex
    pit.init(db)
    cb.init(db)
    return db


def _curl_get(url, dest, timeout, extra=None):
    if not CURL:
        raise RuntimeError('curl_not_found')
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(dest.suffix + '.partial')
    cmd = [CURL, '-sS', '-L', '--http2', '-A', UA, '-e', REFERER,
           '--max-time', str(int(timeout)), '-o', str(tmp), '-w', '%{http_code}', url]
    if extra:
        cmd[1:1] = extra  # after curl
    r = subprocess.run(cmd, capture_output=True, text=True)
    code = (r.stdout or '').strip()
    try:
        status = int(code[-3:]) if code else 0
    except ValueError:
        status = 0
    if r.returncode != 0 and status == 0:
        if tmp.exists():
            tmp.unlink()
        raise RuntimeError(f'curl_failed:{r.returncode}:{(r.stderr or "")[:200]}')
    if status >= 400 or status == 0:
        body_len = tmp.stat().st_size if tmp.exists() else 0
        if tmp.exists():
            tmp.unlink()
        err = urllib.error.HTTPError(url, status or 599, f'http_{status}', hdrs=None, fp=None)
        err.body_len = body_len
        raise err
    tmp.replace(dest)
    return dest


def _urllib_get(url, dest, timeout):
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    req = urllib.request.Request(url, headers={'User-Agent': UA, 'Accept': '*/*', 'Referer': REFERER, 'Accept-Language': 'en-US,en;q=0.9'})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        dest.write_bytes(r.read())
    return dest


def fetch_udiff(url, dest, timeout, retries=3, gap=3.0):
    """Download one UDiFF zip. Prefer curl --http2 (verified against nsearchives). Retry 403/429."""
    last = None
    for attempt in range(1, retries + 1):
        try:
            if CURL:
                return _curl_get(url, dest, timeout)
            return _urllib_get(url, dest, timeout)
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                raise
            if e.code in (403, 429, 500, 502, 503) and attempt < retries:
                time.sleep(gap * attempt)
                continue
            raise
        except Exception as e:
            last = e
            if attempt < retries:
                time.sleep(gap * attempt)
                continue
            raise
    raise last


# Official NSE CM archive forms (nsearchives.nseindia.com only). Never invent a session.
# 1) UDiFF zip (from 2024-07-08)
# 2) Legacy equity cm{DD}{MON}{YYYY}bhav.csv.zip
# 3) sec_bhavdata_full_{DDMMYYYY}.csv
NSE_MONTHS = ('JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC')
SOURCE_BY_FORM = {
    'udiff': 'NSE_BHAVCOPY_UDIFF',
    'legacy_cm': 'NSE_BHAVCOPY_LEGACY_CM',
    'sec_bhavdata_full': 'NSE_BHAVCOPY_SEC_BHAVDATA_FULL',
}


def official_archive_candidates(trade_date):
    """Return official NSE archive (form, url, filename) tuples for a YYYY-MM-DD session."""
    y, m, d = trade_date.split('-')
    mon = NSE_MONTHS[int(m) - 1]
    yyyymmdd = y + m + d
    ddmmyyyy = d + m + y
    udiff_url = BF['udiff_url_template'].format(yyyymmdd=yyyymmdd)
    return [
        ('udiff', udiff_url, f'udiff-{trade_date}.csv.zip'),
        (
            'legacy_cm',
            f'https://nsearchives.nseindia.com/content/historical/EQUITIES/{y}/{mon}/cm{d}{mon}{y}bhav.csv.zip',
            f'cm{d}{mon}{y}bhav.csv.zip',
        ),
        (
            'sec_bhavdata_full',
            f'https://nsearchives.nseindia.com/products/content/sec_bhavdata_full_{ddmmyyyy}.csv',
            f'sec_bhavdata_full_{ddmmyyyy}.csv',
        ),
    ]


def _looks_like_html(raw):
    head = raw[:800].lstrip().lower()
    return head.startswith(b'<!') or head.startswith(b'<html') or b'access denied' in head or b'<title>access' in head


class NseBrowserSession:
    """Fresh cookie jar warmed against www.nseindia.com, reused for nsearchives fetches."""

    def __init__(self, timeout=30):
        self.timeout = int(timeout or 30)
        self._dir = Path(tempfile.mkdtemp(prefix='nse-session-'))
        self.jar = self._dir / 'cookies.txt'
        self.warmed = False

    def _browser_headers(self):
        return [
            '-A', UA,
            '-H', 'Accept: text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8',
            '-H', 'Accept-Language: en-US,en;q=0.9',
            '-H', 'Accept-Encoding: gzip, deflate, br',
            '--compressed',
            '-b', str(self.jar),
            '-c', str(self.jar),
        ]

    def warmup(self):
        dest = self._dir / 'warmup.html'
        for url, referer in (
            ('https://www.nseindia.com/', None),
            ('https://www.nseindia.com/all-reports', 'https://www.nseindia.com/'),
            ('https://www.nseindia.com/market-data/archives', 'https://www.nseindia.com/'),
        ):
            extra = list(self._browser_headers())
            if referer:
                extra.extend(['-H', f'Referer: {referer}', '-e', referer])
            try:
                _curl_get(url, dest, self.timeout, extra=extra)
            except Exception:
                # Homepage may still have written cookies; continue warming.
                pass
        self.warmed = True
        return self

    def fetch(self, url, dest, timeout=None, referer='https://www.nseindia.com/'):
        if not self.warmed:
            self.warmup()
        extra = list(self._browser_headers())
        extra.extend([
            '-H', 'Accept: text/csv,application/zip,application/octet-stream,*/*;q=0.8',
            '-H', f'Referer: {referer}',
            '-e', referer,
        ])
        return _curl_get(url, dest, timeout or self.timeout, extra=extra)


def fetch_official(url, dest, timeout, retries=3, gap=1.0, session=None):
    last = None
    dest = Path(dest)
    dest.parent.mkdir(parents=True, exist_ok=True)
    for i in range(max(1, int(retries))):
        try:
            if session is not None:
                return session.fetch(url, dest, timeout=timeout)
            return fetch_udiff(url, dest, timeout, retries=1, gap=gap)
        except urllib.error.HTTPError as e:
            last = e
            if e.code == 404:
                if dest.exists():
                    dest.unlink()
                raise
            if dest.exists():
                dest.unlink()
            if i + 1 < retries and e.code in (403, 429, 500, 502, 503):
                time.sleep(gap * (i + 2))
                if session is not None and e.code in (403, 429):
                    session.warmed = False
                    session.warmup()
                continue
            raise
        except Exception as e:
            last = e
            if dest.exists():
                dest.unlink()
            if i + 1 < retries:
                time.sleep(gap * (i + 1))
                continue
            raise
    if last:
        raise last


def _strip_bhav_row(row):
    """Strip whitespace from DictReader header names and string values.

    sec_bhavdata_full CSVs have spaces after the commas (' SERIES',
    ' DATE1', ' EQ'), so a plain r.get('DATE1') missed and the date
    check never ran (and every row defaulted to series EQ). Strip once
    here, before any r.get(...). None keys (extra fields) and list
    values (short/long rows) pass through, with str elements stripped.
    """
    clean = {}
    for key, value in row.items():
        key = key.strip() if isinstance(key, str) else key
        if isinstance(value, str):
            value = value.strip()
        elif isinstance(value, list):
            value = [v.strip() if isinstance(v, str) else v for v in value]
        clean[key] = value
    return clean


def parse_tabular_bhav(raw, trade_date):
    """Parse UDiFF CSV, legacy cm bhavcopy, or sec_bhavdata_full. TradDt/TIMESTAMP/DATE1 must match."""
    if isinstance(raw, bytes):
        if raw[:2] == b'PK':
            with zipfile.ZipFile(io.BytesIO(raw)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith('.csv')]
                if not names:
                    raise ValueError('archive_zip_has_no_csv')
                raw = zf.read(names[0])
        if _looks_like_html(raw):
            raise ValueError('archive_file_is_html_or_block_page')
        text = raw.decode('utf-8-sig')
    else:
        text = raw
    rows_in = [_strip_bhav_row(r) for r in csv.DictReader(io.StringIO(text))]
    keep = BF['series_keep_in_priority']
    best, raw_n, seen_dates = {}, 0, set()
    for r in rows_in:
        raw_n += 1
        raw_dt = r.get('TradDt') or r.get('TIMESTAMP') or r.get('DATE1') or r.get('DATE') or r.get('trade_date')
        dt = pit.canonical_trade_date(raw_dt)
        if dt:
            seen_dates.add(dt)
        if 'FinInstrmTp' in r and str(r.get('FinInstrmTp') or '').strip() != BF['instrument_type']:
            continue
        ser = (r.get('SctySrs') or r.get('SERIES') or r.get('series') or 'EQ').strip().upper()
        if ser not in keep:
            continue
        if dt and dt != trade_date:
            continue
        rec = pit.normalize_bhavcopy_row(r, default_trade_date=trade_date)
        base = rec['symbol'].rsplit('-', 1)[0]
        prev = best.get(base)
        if prev is None or keep.index(rec['series']) < keep.index(prev['series']):
            best[base] = rec
    if seen_dates and trade_date not in seen_dates:
        raise ValueError(f'trade_date_mismatch:{sorted(seen_dates)}!={trade_date}')
    return list(best.values()), raw_n


def detect_archive_form(path, raw=None):
    path = Path(path)
    raw = raw if raw is not None else path.read_bytes()
    name = path.name.lower()
    if name.startswith('udiff-') or 'bhavcopy_nse_cm' in name:
        return 'udiff'
    if name.startswith('cm') and name.endswith('bhav.csv.zip'):
        return 'legacy_cm'
    if 'sec_bhavdata_full' in name:
        return 'sec_bhavdata_full'
    # Peek headers.
    peek = raw
    if peek[:2] == b'PK':
        try:
            with zipfile.ZipFile(io.BytesIO(peek)) as zf:
                names = [n for n in zf.namelist() if n.lower().endswith('.csv')]
                peek = zf.read(names[0]) if names else b''
        except zipfile.BadZipFile:
            return 'udiff'
    try:
        header = peek.decode('utf-8-sig', errors='ignore').splitlines()[0].upper()
    except Exception:
        return 'udiff'
    if 'TCKRSYMB' in header or 'TRADDT' in header:
        return 'udiff'
    if 'DATE1' in header or 'OPEN_PRICE' in header or 'TTL_TRD_QNTY' in header:
        return 'sec_bhavdata_full'
    if 'TIMESTAMP' in header or ( 'SYMBOL' in header and 'TOTTRDQTY' in header):
        return 'legacy_cm'
    return 'udiff'


def parse_official_file(path, trade_date):
    path = Path(path)
    raw = path.read_bytes()
    if _looks_like_html(raw):
        raise ValueError('archive_file_is_html_or_block_page')
    form = detect_archive_form(path, raw)
    rows, raw_n = parse_tabular_bhav(raw, trade_date)
    source = SOURCE_BY_FORM[form]
    if form == 'udiff':
        source = BF.get('source_label') or source
    return rows, raw_n, form, source


def local_candidates(raw_dir, trade_date):
    raw_dir = Path(raw_dir)
    found = []
    for form, _url, name in official_archive_candidates(trade_date):
        p = raw_dir / name
        if p.exists() and p.stat().st_size > 0:
            found.append((form, p))
    return found


def obtain_session_file(trade_date, raw_dir, session=None, offline=False, timeout=30, retries=3, gap=1.0):
    """Locate or fetch an official NSE archive for trade_date. Never synthesizes a session.

    Returns a dict that always carries 'attempts': one entry per archive form
    tried, in order, with the HTTP status of each attempt (None for a local
    cache read), which form succeeded, and the final status.
    """
    raw_dir = Path(raw_dir)
    raw_dir.mkdir(parents=True, exist_ok=True)
    errors = []
    attempts = []
    # Prefer an existing local file of any official form.
    for form, path in local_candidates(raw_dir, trade_date):
        try:
            rows, raw_n, form2, source = parse_official_file(path, trade_date)
            return {'status': 'ok', 'form': form2, 'source': source, 'path': str(path),
                    'rows': rows, 'rows_kept': len(rows), 'raw_rows': raw_n, 'from_cache': True,
                    'attempts': attempts + [{'form': form, 'http_status': None, 'outcome': 'local_cache_ok'}]}
        except ValueError as e:
            if 'mismatch' in str(e):
                return {'status': 'no_session', 'error': str(e),
                        'note': 'file date did not match requested session (holiday/weekend placeholder)',
                        'path': str(path), 'form': form,
                        'attempts': attempts + [{'form': form, 'http_status': None, 'outcome': 'date_mismatch', 'error': str(e)}]}
            attempts.append({'form': form, 'http_status': None, 'outcome': 'parse_error', 'error': str(e)})
            errors.append(f'local:{form}:{e}')
    if offline:
        return {'status': 'missing_offline', 'error': ';'.join(errors) or 'no local official file',
                'attempts': attempts}

    last_http = None
    any_403 = False
    any_404 = False
    for form, url, name in official_archive_candidates(trade_date):
        dest = raw_dir / name
        if dest.exists() and dest.stat().st_size > 0:
            # already tried in local_candidates (and failed parse)
            continue
        try:
            fetch_official(url, dest, timeout, retries=retries, gap=gap, session=session)
        except urllib.error.HTTPError as e:
            last_http = e.code
            if e.code == 404:
                any_404 = True
            else:
                any_403 = any_403 or e.code in (403, 429)
            attempts.append({'form': form, 'http_status': e.code, 'outcome': f'http_{e.code}'})
            errors.append(f'{form}:HTTPError:{e.code}')
            time.sleep(gap)
            continue
        except Exception as e:
            attempts.append({'form': form, 'http_status': None, 'outcome': 'error',
                             'error': str(getattr(e, 'code', '') or e)[:160]})
            errors.append(f'{form}:{type(e).__name__}:{str(getattr(e, "code", "") or e)[:160]}')
            time.sleep(gap)
            continue
        try:
            rows, raw_n, form2, source = parse_official_file(dest, trade_date)
        except ValueError as e:
            if dest.exists():
                # Keep a genuine mismatch file for inspection; drop HTML/block pages.
                if 'mismatch' not in str(e):
                    dest.unlink()
            if 'mismatch' in str(e):
                return {'status': 'no_session', 'error': str(e),
                        'note': 'file date did not match requested session (holiday/weekend placeholder)',
                        'path': str(dest), 'form': form,
                        'attempts': attempts + [{'form': form, 'http_status': 200, 'outcome': 'date_mismatch', 'error': str(e)}]}
            attempts.append({'form': form, 'http_status': 200, 'outcome': 'parse_error', 'error': str(e)})
            errors.append(f'{form}:parse:{e}')
            time.sleep(gap)
            continue
        time.sleep(gap)
        attempts.append({'form': form, 'http_status': 200, 'outcome': 'success'})
        return {'status': 'ok', 'form': form2, 'source': source, 'path': str(dest),
                'rows': rows, 'rows_kept': len(rows), 'raw_rows': raw_n, 'from_cache': False, 'url': url,
                'attempts': attempts}
    if any_404 and not any_403 and last_http == 404:
        return {'status': 'no_session', 'error': ';'.join(errors), 'note': 'official archives returned 404',
                'attempts': attempts}
    return {'status': 'fetch_failed', 'error': ';'.join(errors) or f'HTTPError:{last_http}',
            'attempts': attempts}


def compare_to_ohlcv(rows, trade_date, ohlcv_by_symbol):
    """Compare a few EQ rows against a trade_date -> {symbol: {open,high,low,close,volume}} map."""
    want = ohlcv_by_symbol or {}
    checked, open_match, close_match, missing_in_ohlcv, missing_in_bhav, mismatches = 0, 0, 0, 0, 0, []
    bhav = {}
    for r in rows:
        # Match daily_ohlcv keys: BAJAJ-AUTO-EQ, HFCL-BE (series from the row, hyphenated base kept).
        sym = pit.market_symbol(
            r.get('TckrSymb') or r.get('symbol') or r.get('SYMBOL'),
            r.get('SctySrs') or r.get('series') or r.get('SERIES'),
        )
        if not sym:
            continue
        bhav[sym] = r
    # symbols present in either side (cap the mismatch list)
    keys = sorted(set(bhav) | set(want))
    for sym in keys:
        if sym not in bhav:
            missing_in_bhav += 1
            continue
        if sym not in want:
            missing_in_ohlcv += 1
            continue
        checked += 1
        r, o = bhav[sym], want[sym]
        def f(row, *ks):
            for k in ks:
                if k in row and row[k] not in (None, ''):
                    try:
                        return round(float(row[k]), 2)
                    except (TypeError, ValueError):
                        return None
            return None
        bo, bc = f(r, 'OpnPric', 'open'), f(r, 'ClsPric', 'close')
        oo, oc = f(o, 'open'), f(o, 'close')
        if bo == oo:
            open_match += 1
        if bc == oc:
            close_match += 1
        if bo != oo or bc != oc:
            if len(mismatches) < 12:
                mismatches.append({'symbol': sym, 'bhav_open': bo, 'ohlcv_open': oo, 'bhav_close': bc, 'ohlcv_close': oc})
    return {
        'trade_date': trade_date,
        'bhav_eq_rows': len(bhav),
        'ohlcv_rows': len(want),
        'compared': checked,
        'open_match': open_match,
        'close_match': close_match,
        'missing_in_ohlcv': missing_in_ohlcv,
        'missing_in_bhav': missing_in_bhav,
        'mismatches': mismatches,
    }


def load_local_ohlcv(trade_date):
    import sqlite3
    dbp = HERE.parent / 'state' / 'market.sqlite'
    if not dbp.exists():
        return {}
    c = sqlite3.connect(dbp)
    rows = c.execute('SELECT symbol,open,high,low,close,volume FROM daily_ohlcv WHERE trade_date=?', (trade_date,)).fetchall()
    c.close()
    return {r[0]: {'open': r[1], 'high': r[2], 'low': r[3], 'close': r[4], 'volume': r[5]} for r in rows}


def filled_dates_sql(start=None, end=None):
    """(sql, args) for the filled-dates skip-scan.

    One index seek per distinct trade_date instead of a full scan of the
    archive: the recursive CTE walks the (trade_date, symbol) index from
    the smallest date upwards, each step seeking the next date greater
    than the last one found. With start/end given, the walk is bounded
    to that range (the anchor starts at the first date >= start and the
    step never passes end). No DISTINCT, no full-table scan.
    """
    anchor_where = ' WHERE trade_date>=?' if start is not None else ''
    step_where = ' WHERE trade_date>d.t'
    if end is not None:
        step_where += ' AND trade_date<=?'
    sql = (
        'WITH RECURSIVE d(t) AS ('
        'SELECT MIN(trade_date) FROM bhavcopy_series_archive' + anchor_where +
        ' UNION ALL '
        'SELECT (SELECT MIN(trade_date) FROM bhavcopy_series_archive' + step_where + ')'
        ' FROM d WHERE d.t IS NOT NULL'
        ') SELECT t AS trade_date FROM d WHERE t IS NOT NULL'
    )
    args = tuple(v for v in (start, end) if v is not None)
    return sql, args


def filled_trade_dates(db, start=None, end=None):
    """Set of trade_dates that already have archive rows, in ONE query, or None.

    Used by --retry-missing so a restart does not run one COUNT query per
    date (and does not re-parse every local file). The skip-scan reads
    about one index row per distinct date (~630 rows once the archive is
    full) instead of scanning the whole archive (~1.39M rows) the way
    SELECT DISTINCT did. Returns None when there is no DB or the query
    fails, so the caller falls back to the per-date check exactly as
    before.
    """
    if db is None:
        return None
    try:
        sql, args = filled_dates_sql(start, end)
        rows = db.query(sql, args)
    except Exception:
        return None
    return {str(r['trade_date']) for r in rows}


def date_is_missing(trade_date, raw_dir, db=None, filled=None):
    """True when a date still needs loading into the archive. Used by
    --retry-missing.

    When filled is a set (from filled_trade_dates) the DB's filled set
    decides: a date in the set is not missing, and a date outside it is
    missing even with a valid local official file — the file is then
    used to ingest it, so dates whose raw files exist locally but whose
    rows never reached the DB still get loaded. No per-date query or
    local parse runs in this mode.

    The local file is trusted alone only when no DB answer is available
    (filled is None — no DB, or the filled-set query failed): then a
    valid local file means not missing (a corrupt/partial one still
    counts as missing — the parse-based check is kept), and the
    per-date COUNT query runs as the fallback, as before.
    """
    if filled is not None:
        return trade_date not in filled
    for form, path in local_candidates(raw_dir, trade_date):
        try:
            parse_official_file(path, trade_date)
            return False
        except Exception:
            continue
    if db is not None:
        try:
            n = db.query('SELECT COUNT(*) n FROM bhavcopy_series_archive WHERE trade_date=?', (trade_date,))[0]['n']
            if int(n):
                return False
        except Exception:
            pass
    return True


def main(argv=None):
    a = argparse.ArgumentParser()
    a.add_argument('--from', dest='frm', default=None)
    a.add_argument('--to', default=None)
    a.add_argument('--dates', default=None, help='comma-separated YYYY-MM-DD (probe of a few sessions)')
    a.add_argument('--offline-dir', default=None)
    a.add_argument('--scratch-dir', default=None)
    a.add_argument('--no-ingest', action='store_true')
    a.add_argument('--retry-missing', action='store_true',
                   help='re-attempt only dates with no archive rows (with a DB available a valid local file alone no longer counts as filled — it is used to ingest the date); dates NSE already 404\'d are recorded under state/ and skipped; a second run is a no-op when nothing is missing')
    a.add_argument('--probe', action='store_true', help='scratch-only; skip EOD/window gates; never ingest')
    a.add_argument('--db', choices=['local', 'turso'], default='local',
                   help='where the archive is written: local SQLite file (default) or Turso (needs TURSO_DATABASE_URL + TURSO_AUTH_TOKEN RW token)')
    a = a.parse_args(argv)

    if a.dates:
        days = [d.strip() for d in a.dates.split(',') if d.strip()]
    elif a.frm and a.to:
        days = session_days(a.frm, a.to)
    else:
        raise SystemExit('need --from and --to, or --dates')

    probe = bool(a.probe or a.no_ingest or a.scratch_dir)
    if a.probe:
        a.no_ingest = True
    if not a.offline_dir and not probe:
        gate_open(days)

    raw_dir = Path(a.scratch_dir) if a.scratch_dir else (Path(a.offline_dir) if a.offline_dir else HERE.parent / BF['raw_dir'])
    raw_dir.mkdir(parents=True, exist_ok=True)
    stop = HERE.parent / BF['stop_file']
    gap = 60.0 / max(1, int(AP['backfill_max_requests_per_minute']))
    retries = int(BF.get('fetch_retries') or 3)
    fails = 0
    out = []
    db = None if a.no_ingest else (open_turso_db() if a.db == 'turso' else ad.open_adaptive_db())
    if a.retry_missing:
        # R9: skip dates already recorded as no_session (NSE 404'd every
        # form) — a second --retry-missing run makes no fetch calls for them.
        known = load_no_session_dates()
        skipped_known = [d for d in days if d in known]
        # One skip-scan query for the filled set, bounded to the requested
        # range, instead of one COUNT query (plus a local zip parse) per
        # date on every restart.
        filled = filled_trade_dates(db, start=min(days) if days else None,
                                    end=max(days) if days else None)
        days = [d for d in days if d not in known and date_is_missing(d, raw_dir, db, filled=filled)]
    else:
        skipped_known = []
    session = None if a.offline_dir else NseBrowserSession(timeout=BF['request_timeout_seconds'])
    if session is not None and days:
        session.warmup()
        time.sleep(gap)

    for d in days:
        if stop.exists() and not a.offline_dir:
            out.append({'date': d, 'status': 'stopped_by_stop_file'}); break
        got = obtain_session_file(
            d, raw_dir, session=session, offline=bool(a.offline_dir),
            timeout=BF['request_timeout_seconds'], retries=retries, gap=gap,
        )
        if got.get('status') not in ('ok',):
            rec = {'date': d, **{k: v for k, v in got.items() if k != 'rows'}}
            out.append(rec)
            if got.get('status') == 'no_session':
                time.sleep(gap); continue
            fails += 1
            time.sleep(gap)
            if fails >= BF['max_consecutive_failures']:
                out.append({'status': 'aborted_consecutive_failures'}); break
            continue
        fails = 0
        rec = {'date': d, 'status': 'parsed', 'rows': got['rows_kept'], 'raw_rows': got['raw_rows'],
               'path': got['path'], 'form': got['form'], 'source': got['source'],
               'attempts': got.get('attempts') or []}
        local = load_local_ohlcv(d)
        if local:
            rec['vs_local_ohlcv'] = compare_to_ohlcv(got['rows'], d, local)
        if not a.no_ingest and db is not None:
            res = pit.ingest_bhavcopy_series(db, got['rows'], trade_date=d, source=got['source'])
            rec['status'] = 'ingested'
            rec['ingested'] = res['ingested']
        # Official price-band file for the same session. Missing/dynamic stays unknown; never invent.
        cir_dir = Path(a.scratch_dir) if a.scratch_dir else (
            Path(a.offline_dir) if a.offline_dir else HERE.parent / (json.loads((HERE / 'adaptive_live_config.json').read_text()).get('circuit_bands') or {}).get('raw_dir', 'state/circuit_bands')
        )
        rec['circuit'] = cb.process_session_file(
            d, cir_dir, db=None if a.no_ingest else db,
            fetch=not bool(a.offline_dir),
            timeout=BF['request_timeout_seconds'], retries=retries, gap=gap,
        )
        out.append(rec)

    # R9: persist today's no_session outcomes so the next --retry-missing
    # run skips them — but only when the run actually asked NSE (an
    # --offline-dir no_session only means "no valid local file", not a 404).
    # R9b: only record dates old enough to have been published (see
    # recordable_no_session_date) — a recent 404 stays unrecorded and
    # retryable, so a session NSE has not published yet is never frozen
    # in as a holiday. The run still reports it as no_session; only the
    # persistence is gated.
    # Report already-known ones explicitly (not as failures).
    newly_no_session = [x['date'] for x in out if x.get('status') == 'no_session']
    if newly_no_session and not a.offline_dir:
        recordable = [d for d in newly_no_session if nsr.recordable_no_session_date(d)]
        if recordable:
            record_no_session_dates(recordable)
    if skipped_known:
        out = [{'date': d, 'status': 'no_session_known'} for d in skipped_known] + out

    ingested = [x for x in out if x.get('status') in ('ingested', 'parsed')]
    # Coverage is over real sessions only: a no_session date (NSE 404 for
    # every archive form / TradDt mismatch) is a holiday the config
    # calendar does not know (config holidays cover only late 2026), not
    # a missed fill. Counting it made a complete historical fill report
    # ~94% and exit 2 forever. Guard the other direction too: a run
    # that ingested nothing is never "complete", even if every date
    # came back no_session (that shape is indistinguishable from NSE
    # refusing every request with a holiday placeholder).
    no_session_days = [x for x in out if x.get('status') == 'no_session']
    effective_days = len(days) - len(no_session_days)
    coverage = len(ingested) / effective_days if effective_days > 0 else 0
    # False completion (2026-12-09 20:48 IST): a run that ingested 0 of
    # 541 dates exited 0, so the resume loop printed "backfill completed"
    # and stopped. Distinct exit codes so the loop can tell the cases
    # apart instead of retrying forever (Grok review 2026-12-10 2.5):
    #   0 complete (coverage met) or nothing requested (no days under
    #     --retry-missing, or an empty range) — done, never retry.
    #   2 incomplete — the run finished below coverage: retry soon.
    #   3 aborted on consecutive fetch failures (e.g. NSE 403 on every
    #     request): back off 30-60 min, max attempts per night.
    #   4 stopped by the stop file: a human stopped the run; stop the
    #     loop at once, no retry. (0 would also stop a loop, but it
    #     would falsely report completion.)
    # Completion is checked first: a run that already met coverage
    # before it was aborted or stopped is done, not a failure.
    stopped = any(x.get('status') == 'stopped_by_stop_file' for x in out)
    aborted = any(x.get('status') == 'aborted_consecutive_failures' for x in out)
    if not days:
        exit_code, exit_reason = 0, 'nothing_requested'
    elif not ingested:
        # 0 ingested of anything requested is never complete (the
        # 2026-12-09 false completion), whatever the no_session count.
        exit_code, exit_reason = (4, 'stopped_by_stop_file') if stopped else \
            (3, 'aborted_consecutive_failures') if aborted else (2, 'nothing_ingested')
    elif coverage >= AP['archive_min_coverage']:
        exit_code, exit_reason = 0, 'complete'
    elif stopped:
        exit_code, exit_reason = 4, 'stopped_by_stop_file'
    elif aborted:
        exit_code, exit_reason = 3, 'aborted_consecutive_failures'
    else:
        exit_code, exit_reason = 2, 'incomplete'
    result = {
        'days_requested': len(days),
        'effective_days': effective_days,
        'no_session_days': len(no_session_days),
        'ingested_days': len([x for x in out if x.get('status') == 'ingested']),
        'parsed_days': len(ingested),
        'coverage': coverage,
        'required': AP['archive_min_coverage'],
        'exit_code': exit_code,
        'exit_reason': exit_reason,
        'retry_missing': bool(a.retry_missing),
        'skipped_known_no_session': skipped_known,
        'probe': probe,
        'scratch_dir': str(raw_dir),
        'detail': out,
        'failures': [x for x in out if x.get('status') not in ('ingested', 'parsed', 'no_session', 'no_session_known')],
        'no_session': [x for x in out if x.get('status') == 'no_session'],
    }
    print(json.dumps(result, indent=1, default=str))
    return result


if __name__ == '__main__':
    # main() returns the result dict (tests call it directly); the
    # process exit code comes from its exit_code so a resume loop can
    # tell a finished run from an incomplete one.
    sys.exit(main().get('exit_code', 0))
