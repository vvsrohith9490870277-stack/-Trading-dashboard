"""NSE Bhavcopy parsers: legacy (1995-2024-07-05) and CM-UDiFF
(2024-07-08 onwards), auto-detected by header.

Fail-closed: a malformed equity row raises ParseError with its line
number instead of being silently skipped.  The only rows skipped are
explicit non-equity rows in CM-UDiFF (index/derivative instruments),
and those are counted in ParseResult.skipped_non_equity.
"""
import csv
import io
import re
import zipfile
from dataclasses import dataclass
from datetime import date, datetime

_ISIN_RE = re.compile(r'^[A-Z]{2}[A-Z0-9]{9}[0-9]$')

# CM-UDiFF FinInstrmTp values that are cash equities.  Anything else
# present in the file (IDX, FUTSTK, ...) is not a tradable equity bar.
_UDIFF_EQUITY_TYPES = ('STK', 'EQ', '')


class ParseError(ValueError):
    """A Bhavcopy file or row could not be parsed safely."""


@dataclass(frozen=True)
class Bar:
    trade_date: str          # YYYY-MM-DD
    symbol: str
    series: str
    isin: str
    open: float
    high: float
    low: float
    close: float
    prev_close: float        # may be None when the file omits it
    volume: int
    turnover: float          # may be None


@dataclass(frozen=True)
class ParseResult:
    bars: tuple
    format: str              # 'legacy' | 'cm-udiff'
    skipped_non_equity: int = 0


def _parse_date(raw, line_no):
    text = (raw or '').strip()
    for fmt in ('%Y-%m-%d', '%d-%b-%Y', '%d-%b-%y', '%d/%m/%Y',
                '%Y%m%d'):
        try:
            return datetime.strptime(text, fmt).date().isoformat()
        except ValueError:
            continue
    raise ParseError('line %d: unparseable date %r' % (line_no, raw))


def _float(raw, field, line_no, required=True):
    text = (raw or '').strip().replace(',', '')
    if text in ('', '-'):
        if required:
            raise ParseError('line %d: missing %s' % (line_no, field))
        return None
    try:
        return float(text)
    except ValueError:
        raise ParseError('line %d: bad %s %r' % (line_no, field, raw))


def _int(raw, field, line_no):
    value = _float(raw, field, line_no)
    if value < 0 or value != int(value):
        raise ParseError('line %d: bad %s %r' % (line_no, field, raw))
    return int(value)


def _validate(bar, line_no):
    if not _ISIN_RE.match(bar.isin or ''):
        raise ParseError('line %d: bad ISIN %r' % (line_no, bar.isin))
    if not bar.symbol:
        raise ParseError('line %d: missing symbol' % line_no)
    for name in ('open', 'high', 'low', 'close'):
        if getattr(bar, name) <= 0:
            raise ParseError('line %d: %s must be > 0' % (line_no, name))
    if bar.high < max(bar.open, bar.close, bar.low):
        raise ParseError('line %d: high below open/close/low' % line_no)
    if bar.low > min(bar.open, bar.close, bar.high):
        raise ParseError('line %d: low above open/close/high' % line_no)
    if bar.volume < 0:
        raise ParseError('line %d: negative volume' % line_no)
    return bar


def _norm_header(row):
    return [re.sub(r'[^A-Z0-9]', '', (c or '').upper()) for c in row]


def detect_format(header):
    """'legacy' | 'cm-udiff' from a raw CSV header row."""
    cols = set(_norm_header(header))
    if 'TCKRSYMB' in cols or 'FININSTRMTP' in cols:
        return 'cm-udiff'
    if 'SYMBOL' in cols and 'TOTTRDQTY' in cols:
        return 'legacy'
    raise ParseError('unrecognised Bhavcopy header: %r' % (header,))


def _row_dict(header, row):
    return {key: (row[i] if i < len(row) else '')
            for i, key in enumerate(header)}


