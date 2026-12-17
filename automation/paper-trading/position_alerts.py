"""WP-1 sell messages (Sprint W51, 15 Dec 2026).

When the paper book records an exit, or an exit condition fires for
a held position, VVS gets ONE aggregated "consider selling" message
naming the stock, the rule and the price, once per exit, never
repeated. Message only: this module never places an order, never
writes a trading table, and reads the paper book with three small
bounded SELECTs per cycle:

- paper_signals SELL rows still pending for a held position,
  created or eligible today or yesterday (the normal queued exit;
  reason carries the exact rule, e.g. missed_trail_touch,
  stale_held_exit:<entry_at>, daily_exit:<entry_at>; mark_price is
  the latest mark) -- messaged when the exit condition fires, not
  after the next-open fill;
- paper_fills SELL rows filled today or yesterday (the recorded
  exit; reason carries the rule, e.g. trail_touch / trail_gap).
  A fill whose signal was already messaged while pending shares
  that signal's dedupe key, so one exit sends one message;
- paper_positions rows still held with pending_exit=1 (the
  lower-circuit exit that could not fill; mark_price is the
  latest mark), skipped when a pending SELL signal for the same
  position already covers it with the exact rule.

Delivery reuses i22_alert: same channels (Telegram main, Resend
email backup, ntfy kept working), same pacing (>= 5 s between
sends), same dedupe table (support_alert_deliveries, the only table
written, via the support agent's write guard) and the same 4xx
retry rule. Dedupe keys are per exit, so a delivered sell message
is never repeated across cycles or restarts; an exit that could
not be sent because no channel was configured is sent once VVS
sets the env, because no delivery row is burned while unconfigured.
"""
import os
from datetime import timedelta

import i22_alert

# Bounded reads: a day of exits is a handful of rows; the caps only
# guard against a runaway table.
MAX_SELL_FILLS = 50
MAX_PENDING_EXITS = 100
MAX_PENDING_SIGNALS = 100


def _previous_day(session_day):
    from datetime import date
    try:
        day = date.fromisoformat(str(session_day))
    except ValueError:
        return str(session_day)
    return (day - timedelta(days=1)).isoformat()


def collect_sell_events(db, namespace, session_day):
    """Sell events due a message: recorded exits + pending exits.

    Returns a list of dicts {symbol, strategy, rule, price, qty,
    kind, dedupe_key, session_day, finding_id, severity}. Read-only;
    a missing paper table (fresh store) yields no events, never an
    exception.
    """
    namespace = str(namespace)
    session_day = str(session_day)
    previous_day = _previous_day(session_day)
    events = []
    signal_positions = set()
    try:
        signals = db.query(
            "SELECT s.id AS signal_id,s.symbol,s.strategy,s.reason,"
            "s.created_at,p.qty,p.mark_price"
            " FROM paper_signals s"
            " JOIN paper_positions p"
            " ON p.namespace=s.namespace AND p.strategy=s.strategy"
            " AND p.symbol=s.symbol AND p.qty>0"
            " WHERE s.namespace=? AND s.side='SELL'"
            " AND s.status='pending'"
            " AND (substr(s.created_at,1,10) IN (?,?)"
            " OR s.eligible_date IN (?,?))"
            " ORDER BY s.created_at,s.id LIMIT ?",
            (namespace, session_day, previous_day,
             session_day, previous_day, MAX_PENDING_SIGNALS))
    except Exception:
        signals = []
    for row in signals or []:
        symbol = str(row.get('symbol') or '')
        signal_id = str(row.get('signal_id') or '')
        if not symbol or not signal_id:
            continue
        created_day = str(row.get('created_at') or '')[:10] \
            or session_day
        signal_positions.add((row.get('strategy'), symbol))
        events.append({
            'symbol': symbol,
            'strategy': row.get('strategy'),
            'qty': row.get('qty'),
            'price': row.get('mark_price'),
            'rule': str(row.get('reason') or 'exit'),
            'kind': 'exit_signal',
            'session_day': session_day,
            'finding_id': 'sell:%s' % signal_id,
            'severity': 'SEV2',
            'dedupe_key': i22_alert.dedupe_key(
                namespace, created_day, 'sell_signal', signal_id),
        })
    fills_query = (
        "SELECT f.symbol,f.strategy,f.qty,f.price,f.reason,"
        "f.signal_id,f.filled_at,s.created_at AS signal_created_at"
        " FROM paper_fills f"
        " LEFT JOIN paper_signals s"
        " ON s.namespace=f.namespace AND s.id=f.signal_id"
        " WHERE f.namespace=? AND f.side='SELL'"
        " AND substr(f.filled_at,1,10) IN (?,?)"
        " ORDER BY f.filled_at LIMIT ?")
    try:
        fills = db.query(fills_query,
                         (namespace, session_day, previous_day,
                          MAX_SELL_FILLS))
    except Exception:
        # Store without paper_signals (fresh/partial schema): the
        # recorded exits still message, keyed by fill as before.
        try:
            fills = db.query(
                "SELECT symbol,strategy,qty,price,reason,signal_id,"
                "filled_at FROM paper_fills"
                " WHERE namespace=? AND side='SELL'"
                " AND substr(filled_at,1,10) IN (?,?)"
                " ORDER BY filled_at LIMIT ?",
                (namespace, session_day, previous_day,
                 MAX_SELL_FILLS))
        except Exception:
            fills = []
    for row in fills or []:
        symbol = str(row.get('symbol') or '')
        if not symbol:
            continue
        signal_id = str(row.get('signal_id') or '')
        fill_day = str(row.get('filled_at') or '')[:10] or session_day
        signal_day = str(row.get('signal_created_at') or '')[:10]
        if signal_id and signal_day:
            # Same exit the pending-signal message already covered:
            # share its dedupe key so the fill sends nothing again.
            dedupe_key = i22_alert.dedupe_key(
                namespace, signal_day, 'sell_signal', signal_id)
        else:
            dedupe_key = i22_alert.dedupe_key(
                namespace, fill_day, 'sell_fill',
                signal_id or '%s:%s' % (symbol, row.get('filled_at')))
        events.append({
            'symbol': symbol,
            'strategy': row.get('strategy'),
            'qty': row.get('qty'),
            'price': row.get('price'),
            'rule': str(row.get('reason') or 'exit'),
            'kind': 'exit_fill',
            'session_day': fill_day,
            'finding_id': 'sell:%s' % (signal_id or symbol),
            'severity': 'SEV2',
            'dedupe_key': dedupe_key,
        })
    try:
        positions = db.query(
            "SELECT symbol,strategy,qty,mark_price,pending_exit_since"
            " FROM paper_positions"
            " WHERE namespace=? AND pending_exit=1 AND qty>0"
            " ORDER BY symbol LIMIT ?",
            (namespace, MAX_PENDING_EXITS))
    except Exception:
        positions = []
    for row in positions or []:
        symbol = str(row.get('symbol') or '')
        if not symbol:
            continue
        if (row.get('strategy'), symbol) in signal_positions:
            # The pending SELL signal for this position already
            # messages this exit, naming the exact rule.
            continue
        since = str(row.get('pending_exit_since') or '')
        since_day = since[:10] or session_day
        events.append({
            'symbol': symbol,
            'strategy': row.get('strategy'),
            'qty': row.get('qty'),
            'price': row.get('mark_price'),
            'rule': 'pending_exit (exit condition fired%s)'
                    % ((' %s' % since) if since else ''),
            'kind': 'pending_exit',
            'session_day': session_day,
            'finding_id': 'sell:pending:%s:%s' % (symbol, since_day),
            'severity': 'SEV2',
            'dedupe_key': i22_alert.dedupe_key(
                namespace, since_day, 'sell_pending',
                '%s:%s:%s' % (row.get('strategy'), symbol, since)),
        })
    seen = set()
    unique = []
    for event in events:
        if event['dedupe_key'] in seen:
            continue
        seen.add(event['dedupe_key'])
        unique.append(event)
    return unique


