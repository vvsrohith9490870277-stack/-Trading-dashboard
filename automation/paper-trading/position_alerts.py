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

Quantity safety (W53 JM-1): the paper quantity is a Rs50,000-per-
trade reference and is ALWAYS labelled '(paper Rs50k ref: N sh)';
the actionable quantity shown is VVS's manual quantity -- exact
from manual_trade_journal when held there, else a clearly-marked
risk-first estimate (Rs5k ticket). When the journal has entries
(or SELL_ALERT_JOURNAL_FILTER=on), sell alerts for symbols not
held in the journal are suppressed; an empty/missing journal
(paper-only phase) suppresses nothing unless forced on.

Delivery reuses i22_alert: same channels (ALERT_CHANNELS=ntfy for
ntfy-only), same pacing (>= 5 s between
sends), same dedupe table (support_alert_deliveries, the only table
written, via the support agent's write guard) and the same 4xx
retry rule. Dedupe keys are per exit, so a delivered sell message
is never repeated across cycles or restarts; an exit that could
not be sent because no channel was configured is sent once VVS
sets the env, because no delivery row is burned while unconfigured.
"""
import math
import os
import sys
from datetime import timedelta

import i22_alert

# Bounded reads: a day of exits is a handful of rows; the caps only
# guard against a runaway table.
MAX_SELL_FILLS = 50
MAX_PENDING_EXITS = 100
MAX_PENDING_SIGNALS = 100
# Manual sizing guidance from the ONE shared config
# (manual_rules.json via manual_rules.py; identical on JM-2).
from manual_rules import (MANUAL_RISK_INR, MANUAL_TICKET_INR,
                          PAPER_TICKET_INR)
JOURNAL_FILTER_ENV = 'SELL_ALERT_JOURNAL_FILTER'


def _previous_day(session_day):
    from datetime import date
    try:
        day = date.fromisoformat(str(session_day))
    except ValueError:
        return str(session_day)
    return (day - timedelta(days=1)).isoformat()


def _norm_symbol(symbol):
    return str(symbol or '').strip().upper().removesuffix('-EQ')


def journal_holdings(db):
    """(holdings, journal_has_entries) from manual_trade_journal.

    holdings maps normalised symbol -> net manual qty held (>0 only
    kept by caller checks). A missing table (journal not built yet,
    JM-3) or any read error returns ({}, False): paper-only phase,
    suppress nothing. Read-only, bounded aggregate.
    """
    try:
        rows = db.query(
            "SELECT symbol,"
            "SUM(CASE WHEN upper(side)='BUY' THEN qty"
            " WHEN upper(side)='SELL' THEN -qty ELSE 0 END) AS net,"
            "COUNT(*) AS n FROM manual_trade_journal"
            " GROUP BY symbol LIMIT 500", ())
    except Exception as exc:  # journal unreadable: no suppression
        print('position_alerts journal read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        return {}, False
    holdings = {}
    has_entries = False
    for row in rows or []:
        symbol = _norm_symbol(row.get('symbol'))
        try:
            net = float(row.get('net') or 0)
            count = int(row.get('n') or 0)
        except (TypeError, ValueError):
            continue
        if not symbol or count <= 0:
            continue
        has_entries = True
        holdings[symbol] = holdings.get(symbol, 0) + net
    return holdings, has_entries


def journal_filter_active(env=None, has_entries=False):
    """Whether sell alerts suppress symbols not held in the journal.

    SELL_ALERT_JOURNAL_FILTER=on/1 forces it, off/0 disables it;
    unset (auto) activates once the journal has entries and stays
    off while the journal is empty/missing (paper-only phase).
    """
    env = os.environ if env is None else env
    raw = str(env.get(JOURNAL_FILTER_ENV) or '').strip().lower()
    if raw in ('1', 'on', 'true', 'yes'):
        return True
    if raw in ('0', 'off', 'false', 'no'):
        return False
    return bool(has_entries)


def manual_qty_text(event, holdings=None):
    """Actionable manual quantity text for one sell event.

    Exact journal qty when held; else a risk-first estimate from
    the Rs5k ticket at the event price, clearly marked estimate.
    """
    holdings = holdings or {}
    held = holdings.get(_norm_symbol(event.get('symbol')))
    if held is not None and held > 0:
        qty = int(held) if float(held).is_integer() else held
        return 'manual qty: %s sh (from journal)' % qty
    if event.get('manual_qty') is not None:
        return 'manual qty: %s sh (from journal)' % event['manual_qty']
    price = event.get('price')
    if isinstance(price, (int, float)) and price > 0:
        estimate = int(math.floor(MANUAL_TICKET_INR / float(price)))
        if estimate <= 0:
            return ('manual estimate 0 sh (price exceeds '
                    '₹%gk ticket; check journal)'
                    % (MANUAL_TICKET_INR / 1000))
        return ('manual estimate ~%d sh (₹%gk ticket, risk-first; '
                'check journal)' % (estimate, MANUAL_TICKET_INR / 1000))
    qty = event.get('qty')
    if isinstance(qty, (int, float)) and qty > 0:
        estimate = int(math.floor(
            qty * MANUAL_TICKET_INR / PAPER_TICKET_INR))
        return ('manual estimate ~%d sh (₹%gk ticket, risk-first; '
                'check journal)' % (estimate, MANUAL_TICKET_INR / 1000))
    return 'manual qty: check journal'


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


def build_sell_message(events, session_day, holdings=None):
    """One aggregated consider-selling message (W53 JM-1 qty-safe).

    Paper qty is always labelled '(paper ₹50k ref: N sh)' -- never
    a bare qty VVS could mistake for his manual holding -- and the
    manual qty (journal exact, or marked risk-first estimate) is
    the actionable number.
    """
    lines = ['Signal Atlas %s: consider selling (%d paper exit%s)'
             % (session_day, len(events),
                '' if len(events) == 1 else 's')]
    for event in events:
        price = event.get('price')
        price_text = ('%.2f' % price) if isinstance(
            price, (int, float)) else 'price n/a'
        qty = event.get('qty')
        paper_text = (' (paper ₹50k ref: %s sh)' % qty) if qty else ''
        strategy = event.get('strategy')
        strategy_text = (' S%s' % strategy) if strategy else ''
        lines.append('- %s%s%s %s rule %s at %s'
                     % (event['symbol'], strategy_text, paper_text,
                        manual_qty_text(event, holdings),
                        event['rule'], price_text))
    lines.append('Paper book only; no order placed. '
                 'You decide and trade by hand.')
    return '\n'.join(lines)


def deliver_sell_alerts(db, namespace, session_day, env=None,
                        transport=None, now=None, sleep_fn=None,
                        clock_fn=None, holdings=None,
                        journal_filter=None):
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
    # W53 JM-1 journal suppression hook: holdings may be injected
    # (tests / JM-3); otherwise read manual_trade_journal if it
    # exists. Suppressed events burn no delivery row, so logging
    # the journal entry later the same day can still alert.
    if holdings is None:
        holdings, has_entries = journal_holdings(db)
    else:
        holdings = {_norm_symbol(k): v for k, v in holdings.items()}
        has_entries = bool(holdings)
    if journal_filter is None:
        journal_filter = journal_filter_active(env, has_entries)
    suppressed = set()
    if journal_filter:
        for event in events:
            held = holdings.get(_norm_symbol(event['symbol']))
            if held is None or held <= 0:
                suppressed.add(id(event))
    for event in events:
        held = holdings.get(_norm_symbol(event['symbol']))
        if held is not None and held > 0:
            event['manual_qty'] = (
                int(held) if float(held).is_integer() else held)
    configured = i22_alert.configured_channels(env)
    primary = configured[0][0] if configured else None
    classified = []
    for event in events:
        key = event['dedupe_key']
        if id(event) in suppressed:
            classified.append((event, 'suppressed_not_held'))
            continue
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
        message = build_sell_message(due, session_day,
                                     holdings=holdings)
        for event, result in zip(
                due, i22_alert.send_aggregated_items(
                    db, namespace, due, message, env=env,
                    transport=transport, now=now,
                    sleep_fn=sleep_fn, clock_fn=clock_fn,
                    priority='high',
                    title='Signal Atlas sell alert')):
            sent[id(event)] = result
    results = []
    for event, status in classified:
        base = {'finding_id': event['finding_id'],
                'symbol': event['symbol'], 'rule': event['rule'],
                'dedupe_key': event['dedupe_key'],
                'channel': primary, 'delivered_at': None,
                'delivered': False, 'reminder': False,
                'manual_qty': event.get('manual_qty')}
        if status != 'due':
            results.append({**base, 'status': status})
        else:
            results.append({**base, **sent[id(event)]})
    return results
