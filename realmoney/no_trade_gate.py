"""Rule 7: no-trade-day gate (N1).

For a session date, return GO or NO_TRADE plus reasons, using only
data known by 09:00 IST that morning. NO_TRADE if any of:

* bars for the prior session incomplete or stale
  (daily_ohlcv coverage vs the session before it / config floor);
* any open SEV1 support finding (support_findings, latest status
  per finding, recorded by the cutoff);
* morning scan late or failed (paper_job_runs / render_job_runs
  job='scan' for the session; finished after 09:00 IST, failed
  status, or no successful run known by the cutoff);
* regime row missing for the prior session (market_regime_daily);
* ASM/GSM surveillance data not live-ok and no same-evening
  snapshot (paper_meta reference_feeds_status:<session> /
  surveillance_next_session:<session>).

Pure function over a connection (or an injected ``inputs`` dict of
row lists, for fixtures); CLI prints JSON. Read-only: SELECT only,
no DB writes, no network, no scraping.
"""
import argparse
import json
from datetime import datetime, time as dtime

from .common import (IST, cli_json, dashboard_summary, known_by_cutoff,
                     load_config, open_sqlite_readonly, parse_date,
                     parse_dt_ist, prev_weekday, safe_query)

OK_SCAN_STATUSES = frozenset({'ok', 'success', 'succeeded', 'completed',
                              'complete', 'done'})
FAIL_SCAN_STATUSES = frozenset({'error', 'failed', 'failure', 'blocked',
                                'partial', 'retry', 'timeout'})


def _cutoff(session, cfg):
    hh, mm = str(cfg.get('morning_scan_deadline_ist', '09:00')).split(':')
    return datetime.combine(session, dtime(int(hh), int(mm)), tzinfo=IST)


def _prior_session(conn, session, inputs):
    if inputs.get('prior_session'):
        return parse_date(inputs['prior_session'])
    rows, _ = safe_query(
        conn, 'SELECT MAX(trade_date) AS d FROM daily_ohlcv '
              'WHERE trade_date<?', (session.isoformat(),))
    if rows and rows[0].get('d'):
        return parse_date(rows[0]['d'])
    return prev_weekday(session)


def _bars_check(conn, prior, cutoff, cfg, inputs):
    """(reason_or_None, detail). Incomplete = coverage collapse vs
    the previous bar date or below the configured symbol floor;
    stale = no bars at all for the prior session / latest bar date
    is older than the prior session."""
    if 'bars' in inputs:
        bars = inputs['bars'] or {}
        count = bars.get('count')
        prev_count = bars.get('prev_count')
        latest = parse_date(bars.get('latest_date')) if bars.get(
            'latest_date') else prior
        detail = {'prior_session': prior.isoformat(), 'count': count,
                  'prev_count': prev_count,
                  'latest_date': latest.isoformat() if latest else None}
    else:
        rows, err = safe_query(
            conn, 'SELECT trade_date, COUNT(DISTINCT symbol) AS n '
                  'FROM daily_ohlcv WHERE trade_date<=? '
                  'GROUP BY trade_date ORDER BY trade_date DESC LIMIT 3',
            (prior.isoformat(),))
        if err or not rows:
            return 'bars_missing_or_unverified', {
                'prior_session': prior.isoformat(), 'error': err}
        latest = parse_date(rows[0]['trade_date'])
        by_date = {r['trade_date']: int(r['n']) for r in rows}
        count = by_date.get(prior.isoformat())
        earlier = [r for r in rows
                   if r['trade_date'] < prior.isoformat()]
        prev_count = int(earlier[0]['n']) if earlier else None
        detail = {'prior_session': prior.isoformat(), 'count': count,
                  'prev_count': prev_count,
                  'latest_date': latest.isoformat() if latest else None}
    if latest is None or latest < prior or not count:
        return 'bars_stale_for_prior_session', detail
    floor = int(cfg.get('bars_min_symbols', 100))
    ratio = float(cfg.get('bars_min_coverage_ratio', 0.9))
    if count < floor:
        return 'bars_incomplete_for_prior_session', detail
    if prev_count and count < ratio * prev_count:
        return 'bars_incomplete_for_prior_session', detail
    return None, detail


