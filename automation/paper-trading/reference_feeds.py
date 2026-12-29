"""Read-only public reference data that feeds the freeze guards (plan A6/A7).

* NSE corporate actions -> paper_corporate_actions (split, bonus, cash dividend, manual-review kinds).
* NSE ASM list           -> paper_price_bands.surveillance = 'ASM'.
* NSE GSM list           -> paper_price_bands.surveillance = 'GSM' (when NSE serves it).
* Fyers symbol master    -> paper_price_bands.series = 'BE' / 'BZ' when an ISIN no longer trades as EQ.

Every source is fail-soft: a failed fetch is reported (never invented) and the engine keeps running.
No classification threshold is invented: dividends described as special/extraordinary are routed to
manual review because the freeze plan never defines "extraordinary".
"""
import csv, io, json, os, re, shutil, subprocess, tempfile, time, fcntl
from datetime import date, datetime, time as dtime, timedelta, timezone
from fractions import Fraction
from pathlib import Path
import requests
import symbol_series as d12

SOURCE_CA = 'NSE_CORPORATE_ACTIONS_API'
SOURCE_CA_HTTP2 = 'NSE_CORPORATE_ACTIONS_HTTP2'
SOURCE_CA_PR_ARCHIVE = 'NSE_PR_BC_ARCHIVE'
SOURCE_ASM = 'NSE_ASM_REPORT'
SOURCE_GSM = 'NSE_GSM_REPORT'
SOURCE_MASTER = 'FYERS_SYMBOL_MASTER'
SOURCE_FYERS_ASM_GSM = 'FYERS_ASM_GSM_JSON'
SOURCE_VERCEL_NSE = 'VERCEL_NSE_ARCHIVE'
SOURCE_EVENING_SNAPSHOT = 'NSE_SURVEILLANCE_EVENING_SNAPSHOT'
SURVEILLANCE_NEXT_SESSION_KEY = 'surveillance_next_session:'
VERCEL_REQUIRED_FILES = ('Long_Term_ASM.csv', 'Short_Term_ASM.csv', 'GSM.csv')
_AKAMAI_REF_RE = re.compile(r'Reference\s*#([0-9a-fA-F.]+)', re.IGNORECASE)
_COOKIE_ATTRS = frozenset(('expires', 'max-age', 'domain', 'path', 'samesite', 'priority', 'secure', 'httponly', 'partitioned'))
MANUAL_WORDS = (('RIGHTS', r'\brights?\b'), ('DEMERGER', r'\bde-?merger\b'), ('MERGER', r'\bmerger\b|\bamalgamation\b|scheme of arrangement'))
_RS = r'(?:rs\.?|re\.?|inr|₹)\s*([0-9]+(?:\.[0-9]+)?)'


def nse_day(text):
    text = str(text or '').strip()
    for fmt in ('%d-%b-%Y', '%Y-%m-%d', '%d-%m-%Y'):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    return None


def classify(subject):
    """Return [(kind, ratio_num, ratio_den, cash_paise)] for one NSE subject line. [] means not a position event."""
    s = str(subject or '').lower()
    out = []
    for kind, pattern in MANUAL_WORDS:
        if re.search(pattern, s):
            out.append((kind, None, None, None))
    if out:
        return out[:1]
    if 'split' in s or 'sub-division' in s or 'sub division' in s:
        m = re.search(r'from\s*' + _RS + r'.*?to\s*' + _RS, s)
        if m and Fraction(m.group(2)) > 0:
            r = Fraction(m.group(1)) / Fraction(m.group(2))
            return [('SPLIT', r.numerator, r.denominator, None)] if r > 1 else [('SPLIT', None, None, None)]
        return [('SPLIT', None, None, None)]
    if 'bonus' in s:
        m = re.search(r'bonus\D*?(\d+)\s*:\s*(\d+)', s)
        if m and int(m.group(1)) > 0 and int(m.group(2)) > 0:
            # a:b bonus = a new shares for every b held, so r = (a+b)/b shares after per share before.
            r = Fraction(int(m.group(1)) + int(m.group(2)), int(m.group(2)))
            return [('BONUS', r.numerator, r.denominator, None)]
        return [('BONUS', None, None, None)]
    if 'dividend' in s:
        if 'special' in s or 'extraordinary' in s:
            return [('EXTRAORDINARY_DIVIDEND_REVIEW', None, None, None)]
        amounts = [Fraction(a) for a in re.findall(r'dividend[^/]*?' + _RS + r'\s*per\s*share', s)]
        if not amounts:
            return [('DIVIDEND_UNPARSED_REVIEW', None, None, None)]
        return [('CASH_DIVIDEND', None, None, int(round(sum(amounts) * 100)))]
    return []


def corporate_action_rows(rows, symbols, isins, start, end, now_iso, source=SOURCE_CA):
    """Map NSE rows to paper_corporate_actions inserts for universe symbols with ex_date in [start, end]."""
    by_nse = {s.rsplit('-', 1)[0]: s for s in symbols}
    merged, skipped = {}, {'not_in_universe': 0, 'not_equity_series': 0, 'isin_differs_symbol_matched': 0, 'outside_window': 0, 'not_a_position_event': 0}
    for r in rows or []:
        sym = by_nse.get(str(r.get('symbol') or '').strip().upper())
        if not sym:
            skipped['not_in_universe'] += 1; continue
        if r.get('series') not in (None, '', '-', 'EQ', 'BE', 'BZ'):
            skipped['not_equity_series'] += 1; continue
        if isins.get(sym) and r.get('isin') and isins[sym] != r['isin']:
            # NSE corporate-action rows can carry a pre-face-value-change ISIN (e.g. CONCOR INE111A01017 vs current
            # INE111A01025). The NSE symbol is the match key; the difference is counted, not used to drop the event.
            skipped['isin_differs_symbol_matched'] += 1
        day = nse_day(r.get('exDate'))
        if not day or not start <= day <= end:
            skipped['outside_window'] += 1; continue
        events = classify(r.get('subject'))
        if not events:
            skipped['not_a_position_event'] += 1; continue
        for kind, num, den, cash in events:
            key = (sym, day, kind)
            if key in merged and kind == 'CASH_DIVIDEND':
                merged[key][5] += cash
            else:
                merged[key] = [sym, day, kind, num, den, cash, source + ':' + str(r.get('subject'))[:160], now_iso]
    return [tuple(v) for v in merged.values()], skipped


def pr_purpose_subject(purpose):
    """Rewrite an NSE PR Bc PURPOSE code into a subject line the API classifier already understands."""
    raw = str(purpose or '').strip()
    compact = re.sub(r'\s+', ' ', raw).upper()
    if re.search(r'\bRIGHTS?\b', compact):
        return raw
    if 'BUY BACK' in compact or 'BUYBACK' in compact:
        return raw
    if 'BONUS' in compact:
        return raw
    if re.search(r'\bSPLIT\b|SUB-?DIVISION', compact):
        return raw
    if re.search(r'SPL\s*DIV|SPLDIV|\bSPECIAL\b', compact):
        return 'Special Dividend - ' + raw
    amounts = re.findall(r'(?:RS\.?|RE\.?)\s*([0-9]+(?:\.[0-9]+)?)\s*PER\s*SH', compact)
    if not amounts:
        amounts = re.findall(r'(?:RS\.?|RE\.?)\s*([0-9]+(?:\.[0-9]+)?)PERSH', compact)
    label = 'Final Dividend' if re.search(r'FIN(?:AL)?\s*DIV|FNDIV', compact) else 'Interim Dividend'
    if amounts and re.search(r'INT\s*DIV|INTDIV|NTDIV|FIN(?:AL)?\s*DIV|FNDIV|\bDIV\b', compact):
        return ' / '.join(label + ' - Rs ' + a + ' Per Share' for a in amounts)
    return raw


