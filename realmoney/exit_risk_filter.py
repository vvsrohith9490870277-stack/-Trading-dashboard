"""Rule 8: exit-risk filter (N2).

Given a candidate symbol and date, reject with reasons if:

* in ASM/GSM (paper_price_bands.surveillance for the latest date
  on/before the candidate date);
* T2T/BE series (paper_price_bands.series / nse_price_band_archive
  .series in BE/BZ/T2T);
* circuit-prone: hit a price band on >=2 of the last 20 sessions,
  from daily_ohlcv vs the band (paper_price_bands upper/lower, or
  nse_price_band_archive band_pct vs prior close) where data
  exists, otherwise an UNVERIFIED flag (never a silent pass);
* illiquid: 20-day median traded value below the configurable
  threshold in realmoney/config.json (default Rs2 crore);
* results (earnings_calendar_cache) or ex-date
  (paper_corporate_actions) within the next 5 sessions where data
  exists, otherwise flag UNKNOWN, never silently pass.

Budget day 1 Feb 2027 is a separate warning, not a block.
Read-only, offline, fixtures via ``inputs`` or a connection.
"""
import argparse
import json
import statistics
from datetime import timedelta

from .common import (add_weekdays, base_symbol, cli_json,
                     dashboard_summary, load_config,
                     open_sqlite_readonly, parse_date, safe_query,
                     symbol_variants)

T2T_SERIES = frozenset({'BE', 'BZ', 'T2T'})
BAND_TOL = 0.002  # 0.2% of band level counts as a hit (circuit_bands.py)


def _latest_band_row(conn, symbol, day, inputs):
    if 'band_row' in inputs:
        return inputs['band_row'], None
    variants = symbol_variants(symbol)
    marks = ','.join('?' for _ in variants)
    rows, err = safe_query(
        conn, 'SELECT symbol, trade_date, upper_price, lower_price, '
              'series, surveillance FROM paper_price_bands '
              'WHERE symbol IN (%s) AND trade_date<=? '
              'ORDER BY trade_date DESC LIMIT 1' % marks,
        (*variants, day.isoformat()))
    if rows:
        return rows[0], None
    rows2, err2 = safe_query(
        conn, 'SELECT symbol, trade_date, series, band_pct, '
              'static_band FROM nse_price_band_archive '
              'WHERE symbol IN (%s) AND trade_date<=? '
              'ORDER BY trade_date DESC LIMIT 1' % marks,
        (*variants, day.isoformat()))
    if rows2:
        return rows2[0], None
    return None, err or err2


def _bars(conn, symbol, day, lookback, inputs):
    if 'bars' in inputs:
        rows = [r for r in (inputs['bars'] or [])
                if parse_date(r.get('trade_date')) is not None
                and parse_date(r['trade_date']) <= day]
        rows.sort(key=lambda r: r['trade_date'])
        return rows[-(lookback + 1):], None
    variants = symbol_variants(symbol)
    marks = ','.join('?' for _ in variants)
    rows, err = safe_query(
        conn, 'SELECT trade_date, open, high, low, close, volume, '
              'turnover FROM daily_ohlcv WHERE symbol IN (%s) '
              'AND trade_date<=? ORDER BY trade_date DESC LIMIT ?'
        % marks, (*variants, day.isoformat(), lookback + 1))
    rows = list(reversed(rows))
    # One row per date even if several symbol variants matched.
    by_date = {}
    for r in rows:
        by_date[r['trade_date']] = r
    return [by_date[d] for d in sorted(by_date)], err


def _band_history(conn, symbol, day, lookback, inputs):
    """{trade_date: (upper, lower, band_pct)} where data exists."""
    if 'band_history' in inputs:
        return inputs['band_history'] or {}, None
    variants = symbol_variants(symbol)
    marks = ','.join('?' for _ in variants)
    out = {}
    rows, err = safe_query(
        conn, 'SELECT trade_date, upper_price, lower_price '
              'FROM paper_price_bands WHERE symbol IN (%s) '
              'AND trade_date<=? ORDER BY trade_date DESC LIMIT ?'
        % marks, (*variants, day.isoformat(), lookback))
    for r in rows:
        if r.get('upper_price') or r.get('lower_price'):
            out[r['trade_date']] = (r.get('upper_price'),
                                    r.get('lower_price'), None)
    rows2, err2 = safe_query(
        conn, 'SELECT trade_date, band_pct, static_band '
              'FROM nse_price_band_archive WHERE symbol IN (%s) '
              'AND trade_date<=? ORDER BY trade_date DESC LIMIT ?'
        % marks, (*variants, day.isoformat(), lookback))
    for r in rows2:
        if r.get('static_band') and r.get('band_pct'):
            out.setdefault(r['trade_date'],
                           (None, None, float(r['band_pct'])))
    return out, err or err2


