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
                     load_calendar, load_config, open_sqlite_readonly,
                     parse_date, parse_dt_ist, parse_dt_utc_naive,
                     prev_trading_session, prev_weekday, safe_query)

OK_SCAN_STATUSES = frozenset({'ok', 'success', 'succeeded', 'completed',
                              'complete', 'done'})
FAIL_SCAN_STATUSES = frozenset({'error', 'failed', 'failure', 'blocked',
                                'partial', 'retry', 'timeout'})


def _cutoff(session, cfg):
    hh, mm = str(cfg.get('morning_scan_deadline_ist', '09:00')).split(':')
    return datetime.combine(session, dtime(int(hh), int(mm)), tzinfo=IST)


def _prior_session(conn, session, inputs, cfg=None):
    """Expected prior trading session from the app calendar
    (config.json), NOT MAX(trade_date) in daily_ohlcv: if the
    expected session's bars never loaded, an older day must not be
    treated as the prior session (N1-2). Injected inputs win for
    fixtures. None = calendar cannot determine it (fail closed)."""
    if inputs.get('prior_session'):
        return parse_date(inputs['prior_session'])
    calendar = load_calendar(cfg)
    prior = prev_trading_session(session, calendar)
    if prior is not None:
        return prior
    if calendar is None and conn is None:
        return prev_weekday(session)
    return None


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
        # Equality per date only (daily_ohlcv PK is
        # (trade_date, symbol)); never scan all history (B27).
        calendar = load_calendar(cfg)
        before = prev_trading_session(prior, calendar)
        counts, err = {}, None
        for day in (prior, before):
            if day is None:
                continue
            rows, err = safe_query(
                conn, 'SELECT COUNT(DISTINCT symbol) AS n '
                      'FROM daily_ohlcv WHERE trade_date=?',
                (day.isoformat(),))
            if err:
                break
            counts[day.isoformat()] = int(rows[0]['n']) if rows else 0
        if err:
            return 'bars_missing_or_unverified', {
                'prior_session': prior.isoformat(), 'error': err}
        count = counts.get(prior.isoformat()) or None
        prev_count = counts.get(before.isoformat()) if before else None
        latest = prior if count else before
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


def _sev1_check(conn, cutoff, inputs, namespace='paper_v2'):
    if 'support_findings' in inputs:
        rows = inputs['support_findings'] or []
    else:
        rows, err = safe_query(
            conn, 'SELECT finding_id, status_seq, severity, status, '
                  'recorded_at, session_day, detector '
                  'FROM support_findings WHERE namespace=? '
                  'AND severity=?', (namespace, 'SEV1'))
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


def _scan_check(conn, session, cutoff, inputs,
                namespace='paper_v2', mode='morning'):
    if 'scan_runs' in inputs:
        rows = inputs['scan_runs'] or []
    else:
        rows, err = safe_query(
            conn, 'SELECT job, session_day, status, started_at, '
                  'finished_at FROM paper_job_runs '
                  'WHERE namespace=? AND job=? AND session_day=?',
            (namespace, 'scan', session.isoformat()))
        if err or not rows:
            rows2, err2 = safe_query(
                conn, 'SELECT job, trade_date AS session_day, status, '
                      'started_at, finished_at FROM render_job_runs '
                      'WHERE namespace=? AND job=? AND trade_date=?',
                (namespace, 'scan', session.isoformat()))
            if rows2:
                rows, err = rows2, None
            elif err and err2:
                return 'morning_scan_unverified', {'error': err}
    parse = parse_dt_ist if 'scan_runs' in inputs \
        else parse_dt_utc_naive
    known = [r for r in rows
             if parse(r.get('finished_at')) is not None
             and parse(r.get('finished_at')) <= cutoff
             or parse(r.get('started_at')) is not None
             and parse(r.get('started_at')) <= cutoff]
    detail = {'runs': [{'status': r.get('status'),
                        'started_at': r.get('started_at'),
                        'finished_at': r.get('finished_at')}
                       for r in rows]}
    for row in rows:
        status = str(row.get('status', '')).lower()
        finished = parse(row.get('finished_at'))
        if status in OK_SCAN_STATUSES and finished is not None \
                and finished <= cutoff:
            return None, detail
    for row in rows:
        status = str(row.get('status', '')).lower()
        finished = parse(row.get('finished_at'))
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