def build_sell_message(events, session_day):
    """One aggregated consider-selling message naming stock/rule/price."""
    lines = ['Signal Atlas %s: consider selling (%d paper exit%s)'
             % (session_day, len(events),
                '' if len(events) == 1 else 's')]
    for event in events:
        price = event.get('price')
        price_text = ('%.2f' % price) if isinstance(
            price, (int, float)) else 'price n/a'
        qty = event.get('qty')
        qty_text = (' qty %s' % qty) if qty else ''
        strategy = event.get('strategy')
        strategy_text = (' S%s' % strategy) if strategy else ''
        lines.append('- %s%s%s rule %s at %s'
                     % (event['symbol'], strategy_text, qty_text,
                        event['rule'], price_text))
    lines.append('Paper book only; no order placed. '
                 'You decide and trade by hand.')
    return '\n'.join(lines)


def deliver_sell_alerts(db, namespace, session_day, env=None,
                        transport=None, now=None, sleep_fn=None,
                        clock_fn=None):
    """Send one aggregated sell message for exits not yet messaged.

    Returns one result dict per sell event found (delivered /
    already_delivered / throttled / unconfigured / failed), in
    collect order; [] when there is nothing to report. Never
    raises, never places an order.
    """
    env = os.environ if env is None else env
    namespace = str(namespace)
    session_day = str(session_day)
    now_dt = i22_alert._parse_now(now)
    i22_alert._prune_memory(now_dt)
    events = collect_sell_events(db, namespace, session_day)
    if not events:
        return []
    configured = i22_alert.configured_channels(env)
    primary = configured[0][0] if configured else None
    classified = []
    for event in events:
        key = event['dedupe_key']
        if not configured:
            classified.append((event, 'unconfigured'))
            continue
        if key in i22_alert._SENT_AT:
            classified.append((event, 'already_delivered'))
            continue
        _checked, last_at = i22_alert._last_delivered_at(
            db, namespace, key)
        if last_at:
            classified.append((event, 'already_delivered'))
            continue
        if i22_alert._throttled(key, now_dt):
            classified.append((event, 'throttled'))
            continue
        classified.append((event, 'due'))
    due = [event for event, status in classified if status == 'due']
    sent = {}
    if due:
        message = build_sell_message(due, session_day)
        for event, result in zip(
                due, i22_alert.send_aggregated_items(
                    db, namespace, due, message, env=env,
                    transport=transport, now=now,
                    sleep_fn=sleep_fn, clock_fn=clock_fn)):
            sent[id(event)] = result
    results = []
    for event, status in classified:
        base = {'finding_id': event['finding_id'],
                'symbol': event['symbol'], 'rule': event['rule'],
                'dedupe_key': event['dedupe_key'],
                'channel': primary, 'delivered_at': None,
                'delivered': False, 'reminder': False}
        if status != 'due':
            results.append({**base, 'status': status})
        else:
            results.append({**base, **sent[id(event)]})
    return results