def _sev1_check(conn, cutoff, inputs):
    if 'support_findings' in inputs:
        rows = inputs['support_findings'] or []
    else:
        rows, err = safe_query(
            conn, 'SELECT finding_id, status_seq, severity, status, '
                  'recorded_at, session_day, detector '
                  'FROM support_findings WHERE severity=?', ('SEV1',))
        if err:
            return 'sev1_status_unverified', {'error': err}
    latest = {}
    for row in rows:
        if str(row.get('severity', '')).upper() != 'SEV1':
            continue
        if not known_by_cutoff(row, cutoff, 'recorded_at',
                               'first_event_at'):
            continue
        key = row.get('finding_id') or id(row)
        seq = row.get('status_seq') or 0
        if key not in latest or seq >= (latest[key].get('status_seq')
                                        or 0):
            latest[key] = row
    open_rows = [r for r in latest.values()
                 if str(r.get('status', '')).upper()
                 in ('OPEN', 'ACKNOWLEDGED')]
    detail = {'open_sev1': [r.get('finding_id') for r in open_rows]}
    if open_rows:
        return 'open_sev1_support_finding', detail
    return None, detail


def _scan_check(conn, session, cutoff, inputs):
    if 'scan_runs' in inputs:
        rows = inputs['scan_runs'] or []
    else:
        rows, err = safe_query(
            conn, 'SELECT job, session_day, status, started_at, '
                  'finished_at FROM paper_job_runs '
                  'WHERE job=? AND session_day=?',
            ('scan', session.isoformat()))
        if err or not rows:
            rows2, err2 = safe_query(
                conn, 'SELECT job, trade_date AS session_day, status, '
                      'started_at, finished_at FROM render_job_runs '
                      'WHERE job=? AND trade_date=?',
                ('scan', session.isoformat()))
            if rows2:
                rows, err = rows2, None
            elif err and err2:
                return 'morning_scan_unverified', {'error': err}
    known = [r for r in rows
             if known_by_cutoff(r, cutoff, 'finished_at', 'started_at')
             or parse_dt_ist(r.get('started_at')) is not None
             and parse_dt_ist(r.get('started_at')) <= cutoff]
    detail = {'runs': [{'status': r.get('status'),
                        'started_at': r.get('started_at'),
                        'finished_at': r.get('finished_at')}
                       for r in rows]}
    for row in rows:
        status = str(row.get('status', '')).lower()
        finished = parse_dt_ist(row.get('finished_at'))
        if status in OK_SCAN_STATUSES and finished is not None \
                and finished <= cutoff:
            return None, detail
    for row in rows:
        status = str(row.get('status', '')).lower()
        finished = parse_dt_ist(row.get('finished_at'))
        if status in FAIL_SCAN_STATUSES:
            return 'morning_scan_failed', detail
        if status in OK_SCAN_STATUSES and finished is not None \
                and finished > cutoff:
            return 'morning_scan_late', detail
    if not known:
        return 'morning_scan_missing_by_0900_ist', detail
    return 'morning_scan_not_completed_by_0900_ist', detail


def _regime_check(conn, prior, cutoff, inputs):
    if 'regime_row' in inputs:
        row = inputs['regime_row']
        if row and known_by_cutoff(row, cutoff, 'computed_at'):
            return None, {'regime': row.get('regime'),
                          'trade_date': row.get('trade_date')}
        return 'regime_row_missing_for_prior_session', {}
    rows, err = safe_query(
        conn, 'SELECT trade_date, regime, computed_at '
              'FROM market_regime_daily WHERE trade_date=?',
        (prior.isoformat(),))
    if err:
        return 'regime_row_missing_for_prior_session', {'error': err}
    rows = [r for r in rows
            if known_by_cutoff(r, cutoff, 'computed_at')]
    if not rows:
        return 'regime_row_missing_for_prior_session', {}
    return None, {'regime': rows[0].get('regime'),
                  'trade_date': rows[0].get('trade_date')}