def _surveillance_check(conn, session, cutoff, inputs, prior=None,
                        namespace='paper_v2', mode='morning'):
    """Live-ok = reference_feeds_status:<session>, every required
    source 'ok', not dry_run, recorded_at <= 09:00 IST cutoff
    (engine.record_reference_status shape). Fallback = evening
    snapshot under reference_feeds._load_evening_snapshot rules:
    valid_for_trade_day == session, captured on the prior session
    at/after 15:30 IST, flagged/counts/source present. In evening
    mode the live morning status cannot exist yet, so only the
    snapshot counts."""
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
                conn, 'SELECT value FROM paper_meta '
                      'WHERE namespace=? AND key=?',
                (namespace, key))
            if err or not rows:
                detail[label] = 'missing'
                continue
            try:
                payload = json.loads(rows[0]['value'])
            except Exception:
                payload = {}
            detail[label] = payload
            if label == 'live':
                if mode == 'evening':
                    continue
                sources = payload.get('sources') or {}
                required = ('asm', 'gsm', 'series')
                recorded = parse_dt_ist(payload.get('recorded_at'))
                base_ok = (not payload.get('dry_run')
                           and recorded is not None
                           and recorded <= cutoff)
                live_ok = base_ok and (
                    all(str(sources.get(k, '')).lower() == 'ok'
                        for k in required) if sources else bool(
                        payload.get('ready')
                        or payload.get('live_ok')))
            else:
                captured = parse_dt_ist(payload.get('captured_at'))
                snapshot = bool(
                    payload.get('valid_for_trade_day')
                    == session.isoformat()
                    and captured is not None
                    and prior is not None
                    and captured.date() == prior
                    and captured.time() >= dtime(15, 30)
                    and isinstance(payload.get('flagged'), dict)
                    and isinstance(payload.get('counts'), dict)
                    and isinstance(payload.get('source'), dict))
    if live_ok or snapshot:
        return None, detail
    return 'asm_gsm_surveillance_not_live_ok_no_snapshot', detail


def evaluate_no_trade_gate(conn=None, session_date=None, config=None,
                           inputs=None, mode='morning'):
    """GO / NO_TRADE for `session_date` (default: today IST).

    mode='evening' is the provisional next-session evaluation: the
    morning scan has not run yet, so it is PENDING (neither pass
    nor fail) and a clean evening gives PRELIMINARY_GO; the final
    decision needs the 09:00 IST re-check. Default morning mode is
    strictly fail-closed."""
    cfg = load_config(overrides=config)
    inputs = inputs or {}
    namespace = cfg.get('namespace') or 'paper_v2'
    session = parse_date(session_date) or datetime.now(IST).date()
    cutoff = _cutoff(session, cfg)
    prior = _prior_session(conn, session, inputs, cfg)
    if prior is None:
        reason = 'prior_session_unverified_calendar'
        return {
            'module': 'no_trade_gate', 'rule': 7,
            'session_date': session.isoformat(),
            'prior_session': None,
            'cutoff_ist': cutoff.isoformat(), 'mode': mode,
            'decision': 'NO_TRADE', 'reasons': [reason],
            'checks': {}, 'unverified': [reason],
            'dashboard_summary': dashboard_summary(
                'No-trade gate %s: NO_TRADE' % session.isoformat(),
                'blocked', reason),
        }
    checks = {}
    reasons = []
    for name, fn in (
            ('bars', lambda: _bars_check(conn, prior, cutoff, cfg,
                                         inputs)),
            ('sev1', lambda: _sev1_check(conn, cutoff, inputs,
                                         namespace)),
            ('morning_scan', lambda: _scan_check(
                conn, session, cutoff, inputs, namespace, mode)),
            ('regime', lambda: _regime_check(conn, prior, cutoff,
                                             inputs)),
            ('surveillance', lambda: _surveillance_check(
                conn, session, cutoff, inputs, prior, namespace,
                mode))):
        reason, detail = fn()
        status = 'PENDING' if (
            mode == 'evening' and name == 'morning_scan' and reason
            in ('morning_scan_missing_by_0900_ist',
                'morning_scan_not_completed_by_0900_ist',
                'morning_scan_unverified')) else (
            'OK' if reason is None else 'FAIL')
        checks[name] = {'ok': reason is None, 'reason': reason,
                        'status': status, 'detail': detail}
        if reason and status != 'PENDING':
            reasons.append(reason)
    if reasons:
        decision = 'NO_TRADE'
    elif mode == 'evening':
        decision = 'PRELIMINARY_GO'
    else:
        decision = 'GO'
    return {
        'module': 'no_trade_gate', 'rule': 7,
        'session_date': session.isoformat(),
        'prior_session': prior.isoformat(),
        'cutoff_ist': cutoff.isoformat(), 'mode': mode,
        'namespace': namespace,
        'final_decision_requires_0900_recheck': mode == 'evening',
        'decision': decision, 'reasons': reasons, 'checks': checks,
        'unverified': [r for r in reasons if 'unverified' in r],
        'dashboard_summary': dashboard_summary(
            'No-trade gate %s: %s' % (session.isoformat(), decision),
            'ok' if decision in ('GO', 'PRELIMINARY_GO') else 'blocked',
            '; '.join(reasons) or 'all checks passed by 09:00 IST'),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rule 7 no-trade gate')
    ap.add_argument('--date', help='session date YYYY-MM-DD')
    ap.add_argument('--mode', choices=('morning', 'evening'),
                    default='morning')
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
            conn, args.date, inputs=inputs, mode=args.mode))
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
