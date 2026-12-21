"""Bhavcopy ingest: seed 18y once, then a nightly 1-day delta.

Transport is injectable: production uses urllib with polite
throttling, tests use an in-memory/file fake.  No test ever touches
the network, and this module never reads Turso.

Idempotency: every fetched file is SHA-256 manifested by source key
(URL or file name).  A rerun skips manifested days BEFORE any HTTP
call (zero network for already-seeded days, so top-ups cannot trip
upstream rate blocks); pass force_refetch=True to re-download and
re-check the SHA explicitly.
Missing days (holidays) are reported explicitly, never silently
treated as success, and a range where every day is missing fails.
"""
import hashlib
import sys
import time
import urllib.error
import urllib.request
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo

from . import local_warehouse as warehouse
from .adjuster import rebuild_adjusted
from .bhavcopy_parsers import (ParseError, bhavcopy_url,
                               extract_csv_from_zip,
                               index_bhavcopy_url, parse_bhavcopy,
                               parse_index_bhavcopy)
from .config import DEFAULT_CONFIG, INDEX_DISPLAY_NAMES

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
               config=DEFAULT_CONFIG, sleep=time.sleep, throttle=True,
               force_refetch=False):
    """Ingest one session.  Returns a result dict.

    ``skipped_manifest`` is True when the day is already manifested:
    by default that check happens BEFORE any transport call (zero
    HTTP, zero sleep).  With ``force_refetch=True`` the file is
    re-downloaded and skipped only when its SHA still matches.
    """
    if isinstance(trade_date, str):
        trade_date = date.fromisoformat(trade_date)
    url = bhavcopy_url(trade_date, config)
    if not force_refetch:
        manifested = warehouse.manifest_sha(conn, url)
        if manifested is not None:
            return {'trade_date': trade_date.isoformat(), 'rows': 0,
                    'skipped_manifest': True, 'sha256': manifested}
    payload = transport(url, config=config)
    sha = hashlib.sha256(payload).hexdigest()
    if warehouse.manifest_sha(conn, url) == sha:
        return {'trade_date': trade_date.isoformat(), 'rows': 0,
                'skipped_manifest': True, 'sha256': sha}
    csv_bytes = extract_csv_from_zip(payload) \
        if url.endswith('.zip') else payload
    result = parse_bhavcopy(csv_bytes, config)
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
            'skipped_non_equity': result.skipped_non_equity,
            'skipped_bad_rows': result.skipped_bad_rows,
            'skipped_bad_examples':
                list(result.skipped_bad_examples)}


