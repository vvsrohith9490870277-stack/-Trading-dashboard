"""Rules 6 + 4 + 9: shadow tracker (N5).

Replay the paper ledger as if the staged real plan had run:

* stage 1: one stock at a time; Rs150-200 planned risk per trade
  (qty = floor(risk / (entry - stop))); gap/circuit losses recorded
  as actual (exit price as given, never clamped to the stop);
* stage-1 pause once cumulative loss reaches Rs750;
* stock 2 only after 10-15 completed trades with no missed stops,
  no overrides, no active pause, and (VVS default) average
  paper-vs-real fill gap at most 0.5% per trade;
* total open risk cap Rs300 with 2 stocks (VVS default);
* a missed entry = skip, never chase;
* N1 no-trade days and N2 rejected symbols are skipped.

Input ledger rows (dicts): symbol, entry_date, entry_price, stop,
exit_date, exit_price, optional missed_entry, missed_stop,
override, fill_gap_pct. ``gate_by_date`` / ``risk_by_symbol_date``
may carry precomputed N1/N2 verdicts; otherwise, when a connection
is supplied, N1/N2 are evaluated live (read-only) per entry.
Output: trade list, equity curve, stage transitions, pause events.
"""
import argparse
import json
import math
import statistics

from .common import cli_json, dashboard_summary, load_config, \
    open_sqlite_readonly, parse_date


def _qty(risk_rs, entry, stop):
    per_share = float(entry) - float(stop)
    if per_share <= 0:
        return 0
    return int(math.floor(float(risk_rs) / per_share))


