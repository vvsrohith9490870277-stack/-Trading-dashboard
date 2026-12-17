"""Morning picks digest (WP-4, GX-6): build one message listing the
day's FINAL manual-buy picks. Signals only: VVS buys by hand, no
orders. Scheduled 09:15 IST as signal_digest (engine.py
signal-digest), dry-run by default: a real send needs the explicit
--send-digest flag, which the schedule never passes. No real send
in tests (sender is injected; the production adapter imports
i22_alert.send_alert without editing WP-1 files).
"""
import math
from datetime import datetime, time
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
# D5 is still VVS's decision: proposed late cutoff, one named
# constant so it is easy to set. Picks finalised after this IST time
# are labelled "late, paper only" on the card and in the digest.
LATE_CUTOFF_IST = time(10, 30)
NOT_FINAL_AFTER_IST = time(9, 15)
REAL_MONEY_LIMIT_INR = 15000


def _ist(now):
    if now is None:
        return datetime.now(IST)
    if now.tzinfo is None:
        return now.replace(tzinfo=IST)
    return now.astimezone(IST)


def is_late(finalized_at):
    """True when a FINAL stamp is after the proposed late cutoff."""
    if not finalized_at:
        return False
    try:
        dt = datetime.fromisoformat(str(finalized_at).replace('Z', '+00:00'))
    except ValueError:
        return False
    return _ist(dt).time() > LATE_CUTOFF_IST


def _money(v):
    try:
        return '₹{:,.2f}'.format(float(v))
    except (TypeError, ValueError):
        return 'not available'


def _shares(pick):
    shares = pick.get('shares_at_limit')
    if isinstance(shares, int) and shares >= 0:
        return shares
    close = pick.get('ref_close')
    try:
        close = float(close)
    except (TypeError, ValueError):
        return None
    if close <= 0:
        return None
    return int(math.floor(REAL_MONEY_LIMIT_INR / close))


def pick_line(pick):
    """One digest line: stock, entry reference, indicative stop,
    quantity within ₹15,000, sleeve status."""
    symbol = str(pick.get('symbol') or '').replace('-EQ', '')
    stop = pick.get('indicative_stop') or {}
    level = stop.get('level') if isinstance(stop, dict) else None
    basis = stop.get('basis') if isinstance(stop, dict) else None
    stop_text = (_money(level) if level is not None
                 else 'no fixed level')
    if basis:
        stop_text += ' ({})'.format(basis)
    shares = _shares(pick)
    qty = ('{} shares'.format(shares) if shares is not None
           else 'quantity not available')
    sleeve = pick.get('sleeve_status') or 'sleeve status not available'
    late = ' · late, paper only' if is_late(pick.get('finalized_at')) else ''
    return ('S{} {}: entry reference {} (recheck live price), '
            'indicative stop {}, {} within ₹15,000, {}{}').format(
                pick.get('strategy'), symbol, _money(pick.get('ref_close')),
                stop_text, qty, sleeve, late)


def build_digest(picks, now=None):
    """(kind, message) or (None, None) when nothing should be sent.

    kind 'final': every strategy row given is FINAL (NO_SIGNAL rows
    are listed as no signal). kind 'not_final': at/after 09:15 IST
    some pick is still PROVISIONAL. Before 09:15 with provisional
    picks: nothing yet, the finalise job may still stamp them.
    """
    now_ist = _ist(now)
    rows = [p for p in (picks or []) if isinstance(p, dict)]
    if not rows:
        return None, None
    day = str(rows[0].get('bar_date') or now_ist.date().isoformat())
    provisional = [p for p in rows if p.get('state') != 'FINAL']
    if provisional:
        if now_ist.time() < NOT_FINAL_AFTER_IST:
            return None, None
        names = ', '.join('S{}'.format(p.get('strategy'))
                          for p in provisional)
        return 'not_final', (
            'Signal Atlas picks not final yet ({}): {} still '
            'provisional at {}. Do not buy from provisional picks.'
        ).format(day, names, now_ist.strftime('%H:%M IST'))
    lines = ['Signal Atlas morning picks {} (FINAL). '
             'Paper signals only, buy by hand.'.format(day)]
    for pick in sorted(rows, key=lambda p: int(p.get('strategy') or 0)):
        if pick.get('label') == 'NO_SIGNAL' or not pick.get('symbol'):
            reason = pick.get('no_signal_reason') or 'no signal'
            lines.append('S{}: no signal ({})'.format(
                pick.get('strategy'), reason.replace('_', ' ')))
        else:
            lines.append(pick_line(pick))
    return 'final', '\n'.join(lines)