def ingest_range(conn, start, end, transport=http_transport,
                 config=DEFAULT_CONFIG, sleep=time.sleep,
                 rebuild=True, allow_all_missing=False,
                 allow_partial=False, progress_stream=None,
                 force_refetch=False):
    """Ingest every weekday in [start, end] ascending.

    Weekends are skipped by calendar; weekday 404s are collected as
    ``missing`` (holidays) and reported.  Raises IngestError when no
    day at all ingested, so a broken seed can never look successful.
    Adjusted bars are rebuilt once at the end -- including on partial
    progress, before any error is raised, so valid bars already
    upserted never leave ``adjusted_bars`` unbuilt.

    Resilience (W55): error paths are throttled like successes, and
    ``config.max_consecutive_errors`` consecutive IngestErrors abort
    the range immediately (upstream 403 block) instead of churning
    thousands of weekdays.  A success, manifest skip or 404 holiday
    resets the counter.  ``allow_partial=True`` returns the summary
    with ``errors`` populated instead of raising -- but still fails
    closed when zero days ingested/skipped.  A circuit-breaker abort
    always raises.  Progress goes to ``progress_stream`` (the
    current sys.stderr by default; pass False to disable) so stdout
    JSON stays clean.
    """
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if end < start:
        raise ValueError('end before start')
    summary = {'days_ok': 0, 'days_skipped_manifest': 0, 'rows': 0,
               'skipped_bad_rows': 0, 'missing': [], 'errors': []}
    weekdays = 0
    consecutive_errors = 0
    first_error = None

    stream = sys.stderr if progress_stream is None else progress_stream

    def progress(day, note=''):
        if stream:
            print('[seed] %s days_ok=%d skipped=%d missing=%d '
                  'errors=%d rows=%d%s'
                  % (day, summary['days_ok'],
                     summary['days_skipped_manifest'],
                     len(summary['missing']), len(summary['errors']),
                     summary['rows'], note), file=stream)

    def finish_rebuild():
        if rebuild and summary['days_ok'] > 0:
            summary['adjusted'] = rebuild_adjusted(conn, config=config)

    day = start
    while day <= end:
        if day.weekday() < 5:
            weekdays += 1
            try:
                result = ingest_day(conn, day, transport, config,
                                    sleep=sleep,
                                    force_refetch=force_refetch)
                if result['skipped_manifest']:
                    summary['days_skipped_manifest'] += 1
                else:
                    summary['days_ok'] += 1
                summary['rows'] += result['rows']
                summary['skipped_bad_rows'] += result.get(
                    'skipped_bad_rows', 0)
                consecutive_errors = 0
                first_error = None
            except MissingDayError:
                summary['missing'].append(day.isoformat())
                consecutive_errors = 0
                first_error = None
            except (IngestError, ParseError) as exc:
                summary['errors'].append(
                    {'trade_date': day.isoformat(), 'error': str(exc)})
                if consecutive_errors == 0:
                    first_error = (day.isoformat(), str(exc))
                    progress(day, ' first_error=%s' % exc)
                consecutive_errors += 1
                # Throttle error paths too: never hammer upstream
                # unthrottled on 403/429/5xx.
                if config.http_throttle_seconds > 0:
                    sleep(config.http_throttle_seconds)
                if consecutive_errors >= config.max_consecutive_errors:
                    progress(day, ' abort=consecutive_errors')
                    finish_rebuild()
                    err = IngestError(
                        'aborting after %d consecutive ingest errors '
                        '(%s..%s), first: %s, last: %s'
                        % (consecutive_errors, first_error[0],
                           day.isoformat(), first_error[1], exc))
                    err.summary = summary
                    raise err
            if weekdays % config.progress_every_weekdays == 0:
                progress(day)
        day += timedelta(days=1)
    if summary['days_ok'] == 0 and summary['days_skipped_manifest'] == 0 \
            and not allow_all_missing:
        finish_rebuild()
        err = IngestError(
            'no Bhavcopy days ingested in %s..%s (missing=%d errors=%d)'
            % (start, end, len(summary['missing']),
               len(summary['errors'])))
        err.summary = summary
        raise err
    finish_rebuild()
    if summary['errors'] and not allow_partial:
        err = IngestError(
            'ingest errors on %d day(s), first: %s'
            % (len(summary['errors']), summary['errors'][0]))
        err.summary = summary
        raise err
    if rebuild and 'adjusted' not in summary:
        # All days manifest-skipped / holiday-only delta: keep the
        # historical behaviour of rebuilding once at the end.
        summary['adjusted'] = rebuild_adjusted(conn, config=config)
    return summary


def ingest_delta(conn, today=None, max_days=None,
                 transport=http_transport, config=DEFAULT_CONFIG,
                 sleep=time.sleep, force_refetch=False):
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
                        allow_all_missing=latest is not None,
                        force_refetch=force_refetch)


