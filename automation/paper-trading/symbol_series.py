"""D12 Option A symbol/series overrides (N1, W52).

Standalone pure helpers: zero DB/network imports. Data lives in
symbol_series_overrides.json next to this module:

* HINDWAREAP excluded effective 2026-12-11 (suspended/delisted,
  successors unlisted, no mapping).
* RAYMOND quote symbol maps NSE:RAYMOND-EQ -> NSE:RAYMOND-BE
  effective 2026-12-11; new entries blocked while in BE series,
  existing position exits/valuation still allowed (RAYMOND is
  never "excluded", and its quote symbol still resolves).

Fail-closed contract: a malformed/empty symbol or as_of_date makes
is_excluded / is_new_entry_blocked return True (never trade on
unparseable input), while resolve_quote_symbol returns the input
unchanged (never invent a mapping on a bad date).

as_of_date may be a datetime.date or a 'YYYY-MM-DD' string.
Symbols may be bare ('RAYMOND'), series-qualified ('RAYMOND-EQ')
or exchange-qualified ('NSE:RAYMOND-EQ'); matching is
case-insensitive on the base symbol.
"""
import json
from datetime import date, datetime
from functools import lru_cache
from pathlib import Path

_OVERRIDES_PATH = Path(__file__).resolve().parent / (
    'symbol_series_overrides.json')
# NSE series suffixes stripped to get the base symbol. Only these,
# so hyphenated bases such as BAJAJ-AUTO are never mangled.
_SERIES_SUFFIXES = ('-EQ', '-BE', '-BZ', '-SM', '-ST')


@lru_cache(maxsize=1)
def _overrides():
    with open(_OVERRIDES_PATH, encoding='utf-8') as fh:
        return json.load(fh)


def _base_symbol(symbol):
    """Upper-case base symbol, or None for empty/non-string input."""
    if not isinstance(symbol, str):
        return None
    text = symbol.strip().upper()
    if not text:
        return None
    if ':' in text:
        text = text.rsplit(':', 1)[1]
    for suffix in _SERIES_SUFFIXES:
        if text.endswith(suffix) and len(text) > len(suffix):
            text = text[:-len(suffix)]
            break
    return text or None


def _parse_date(value):
    """datetime.date for a date/'YYYY-MM-DD' input, else None."""
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    if isinstance(value, str):
        try:
            return datetime.strptime(value.strip(), '%Y-%m-%d').date()
        except ValueError:
            return None
    return None


def _active(entry, as_of):
    effective = _parse_date(entry.get('effective_from'))
    return effective is not None and as_of >= effective


def is_excluded(symbol, as_of_date):
    """(excluded, reason). Fail closed on malformed input."""
    base = _base_symbol(symbol)
    if base is None:
        return True, 'malformed symbol: %r (fail closed)' % (symbol,)
    as_of = _parse_date(as_of_date)
    if as_of is None:
        return True, ('malformed as_of_date: %r (fail closed)'
                      % (as_of_date,))
    for entry in _overrides().get('excluded', []):
        if entry.get('symbol') == base and _active(entry, as_of):
            return True, ('%s excluded effective %s: %s'
                          % (base, entry['effective_from'],
                             entry.get('reason', '')))
    return False, ''


def resolve_quote_symbol(symbol, as_of_date):
    """Quote symbol to use on as_of_date; input unchanged when no
    override applies or the date is malformed."""
    base = _base_symbol(symbol)
    as_of = _parse_date(as_of_date)
    if base is None or as_of is None:
        return symbol
    for entry in _overrides().get('quote_symbol_overrides', []):
        if entry.get('symbol') == base and _active(entry, as_of):
            return entry['to_quote_symbol']
    return symbol


def expected_excluded(symbol, as_of_date):
    """(expected, reason) for scan-completeness accounting.

    True only for an explicit, active D12 override: an excluded
    symbol, or a quote override that blocks new entries (RAYMOND in
    BE series). Unlike is_new_entry_blocked this does NOT fail
    closed on malformed input: a malformed symbol/date is not a
    known exclusion, so a missing bar for it must still surface as
    missing/partial instead of being silently excused."""
    base = _base_symbol(symbol)
    as_of = _parse_date(as_of_date)
    if base is None or as_of is None:
        return False, ''
    excluded, reason = is_excluded(symbol, as_of)
    if excluded:
        return True, reason
    for entry in _overrides().get('quote_symbol_overrides', []):
        if (entry.get('symbol') == base and _active(entry, as_of)
                and entry.get('block_new_entries')):
            return True, ('%s new entries blocked effective %s: '
                          '%s series (%s)'
                          % (base, entry['effective_from'],
                             entry.get('series', ''),
                             entry.get('reason', '')))
    return False, ''


def is_new_entry_blocked(symbol, as_of_date):
    """(blocked, reason). Excluded symbols and symbols whose quote
    override sets block_new_entries (e.g. RAYMOND in BE series)
    block new entries; exits/valuation are unaffected. Fail
    closed on malformed input."""
    excluded, reason = is_excluded(symbol, as_of_date)
    if excluded:
        return True, reason
    base = _base_symbol(symbol)
    as_of = _parse_date(as_of_date)
    for entry in _overrides().get('quote_symbol_overrides', []):
        if (entry.get('symbol') == base and _active(entry, as_of)
                and entry.get('block_new_entries')):
            return True, ('%s new entries blocked effective %s: '
                          '%s series (%s)'
                          % (base, entry['effective_from'],
                             entry.get('series', ''),
                             entry.get('reason', '')))
    return False, ''