def ca_from_pr_zip(blob):
    """Bytes of an NSE PR zip (or a raw Bc*.csv) -> list of dicts in the API row shape."""
    if blob is None:
        raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
    data = blob if isinstance(blob, (bytes, bytearray)) else str(blob).encode('utf-8')
    text = None
    if len(data) >= 2 and data[:2] == b'PK':
        import zipfile
        try:
            zf = zipfile.ZipFile(io.BytesIO(data))
        except zipfile.BadZipFile:
            raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
        names = [n for n in zf.namelist() if re.match(r'(?i)(?:.*/)?bc\d+\.csv$', n)]
        if not names:
            raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
        raw = zf.read(names[0])
        text = raw.decode('utf-8-sig')
    else:
        if data.lstrip()[:1] in (b'<',):
            raise RuntimeError('html_instead_of_data')
        try:
            text = data.decode('utf-8-sig')
        except UnicodeDecodeError:
            raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
    if not text or '<html' in text[:200].lower():
        raise RuntimeError('html_instead_of_data')
    reader = csv.DictReader(io.StringIO(text))
    if not reader.fieldnames or 'PURPOSE' not in {f.upper() for f in reader.fieldnames}:
        raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
    def cell(row, *names):
        lower = {str(k).strip().upper(): v for k, v in row.items()}
        for n in names:
            if n.upper() in lower:
                return lower[n.upper()]
        return None
    out = []
    for row in reader:
        purpose = cell(row, 'PURPOSE')
        symbol = str(cell(row, 'SYMBOL') or '').strip().upper()
        series = str(cell(row, 'SERIES') or '').strip().upper()
        ex = nse_day(cell(row, 'EX_DT', 'EXDATE', 'EX-DATE'))
        if not symbol or not ex:
            continue
        # nse_day already returns ISO; API mapper expects %d-%b-%Y via nse_day, so pass ISO (now accepted).
        out.append({'symbol': symbol, 'series': series or None, 'isin': None, 'exDate': ex, 'subject': pr_purpose_subject(purpose)})
    # The PR file lists EQ and BE rows for the same action; keep one so cash is not summed twice.
    rank = {'EQ': 0, 'BE': 1, 'BZ': 2}
    best = {}
    for row in out:
        key = (row['symbol'], row['exDate'], row['subject'])
        prev = best.get(key)
        if prev is None or rank.get(row['series'] or '', 9) < rank.get(prev['series'] or '', 9):
            best[key] = row
    out = list(best.values())
    if not out:
        raise RuntimeError('corporate_actions_pr_archive_unexpected_format')
    return out


def pr_session_dates(e, trade_day, n=3):
    """Latest completed sessions at or before trade_day, newest first, for PR zip lookback."""
    from datetime import time as dt_time
    n = max(1, int(n))
    cap = datetime.combine(date.fromisoformat(str(trade_day)), dt_time(23, 59, 59), tzinfo=e.IST)
    try:
        start = e.completed_day(min(e.now(), cap))
    except Exception:
        start = date.fromisoformat(str(trade_day))
    out, d = [], start
    for _ in range(40):
        s = e.session(d)
        if s is None:
            break
        if s and d not in out:
            out.append(d)
            if len(out) >= n:
                break
        d -= timedelta(days=1)
    return out


def pr_zip_url(cfg, session_day):
    template = cfg.get('nse_pr_zip_url_template') or 'https://nsearchives.nseindia.com/archives/equities/bhavcopy/pr/PR{ddmmyy}.zip'
    return template.format(ddmmyy=session_day.strftime('%d%m%y'), ddmmyyyy=session_day.strftime('%d%m%Y'))


def pr_zip_get(cfg, url):
    """Bare GET of a PR zip. nsearchives must not use the www NSE warmup session."""
    timeout = cfg.get('timeout_seconds') or 20
    ua = cfg.get('user_agent') or 'Mozilla/5.0'
    headers = {'User-Agent': ua, 'Accept': 'application/zip,application/octet-stream,*/*'}
    refs = cfg.get('nse_referers') or {}
    ref = next((r for prefix, r in refs.items() if prefix in url), cfg.get('nse_default_referer'))
    if ref:
        headers['Referer'] = ref
    r = requests.get(url, headers=headers, timeout=timeout)
    if r.status_code != 200:
        raise RuntimeError('http_' + str(r.status_code))
    kind = (r.headers.get('content-type') or '').lower()
    if 'text/html' in kind or (r.content.lstrip()[:1] == b'<'):
        raise RuntimeError('html_instead_of_data')
    return r.content


def load_pr_corporate_actions(e, cfg, trade_day, pr_fetch=None):
    last = 'corporate_actions_pr_archive_unavailable'
    lookback = cfg.get('nse_pr_ca_lookback_sessions') or 3
    for session_day in pr_session_dates(e, trade_day, lookback):
        url = pr_zip_url(cfg, session_day)
        try:
            blob = pr_fetch(url) if pr_fetch is not None else pr_zip_get(cfg, url)
            rows = ca_from_pr_zip(blob)
            return rows, url, session_day.isoformat()
        except Exception as ex:
            last = e.au.safe_error(ex) if hasattr(e, 'au') else str(ex)
            continue
    raise RuntimeError(last)


def surveillance_rows(report, symbols, isins, label):
    by_nse = {s.rsplit('-', 1)[0]: s for s in symbols}
    found = {}
    if isinstance(report, dict):
        groups = [g.get('data', []) for g in report.values() if isinstance(g, dict)]
    elif isinstance(report, list):
        groups = [report]
    else:
        groups = []
    for group in groups:
        for r in group or []:
            sym = by_nse.get(str(r.get('symbol') or '').strip().upper())
            if sym:
                found[sym] = label
    return found


def series_from_master(text, symbols, isins):
    """ISIN -> series present in the Fyers NSE_CM master. A universe ISIN with BE/BZ and no EQ row is a transition."""
    series = {}
    for row in csv.reader(io.StringIO(text)):
        if len(row) < 10 or not row[9].startswith('NSE:'):
            continue
        isin, ticker = row[5].strip(), row[9]
        suffix = ticker.rsplit('-', 1)[-1] if '-' in ticker else ''
        series.setdefault(isin, set()).add(suffix)
    out = {}
    for sym in symbols:
        have = series.get(isins.get(sym) or '', set())
        if 'EQ' not in have and have & {'BE', 'BZ'}:
            out[sym] = 'BZ' if 'BZ' in have else 'BE'
    return out


def _get(url, timeout, agent, as_json=True):
    r = requests.get(url, timeout=timeout, headers={'User-Agent': agent, 'Accept': 'application/json,text/csv,*/*'})
    if r.status_code != 200:
        raise RuntimeError('http_' + str(r.status_code))
    return r.json() if as_json else r.text



def _lower_headers(headers):
    if not headers:
        return {}
    if isinstance(headers, dict):
        return {str(k).lower(): str(v) for k, v in headers.items()}
    try:
        return {str(k).lower(): str(v) for k, v in headers.items()}
    except Exception:
        return {}


def _cookie_names_from_set_cookie(raw_values):
    names = set()
    for val in raw_values:
        if not val:
            continue
        for chunk in re.split(r'\r?\n|,(?=\s*[A-Za-z0-9_.-]+=)', str(val)):
            first = chunk.split(';', 1)[0].strip()
            if '=' in first:
                name = first.split('=', 1)[0].strip()
                if name and name.lower() not in _COOKIE_ATTRS:
                    names.add(name[:64])
    return sorted(names)


def _cookie_names_from_session(session):
    if session is None:
        return []
    jar = getattr(session, 'cookies', None)
    if jar is None:
        return []
    try:
        return sorted({str(k)[:64] for k in jar.keys() if k})
    except Exception:
        return []


