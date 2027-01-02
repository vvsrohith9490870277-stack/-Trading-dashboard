"""N6: evening realmoney report (one JSON, read-only).

Runs after the existing evening jobs (after adaptive_eod; scheduled
19:15 IST, after db_sync 19:00) and combines: no_trade_gate for the
next session, exit_risk_filter on the latest top picks, go_no_go,
shadow_tracker and the fill_log summary. READ-ONLY against the live
DB via live/ro_client.TursoRO (SELECT-only) when no local DB is
given; no DB writes of any kind, no new tables. The report is
stored as a JSON file (state/realmoney_latest.json, gitignored)
that GET /realmoney/latest serves with generated_at (IST) -- no DB
write needed for the dashboard to read it.

Failure isolation: each section is wrapped; a failing section is
recorded in the report and never affects the paper engine or other
jobs. The Render job itself has a 5-minute timeout
(render_schedule.json timeout_s=300).
"""
import argparse
import json
import os
import sys
from datetime import datetime
from pathlib import Path

try:
    from .common import (IST, assert_read_only, cli_json,
                         dashboard_summary, load_config,
                         load_calendar, next_trading_session, next_weekday,
                         open_sqlite_readonly, parse_date,
                         safe_query)
    from .exit_risk_filter import evaluate_exit_risk
    from .fill_log import DEFAULT_PATH as FILL_LOG_PATH
    from .fill_log import load_fills, summarise_fills
    from .go_no_go import evaluate_go_no_go
    from .no_trade_gate import evaluate_no_trade_gate
    from .shadow_tracker import replay_shadow
except ImportError:  # run as a script by the Render job child
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
    from realmoney.common import (IST, assert_read_only, cli_json,
                                  dashboard_summary, load_config,
                                  load_calendar, next_trading_session,
                                  next_weekday, open_sqlite_readonly,
                                  parse_date, safe_query)
    from realmoney.exit_risk_filter import evaluate_exit_risk
    from realmoney.fill_log import DEFAULT_PATH as FILL_LOG_PATH
    from realmoney.fill_log import load_fills, summarise_fills
    from realmoney.go_no_go import evaluate_go_no_go
    from realmoney.no_trade_gate import evaluate_no_trade_gate
    from realmoney.shadow_tracker import replay_shadow

REPO = Path(__file__).resolve().parent.parent
DEFAULT_REPORT_PATH = REPO / 'state' / 'realmoney_latest.json'
TIMEOUT_SECONDS = 300


class ReadOnlyGuard:
    """Wraps a connection/client so any write attempt raises.
    Tests use this to prove the report never writes."""

    def __init__(self, conn):
        self._conn = conn

    def query(self, sql, args=()):
        assert_read_only(sql)
        if hasattr(self._conn, 'query'):
            return self._conn.query(sql, tuple(args))
        cur = self._conn.execute(sql, tuple(args))
        cols = [d[0] for d in cur.description] if cur.description else []
        return [dict(zip(cols, row)) for row in cur.fetchall()]

    def execute(self, sql, args=()):
        assert_read_only(sql)
        return self._conn.execute(sql, tuple(args))

    def batch(self, statements):
        raise PermissionError('realmoney_read_only_client')

    def commit(self):
        raise PermissionError('realmoney_read_only_client')


def report_path(env=None):
    env = os.environ if env is None else env
    return Path(env.get('REALMONEY_REPORT_PATH')
                or DEFAULT_REPORT_PATH)


def latest_top_picks(conn, limit=10, session_date=None,
                     namespace='paper_v2'):
    """Primary ranked list: paper_top_picks, namespace paper_v2,
    FINAL state, original order (strategy, rank as shown by the
    app). Adaptive picks are exploratory/shadow and never mixed
    in. Flags stale when pick date != session_date."""
    rows, err = safe_query(
        conn, 'SELECT symbol, bar_date, strategy, rank, label '
              'FROM paper_top_picks WHERE namespace=? AND state=? '
              'AND symbol IS NOT NULL AND bar_date=('
              'SELECT MAX(bar_date) FROM paper_top_picks '
              'WHERE namespace=? AND state=?) '
              'ORDER BY strategy, rank LIMIT ?',
        (namespace, 'FINAL', namespace, 'FINAL', limit))
    picks = [{'symbol': r['symbol'], 'bar_date': r['bar_date'],
              'strategy': r.get('strategy'), 'rank': r.get('rank'),
              'label': r.get('label'), 'source': 'paper_top_picks'}
             for r in rows]
    pick_date = picks[0]['bar_date'] if picks else None
    session = parse_date(session_date)
    stale = bool(pick_date and session
                 and parse_date(pick_date) != session)
    return {'picks': picks, 'pick_date': pick_date, 'stale': stale,
            'source': 'paper_top_picks', 'error': err}