def _surveillance_check(conn, session, cutoff, inputs):
    """Live-ok = reference_feeds_status:<session> with every required
    source 'ok', known by cutoff. Fallback = same-evening snapshot
    surveillance_next_session:<session> written the prior evening."""
    if 'surveillance' in inputs:
        data = inputs['surveillance'] or {}
        live_ok = bool(data.get('live_ok'))
        snapshot = bool(data.get('evening_snapshot'))
        detail = {'live_ok': live_ok, 'evening_snapshot': snapshot}
    else:
        live_ok, snapshot, detail = False, False, {}
        for key, label in (
                ('reference_feeds_status:' + session.isoformat(),
                 'live'),
                ('surveillance_next_session:' + session.isoformat(),
                 'snapshot')):
            rows, err = safe_query(
                conn, 'SELECT value FROM paper_meta WHERE key=?', (key,))
            if err or not rows:
                detail[label] = 'missing'
                continue
            try:
                payload = json.loads(rows[0]['value'])
            except Exception:
                payload = {}
            detail[label] = payload
            if label == 'live':
                sources = payload.get('sources') or {}
                required = ('asm', 'gsm', 'series')
                live_ok = all(
                    str(sources.get(k, '')).lower() == 'ok'
                    for k in required) if sources else bool(
                    payload.get('ready') or payload.get('live_ok'))
            else:
                snapshot = bool(payload.get('flagged') is not None
                                or payload.get('counts')
                                or payload.get('written'))
    if live_ok or snapshot:
        return None, detail
    return 'asm_gsm_surveillance_not_live_ok_no_snapshot', detail


def evaluate_no_trade_gate(conn=None, session_date=None, config=None,
                           inputs=None):
    """GO / NO_TRADE for `session_date` (default: today IST)."""
    cfg = load_config(overrides=config)
    inputs = inputs or {}
    session = parse_date(session_date) or datetime.now(IST).date()
    cutoff = _cutoff(session, cfg)
    prior = _prior_session(conn, session, inputs) \
        if conn is not None or inputs.get('prior_session') \
        else prev_weekday(session)
    checks = {}
    reasons = []
    for name, fn in (
            ('bars', lambda: _bars_check(conn, prior, cutoff, cfg,
                                         inputs)),
            ('sev1', lambda: _sev1_check(conn, cutoff, inputs)),
            ('morning_scan', lambda: _scan_check(conn, session, cutoff,
                                                 inputs)),
            ('regime', lambda: _regime_check(conn, prior, cutoff,
                                             inputs)),
            ('surveillance', lambda: _surveillance_check(
                conn, session, cutoff, inputs))):
        reason, detail = fn()
        checks[name] = {'ok': reason is None, 'reason': reason,
                        'detail': detail}
        if reason:
            reasons.append(reason)
    decision = 'GO' if not reasons else 'NO_TRADE'
    return {
        'module': 'no_trade_gate', 'rule': 7,
        'session_date': session.isoformat(),
        'prior_session': prior.isoformat(),
        'cutoff_ist': cutoff.isoformat(),
        'decision': decision, 'reasons': reasons, 'checks': checks,
        'unverified': [r for r in reasons if 'unverified' in r],
        'dashboard_summary': dashboard_summary(
            'No-trade gate %s: %s' % (session.isoformat(), decision),
            'ok' if decision == 'GO' else 'blocked',
            '; '.join(reasons) or 'all checks passed by 09:00 IST'),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rule 7 no-trade gate')
    ap.add_argument('--date', help='session date YYYY-MM-DD')
    ap.add_argument('--db', help='local SQLite path (opened read-only)')
    ap.add_argument('--inputs-json',
                    help='JSON file with fixture inputs instead of a DB')
    args = ap.parse_args(argv)
    inputs = None
    if args.inputs_json:
        with open(args.inputs_json, encoding='utf-8') as fh:
            inputs = json.load(fh)
    conn = open_sqlite_readonly(args.db) if args.db else None
    try:
        return cli_json(evaluate_no_trade_gate(
            conn, args.date, inputs=inputs))
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