def _cookie_names_from_jar(jar_path):
    names = set()
    try:
        for line in Path(jar_path).read_text(errors='replace').splitlines():
            s = line.strip()
            if not s:
                continue
            if s.startswith('#') and not s.startswith('#HttpOnly_'):
                continue
            parts = line.split('\t')
            if len(parts) >= 7:
                name = parts[5].strip()
                if name:
                    names.add(name[:64])
    except Exception:
        pass
    return sorted(names)


def _akamai_ref(body):
    if body is None:
        return None
    text = body.decode('utf-8', errors='replace') if isinstance(body, bytes) else str(body)
    m = _AKAMAI_REF_RE.search(text[:4096])
    return m.group(1)[:64] if m else None


def _is_akamai_403(status, headers=None, body=None):
    if int(status) != 403:
        return False
    hdrs = _lower_headers(headers)
    if 'akamai' in (hdrs.get('server') or '').lower() or 'akamai-grn' in hdrs:
        return True
    if body is not None:
        text = body.decode('utf-8', errors='replace') if isinstance(body, bytes) else str(body)
        low = text[:4096].lower()
        if 'reference #' in low or 'edgesuite' in low or 'access denied' in low:
            return True
    return False


def _http_error_diag(status, headers=None, body=None, cookie_names=None, stage=None, host=None, set_cookie_values=None):
    """Safe 403/HTTP diagnostics: status, Server, Akamai-GRN presence, cookie NAMES only, Akamai Reference #.
    Never includes cookie values or full response bodies.
    """
    hdrs = _lower_headers(headers)
    sc_vals = list(set_cookie_values or [])
    if 'set-cookie' in hdrs and hdrs['set-cookie'] not in sc_vals:
        sc_vals.append(hdrs['set-cookie'])
    names = set(_cookie_names_from_set_cookie(sc_vals))
    for n in (cookie_names or ()):
        if n:
            names.add(str(n)[:64])
    out = {
        'status': int(status),
        'server': (hdrs.get('server') or '')[:80] or None,
        'akamai_grn': 'akamai-grn' in hdrs,
        'cookie_names': sorted(names),
        'akamai_ref': _akamai_ref(body),
    }
    if stage:
        out['stage'] = stage
    if host:
        out['host'] = host
    return out


def _parse_curl_headers(hdr_path):
    """Parse the final HTTP response header block written by curl -D."""
    headers = {}
    set_cookies = []
    try:
        raw = Path(hdr_path).read_text(errors='replace')
    except Exception:
        return headers, set_cookies
    blocks = [b for b in re.split(r'\r?\n\r?\n', raw) if b.strip()]
    last_block = blocks[-1] if blocks else ''
    for line in last_block.splitlines()[1:]:
        if ':' not in line:
            continue
        k, v = line.split(':', 1)
        kl = k.strip().lower()
        vv = v.strip()
        if kl == 'set-cookie':
            set_cookies.append(vv)
        else:
            headers[kl] = vv
    return headers, set_cookies


class NseFetcher:
    """Browser-like, session-based reader for NSE's public pages.

    NSE's CDN refuses non-browser user agents outright and refuses whole sessions at random (HTTP 403 for every
    request in the session, roughly 4 in 10 fresh sessions observed 11 Nov 2026). The homepage cookie warm-up
    never discards a session by itself (it can 403 while setting cookies); a session whose data request is
    refused is discarded and a fresh one tried after a bounded backoff, up to max_sessions_per_refresh across
    the whole refresh. A working session is reused for every NSE source. HTML error pages are never parsed
    as data. Archive-host CSVs get archive_max_attempts; other non-NSE URLs get the same bounded retries.
    """
    RETRY_STATUS = {401, 403, 429, 500, 502, 503, 504}

    def __init__(self, cfg, session_factory=requests.Session, sleep=time.sleep):
        self.cfg, self.session_factory, self.sleep = cfg, session_factory, sleep
        self.session = None; self.attempts = 0; self.sessions = 0
        self.warmup_status = None
        self.diagnostics = []

    def _headers(self, url):
        h = dict(self.cfg['nse_headers']); h['User-Agent'] = self.cfg['user_agent']
        ref = next((r for prefix, r in self.cfg['nse_referers'].items() if prefix in url), self.cfg['nse_default_referer'])
        if ref: h['Referer'] = ref
        return h

    def _bare_headers(self, url):
        # Archive CSVs and the Fyers master are plain file downloads, not
        # same-origin XHR: sending X-Requested-With / Sec-Fetch-Site:
        # same-origin / Accept: application/json to a different host is
        # anomalous and can trip CDN bot rules (both NSE hosts answered
        # 403 from Render on 23/24/28 Dec 2026 while the same URLs load
        # bare). Keep only UA, a CSV Accept and the Referer.
        h = {'User-Agent': self.cfg['user_agent'], 'Accept': 'text/csv,application/octet-stream,*/*'}
        ref = next((r for prefix, r in self.cfg['nse_referers'].items() if prefix in url), self.cfg['nse_default_referer'])
        if ref: h['Referer'] = ref
        return h

    def _new_session(self):
        if self.session is not None:
            try: self.session.close()
            except Exception: pass
        self.session = self.session_factory(); self.sessions += 1
        self.warmup_status = None
        if self.cfg.get('nse_warmup_url'):
            # Cookie warm-up only: the homepage can answer 403 while
            # still setting the cookies the API checks (the curl path
            # already relies on this). A non-200 warm-up must not
            # discard the session before the data request is tried --
            # doing so burned one fresh session per attempt per source
            # (18 sessions / 31 requests on 23-24 Dec 2026, vs 1/4 on
            # a good day). The data response decides refusal.
            r = self.session.get(self.cfg['nse_warmup_url'], headers=self._headers(self.cfg['nse_warmup_url']), timeout=self.cfg['timeout_seconds'])
            self.warmup_status = r.status_code
            if r.status_code != 200:
                self._record_diag('warmup', self.cfg['nse_warmup_url'], r)

    def _record_diag(self, stage, url, resp):
        body = None
        try:
            body = getattr(resp, 'text', None)
        except Exception:
            body = None
        host = url.split('/')[2] if isinstance(url, str) and '://' in url else None
        entry = _http_error_diag(
            resp.status_code,
            headers=getattr(resp, 'headers', None),
            body=body,
            cookie_names=_cookie_names_from_session(self.session),
            stage=stage,
            host=host,
        )
        self.diagnostics.append(entry)
        if len(self.diagnostics) > 20:
            self.diagnostics = self.diagnostics[-20:]
        return body

    def _attempts_for(self, url):
        archive_hosts = [h for h in (self.cfg.get('nse_archive_host'), self.cfg.get('nse_archive_mirror_host')) if h]
        if any(h in url for h in archive_hosts):
            return max(1, int(self.cfg.get('archive_max_attempts') or self.cfg['max_attempts']))
        return int(self.cfg['max_attempts'])

    def _session_cap_reached(self, url):
        cap = self.cfg.get('max_sessions_per_refresh')
        return (cap is not None and self.session is None
                and self.cfg['nse_session_host'] in url
                and self.sessions >= int(cap))

    def __call__(self, url, as_json=True):
        last = 'request_failed'
        for attempt in range(self._attempts_for(url)):
            if attempt and self._session_cap_reached(url):
                break
            if attempt:
                self.sleep(min(self.cfg['backoff_seconds'] * 2 ** (attempt - 1), self.cfg['backoff_max_seconds']))
            self.attempts += 1
            try:
                if self.cfg['nse_session_host'] in url:
                    if self.session is None:
                        # One fetcher serves one whole refresh: cap the
                        # sessions it may burn across all sources, so a
                        # host refusing this IP fails the remaining
                        # sources fast (fail-closed, pre-open alert)
                        # instead of retrying each source from scratch.
                        cap = self.cfg.get('max_sessions_per_refresh')
                        if cap is not None and self.sessions >= int(cap):
                            raise RuntimeError(last if last != 'request_failed' else 'http_403')
                        self._new_session()
                    r = self.session.get(url, headers=self._headers(url), timeout=self.cfg['timeout_seconds'])
                else:
                    r = requests.get(url, headers=self._bare_headers(url), timeout=self.cfg['timeout_seconds'])
            except RuntimeError as ex:
                last = str(ex); self.session = None; continue
            except requests.RequestException as ex:
                last = 'transport_' + type(ex).__name__; self.session = None; continue
            if r.status_code != 200:
                body = self._record_diag('requests', url, r)
                last = 'http_' + str(r.status_code)
                if _is_akamai_403(r.status_code, getattr(r, 'headers', None), body):
                    self.session = None
                    raise RuntimeError(last)
                if r.status_code in self.RETRY_STATUS:
                    self.session = None; continue
                raise RuntimeError(last)
            kind = r.headers.get('content-type', '').lower()
            if 'text/html' in kind:
                last = 'html_instead_of_data'; self.session = None; continue
            if not as_json:
                return r.text
            try:
                return r.json()
            except ValueError:
                last = 'invalid_json'; self.session = None; continue
        raise RuntimeError(last)