def _circuit_check(bars, band_history, cfg):
    lookback = int(cfg.get('circuit_lookback_sessions', 20))
    threshold = int(cfg.get('circuit_hit_threshold', 2))
    window = bars[-lookback:] if len(bars) > lookback else bars
    prev_close = {}
    for i, bar in enumerate(bars):
        if i:
            prev_close[bar['trade_date']] = bars[i - 1].get('close')
    hits, verified = [], 0
    for bar in window:
        band = band_history.get(bar['trade_date'])
        if not band:
            continue
        upper, lower, pct = band
        if pct and prev_close.get(bar['trade_date']):
            pc = float(prev_close[bar['trade_date']])
            upper = round(pc * (1 + pct / 100.0), 2)
            lower = round(pc * (1 - pct / 100.0), 2)
        if not upper and not lower:
            continue
        verified += 1
        high, low, close = (bar.get('high'), bar.get('low'),
                            bar.get('close'))
        hit = False
        if upper and high is not None and float(high) >= \
                float(upper) * (1 - BAND_TOL):
            hit = True
        if lower and low is not None and float(low) <= \
                float(lower) * (1 + BAND_TOL):
            hit = True
        if close is not None and upper and abs(float(close)
                                               - float(upper)) \
                <= BAND_TOL * float(upper):
            hit = True
        if close is not None and lower and abs(float(close)
                                               - float(lower)) \
                <= BAND_TOL * float(lower):
            hit = True
        if hit:
            hits.append(bar['trade_date'])
    detail = {'lookback_sessions': lookback,
              'sessions_with_band_data': verified,
              'band_hit_dates': hits, 'hit_count': len(hits),
              'threshold': threshold}
    if len(hits) >= threshold:
        return 'circuit_prone', detail, []
    if verified < lookback:
        return None, detail, ['circuit_history_unverified']
    return None, detail, []


def _liquidity_check(bars, cfg):
    lookback = int(cfg.get('liquidity_lookback_sessions', 20))
    threshold = float(cfg.get(
        'liquidity_min_median_traded_value_inr', 20000000))
    window = bars[-lookback:]
    values = []
    for bar in window:
        turnover = bar.get('turnover')
        if turnover is None and bar.get('close') and bar.get('volume'):
            turnover = float(bar['close']) * float(bar['volume'])
        if turnover is not None:
            values.append(float(turnover))
    detail = {'lookback_sessions': lookback,
              'sessions_with_value': len(values),
              'threshold_inr': threshold,
              'median_traded_value_inr':
                  statistics.median(values) if values else None}
    if len(values) < lookback:
        return None, detail, ['liquidity_unverified']
    if detail['median_traded_value_inr'] < threshold:
        return 'illiquid', detail, []
    return None, detail, []


def _event_check(conn, symbol, day, cfg, inputs):
    """Results / ex-date within next N sessions. UNKNOWN (flagged,
    and treated as not-a-pass) when no calendar data exists."""
    window = int(cfg.get('event_window_sessions', 5))
    sessions = inputs.get('upcoming_sessions')
    if sessions:
        horizon = parse_date(sorted(sessions)[min(window,
                                                  len(sessions)) - 1]) \
            if len(sessions) >= 1 else add_weekdays(day, window)
        # next `window` sessions strictly after `day`
        future = [parse_date(s) for s in sorted(sessions)
                  if parse_date(s) and parse_date(s) > day]
        horizon = future[window - 1] if len(future) >= window \
            else add_weekdays(day, window)
    else:
        horizon = add_weekdays(day, window)
    detail = {'window_sessions': window,
              'horizon_date': horizon.isoformat(),
              'results_dates': [], 'ex_dates': []}
    reasons, flags = [], []
    if 'events' in inputs:
        events = inputs['events']
        if events is None:
            return [], detail, ['events_unknown']
        detail['results_dates'] = sorted(
            d for d in (events.get('results_dates') or [])
            if day.isoformat() < d <= horizon.isoformat())
        detail['ex_dates'] = sorted(
            d for d in (events.get('ex_dates') or [])
            if day.isoformat() < d <= horizon.isoformat())
    else:
        variants = symbol_variants(symbol)
        marks = ','.join('?' for _ in variants)
        rows, err = safe_query(
            conn, 'SELECT results_date FROM earnings_calendar_cache '
                  'WHERE symbol IN (%s) AND results_date>? '
                  'AND results_date<=?' % marks,
            (*variants, day.isoformat(), horizon.isoformat()))
        rows2, err2 = safe_query(
            conn, 'SELECT ex_date FROM paper_corporate_actions '
                  'WHERE symbol IN (%s) AND ex_date>? AND ex_date<=?'
            % marks, (*variants, day.isoformat(),
                      horizon.isoformat()))
        detail['results_dates'] = sorted(
            r['results_date'] for r in rows)
        detail['ex_dates'] = sorted(r['ex_date'] for r in rows2)
        # A calendar table that exists but is empty for everyone is
        # still UNKNOWN: absence of a row only means "no known date"
        # after a fresh universe refresh, which we cannot prove here
        # without a fetched_at stamp.
        fresh, ferr = safe_query(
            conn, 'SELECT MAX(fetched_at) AS f '
                  'FROM earnings_calendar_cache')
        fetched = parse_date(fresh[0]['f']) if fresh and fresh[0] \
            .get('f') else None
        if err and err2:
            flags.append('events_unknown')
        elif fetched is None or fetched < day - timedelta(days=7):
            flags.append('events_unknown')
    if detail['results_dates']:
        reasons.append('results_within_5_sessions')
    if detail['ex_dates']:
        reasons.append('ex_date_within_5_sessions')
    return reasons, detail, flags


