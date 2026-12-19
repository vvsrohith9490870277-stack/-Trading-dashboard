"""Adaptive dashboard_daily_summary writer (WP-52.7a, contract C4).

Builds the overview/analytics payloads for the virtual `adaptive` book
(same shape server/adaptive-analytics.mjs returns live) and writes them
to dashboard_daily_summary(book, view, trade_date, payload_json,
computed_at) so the dashboard serves daily views from one PK seek
(server/dashboard-summary.mjs reader, wired in server/data.mjs).

Evidence is never summed: one call writes exactly one evidence source
('live_shadow' -> stored mode 'shadow', 'replay' -> mode 'replay'),
namespace 'adaptive_v1' only. A1-A8 (201-208) are replay_only in W52
and never started; they appear as empty registry rows.

This module is NOT called yet: adaptive_eod wiring lands in WP-52.9a
(S6), and the DDL below is Gate-G1 code only -- it must not be applied
to a real DB until VVS opens Gate G1. Tests run on local SQLite only.
"""
import json
from datetime import datetime, timezone

BOOK = 'adaptive'
NAMESPACE = 'adaptive_v1'
STRATEGY_IDS = tuple(list(range(101, 110)) + list(range(201, 209)))
EVIDENCE_MODES = {'live_shadow': 'shadow', 'replay': 'replay'}
SUMMARY_VIEWS = ('overview', 'analytics')
DDL = ('CREATE TABLE IF NOT EXISTS dashboard_daily_summary'
       '(book TEXT NOT NULL,view TEXT NOT NULL,trade_date TEXT NOT NULL,'
       'payload_json TEXT NOT NULL,computed_at TEXT NOT NULL,'
       'PRIMARY KEY(book,view,trade_date))')
# Bounded namespace seeks, mirroring server/adaptive-analytics.mjs.
TRADES_AGG_SQL = (
    'SELECT strategy,'
    "SUM(CASE WHEN exit_date IS NOT NULL THEN 1 ELSE 0 END) AS closed_trades,"
    'SUM(CASE WHEN exit_date IS NOT NULL AND net_pnl_paise>0 THEN 1 ELSE 0 END) AS wins,'
    'COALESCE(SUM(CASE WHEN exit_date IS NOT NULL THEN net_pnl_paise ELSE 0 END),0) AS net_pnl_paise,'
    'SUM(CASE WHEN exit_date IS NULL THEN 1 ELSE 0 END) AS open_positions '
    'FROM adaptive_candidate_trades WHERE namespace=? AND mode=? '
    'GROUP BY strategy ORDER BY strategy LIMIT 32')
DAILY_SQL = (
    'SELECT strategy,trade_date,equity_paise FROM adaptive_candidate_daily '
    'WHERE namespace=? AND mode=? ORDER BY trade_date DESC,strategy LIMIT 366')


def _per_strategy(trade_rows):
    by_id = {int(r['strategy']): r for r in trade_rows}
    per = []
    for sid in STRATEGY_IDS:
        r = by_id.get(sid, {})
        per.append({
            'strategy': sid,
            'closed_trades': int(r.get('closed_trades') or 0),
            'wins': int(r.get('wins') or 0),
            'net_pnl_paise': int(r.get('net_pnl_paise') or 0),
            'open_positions': int(r.get('open_positions') or 0),
        })
    return per