def replay_shadow(ledger, config=None, conn=None, gate_by_date=None,
                  risk_by_symbol_date=None, fill_gaps_pct=None):
    cfg = load_config(overrides=config)
    risk_rs = float(cfg.get('planned_risk_inr', 175))
    risk_rs = min(max(risk_rs, float(cfg.get(
        'planned_risk_min_inr', 150))),
        float(cfg.get('planned_risk_max_inr', 200)))
    pause_loss = float(cfg.get('stage1_pause_loss_inr', 750))
    open_cap = float(cfg.get('total_open_risk_cap_inr', 300))
    gap_limit = float(cfg.get('fill_gap_limit_pct', 0.5))
    min_trades = int(cfg.get('stage2_min_completed_trades', 10))
    max_trades = int(cfg.get('stage2_max_completed_trades', 15))
    gate_by_date = gate_by_date or {}
    risk_by_symbol_date = risk_by_symbol_date or {}

    rows = sorted(ledger or [],
                  key=lambda r: (str(r.get('entry_date') or ''),
                                 str(r.get('symbol') or '')))
    trades, skipped, equity_curve = [], [], []
    transitions, pauses = [], []
    open_positions = []  # dicts with exit_date, open_risk
    cumulative = 0.0
    stage = 1
    paused = False
    completed = 0
    missed_stops = 0
    overrides = 0
    gaps = list(fill_gaps_pct or [])

    def stage2_ready():
        if completed < min_trades or paused or missed_stops \
                or overrides:
            return False
        if gaps and statistics.mean(abs(g) for g in gaps) > gap_limit:
            return False
        if not gaps:
            return False  # fill gap UNVERIFIED: do not advance
        return True

    for row in rows:
        entry_day = parse_date(row.get('entry_date'))
        exit_day = parse_date(row.get('exit_date')) or entry_day
        symbol = str(row.get('symbol') or '').upper()
        # Close positions whose exit is on/before this entry day.
        open_positions = [p for p in open_positions
                          if p['exit_date'] > entry_day] \
            if entry_day else open_positions
        def skip(reason):
            skipped.append({'symbol': symbol,
                            'entry_date': str(row.get('entry_date')),
                            'reason': reason})
        if entry_day is None or not symbol:
            skip('invalid_ledger_row')
            continue
        if paused:
            skip('stage1_paused_cumulative_loss_750')
            continue
        if row.get('missed_entry'):
            skip('missed_entry_skip_never_chase')
            continue
        # N1 gate for the entry session.
        gate = gate_by_date.get(entry_day.isoformat())
        if gate is None and conn is not None:
            try:
                from .no_trade_gate import evaluate_no_trade_gate
            except ImportError:
                from realmoney.no_trade_gate import \
                    evaluate_no_trade_gate
            gate = evaluate_no_trade_gate(conn, entry_day)
        if gate and gate.get('decision') == 'NO_TRADE':
            skip('no_trade_day:' + ','.join(gate.get('reasons') or []))
            continue
        # N2 exit-risk for the candidate.
        risk = risk_by_symbol_date.get(
            '%s|%s' % (symbol, entry_day.isoformat())) or \
            risk_by_symbol_date.get(symbol)
        if risk is None and conn is not None:
            try:
                from .exit_risk_filter import evaluate_exit_risk
            except ImportError:
                from realmoney.exit_risk_filter import \
                    evaluate_exit_risk
            risk = evaluate_exit_risk(conn, symbol, entry_day)
        if risk and risk.get('decision') == 'REJECT':
            skip('exit_risk_reject:' + ','.join(
                risk.get('reasons') or []))
            continue
        if risk and risk.get('decision') == 'PASS_WITH_FLAGS':
            skip('exit_risk_unverified:' + ','.join(
                risk.get('flags') or []))
            continue
        # Stage transition check before opening a second slot.
        if stage == 1 and stage2_ready():
            stage = 2
            transitions.append({
                'date': entry_day.isoformat(), 'from_stage': 1,
                'to_stage': 2, 'completed_trades': completed,
                'average_fill_gap_pct': round(
                    statistics.mean(abs(g) for g in gaps), 4),
                'fill_gap_limit_pct': gap_limit,
                'total_open_risk_cap_inr': open_cap})
        slots = 1 if stage == 1 else 2
        if len(open_positions) >= slots:
            skip('slot_full_stage%d' % stage)
            continue
        if any(p['symbol'] == symbol for p in open_positions):
            skip('already_held')
            continue
        entry, stop = row.get('entry_price'), row.get('stop')
        exit_price = row.get('exit_price')
        if entry is None or stop is None or exit_price is None:
            skip('missing_entry_stop_or_exit')
            continue
        qty = _qty(risk_rs, entry, stop)
        if qty <= 0:
            skip('zero_qty_stop_not_below_entry_or_risk_too_small')
            continue
        open_risk = qty * (float(entry) - float(stop))
        current_open = sum(p['open_risk'] for p in open_positions)
        if current_open + open_risk > open_cap:
            # Reduce qty to fit the Rs300 cap; skip if none fits.
            room = open_cap - current_open
            qty = _qty(room, entry, stop)
            if qty <= 0:
                skip('total_open_risk_cap_300')
                continue
            open_risk = qty * (float(entry) - float(stop))
        pnl = round(qty * (float(exit_price) - float(entry))
                    - float(row.get('charges_rs') or 0), 2)
        planned_loss = round(open_risk, 2)
        gap_loss = pnl < -planned_loss
        cumulative = round(cumulative + pnl, 2)
        completed += 1
        if row.get('missed_stop'):
            missed_stops += 1
        if row.get('override'):
            overrides += 1
        if row.get('fill_gap_pct') is not None:
            gaps.append(float(row['fill_gap_pct']))
        trade = {'symbol': symbol,
                 'entry_date': entry_day.isoformat(),
                 'exit_date': exit_day.isoformat() if exit_day
                 else None,
                 'entry_price': float(entry), 'stop': float(stop),
                 'exit_price': float(exit_price), 'qty': qty,
                 'planned_risk_rs': planned_loss, 'pnl_rs': pnl,
                 'gap_or_circuit_loss_beyond_stop': gap_loss,
                 'cumulative_pnl_rs': cumulative, 'stage': stage,
                 'missed_stop': bool(row.get('missed_stop')),
                 'override': bool(row.get('override'))}
        trades.append(trade)
        open_positions.append({'symbol': symbol,
                               'exit_date': exit_day,
                               'open_risk': open_risk})
        equity_curve.append({'date': trade['exit_date'],
                             'cumulative_pnl_rs': cumulative,
                             'stage': stage})
        if cumulative <= -pause_loss and not paused:
            paused = True
            pauses.append({'date': trade['exit_date'],
                           'cumulative_pnl_rs': cumulative,
                           'pause_loss_inr': pause_loss,
                           'reason': 'stage1_pause_cumulative_loss'})
        if stage == 1 and completed >= max_trades \
                and not stage2_ready():
            transitions.append({
                'date': entry_day.isoformat(), 'from_stage': 1,
                'to_stage': 1, 'completed_trades': completed,
                'note': 'stage2_conditions_not_met_by_15_remain_stage1',
                'missed_stops': missed_stops,
                'overrides': overrides,
                'average_fill_gap_pct': round(
                    statistics.mean(abs(g) for g in gaps), 4)
                if gaps else None})
            # Record once only.
            max_trades = 10 ** 9
    unverified = []
    if not gaps:
        unverified.append('fill_gap_unverified_stage2_blocked')
    return {
        'module': 'shadow_tracker', 'rules': [6, 4, 9],
        'planned_risk_inr': risk_rs,
        'total_open_risk_cap_inr': open_cap,
        'fill_gap_limit_pct': gap_limit,
        'average_fill_gap_pct': round(
            statistics.mean(abs(g) for g in gaps), 4) if gaps else None,
        'stage': stage, 'paused': paused,
        'completed_trades': completed,
        'missed_stops': missed_stops, 'overrides': overrides,
        'cumulative_pnl_rs': cumulative,
        'trades': trades, 'skipped': skipped,
        'equity_curve': equity_curve,
        'stage_transitions': transitions, 'pause_events': pauses,
        'unverified': unverified,
        'dashboard_summary': dashboard_summary(
            'Shadow tracker: stage %d, %d trades, Rs%.2f%s'
            % (stage, completed, cumulative,
               ', PAUSED' if paused else ''),
            'blocked' if paused else 'ok',
            '%d skipped' % len(skipped)),
    }


def main(argv=None):
    ap = argparse.ArgumentParser(description='Rules 6+4+9 shadow')
    ap.add_argument('--ledger-json', required=True,
                    help='JSON list of paper ledger rows')
    ap.add_argument('--db', help='local SQLite path (read-only) '
                                 'for live N1/N2 evaluation')
    args = ap.parse_args(argv)
    with open(args.ledger_json, encoding='utf-8') as fh:
        payload = json.load(fh)
    ledger = payload.get('ledger', payload) \
        if isinstance(payload, dict) else payload
    conn = open_sqlite_readonly(args.db) if args.db else None
    try:
        return cli_json(replay_shadow(
            ledger, conn=conn,
            gate_by_date=payload.get('gate_by_date')
            if isinstance(payload, dict) else None,
            risk_by_symbol_date=payload.get('risk_by_symbol_date')
            if isinstance(payload, dict) else None,
            fill_gaps_pct=payload.get('fill_gaps_pct')
            if isinstance(payload, dict) else None))
    finally:
        if conn is not None:
            conn.close()


if __name__ == '__main__':
    raise SystemExit(main())