def ingest_index_day(conn, trade_date, transport=http_transport,
                     config=DEFAULT_CONFIG, sleep=time.sleep,
                     throttle=True, force_refetch=False):
    """Ingest one session's NIFTY50 close into index_bars.

    Manifested by URL+index name; manifested days skip BEFORE any
    transport call unless ``force_refetch=True``.  The file's own
    index date must match the requested date, except NSE's known
    April 2023 month-first files (day/month swapped), which are
    normalized to the requested date.
    """
    if isinstance(trade_date, str):
        trade_date = date.fromisoformat(trade_date)
    display = INDEX_DISPLAY_NAMES.get(config.index_name)
    if display is None:
        raise IngestError('no index display name for %r'
                          % (config.index_name,))
    url = index_bhavcopy_url(trade_date)
    key = url + '#' + config.index_name
    if not force_refetch:
        manifested = warehouse.manifest_sha(conn, key)
        if manifested is not None:
            return {'trade_date': trade_date.isoformat(), 'rows': 0,
                    'skipped_manifest': True, 'sha256': manifested}
    payload = transport(url, config=config)
    sha = hashlib.sha256(payload).hexdigest()
    if warehouse.manifest_sha(conn, key) == sha:
        return {'trade_date': trade_date.isoformat(), 'rows': 0,
                'skipped_manifest': True, 'sha256': sha}
    file_date, close = parse_index_bhavcopy(payload, display)
    normalized = False
    if file_date != trade_date.isoformat():
        parsed = date.fromisoformat(file_date)
        if (parsed.year == trade_date.year
                and parsed.month == trade_date.day
                and parsed.day == trade_date.month):
            # NSE April 2023: file content is MM-DD-YYYY inside a
            # DDMMYYYY-named file; the close belongs to trade_date.
            file_date = trade_date.isoformat()
            normalized = True
        else:
            raise IngestError(
                'index file for %s is dated %s'
                % (trade_date, file_date))
    warehouse.upsert_index_bar(conn, config.index_name, file_date,
                               close)
    warehouse.record_manifest(conn, key, sha, file_date, 1,
                              _now_iso())
    if throttle and config.http_throttle_seconds > 0:
        sleep(config.http_throttle_seconds)
    return {'trade_date': file_date, 'rows': 1,
            'skipped_manifest': False, 'sha256': sha, 'close': close,
            'date_normalized': normalized}


def ingest_index_range(conn, start, end, transport=http_transport,
                       config=DEFAULT_CONFIG, sleep=time.sleep,
                       allow_partial=False, progress_stream=None,
                       force_refetch=False):
    """Seed index_bars over [start, end] weekdays.

    Same resilience contract as ingest_range: 404 holidays reported
    as missing, error paths throttled, consecutive-error circuit
    breaker, zero-days fails closed unless allow_partial with some
    progress.  Progress to stderr; summary is JSON-safe.
    """
    if isinstance(start, str):
        start = date.fromisoformat(start)
    if isinstance(end, str):
        end = date.fromisoformat(end)
    if end < start:
        raise ValueError('end before start')
    summary = {'index_name': config.index_name, 'days_ok': 0,
               'days_skipped_manifest': 0, 'rows': 0,
               'missing': [], 'errors': []}
    stream = sys.stderr if progress_stream is None else progress_stream
    consecutive_errors = 0
    first_error = None
    day = start
    while day <= end:
        if day.weekday() < 5:
            try:
                result = ingest_index_day(
                    conn, day, transport, config, sleep=sleep,
                    force_refetch=force_refetch)
                if result['skipped_manifest']:
                    summary['days_skipped_manifest'] += 1
                else:
                    summary['days_ok'] += 1
                summary['rows'] += result['rows']
                consecutive_errors = 0
                first_error = None
            except MissingDayError:
                summary['missing'].append(day.isoformat())
                consecutive_errors = 0
                first_error = None
            except (IngestError, ParseError) as exc:
                summary['errors'].append(
                    {'trade_date': day.isoformat(), 'error': str(exc)})
                if consecutive_errors == 0:
                    first_error = (day.isoformat(), str(exc))
                consecutive_errors += 1
                if config.http_throttle_seconds > 0:
                    sleep(config.http_throttle_seconds)
                if consecutive_errors >= config.max_consecutive_errors:
                    if stream:
                        print('[seed-index] %s abort=consecutive_'
                              'errors' % day, file=stream)
                    err = IngestError(
                        'aborting index seed after %d consecutive '
                        'errors (%s..%s), first: %s, last: %s'
                        % (consecutive_errors, first_error[0],
                           day.isoformat(), first_error[1], exc))
                    err.summary = summary
                    raise err
        day += timedelta(days=1)
    if summary['days_ok'] == 0 \
            and summary['days_skipped_manifest'] == 0:
        err = IngestError(
            'no index days ingested in %s..%s (missing=%d errors=%d)'
            % (start, end, len(summary['missing']),
               len(summary['errors'])))
        err.summary = summary
        raise err
    if summary['errors'] and not allow_partial:
        err = IngestError(
            'index ingest errors on %d day(s), first: %s'
            % (len(summary['errors']), summary['errors'][0]))
        err.summary = summary
        raise err
    return summary