class DigestSender:
    """Same-day dedupe: a second call for the same day and kind does
    not build a second distinct message to send."""

    def __init__(self, sender):
        self._sender = sender
        self._sent = set()

    def send(self, picks, now=None):
        kind, message = build_digest(picks, now=now)
        if kind is None:
            return {'status': 'nothing_to_send', 'kind': None}
        day = _ist(now).date().isoformat()
        key = (day, kind)
        if key in self._sent:
            return {'status': 'already_sent', 'kind': kind}
        ok = bool(self._sender(message))
        if ok:
            self._sent.add(key)
        return {'status': 'sent' if ok else 'failed', 'kind': kind,
                'message': message}


def i22_sender(db, namespace):
    """Production adapter: existing WP-1 send path, imported only.
    i22_alert builds a one-line alert from the finding, so the
    digest rides as the finding detail summary; full multi-line
    delivery format is part of the schedule-wiring follow-up."""
    import i22_alert

    def send(message):
        first = message.splitlines()[0] if message else ''
        finding = {'finding_id': 'signal_digest', 'detector': 'signal_digest',
                   'severity': 'SEV2', 'correlation_id': 'morning_picks',
                   'session_day': datetime.now(IST).date().isoformat(),
                   'details': {'reason': first}}
        result = i22_alert.send_alert(db, namespace, finding)
        return bool(result.get('delivered'))

    return send


def load_picks(query, namespace):
    """Rank-1 pick rows for the latest bar date, as digest dicts.
    Read-only. `query(sql, args)` is db.query in the engine and
    store.execute in the supervisor; both return row dicts."""
    import json as _json
    rows = query(
        'SELECT * FROM paper_top_picks WHERE namespace=? AND rank=1 '
        'AND bar_date=(SELECT MAX(bar_date) FROM paper_top_picks '
        'WHERE namespace=? AND rank=1) ORDER BY strategy',
        (namespace, namespace)) or []
    try:
        sleeve = {int(r['strategy']): int(r['n']) for r in query(
            'SELECT strategy, COUNT(*) AS n FROM paper_positions '
            'WHERE namespace=? AND qty>0 GROUP BY strategy',
            (namespace,)) or []}
    except Exception:
        sleeve = {}
    picks = []
    for row in rows:
        pick = dict(row)
        try:
            comp = _json.loads(row.get('components_json') or '{}')
        except Exception:
            comp = {}
        pick['indicative_stop'] = comp.get('indicative_stop')
        pick['no_signal_reason'] = comp.get('no_signal_reason')
        n = sleeve.get(int(row.get('strategy') or 0))
        pick['sleeve_status'] = (
            'sleeve {} open'.format(n) if n is not None
            else 'sleeve status not available')
        picks.append(pick)
    return picks


def run_digest_job(query, namespace, now=None, send=False,
                   sender=None):
    """The scheduled morning digest job (09:15 IST, after the 09:10
    FINAL stamp). Dry-run by default: builds and returns/prints the
    message and sends nothing. A real send happens only when
    send=True is passed explicitly; the schedule never passes it.
    `sender` is injected in tests; production send uses i22_sender
    with a db-like query object only when send=True."""
    picks = load_picks(query, namespace)
    kind, message = build_digest(picks, now=now)
    if kind is None:
        return {'status': 'nothing_to_send', 'kind': None,
                'sent': False, 'message': None}
    if not send:
        print(message)
        return {'status': 'dry_run', 'kind': kind, 'sent': False,
                'message': message}
    send_fn = sender
    if send_fn is None:
        raise ValueError('digest_send_needs_sender')
    ok = bool(send_fn(message))
    return {'status': 'sent' if ok else 'failed', 'kind': kind,
            'sent': ok, 'message': message}