def asm_from_archive(texts):
    """NSE archive ASM CSVs (fixed-width padded columns, dashed separator row) -> [{'symbol','isin','stage'}]."""
    out = []
    for text in texts:
        reader = csv.reader(io.StringIO(text))
        header = None
        for row in reader:
            cells = [c.strip() for c in row]
            if not any(cells) or set(''.join(cells)) <= {'-'}:
                continue
            if header is None:
                if cells and cells[0].upper() == 'SYMBOL':
                    header = [c.upper() for c in cells]
                continue
            rec = dict(zip(header, cells))
            if rec.get('SYMBOL'):
                out.append({'symbol': rec['SYMBOL'], 'isin': rec.get('ISIN'), 'stage': next((v for k, v in rec.items() if k.startswith('ASM STAG')), None)})
        if header is None:
            raise RuntimeError('asm_archive_unexpected_format')
    return out


def gsm_from_archive(texts):
    """NSE archive GSM CSV (BOM; quoted header cells may contain newlines) -> [{'symbol','isin','stage'}]."""
    out = []
    for text in texts:
        if isinstance(text, bytes):
            text = text.decode('utf-8-sig')
        elif text.startswith('﻿'):
            text = text.lstrip('﻿')
        elif text.startswith('ï»¿'):
            # UTF-8 BOM misdecoded as Latin-1 (requests default when the response has no charset).
            text = text[3:].encode('latin-1').decode('utf-8')
        reader = csv.reader(io.StringIO(text))
        header = None
        for row in reader:
            cells = [c.strip().strip('|').strip() for c in row]
            if not any(cells) or set(''.join(cells)) <= {'-'}:
                continue
            names = [c.upper() for c in cells]
            if header is None:
                if 'SYMBOL' in names:
                    header = names
                continue
            rec = dict(zip(header, cells))
            if rec.get('SYMBOL'):
                out.append({'symbol': rec['SYMBOL'], 'isin': rec.get('ISIN'), 'stage': next((v for k, v in rec.items() if k.startswith('GSM STAG')), None)})
        if header is None:
            raise RuntimeError('gsm_archive_unexpected_format')
    return out


def _payload_rows(report):
    if isinstance(report, dict):
        return sum(len(g.get('data', []) or []) for g in report.values() if isinstance(g, dict))
    return len(report) if isinstance(report, list) else 0


def http2_json(cfg, url, curl_get=None, cookie_dir=None, diag_out=None):
    """Same NSE URL as the requests API, but via curl --http2 and a cookie warmup (UDiFF pattern)."""
    body = curl_get(cfg, url) if curl_get is not None else _curl_http2(cfg, url, cookie_dir, diag_out=diag_out)
    text = body.decode('utf-8-sig', errors='replace') if isinstance(body, bytes) else str(body)
    head = text.lstrip()[:200].lower()
    if not text.strip() or head.startswith('<') or '<html' in head:
        raise RuntimeError('html_instead_of_data')
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        raise RuntimeError('corporate_actions_unexpected_payload')


def _curl_http2(cfg, url, cookie_dir=None, diag_out=None):
    curl = shutil.which('curl')
    if not curl:
        raise RuntimeError('curl_not_found')
    timeout = str(int(cfg.get('timeout_seconds') or 30))
    ua = cfg.get('user_agent') or 'Mozilla/5.0'
    referer = next((r for prefix, r in (cfg.get('nse_referers') or {}).items() if prefix in url), None) or cfg.get('nse_default_referer') or 'https://www.nseindia.com/'
    work = Path(cookie_dir) if cookie_dir else Path(tempfile.mkdtemp(prefix='nse-ca-'))
    work.mkdir(parents=True, exist_ok=True)
    cookie = work / 'cookies.txt'
    def run(target, dest, hdr_dest, stage, allow_non_200=False):
        cmd = [curl, '-sS', '-L', '--http2', '-A', ua, '-e', referer, '--max-time', timeout,
               '-D', str(hdr_dest), '-c', str(cookie), '-b', str(cookie), '-o', str(dest), '-w', '%{http_code}', target]
        r = subprocess.run(cmd, capture_output=True, text=True)
        code = (r.stdout or '').strip()
        try:
            status = int(code[-3:]) if code else 0
        except ValueError:
            status = 0
        if r.returncode != 0 and status == 0:
            raise RuntimeError('curl_failed_' + str(r.returncode))
        if diag_out is not None and status >= 400:
            hdrs, sc_vals = _parse_curl_headers(hdr_dest)
            body = dest.read_bytes()[:4096] if dest.exists() else b''
            host = target.split('/')[2] if isinstance(target, str) and '://' in target else None
            diag_out.append(_http_error_diag(
                status, headers=hdrs, body=body,
                cookie_names=_cookie_names_from_jar(cookie),
                stage=stage, host=host, set_cookie_values=sc_vals,
            ))
            if len(diag_out) > 20:
                del diag_out[:-20]
        if not allow_non_200 and (status >= 400 or status == 0):
            raise RuntimeError('http_' + str(status))
        return status
    warmup = cfg.get('nse_warmup_url') or 'https://www.nseindia.com/'
    try:
        run(warmup, work / 'warmup.body', work / 'warmup.hdr', 'curl_warmup', allow_non_200=True)  # homepage 403 may still set cookies
        dest = work / 'payload.body'
        run(url, dest, work / 'payload.hdr', 'curl_http2')
        return dest.read_bytes()
    finally:
        # leave no cookie material behind in the default temp dir
        if cookie_dir is None:
            shutil.rmtree(work, ignore_errors=True)


def _ca_url(cfg, day, end):
    template = cfg.get('nse_corporate_actions_range_url')
    if not template:
        return cfg['nse_corporate_actions_url']
    fmt = lambda d: date.fromisoformat(d).strftime('%d-%m-%Y')
    return template.format(from_date=fmt(day), to_date=fmt(end))


