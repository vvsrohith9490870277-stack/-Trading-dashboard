"""Bhavcopy ingest: seed 18y once, then a nightly 1-day delta.

Transport is injectable: production uses urllib with polite
throttling, tests use an in-memory/file fake.  No test ever touches
the network, and this module never reads Turso.

Idempotency: every fetched file is SHA-256 manifested by source key
(URL or file name).  A rerun whose manifest SHA matches skips the
parse/upsert entirely; a changed file re-upserts by primary key.
Missing days (holidays) are reported explicitly, never silently
treated as success, and a range where every day is missing fails.
"""
import hashlib
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import local_warehouse as warehouse
from .adjuster import rebuild_adjusted
from .bhavcopy_parsers import (ParseError, bhavcopy_url,
                               extract_csv_from_zip, parse_bhavcopy)
from .config import DEFAULT_CONFIG

IST = ZoneInfo('Asia/Kolkata')


class MissingDayError(RuntimeError):
    """No Bhavcopy file for a date (holiday or not yet published)."""


class IngestError(RuntimeError):
    """Ingest failed in a way the caller must surface."""


def http_transport(url, timeout_seconds=None, config=DEFAULT_CONFIG):
    """Fetch one URL as bytes.  404 -> MissingDayError."""
    request = urllib.request.Request(
        url, headers={'User-Agent': 'signal-atlas-backtest-lab/1.0 '
                                    '(personal research)'})
    timeout = timeout_seconds or config.http_timeout_seconds
    try:
        with urllib.request.urlopen(request, timeout=timeout) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        if exc.code == 404:
            raise MissingDayError('no Bhavcopy at %s' % url)
        raise IngestError('HTTP %d fetching %s' % (exc.code, url))
    except urllib.error.URLError as exc:
        raise IngestError('fetch failed for %s: %s' % (url, exc.reason))


def file_transport(source_dir):
    """Transport reading ``<source_dir>/<basename of url>`` offline."""
    root = Path(source_dir)

    def fetch(url, timeout_seconds=None, config=DEFAULT_CONFIG):
        path = root / Path(url).name
        if not path.exists():
            raise MissingDayError('no local Bhavcopy file %s' % path)
        return path.read_bytes()

    return fetch


def _now_iso():
    return datetime.now(timezone.utc).isoformat()


def ingest_day(conn, trade_date, transport=http_transport,
               config=DEFAULT_CONFIG, sleep=time.sleep, throttle=True):
    """Ingest one session.  Returns a result dict.

    ``skipped_manifest`` is True when the file SHA already matches the
    manifest (idempotent rerun, zero writes).
    """
    if isinstance(trade_date, str):
        trade_date = date.fromisoformat(trade_date)
    url = bhavcopy_url(trade_date, config)
    payload = transport(url, config=config)
    sha = hashlib.sha256(payload).hexdigest()
    if warehouse.manifest_sha(conn, url) == sha:
        return {'trade_date': trade_date.isoformat(), 'rows': 0,
                'skipped_manifest': True, 'sha256': sha}
    csv_bytes = extract_csv_from_zip(payload) \
        if url.endswith('.zip') else payload
    result = parse_bhavcopy(csv_bytes)
    wrong = [b for b in result.bars
             if b.trade_date != trade_date.isoformat()]
    if wrong:
        raise IngestError(
            'Bhavcopy for %s contains %d rows dated %s'
            % (trade_date, len(wrong), wrong[0].trade_date))
    rows = warehouse.upsert_bars(conn, result.bars, source=url,
                                 source_sha256=sha)
    warehouse.record_manifest(conn, url, sha, trade_date.isoformat(),
                              rows, _now_iso())
    if throttle and config.http_throttle_seconds > 0:
        sleep(config.http_throttle_seconds)
    return {'trade_date': trade_date.isoformat(), 'rows': rows,
            'skipped_manifest': False, 'sha256': sha,
            'format': result.format,
            'skipped_non_equity': result.skipped_non_equity}


def ingest_range(conn, start, end, transport=http_transport,
                 config=DEFAULT_CONFIG, sleep=time.sleep,
                 rebuild=True, allow_all_missing=False):
    """Ingest every weekday in [start, end] ascending.

    Weekends are skipped by calendar; weekday 404s are collected as
    ``missing`` (holidays) and reported.  Raises IngestError when no
    day at all ingested, so a broken seed can never look successful.
    Adjusted bars are rebuilt once at the end.
    """
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if end < start:
        raise ValueError('end before start')
    summary = {'days_ok': 0, 'days_skipped_manifest': 0, 'rows': 0,
               'missing': [], 'errors': []}
    day = start
    while day <= end:
        if day.weekday() < 5:
            try:
                result = ingest_day(conn, day, transport, config,
                                    sleep=sleep)
                if result['skipped_manifest']:
                    summary['days_skipped_manifest'] += 1
                else:
                    summary['days_ok'] += 1
                summary['rows'] += result['rows']
            except MissingDayError:
                summary['missing'].append(day.isoformat())
            except (IngestError, ParseError) as exc:
                summary['errors'].append(
                    {'trade_date': day.isoformat(), 'error': str(exc)})
        day += timedelta(days=1)
    if summary['days_ok'] == 0 and summary['days_skipped_manifest'] == 0 \
            and not allow_all_missing:
        raise IngestError(
            'no Bhavcopy days ingested in %s..%s (missing=%d errors=%d)'
            % (start, end, len(summary['missing']),
               len(summary['errors'])))
    if summary['errors']:
        raise IngestError(
            'ingest errors on %d day(s), first: %s'
            % (len(summary['errors']), summary['errors'][0]))
    if rebuild:
        summary['adjusted'] = rebuild_adjusted(conn, config=config)
    return summary


def ingest_delta(conn, today=None, max_days=None,
                 transport=http_transport, config=DEFAULT_CONFIG,
                 sleep=time.sleep):
    """Nightly delta: from the day after the latest stored bar (or
    ``max_days`` back on an empty warehouse) through ``today`` IST."""
    if today is None:
        today = datetime.now(IST).date()
    elif isinstance(today, str):
        today = date.fromisoformat(today)
    latest = warehouse.latest_trade_date(conn)
    if latest is not None:
        start = date.fromisoformat(latest) + timedelta(days=1)
    else:
        span = max_days or config.delta_default_days
        start = today - timedelta(days=span - 1)
    if start > today:
        return {'days_ok': 0, 'days_skipped_manifest': 0, 'rows': 0,
                'missing': [], 'errors': [], 'already_current': True}
    # A delta whose only new days are holidays is a clean no-op with
    # the missing days reported; an empty-warehouse delta that finds
    # nothing still fails loudly.
    return ingest_range(conn, start, today, transport, config,
                        sleep=sleep,
                        allow_all_missing=latest is not None)