def evaluate_exit_risk(conn=None, symbol=None, on_date=None,
                       config=None, inputs=None):
    cfg = load_config(overrides=config)
    inputs = inputs or {}
    day = parse_date(on_date)
    if day is None or not base_symbol(symbol or ''):
        return {'module': 'exit_risk_filter', 'rule': 8,
                'symbol': symbol, 'date': str(on_date),
                'decision': 'REJECT', 'reasons': ['invalid_input'],
                'flags': ['UNVERIFIED'], 'warnings': [],
                'dashboard_summary': dashboard_summary(
                    'Exit-risk: invalid input', 'blocked')}
    reasons, flags, warnings, checks = [], [], [], {}
    band_row, band_err = _latest_band_row(conn, symbol, day, inputs)
    surveillance = str((band_row or {}).get('surveillance')
                       or '').upper()
    series = str((band_row or {}).get('series') or '').upper()
    checks['surveillance'] = {'value': surveillance or None,
                              'series': series or None,
                              'band_row_date': (band_row or {}).get(
                                  'trade_date'),
                              'error': band_err}
    if surveillance in ('ASM', 'GSM'):
        reasons.append('in_%s' % surveillance.lower())
    elif band_row is None:
        flags.append('surveillance_unverified')
    if series in T2T_SERIES:
        reasons.append('t2t_be_series')
    bars, bars_err = _bars(conn, symbol, day,
                           max(int(cfg.get(
                               'circuit_lookback_sessions', 20)),
                               int(cfg.get(
                                   'liquidity_lookback_sessions', 20))),
                           inputs)
    band_history, bh_err = _band_history(
        conn, symbol, day,
        int(cfg.get('circuit_lookback_sessions', 20)), inputs)
    reason, detail, cflags = _circuit_check(bars, band_history, cfg)
    checks['circuit'] = detail
    if reason:
        reasons.append(reason)
    flags.extend(cflags)
    reason, detail, lflags = _liquidity_check(bars, cfg)
    checks['liquidity'] = detail
    if reason:
        reasons.append(reason)
    flags.extend(lflags)
    ereasons, edetail, eflags = _event_check(conn, symbol, day, cfg,
                                             inputs)
    checks['events'] = edetail
    reasons.extend(ereasons)
    flags.extend(eflags)
    budget_day = parse_date(cfg.get('budget_day', '2027-02-01'))
    if budget_day and day < budget_day <= add_weekdays(
            day, int(cfg.get('event_window_sessions', 5))):
        warnings.append('budget_day_2027_02_01_within_window')
    elif budget_day and day == budget_day:
        warnings.append('budget_day_2027_02_01_today')
    # UNVERIFIED/UNKNOWN flags mean "not a clean pass": the caller
    # (pick rule) must treat flagged candidates as ineligible until
    # verified, but they are reported separately from hard rejects.
    decision = 'REJECT' if reasons else (
        'PASS_WITH_FLAGS' if flags else 'PASS')
    return {
        'module': 'exit_risk_filter', 'rule': 8,
        'symbol': base_symbol(symbol), 'date': day.isoformat(),
        'decision': decision, 'reasons': reasons,
        'flags': sorted(set(flags)), 'warnings': warnings,
        'checks': checks,
        'unverified': sorted(set(flags)),
        'dashboard_summary': dashboard_summary(
            'Exit-risk %s %s: %s' % (base_symbol(symbol),
                                     day.isoformat(), decision),
            'ok' if decision == 'PASS' else 'blocked',
            '; '.join(reasons + sorted(set(flags)) + warnings)),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rule 8 exit-risk filter')
    ap.add_argument('--symbol', required=True)
    ap.add_argument('--date', required=True)
    ap.add_argument('--db', help='local SQLite path (opened read-only)')
    ap.add_argument('--inputs-json')
    args = ap.parse_args(argv)
    inputs = None
    if args.inputs_json:
        with open(args.inputs_json, encoding='utf-8') as fh:
            inputs = json.load(fh)
    conn = open_sqlite_readonly(args.db) if args.db else None
    try:
        return cli_json(evaluate_exit_risk(conn, args.symbol,
                                           args.date, inputs=inputs))
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