def _parse_legacy(header, rows):
    bars = []
    for line_no, row in rows:
        d = _row_dict(header, row)
        bar = Bar(
            trade_date=_parse_date(d.get('TIMESTAMP'), line_no),
            symbol=(d.get('SYMBOL') or '').strip().upper(),
            series=(d.get('SERIES') or '').strip().upper(),
            isin=(d.get('ISIN') or '').strip().upper(),
            open=_float(d.get('OPEN'), 'open', line_no),
            high=_float(d.get('HIGH'), 'high', line_no),
            low=_float(d.get('LOW'), 'low', line_no),
            close=_float(d.get('CLOSE'), 'close', line_no),
            prev_close=_float(d.get('PREVCLOSE'), 'prev_close', line_no,
                              required=False),
            volume=_int(d.get('TOTTRDQTY'), 'volume', line_no),
            turnover=_float(d.get('TOTTRDVAL'), 'turnover', line_no,
                            required=False))
        bars.append(_validate(bar, line_no))
    return ParseResult(tuple(bars), 'legacy', 0)


def _parse_udiff(header, rows):
    bars = []
    skipped = 0
    for line_no, row in rows:
        d = _row_dict(header, row)
        instr = (d.get('FININSTRMTP') or '').strip().upper()
        if instr not in _UDIFF_EQUITY_TYPES:
            skipped += 1
            continue
        bar = Bar(
            trade_date=_parse_date(d.get('TRADDT') or d.get('BIZDT'),
                                   line_no),
            symbol=(d.get('TCKRSYMB') or '').strip().upper(),
            series=(d.get('SCTYSRS') or '').strip().upper(),
            isin=(d.get('ISIN') or '').strip().upper(),
            open=_float(d.get('OPNPRIC'), 'open', line_no),
            high=_float(d.get('HGHPRIC'), 'high', line_no),
            low=_float(d.get('LWPRIC'), 'low', line_no),
            close=_float(d.get('CLSPRIC'), 'close', line_no),
            prev_close=_float(d.get('PRVSCLSGPRIC'), 'prev_close',
                              line_no, required=False),
            volume=_int(d.get('TTLTRADGVOL'), 'volume', line_no),
            turnover=_float(d.get('TTLTRFVAL'), 'turnover', line_no,
                            required=False))
        bars.append(_validate(bar, line_no))
    return ParseResult(tuple(bars), 'cm-udiff', skipped)


def parse_bhavcopy(content):
    """Parse Bhavcopy CSV text/bytes into a ParseResult.

    Raises ParseError on an unknown header or any malformed equity
    row.  An empty file is an error, never an empty success.
    """
    if isinstance(content, bytes):
        content = content.decode('utf-8-sig')
    reader = csv.reader(io.StringIO(content))
    rows = [(i + 1, row) for i, row in enumerate(reader)
            if row and any((c or '').strip() for c in row)]
    if not rows:
        raise ParseError('empty Bhavcopy file')
    header = _norm_header(rows[0][1])
    fmt = detect_format(rows[0][1])
    body = rows[1:]
    if not body:
        raise ParseError('Bhavcopy file has a header but no rows')
    if fmt == 'legacy':
        return _parse_legacy(header, body)
    return _parse_udiff(header, body)


def extract_csv_from_zip(payload):
    """Bytes of the single CSV member of a Bhavcopy zip.

    Fail-closed: zero or multiple CSV members is an error.
    """
    try:
        archive = zipfile.ZipFile(io.BytesIO(payload))
    except zipfile.BadZipFile as exc:
        raise ParseError('not a zip file: %s' % exc)
    names = [n for n in archive.namelist()
             if n.lower().endswith('.csv')]
    if len(names) != 1:
        raise ParseError('expected exactly one CSV in zip, found %d'
                         % len(names))
    return archive.read(names[0])


def bhavcopy_url(trade_date, config=None):
    """Download URL for one session, format chosen by date."""
    from .config import (DEFAULT_CONFIG, LEGACY_BHAVCOPY_URL,
                         UDIFF_BHAVCOPY_URL, UDIFF_START)
    if isinstance(trade_date, str):
        trade_date = date.fromisoformat(trade_date)
    if trade_date >= UDIFF_START:
        return UDIFF_BHAVCOPY_URL.format(
            yyyymmdd=trade_date.strftime('%Y%m%d'))
    return LEGACY_BHAVCOPY_URL.format(
        year=trade_date.strftime('%Y'),
        mon=trade_date.strftime('%b').upper(),
        day=trade_date.strftime('%d'))