def impact(e, db, day, ca_rows, flags):
    """What today's guards would touch: open positions and pending signals in blocked symbols, and ex-date actions on held symbols."""
    held = db.query('SELECT strategy,symbol,qty FROM paper_positions WHERE namespace=? AND qty>0', (e.NS,))
    pending = db.query("SELECT strategy,symbol,side FROM paper_signals WHERE namespace=? AND status='pending'", (e.NS,))
    held_syms = {p['symbol'] for p in held}
    return {
        'entry_blocked_symbols_held': sorted(held_syms & set(flags)),
        'pending_signals_in_blocked_symbols': sorted({(p['strategy'], p['symbol'], p['side']) for p in pending if p['symbol'] in flags}),
        'corporate_actions_on_held_symbols': sorted({(r[0], r[1], r[2]) for r in ca_rows if r[0] in held_syms}),
        'corporate_actions_ex_trade_day_on_held_symbols': sorted({(r[0], r[2]) for r in ca_rows if r[0] in held_syms and r[1] == str(day)}),
        'note': 'Surveillance and BE/BZ series block BUY entries only; exits are never blocked by these guards. Corporate actions on held symbols are applied by the monitor on their ex-date.',
    }


def refresh(e, db, trade_day, fetch=None, dry_run=False, http2_fetch=None, feeds_lock=None, pr_fetch=None, surveillance_http2_fetch=None, fyers_fetch=None, vercel_fetch=None):
    """Fetch every source, write what parsed, and report errors per source. Paper data only."""
    lock_path = Path(feeds_lock) if feeds_lock is not None else (e.ROOT / 'reference_feeds.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open('a+')
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        return {'trade_day': str(trade_day), 'dry_run': bool(dry_run), 'sources': {}, 'status': 'unavailable', 'error': 'reference_feeds_busy'}
    try:
        return _refresh(e, db, trade_day, fetch=fetch, dry_run=dry_run, http2_fetch=http2_fetch, pr_fetch=pr_fetch, surveillance_http2_fetch=surveillance_http2_fetch, fyers_fetch=fyers_fetch, vercel_fetch=vercel_fetch)
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def _surveillance_payload_ok(payload):
    return isinstance(payload, (dict, list)) and not (
        isinstance(payload, dict) and not any(isinstance(g, dict) and 'data' in g for g in payload.values()))


def _archive_texts(fetch, cfg, archives):
    """Every archive file must load (a partial list would under-block).

    Each file is tried on its listed host first, then on the mirror host
    (archives.nseindia.com serves the same files as nsearchives), so one
    host refusing this egress IP does not by itself fail the safety gate.
    Returns (texts, hosts_used); raises the last error if any file loads
    from neither host.
    """
    primary = cfg.get('nse_archive_host'); mirror = cfg.get('nse_archive_mirror_host')
    texts, hosts = [], []
    for url in archives:
        candidates = [url]
        if primary and mirror and primary in url:
            candidates.append(url.replace(primary, mirror, 1))
        last = None
        for candidate in candidates:
            try:
                texts.append(fetch(candidate, as_json=False))
                hosts.append(candidate.split('/')[2])
                break
            except Exception as ex:
                last = ex
        else:
            raise last
    return texts, hosts



def _previous_session(e, trade_day):
    d = date.fromisoformat(str(trade_day)) - timedelta(days=1)
    for _ in range(370):
        sess = e.session(d)
        if sess is None:
            raise RuntimeError('calendar_unverified_previous_session')
        if sess:
            return d
        d -= timedelta(days=1)
    raise RuntimeError('no_previous_session')


def _next_session(e, trade_day):
    d = date.fromisoformat(str(trade_day)) + timedelta(days=1)
    for _ in range(370):
        sess = e.session(d)
        if sess is None:
            raise RuntimeError('calendar_unverified_next_session')
        if sess:
            return d
        d += timedelta(days=1)
    raise RuntimeError('no_next_session')


def _parse_iso_aware(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    text = raw.strip()
    if text.endswith('Z'):
        text = text[:-1] + '+00:00'
    try:
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    return dt if dt.tzinfo is not None else None


def _validate_vercel_payload(payload, cfg, now_dt):
    """Fail-closed validation for Vercel egress payload:
    all 3 official CSV files present, fresh fetched_at within max age,
    and ASM/GSM row counts within sane ranges.
    """
    if not isinstance(payload, dict):
        raise RuntimeError('vercel_surveillance_unexpected_payload')
    files = payload.get('files')
    if not isinstance(files, list):
        raise RuntimeError('vercel_surveillance_missing_files')
    seen_files = {}
    for item in files:
        if isinstance(item, dict) and isinstance(item.get('name'), str):
            rows_n = item.get('rows')
            if isinstance(rows_n, bool) or not isinstance(rows_n, int) or rows_n < 0:
                raise RuntimeError('vercel_surveillance_invalid_file_rows')
            seen_files[item['name']] = rows_n
    missing_files = [n for n in VERCEL_REQUIRED_FILES if n not in seen_files]
    if missing_files:
        raise RuntimeError('vercel_surveillance_missing_files_' + str(len(missing_files)))
    fetched_raw = payload.get('fetched_at')
    if not isinstance(fetched_raw, str) or not fetched_raw.strip():
        raise RuntimeError('vercel_surveillance_missing_fetched_at')
    fetched_dt = _parse_iso_aware(fetched_raw)
    if fetched_dt is None:
        raise RuntimeError('vercel_surveillance_invalid_fetched_at')
    age_s = (now_dt.astimezone(timezone.utc) - fetched_dt.astimezone(timezone.utc)).total_seconds()
    max_age = int(cfg.get('vercel_surveillance_max_age_seconds') or 600)
    if age_s < -60 or age_s > max_age:
        raise RuntimeError('vercel_surveillance_stale_' + str(int(age_s)) + 's')
    for name in ('asm', 'gsm'):
        rows = payload.get(name)
        if not isinstance(rows, list):
            raise RuntimeError('vercel_surveillance_unexpected_payload')
        lo, hi = cfg.get('fyers_' + name + '_count_range') or [1, 100000]
        if not int(lo) <= len(rows) <= int(hi):
            raise RuntimeError('vercel_' + name + '_count_insane_' + str(len(rows)))
    return round(age_s, 1)


def save_evening_snapshot(e, db, report):
    """After a full successful live surveillance fetch after 15:30 IST on a trading day,
    write ONE paper_meta row surveillance_next_session:<next_trading_day>.
    """
    now_ist = e.now().astimezone(e.IST)
    if not e.session(now_ist.date()):
        return {'written': False, 'reason': 'not_a_trading_day'}
    if now_ist.time() < dtime(15, 30):
        return {'written': False, 'reason': 'before_1530_ist'}
    sources = report.get('sources') or {}
    for name in ('asm', 'gsm'):
        src = sources.get(name) or {}
        if src.get('status') != 'ok' or src.get('via') == 'evening_snapshot':
            return {'written': False, 'reason': 'source_not_live_ok_' + name}
    next_day = _next_session(e, now_ist.date()).isoformat()
    key = SURVEILLANCE_NEXT_SESSION_KEY + next_day
    snap = {
        'valid_for_trade_day': next_day,
        'captured_at': now_ist.isoformat(),
        'captured_trade_day': now_ist.date().isoformat(),
        'source': {n: sources[n].get('source') for n in ('asm', 'gsm')},
        'via': {n: sources[n].get('via') for n in ('asm', 'gsm')},
        'flagged': {n: sorted(sources[n].get('flagged_symbols') or []) for n in ('asm', 'gsm')},
        'counts': {n: int(sources[n].get('rows_received') or 0) for n in ('asm', 'gsm')},
    }
    db.batch([(
        'INSERT INTO paper_meta(namespace,key,value) VALUES(?,?,?) '
        'ON CONFLICT(namespace,key) DO UPDATE SET value=excluded.value',
        (e.NS, key, json.dumps(snap, sort_keys=True)),
    )])
    return {'written': True, 'key': key, 'valid_for_trade_day': next_day, 'captured_at': snap['captured_at']}


def _load_evening_snapshot(e, db, cfg, trade_day):
    """Strict fail-closed read of surveillance_next_session:<trade_day>."""
    day_str = str(trade_day)
    key = SURVEILLANCE_NEXT_SESSION_KEY + day_str
    rows = db.query('SELECT value FROM paper_meta WHERE namespace=? AND key=?', (e.NS, key))
    if not rows:
        return None, 'snapshot_missing'
    try:
        snap = json.loads(rows[0]['value'])
    except Exception:
        return None, 'snapshot_invalid_json'
    if not isinstance(snap, dict):
        return None, 'snapshot_unexpected_format'
    if snap.get('valid_for_trade_day') != day_str:
        return None, 'snapshot_wrong_trade_day'
    cap_dt = _parse_iso_aware(snap.get('captured_at'))
    if cap_dt is None:
        return None, 'snapshot_invalid_captured_at'
    cap_ist = cap_dt.astimezone(e.IST)
    prev = _previous_session(e, day_str)
    if cap_ist.date() != prev:
        return None, 'snapshot_not_previous_session'
    if cap_ist.time() < dtime(15, 30):
        return None, 'snapshot_captured_before_1530'
    flagged = snap.get('flagged')
    counts = snap.get('counts')
    source = snap.get('source')
    if not isinstance(flagged, dict) or not isinstance(counts, dict) or not isinstance(source, dict):
        return None, 'snapshot_partial'
    for name in ('asm', 'gsm'):
        if not isinstance(flagged.get(name), list) or not all(isinstance(s, str) for s in flagged[name]):
            return None, 'snapshot_partial_' + name
        if not source.get(name):
            return None, 'snapshot_missing_source_' + name
        cnt = counts.get(name)
        if isinstance(cnt, bool) or not isinstance(cnt, int):
            return None, 'snapshot_invalid_count_' + name
        lo, hi = cfg.get('fyers_' + name + '_count_range') or [1, 100000]
        if not int(lo) <= cnt <= int(hi):
            return None, 'snapshot_count_insane_' + name + '_' + str(cnt)
    return snap, None


def fyers_surveillance(payload, symbols, isins, cfg, trade_day, e):
    """Validate Fyers JSON master asmGsmVal; only LTASM/STASM/GSM tokens block.

    Freshness uses the dominant lastUpdate among equity rows and must be
    >= previous trading session (file rolls evening/next morning).
    Every universe symbol must be present (ticker or ISIN), counts must
    be sane; partial/stale/unexpected payloads raise (fail-closed).
    """
    if not isinstance(payload, dict) or not payload:
        raise RuntimeError('fyers_asm_gsm_unexpected_payload')
    by_ticker = {s.rsplit('-', 1)[0]: s for s in symbols}
    by_isin = {v: k for k, v in (isins or {}).items() if v}
    present, flagged = set(), {'asm': set(), 'gsm': set()}
    counts = {'asm': 0, 'gsm': 0}; dates = {}
    for row in payload.values():
        if not isinstance(row, dict):
            continue
        ticker = str(row.get('symTicker') or '')
        ex = str(row.get('exSymbol') or '').strip().upper()
        series = str(row.get('exSeries') or '').strip().upper()
        if series not in ('EQ', 'BE', 'BZ') and not ticker.startswith('NSE:'):
            continue
        sym = by_ticker.get(ex) or by_isin.get(str(row.get('isin') or ''))
        if sym:
            present.add(sym)
        upd = nse_day(row.get('lastUpdate'))
        if upd:
            dates[upd] = dates.get(upd, 0) + 1
        tokens = set(re.findall(r'\b(LTASM|STASM|GSM)\b', str(row.get('asmGsmVal') or '').upper()))
        for tok in tokens:
            key = 'gsm' if tok == 'GSM' else 'asm'
            counts[key] += 1
            if sym:
                flagged[key].add(sym)
    as_of = trade_day if trade_day is not None else e.now().date()
    active_symbols = [s for s in symbols if not d12.is_excluded(s, as_of)[0]]
    excluded_ignored = sorted(set(symbols) - set(active_symbols))
    missing = sorted(set(active_symbols) - present)
    if missing:
        raise RuntimeError('fyers_asm_gsm_universe_missing_' + str(len(missing)))
    if not dates:
        raise RuntimeError('fyers_asm_gsm_no_last_update')
    dominant = max(dates, key=lambda d: dates[d])
    prev = _previous_session(e, trade_day).isoformat()
    if dominant < prev or dominant > str(trade_day):
        raise RuntimeError('fyers_asm_gsm_stale_' + dominant)
    for key in ('asm', 'gsm'):
        lo, hi = (cfg.get('fyers_' + key + '_count_range') or [1, 100000])
        if not int(lo) <= counts[key] <= int(hi):
            raise RuntimeError('fyers_' + key + '_count_insane_' + str(counts[key]))
    return {'flagged': {k: sorted(v) for k, v in flagged.items()}, 'counts': counts,
            'last_update': dominant, 'previous_session': prev, 'rows_received': len(payload),
            'excluded_ignored': excluded_ignored}


def _shadow_compare(report, name, shadow_flagged):
    src = report['sources'].get(name) or {}
    official = set(src.get('flagged_symbols') or []) if src.get('status') == 'ok' else None
    shadow = set(shadow_flagged)
    return {'shadow_flagged': sorted(shadow),
            'official_flagged': sorted(official) if official is not None else None,
            'only_shadow': sorted(shadow - official) if official is not None else None,
            'only_official': sorted(official - shadow) if official is not None else None,
            'exact_match': (shadow == official) if official is not None else None}


def _surveillance(e, cfg, fetch, fetcher, surveillance_http2_fetch, symbols, isins, report, trade_day=None, fyers_fetch=None, vercel_fetch=None, db=None):
    """ASM/GSM first, before corporate actions can burn the session cap.

    Layered, all fail-closed: session API -> curl --http2 API -> archive
    CSVs (primary host, then mirror). On 28 Dec 2026 corporate actions
    burned 6 of 10 sessions, ASM got 4 API attempts and GSM none, and
    the archive fallback then 403'd too; the safety gate must get first
    use of the bounded session budget. Corporate actions keep their own
    http2 + PR-archive fallbacks afterwards.
    """
    flags = {}
    for name, url, label in (('asm', cfg['nse_asm_url'], 'ASM'), ('gsm', cfg['nse_gsm_url'], 'GSM')):
        try:
            via = 'api'; fallback = {}
            try:
                payload = fetch(url)
                if not _surveillance_payload_ok(payload):
                    raise RuntimeError(name + '_unexpected_payload')
            except Exception as api_error:
                fallback['api_error'] = e.au.safe_error(api_error)
                getter = surveillance_http2_fetch
                if getter is None and fetcher is not None:
                    getter = lambda u, _cfg=cfg, _d=fetcher.diagnostics: http2_json(_cfg, u, diag_out=_d)
                payload = None
                if getter is not None:
                    try:
                        candidate = getter(url)
                        if not _surveillance_payload_ok(candidate):
                            raise RuntimeError(name + '_unexpected_payload')
                        payload = candidate; via = 'http2'
                    except Exception as http2_ex:
                        fallback['http2_error'] = e.au.safe_error(http2_ex)
                if payload is None:
                    archives = cfg.get('nse_' + name + '_archive_urls') or []
                    if not archives:
                        raise
                    parser = gsm_from_archive if name == 'gsm' else asm_from_archive
                    texts, hosts = _archive_texts(fetch, cfg, archives)
                    payload = parser(texts); via = 'archive_csv'
                    fallback['archive_files'] = len(archives)
                    fallback['archive_hosts'] = hosts
                report.setdefault('fallbacks', {})[name] = fallback
            found = surveillance_rows(payload, symbols, isins, label)
            for sym, lab in found.items():
                flags.setdefault(sym, {})['surveillance'] = 'GSM' if 'GSM' in (lab, flags.get(sym, {}).get('surveillance')) else lab
            report['sources'][name] = {'status': 'ok', 'via': via, 'source': {'api': 'NSE_' + label + '_REPORT', 'http2': 'NSE_' + label + '_HTTP2', 'archive_csv': 'NSE_' + label + '_ARCHIVE'}[via], 'rows_received': _payload_rows(payload), 'universe_symbols_flagged': len(found), 'flagged_symbols': sorted(found)}
        except Exception as ex:
            report['sources'][name] = {'status': 'unavailable', 'error': e.au.safe_error(ex)}
    # Layer 4 Fyers JSON, layer 5 Vercel egress. Both default shadow:
    # validated + compared/logged, but cannot clear entries (source
    # stays unavailable) until proof criteria are met and config mode
    # is deliberately flipped to 'live' in a later reviewed deploy.
    unavailable = [n for n in ('asm', 'gsm') if report['sources'][n]['status'] != 'ok']
    getter = fyers_fetch or (fetch if fetcher is not None else None)
    if getter is not None and (unavailable or cfg.get('fyers_shadow_compare_when_nse_ok')):
        try:
            result = fyers_surveillance(getter(cfg['fyers_symbol_master_json_url']), symbols, isins, cfg, trade_day, e)
            mode = cfg.get('fyers_asm_gsm_mode') or 'shadow'
            report['fyers_shadow'] = {'mode': mode, 'counts': result['counts'], 'last_update': result['last_update'],
                'previous_session': result['previous_session'], 'rows_received': result['rows_received'],
                **{n: _shadow_compare(report, n, result['flagged'][n]) for n in ('asm', 'gsm')}}
            if mode == 'live':
                for name in unavailable:
                    label = name.upper()
                    for sym in result['flagged'][name]:
                        flags.setdefault(sym, {})['surveillance'] = 'GSM' if 'GSM' in (label, flags.get(sym, {}).get('surveillance')) else label
                    report['sources'][name] = {'status': 'ok', 'via': 'fyers_json', 'source': SOURCE_FYERS_ASM_GSM,
                        'rows_received': result['rows_received'], 'universe_symbols_flagged': len(result['flagged'][name]),
                        'flagged_symbols': result['flagged'][name], 'last_update': result['last_update']}
        except Exception as ex:
            report['fyers_shadow'] = {'mode': cfg.get('fyers_asm_gsm_mode') or 'shadow', 'error': e.au.safe_error(ex)}
    unavailable = [n for n in ('asm', 'gsm') if report['sources'][n]['status'] != 'ok']
    vurl = cfg.get('vercel_surveillance_url')
    if (unavailable or cfg.get('vercel_shadow_compare_when_nse_ok')) and vurl and (vercel_fetch is not None or fetcher is not None):
        try:
            if vercel_fetch is not None:
                payload = vercel_fetch(vurl)
            else:
                secret = os.environ.get(cfg.get('vercel_surveillance_secret_env') or 'NSE_SURVEILLANCE_SECRET') or ''
                if not secret:
                    raise RuntimeError('vercel_surveillance_secret_unset')
                r = requests.get(vurl, headers={'x-nse-surveillance-secret': secret}, timeout=cfg['timeout_seconds'])
                if r.status_code != 200:
                    raise RuntimeError('http_' + str(r.status_code))
                payload = r.json()
            mode = cfg.get('vercel_surveillance_mode') or 'shadow'
            age_seconds = _validate_vercel_payload(payload, cfg, e.now())
            flagged = {name: sorted(surveillance_rows(payload[name], symbols, isins, name.upper())) for name in ('asm', 'gsm')}
            report['vercel_shadow'] = {'mode': mode, 'status': 'ok', 'fetched_at': payload.get('fetched_at'),
                'age_seconds': age_seconds, 'files': payload.get('files'),
                **{n: _shadow_compare(report, n, flagged[n]) for n in ('asm', 'gsm')}}
            if mode == 'live':
                for name in unavailable:
                    label = name.upper()
                    for sym in flagged[name]:
                        flags.setdefault(sym, {})['surveillance'] = 'GSM' if 'GSM' in (label, flags.get(sym, {}).get('surveillance')) else label
                    report['sources'][name] = {'status': 'ok', 'via': 'vercel_egress', 'source': SOURCE_VERCEL_NSE,
                        'rows_received': len(payload[name]), 'universe_symbols_flagged': len(flagged[name]),
                        'flagged_symbols': flagged[name], 'fetched_at': payload.get('fetched_at')}
        except Exception as ex:
            report['vercel_shadow'] = {'mode': cfg.get('vercel_surveillance_mode') or 'shadow', 'status': 'error', 'error': e.au.safe_error(ex)}
    # Layer 6: evening snapshot fallback (next trading session only, captured previous session >= 15:30 IST).
    unavailable = [n for n in ('asm', 'gsm') if report['sources'][n]['status'] != 'ok']
    if unavailable and cfg.get('evening_snapshot_fallback_enabled') and db is not None and trade_day:
        snap, reason = _load_evening_snapshot(e, db, cfg, trade_day)
        if snap is not None:
            for name in unavailable:
                label = name.upper()
                snap_syms = sorted(snap['flagged'][name])
                for sym in snap_syms:
                    flags.setdefault(sym, {})['surveillance'] = 'GSM' if 'GSM' in (label, flags.get(sym, {}).get('surveillance')) else label
                report['sources'][name] = {
                    'status': 'ok', 'via': 'evening_snapshot', 'source': SOURCE_EVENING_SNAPSHOT,
                    'rows_received': snap['counts'][name], 'universe_symbols_flagged': len(snap_syms),
                    'flagged_symbols': snap_syms, 'captured_at': snap['captured_at'],
                    'valid_for_trade_day': snap['valid_for_trade_day'],
                }
            report['evening_snapshot_fallback'] = {
                'status': 'used', 'valid_for_trade_day': snap['valid_for_trade_day'],
                'captured_at': snap['captured_at'],
            }
        else:
            report['evening_snapshot_fallback'] = {'status': 'unavailable', 'reason': reason}
    return flags


def _refresh(e, db, trade_day, fetch=None, dry_run=False, http2_fetch=None, pr_fetch=None, surveillance_http2_fetch=None, fyers_fetch=None, vercel_fetch=None):
    cfg = e.CFG['reference_feeds']
    fetcher = None
    if fetch is None:
        fetcher = fetch = NseFetcher(cfg)
    symbols = e.universe(); isins = e.ISINS; now_iso = e.now().isoformat(); day = str(trade_day)
    end = (date.fromisoformat(day) + timedelta(days=cfg['corporate_action_lookahead_days'])).isoformat()
    report = {'trade_day': day, 'dry_run': bool(dry_run), 'sources': {}}
    write = (lambda statements: None) if dry_run else db.batch
    rows = []
    flags = _surveillance(e, cfg, fetch, fetcher, surveillance_http2_fetch, symbols, isins, report, trade_day=day, fyers_fetch=fyers_fetch, vercel_fetch=vercel_fetch, db=db)
    if not dry_run and cfg.get('evening_snapshot_fallback_enabled'):
        snap_res = save_evening_snapshot(e, db, report)
        if snap_res.get('written'):
            report['evening_snapshot'] = snap_res
    try:
        via = 'api'
        ca_source = SOURCE_CA
        try:
            payload = fetch(_ca_url(cfg, day, end))
            if not isinstance(payload, list):
                raise RuntimeError('corporate_actions_unexpected_payload')
        except Exception as api_error:
            http2_error = None
            try:
                getter = http2_fetch
                if getter is None and fetcher is not None:
                    getter = lambda u, _cfg=cfg: http2_json(_cfg, u)
                if getter is None:
                    raise
                payload = getter(_ca_url(cfg, day, end))
                if not isinstance(payload, list):
                    raise RuntimeError('corporate_actions_unexpected_payload')
                via = 'http2'
                ca_source = SOURCE_CA_HTTP2
                report.setdefault('fallbacks', {})['corporate_actions'] = {'api_error': e.au.safe_error(api_error)}
            except Exception as http2_ex:
                http2_error = http2_ex
                if pr_fetch is None and fetcher is None:
                    raise
                payload, pr_url, pr_session = load_pr_corporate_actions(e, cfg, day, pr_fetch=pr_fetch)
                if not isinstance(payload, list):
                    raise RuntimeError('corporate_actions_unexpected_payload')
                via = 'pr_archive'
                ca_source = SOURCE_CA_PR_ARCHIVE
                report.setdefault('fallbacks', {})['corporate_actions'] = {
                    'api_error': e.au.safe_error(api_error),
                    'http2_error': e.au.safe_error(http2_error),
                    'pr_url': pr_url,
                    'pr_session_day': pr_session,
                }
        rows, skipped = corporate_action_rows(payload, symbols, isins, day, end, now_iso, source=ca_source)
        write([('INSERT INTO paper_corporate_actions(symbol,ex_date,kind,ratio_num,ratio_den,cash_paise,source,recorded_at) VALUES(?,?,?,?,?,?,?,?) ON CONFLICT(symbol,ex_date,kind) DO UPDATE SET ratio_num=excluded.ratio_num,ratio_den=excluded.ratio_den,cash_paise=excluded.cash_paise,source=excluded.source,recorded_at=excluded.recorded_at', r) for r in rows])
        report['sources']['corporate_actions'] = {'status': 'ok', 'via': via, 'source': ca_source, 'rows_received': len(payload), 'rows_written': 0 if dry_run else len(rows), 'rows_matched': len(rows), 'window': [day, end], 'skipped': skipped, 'kinds': sorted({r[2] for r in rows})}
    except Exception as ex:
        rows = []
        report['sources']['corporate_actions'] = {'status': 'unavailable', 'error': e.au.safe_error(ex)}
    try:
        moved = series_from_master(fetch(cfg['fyers_symbol_master_url'], as_json=False), symbols, isins)
        for sym, series in moved.items():
            flags.setdefault(sym, {})['series'] = series
        report['sources']['series'] = {'status': 'ok', 'universe_symbols_not_eq': len(moved)}
    except Exception as ex:
        report['sources']['series'] = {'status': 'unavailable', 'error': e.au.safe_error(ex)}
    statements = []
    for sym, f in sorted(flags.items()):
        source = '+'.join(k for k, ok in (('NSE_ASM_GSM', 'surveillance' in f), (SOURCE_MASTER, 'series' in f)) if ok)
        statements.append(('INSERT INTO paper_price_bands(symbol,trade_date,upper_price,lower_price,series,surveillance,fo_eligible,source) VALUES(?,?,NULL,NULL,?,?,0,?) ON CONFLICT(symbol,trade_date) DO UPDATE SET series=COALESCE(excluded.series,paper_price_bands.series),surveillance=COALESCE(excluded.surveillance,paper_price_bands.surveillance),source=excluded.source', (sym, day, f.get('series'), f.get('surveillance'), source)))
    write(statements)
    report['guard_rows_written'] = 0 if dry_run else len(statements)
    report['entry_blocked_symbols'] = sorted(flags)
    report['impact'] = impact(e, db, day, rows, flags)
    if fetcher is not None:
        report['fetch'] = {'requests': fetcher.attempts, 'sessions': fetcher.sessions}
        if fetcher.diagnostics:
            report['fetch']['diagnostics'] = list(fetcher.diagnostics)
    e.log('reference_feeds_dry_run' if dry_run else 'reference_feeds', **report)
    return report


def capture_evening_snapshot(e, db, fetch=None, dry_run=False, surveillance_http2_fetch=None, fyers_fetch=None, vercel_fetch=None, feeds_lock=None):
    """Lightweight evening surveillance-only job: fetch ASM/GSM and save ONE
    surveillance_next_session:<next_trading_day> row in paper_meta (after 15:30 IST).
    """
    lock_path = Path(feeds_lock) if feeds_lock is not None else (e.ROOT / 'reference_feeds.lock')
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    lock_fh = lock_path.open('a+')
    try:
        fcntl.flock(lock_fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        lock_fh.close()
        return {'status': 'unavailable', 'error': 'reference_feeds_busy', 'dry_run': bool(dry_run)}
    try:
        cfg = e.CFG['reference_feeds']
        fetcher = None
        if fetch is None:
            fetcher = fetch = NseFetcher(cfg)
        day = str(e.now().astimezone(e.IST).date())
        report = {'trade_day': day, 'dry_run': bool(dry_run), 'sources': {}}
        _surveillance(e, cfg, fetch, fetcher, surveillance_http2_fetch, e.universe(), e.ISINS,
                      report, trade_day=day, fyers_fetch=fyers_fetch, vercel_fetch=vercel_fetch, db=None)
        if not dry_run and cfg.get('evening_snapshot_fallback_enabled'):
            report['evening_snapshot'] = save_evening_snapshot(e, db, report)
        else:
            report['evening_snapshot'] = {'written': False, 'reason': 'dry_run' if dry_run else 'disabled'}
        if fetcher is not None:
            report['fetch'] = {'requests': fetcher.attempts, 'sessions': fetcher.sessions}
            if fetcher.diagnostics:
                report['fetch']['diagnostics'] = list(fetcher.diagnostics)
        e.log('surveillance_snapshot_dry_run' if dry_run else 'surveillance_snapshot', **report)
        return report
    finally:
        try:
            fcntl.flock(lock_fh, fcntl.LOCK_UN)
        finally:
            lock_fh.close()


def shadow_test():
    """Startup proof: official + Fyers + Vercel mode & outcomes, no DB write."""
    import engine as e
    cfg = e.CFG['reference_feeds']
    vercel_mode = cfg.get('vercel_surveillance_mode') or 'shadow'
    report = {'trade_day': str(e.now().date()), 'dry_run': True, 'vercel_mode': vercel_mode, 'sources': {}}
    fetcher = NseFetcher(cfg)
    _surveillance(e, cfg, fetcher, fetcher, None, e.universe(), e.ISINS,
                  report, trade_day=report['trade_day'])
    report['fetch'] = {'requests': fetcher.attempts, 'sessions': fetcher.sessions}
    if fetcher.diagnostics:
        report['fetch']['diagnostics'] = list(fetcher.diagnostics)
    vs = report.get('vercel_shadow') or {}
    fs = report.get('fyers_shadow') or {}
    report['outcomes'] = {
        'asm': {
            'status': (report['sources'].get('asm') or {}).get('status'),
            'via': (report['sources'].get('asm') or {}).get('via'),
            'flagged': (report['sources'].get('asm') or {}).get('universe_symbols_flagged'),
        },
        'gsm': {
            'status': (report['sources'].get('gsm') or {}).get('status'),
            'via': (report['sources'].get('gsm') or {}).get('via'),
            'flagged': (report['sources'].get('gsm') or {}).get('universe_symbols_flagged'),
        },
        'vercel': {
            'mode': vs.get('mode', vercel_mode),
            'status': vs.get('status') or ('error' if vs.get('error') else 'skipped'),
            'fetched_at': vs.get('fetched_at'),
            'error': vs.get('error'),
        },
        'fyers': {
            'mode': fs.get('mode', cfg.get('fyers_asm_gsm_mode') or 'shadow'),
            'status': 'error' if fs.get('error') else ('ok' if fs else 'skipped'),
            'error': fs.get('error'),
        },
    }
    return report