def build_shadow_ledger(conn, config=None):
    """Ledger for shadow replay from paper_closed_trades
    (paper_v2, capped) + paper_fills (postmortem join), stop from
    paper_shadow_signals.stop_level (recorded protective stop;
    schema.sql:47, written engine.py shadow SELL queue). Trades
    with no recorded stop are excluded and listed UNVERIFIED;
    never invent a stop. Charges+slippage at the rescaled ticket
    via go_no_go.round_trip_costs."""
    try:
        from .go_no_go import round_trip_costs
    except ImportError:  # script mode (Render launcher)
        from realmoney.go_no_go import round_trip_costs
    cfg = load_config(overrides=config)
    namespace = cfg.get('namespace') or 'paper_v2'
    ticket = float(cfg.get('capital_base_rs') or 12500)
    closed, err = safe_query(
        conn, 'SELECT trade_id, strategy, closed_at '
              'FROM paper_closed_trades WHERE namespace=? '
              "AND book='capped' ORDER BY closed_at", (namespace,))
    if err:
        return [], ['shadow_ledger_unverified']
    fills, ferr = safe_query(
        conn, 'SELECT signal_id, strategy, symbol, side, qty, price, '
              'filled_at FROM paper_fills WHERE namespace=? '
              'ORDER BY filled_at', (namespace,))
    stops, serr = safe_query(
        conn, 'SELECT strategy, symbol, stop_level, entry_price, '
              'entry_at FROM paper_shadow_signals WHERE namespace=?',
        (namespace,))
    if ferr:
        return [], ['shadow_ledger_unverified']
    sells = {}
    for f in fills:
        if str(f.get('side')).upper() == 'SELL':
            sells.setdefault(f.get('signal_id'), f)
    ledger, unverified = [], []
    for row in closed:
        sell = sells.get(row.get('trade_id'))
        if sell is None:
            unverified.append('shadow_trade_unmatched:%s'
                              % row.get('trade_id'))
            continue
        buys = [f for f in fills
                if str(f.get('side')).upper() == 'BUY'
                and f.get('strategy') == sell.get('strategy')
                and f.get('symbol') == sell.get('symbol')
                and str(f.get('filled_at'))
                <= str(sell.get('filled_at'))]
        if not buys:
            unverified.append('shadow_trade_no_entry:%s'
                              % row.get('trade_id'))
            continue
        buy = buys[-1]
        # Match the recorded stop to THIS entry: strategy, symbol
        # and entry_at as datetimes. Another position's stop, or
        # an ambiguous match, is UNVERIFIED, never guessed.
        try:
            from .common import parse_dt_ist as _pdt
        except ImportError:
            from realmoney.common import parse_dt_ist as _pdt
        entry_dt = _pdt(buy.get('filled_at'))
        stop_rows = [r for r in (stops or [])
                     if r.get('strategy') == sell.get('strategy')
                     and r.get('symbol') == sell.get('symbol')
                     and r.get('stop_level')
                     and entry_dt is not None
                     and _pdt(r.get('entry_at')) == entry_dt]
        if serr or len(stop_rows) != 1:
            unverified.append('shadow_stop_unverified:%s:%s'
                              % (sell.get('symbol'),
                                 row.get('trade_id')))
            continue
        stop = float(stop_rows[0]['stop_level'])
        entry, exit_ = float(buy['price']), float(sell['price'])
        qty = ticket / entry if entry > 0 else 0
        charges = round_trip_costs(
            ticket, qty * exit_,
            slippage_bps_per_side=cfg.get(
                'slippage_bps_per_side', 5.0))['total_rs']
        ledger.append({
            'symbol': sell.get('symbol'),
            'strategy': sell.get('strategy'),
            'entry_date': str(buy.get('filled_at'))[:10],
            'entry_price': entry, 'stop': stop,
            'stop_source': 'paper_shadow_signals.stop_level',
            'exit_date': str(sell.get('filled_at'))[:10],
            'exit_price': exit_, 'charges_rs': charges,
        })
    return ledger, unverified


def _section(name, fn):
    try:
        return {'status': 'ok', 'result': fn()}
    except Exception as ex:  # noqa: BLE001 - isolation is the point
        return {'status': 'error',
                'error': '%s: %s' % (type(ex).__name__, ex)}