def build_payloads(trade_rows, daily_rows, evidence, trade_date):
    """Pure: aggregate rows -> {view: payload} in the paper_v2 shape."""
    if evidence not in EVIDENCE_MODES:
        raise ValueError(f'bad_evidence:{evidence}')
    per = _per_strategy(trade_rows)
    totals = {k: sum(p[k] for p in per)
              for k in ('closed_trades', 'wins', 'net_pnl_paise', 'open_positions')}
    by_day = {}
    for r in daily_rows:
        by_day[r['trade_date']] = by_day.get(r['trade_date'], 0) + int(r['equity_paise'])
    daily = [{'day': d, 'equity_paise': by_day[d]} for d in sorted(by_day)]
    head = {'book': BOOK, 'namespace': NAMESPACE, 'evidence': evidence,
            'isArchive': False}
    overview = {
        **head, 'day': trade_date, 'cappedLedger': None, 'publicLabels': {},
        'totals': {
            'filledOrders': 0, 'closedTrades': totals['closed_trades'],
            'todayFills': 0, 'openPositions': totals['open_positions'],
            'realized': totals['net_pnl_paise'] / 100,
            'unrealized': None if totals['open_positions'] else 0,
            'total': None if totals['open_positions'] else totals['net_pnl_paise'] / 100,
            'daily': None, 'staleMarks': totals['open_positions'],
            'missingMarks': totals['open_positions'], 'pendingSignals': 0,
        },
        'closedStats': {
            'count': totals['closed_trades'],
            'winRate': (totals['wins'] / totals['closed_trades'] * 100
                        if totals['closed_trades'] else None),
            'averageHoldDays': None, 'matchedClosures': totals['closed_trades'],
        },
        'signalsToday': 0, 'demoTrades': [], 'positions': [],
        'performance': [{
            'strategy': p['strategy'], 'closedTrades': p['closed_trades'],
            'winRate': (p['wins'] / p['closed_trades'] * 100
                        if p['closed_trades'] else None),
            'realized': p['net_pnl_paise'] / 100,
            'openPositions': p['open_positions'],
        } for p in per],
        'dailyHistory': [], 'latestSnapshot': None, 'recentFills': [],
        'recentSignals': [], 'lastRuns': [], 'quoteAudit': [],
        'coverage': {'watermarks': 0, 'excluded_bars': 0,
                     'pending_signals': 0, 'signals_today': 0},
    }

    def finish(p):
        return {
            'gross_paise': p['net_pnl_paise'], 'accrued_cost_paise': 0,
            'open_entry_cost_paise': 0, 'missing_costs': 0,
            'missing_marks': p['open_positions'],
            'stale_marks': p['open_positions'], 'fills': 0,
            'closed_trades': p['closed_trades'], 'wins': p['wins'],
            'open_positions': p['open_positions'],
            'gross_total_paise': None if p['open_positions'] else p['net_pnl_paise'],
            'net_total_accrued_paise': None if p['open_positions'] else p['net_pnl_paise'],
            'win_rate': (p['wins'] / p['closed_trades'] * 100
                         if p['closed_trades'] else None),
        }

    total_row = finish(totals)
    empty = finish({'net_pnl_paise': 0, 'closed_trades': 0, 'wins': 0,
                    'open_positions': 0})
    analytics = {
        **head, 'available': True, 'totals': total_row,
        'strategies': [{'strategy': p['strategy'], **finish(p)} for p in per],
        'cohorts': [{'cohort': c, **(total_row if c == 'unavailable' else empty)}
                    for c in ('single', 'exactly_2', 'exactly_3', '4_plus',
                              'unavailable')],
        'capped_master_ledger': None, 'adaptive': None, 'public_labels': {},
        'policy': None, 'policyCurrent': False,
        'charge_breakdown_paise': {k: None for k in (
            'brokerage', 'exchange', 'sebi', 'ipft', 'clearing', 'stt',
            'stamp', 'gst', 'dp', 'dp_gst')},
        'ledger_reconciled': False,
        'gross_realized_paise': totals['net_pnl_paise'],
        'net_realized_paise': totals['net_pnl_paise'],
        'net_unrealized_accrued_paise': None if totals['open_positions'] else 0,
        'estimated_exit_cost_paise': None,
        'net_after_estimated_exit_paise': None,
        'eods': [{'day': d['day'], 'as_of': None, 'gross_total_paise': None,
                  'net_total_accrued_paise': None, 'daily_gross_paise': None,
                  'daily_net_accrued_paise': None,
                  'closing_valuation_complete': False,
                  'daily_baseline_known': False, 'revaluation': False,
                  'mark_basis': None, 'official_close_status': None,
                  'official_close_reason': None, 'daily_baseline_day': None,
                  'performance': None, 'equity_paise': d['equity_paise']}
                 for d in daily],
        'outages': [], 'weekly': None, 'calendarCurrent': True,
        'sessionExpected': False, 'heartbeatStale': False, 'health': None,
        'funded_capital': None, 'demoExcluded': True,
    }
    return {'overview': overview, 'analytics': analytics}


def summary_statements(payloads, trade_date, computed_at):
    """Guarded DDL + one INSERT OR REPLACE per summary view."""
    stmts = [(DDL, ())]
    for view in SUMMARY_VIEWS:
        payload = payloads[view]
        if payload.get('book') != BOOK or payload.get('evidence') not in EVIDENCE_MODES:
            raise ValueError(f'bad_payload:{view}')
        stmts.append((
            'INSERT OR REPLACE INTO dashboard_daily_summary'
            '(book,view,trade_date,payload_json,computed_at) VALUES(?,?,?,?,?)',
            (BOOK, view, trade_date, json.dumps(payload, sort_keys=True),
             computed_at)))
    return stmts


def write_summary(db, trade_date, evidence='live_shadow', computed_at=None):
    """Read bounded aggregates and write both summary rows in one batch.

    db needs query(sql, args) -> list[dict] and batch(statements), the
    live/turso_write.py interface. Called from adaptive_eod in WP-52.9a
    (S6) only, after Gate G1; never called in WP-52.7a.
    """
    if evidence not in EVIDENCE_MODES:
        raise ValueError(f'bad_evidence:{evidence}')
    mode = EVIDENCE_MODES[evidence]
    trade_rows = db.query(TRADES_AGG_SQL, (NAMESPACE, mode))
    daily_rows = db.query(DAILY_SQL, (NAMESPACE, mode))
    payloads = build_payloads(trade_rows, daily_rows, evidence, trade_date)
    stamp = computed_at or datetime.now(timezone.utc).isoformat()
    db.batch(summary_statements(payloads, trade_date, stamp))
    return {'status': 'ok', 'book': BOOK, 'evidence': evidence,
            'trade_date': trade_date, 'views': list(SUMMARY_VIEWS)}