def build_report(conn=None, session_date=None, next_session=None,
                 config=None, inputs=None, now=None):
    cfg = load_config(overrides=config)
    inputs = inputs or {}
    today = parse_date(session_date) or datetime.now(IST).date()
    nxt = parse_date(next_session) or next_trading_session(
        today, load_calendar(cfg)) or next_weekday(today)
    guarded = ReadOnlyGuard(conn) if conn is not None else None
    generated = (now or datetime.now(IST)).astimezone(IST)

    def gate():
        return evaluate_no_trade_gate(
            guarded, nxt, config=cfg,
            inputs=inputs.get('gate_inputs'), mode='evening')

    def exit_risk():
        picks = inputs.get('top_picks')
        pick_meta = {}
        if picks is None:
            pick_meta = latest_top_picks(
                guarded, session_date=today,
                namespace=cfg.get('namespace') or 'paper_v2') \
                if guarded else {'picks': [], 'stale': False}
            picks = pick_meta['picks']
        out = []
        for pick in picks:
            symbol = pick['symbol'] if isinstance(pick, dict) \
                else pick
            out.append(evaluate_exit_risk(
                guarded, symbol, today, config=cfg,
                inputs=(inputs.get('risk_inputs') or {}).get(symbol)))
        return {'top_picks': picks, 'pick_date':
                pick_meta.get('pick_date'),
                'stale_picks': pick_meta.get('stale', False),
                'verdicts': out}

    def go_no_go():
        return evaluate_go_no_go(guarded, config=cfg,
                                 inputs=inputs.get('go_no_go_inputs'))

    def shadow():
        ledger = inputs.get('ledger')
        ledger_unverified = []
        if ledger is None:
            if guarded is None:
                result = replay_shadow([], config=cfg)
                result['unverified'].append(
                    'shadow_ledger_not_supplied_entry_stop_unavailable')
                return result
            ledger, ledger_unverified = build_shadow_ledger(
                guarded, config=cfg)
        result = replay_shadow(
            ledger, config=cfg, conn=guarded,
            gate_by_date=inputs.get('gate_by_date'),
            risk_by_symbol_date=inputs.get('risk_by_symbol_date'),
            fill_gaps_pct=inputs.get('fill_gaps_pct'))
        result['unverified'] = sorted(set(
            result.get('unverified') or []) | set(ledger_unverified))
        result['ledger_trades'] = len(ledger)
        return result

    def fills():
        if inputs.get('fills') is not None:
            return summarise_fills(inputs['fills'], config=cfg)
        path = Path(inputs.get('fill_log_path') or FILL_LOG_PATH)
        return summarise_fills(load_fills(path), config=cfg)

    sections = {
        'no_trade_gate_next_session': _section('gate', gate),
        'exit_risk_top_picks': _section('exit_risk', exit_risk),
        'go_no_go': _section('go_no_go', go_no_go),
        'shadow_tracker': _section('shadow', shadow),
        'fill_log': _section('fill_log', fills),
    }
    errors = [k for k, v in sections.items() if v['status'] != 'ok']
    return {
        'module': 'evening_report',
        'generated_at': generated.isoformat(),
        'generated_at_ist': generated.strftime('%Y-%m-%d %H:%M:%S IST'),
        'session_date': today.isoformat(),
        'next_session': nxt.isoformat(),
        'read_only': True,
        'sections': sections,
        'section_errors': errors,
        'dashboard_summary': dashboard_summary(
            'Realmoney evening report %s' % today.isoformat(),
            'ok' if not errors else 'blocked',
            ('errors: ' + ', '.join(errors)) if errors
            else 'all sections ok'),
    }


def write_report(report, path=None):
    """Atomic file write (tmp + rename); the only write this job
    makes, and it is a local state file, never a DB write."""
    path = Path(path) if path else report_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + '.tmp')
    tmp.write_text(json.dumps(report, indent=2, sort_keys=True,
                              default=str), encoding='utf-8')
    tmp.replace(path)
    return path


def load_latest(path=None):
    path = Path(path) if path else report_path()
    if not path.exists():
        return None
    try:
        return json.loads(path.read_text(encoding='utf-8'))
    except Exception:
        return None


def latest_payload(path=None):
    """Shape served by GET /realmoney/latest."""
    report = load_latest(path)
    if report is None:
        return 404, {'status': 'not_available',
                     'reason': 'realmoney_report_not_generated_yet',
                     'generated_at': None, 'report': None}
    return 200, {'status': 'ok',
                 'generated_at': report.get('generated_at'),
                 'generated_at_ist': report.get('generated_at_ist'),
                 'report': report}


def _ro_conn(db_path):
    if db_path:
        return open_sqlite_readonly(db_path)
    # Live DB: existing SELECT-only client (read-only token).
    sys.path.insert(0, str(REPO / 'live'))
    from ro_client import TursoRO
    return TursoRO(timeout=TIMEOUT_SECONDS)


def main(argv=None):
    ap = argparse.ArgumentParser(description='N6 evening report')
    ap.add_argument('--date', help='session date YYYY-MM-DD')
    ap.add_argument('--next-session')
    ap.add_argument('--db', help='local SQLite path (read-only); '
                                 'default is the Turso RO client')
    ap.add_argument('--out', help='report JSON path')
    ap.add_argument('--inputs-json')
    args = ap.parse_args(argv)
    inputs = None
    if args.inputs_json:
        with open(args.inputs_json, encoding='utf-8') as fh:
            inputs = json.load(fh)
    try:
        conn = _ro_conn(args.db)
        report = build_report(conn, args.date, args.next_session,
                              inputs=inputs)
        path = write_report(report, args.out)
    except Exception as ex:  # noqa: BLE001 - normal job failure only
        print(json.dumps({'status': 'error',
                          'error': '%s: %s'
                          % (type(ex).__name__, ex)}))
        return 1
    print(json.dumps({'status': 'ok', 'report_path': str(path),
                      'generated_at': report['generated_at'],
                      'section_errors': report['section_errors']}))
    return 0


if __name__ == '__main__':
    raise SystemExit(main())
