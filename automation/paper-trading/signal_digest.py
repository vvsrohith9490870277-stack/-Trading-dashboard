"""Morning + evening picks digests (WP-4, W53 JM-1).

Morning (09:15 IST): FINAL manual-buy picks. Evening (18:15 IST,
evening_action_digest): tomorrow's pending picks, exits/GTT
updates and missing manual-journal entries. Signals only: VVS
buys/sells by hand, no orders. Both digests also carry the adaptive
paper book (all 17 sleeves, simulated, Rs15,000/1 slot each) like
S1-S7, labelled simulated paper -- never a hand-buy instruction;
stale adaptive picks (blocked adaptive_eod) are labelled STALE and
not listed as fillable.

Sending is OFF by default: a real send needs --send-digest or
SIGNAL_DIGEST_SEND=1 in env (VVS flips it on Render); the schedule
passes neither. No real send in tests (sender/transport injected).

W53 JM-1 fixes: the production sender delivers the FULL multi-line
message via i22_alert.send_message (never header-only), dedupe is
split by kind (morning_picks:provisional vs morning_picks:final,
so a provisional alert never blocks the final digest), a
freshness/completeness guard refuses to label stale or partial
(1-of-7) picks as today's FINAL, the real-money limit label is
dynamic (TOP_PICK_REAL_MONEY_LIMIT_INR / stored limit_inr_used),
and shares==0 says the price exceeds the ticket cap.
"""
import inspect
import json
import math
import os
import sys
from datetime import date, datetime, time, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
# D5 is still VVS's decision: proposed late cutoff, one named
# constant so it is easy to set. Picks finalised after this IST time
# are labelled "late, paper only" on the card and in the digest.
LATE_CUTOFF_IST = time(10, 30)
NOT_FINAL_AFTER_IST = time(9, 15)
ENV_LIMIT = 'TOP_PICK_REAL_MONEY_LIMIT_INR'
ENV_SEND = 'SIGNAL_DIGEST_SEND'
EXPECTED_STRATEGIES = tuple(range(1, 8))
# Adaptive paper book (simulated adaptive_paper_v1): all 17 sleeves
# live from Mon 2027-01-04 (VVS 2027-01-01), Rs15,000/sleeve, 1 slot
# each. Shown in both digests like S1-S7, clearly labelled simulated
# paper -- never a hand-buy instruction.
ADAPTIVE_STRATEGIES = tuple(range(101, 110)) + tuple(range(201, 209))
ADAPTIVE_NAMESPACE = 'adaptive_v1'
ADAPTIVE_PAPER_NAMESPACE = 'adaptive_paper_v1'
# Sentinel: adaptive section not loaded (old callers) vs loaded but
# unavailable (None from load_adaptive_picks -> explicit line).
_ADAPTIVE_NOT_LOADED = object()
# Manual-execution rules: ONE shared config (manual_rules.json via
# manual_rules.py), identical file on JM-2 for the Action Sheet.
# Sleeve limit stays dynamic via ENV_LIMIT/top_pick_policy.json,
# defaulting to the shared sleeve value.
from manual_rules import (GAP_SKIP_PCT, GTT_LIMIT_FACTOR,
                          MANUAL_RISK_INR, MANUAL_SLOTS,
                          MANUAL_TICKET_INR, SLEEVE_INR)
REAL_MONEY_LIMIT_INR = SLEEVE_INR
_CALENDAR_CACHE = [None]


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


def digest_send_enabled(env=None):
    """SIGNAL_DIGEST_SEND gate: default OFF until VVS flips it."""
    env = os.environ if env is None else env
    return str(env.get(ENV_SEND) or '').strip().lower() in (
        '1', 'true', 'yes', 'on')


def _positive_float(value):
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if number > 0 and math.isfinite(number) else None


def real_money_limit(pick=None, env=None):
    """Dynamic real-money limit for labels (W53 JM-1).

    The pick's stored limit_inr_used wins (shares_at_limit was
    computed from it); else TOP_PICK_REAL_MONEY_LIMIT_INR; else
    top_pick_policy.json; else the Rs15,000 default. Never a
    hardcoded label that can disagree with the shares shown.
    """
    if pick:
        stored = _positive_float(pick.get('limit_inr_used'))
        if stored is not None:
            return stored
    env = os.environ if env is None else env
    override = _positive_float(env.get(ENV_LIMIT))
    if override is not None:
        return override
    try:
        policy = json.loads(
            (Path(__file__).resolve().parent
             / 'top_pick_policy.json').read_text())
        value = _positive_float(policy.get('real_money_limit_inr'))
        if value is not None:
            return value
    except Exception as exc:
        print('signal_digest policy read failed: %s'
              % type(exc).__name__, file=sys.stderr)
    return float(REAL_MONEY_LIMIT_INR)


def _money(v):
    try:
        return '₹{:,.2f}'.format(float(v))
    except (TypeError, ValueError):
        return 'not available'


def _money_limit(v):
    value = float(v)
    if value.is_integer():
        return '₹{:,.0f}'.format(value)
    return '₹{:,.2f}'.format(value)


def _shares(pick, limit):
    shares = pick.get('shares_at_limit')
    if isinstance(shares, int) and not isinstance(shares, bool) \
            and shares >= 0:
        return shares
    close = _positive_float(pick.get('ref_close'))
    if close is None:
        return None
    return int(math.floor(limit / close))


def _manual_qty_text(pick):
    """Risk-first manual qty: Rs200 risk, Rs5k ticket cap."""
    ref = _positive_float(pick.get('ref_close'))
    if ref is None:
        return 'manual qty not available'
    ticket_qty = int(math.floor(MANUAL_TICKET_INR / ref))
    stop = pick.get('indicative_stop') or {}
    level = _positive_float(
        stop.get('level') if isinstance(stop, dict) else None)
    if level is not None and level < ref:
        risk_qty = int(math.floor(MANUAL_RISK_INR / (ref - level)))
        qty = min(risk_qty, ticket_qty)
        if qty <= 0:
            return ('manual qty 0 sh (₹%g risk too small for '
                    'stop distance / price exceeds ₹%gk ticket)'
                    % (MANUAL_RISK_INR, MANUAL_TICKET_INR / 1000))
        return ('manual qty ~%d sh (₹%g risk, ₹%gk ticket cap)'
                % (qty, MANUAL_RISK_INR, MANUAL_TICKET_INR / 1000))
    if ticket_qty <= 0:
        return ('manual qty 0 sh (price exceeds ₹%gk ticket)'
                % (MANUAL_TICKET_INR / 1000))
    return ('manual qty ~%d sh (₹%gk ticket cap)'
            % (ticket_qty, MANUAL_TICKET_INR / 1000))


def pick_line(pick, env=None):
    """One digest line: stock, ref close, 1.5% max-chase ceiling,
    indicative stop, GTT limit (-0.5%), shares within the dynamic
    limit, risk-first manual qty, sleeve status."""
    symbol = str(pick.get('symbol') or '').replace('-EQ', '')
    ref = _positive_float(pick.get('ref_close'))
    stop = pick.get('indicative_stop') or {}
    level = stop.get('level') if isinstance(stop, dict) else None
    basis = stop.get('basis') if isinstance(stop, dict) else None
    stop_text = (_money(level) if level is not None
                 else 'no fixed level')
    if basis:
        stop_text += ' ({})'.format(basis)
    limit = real_money_limit(pick, env=env)
    shares = _shares(pick, limit)
    if shares is None:
        qty = 'quantity not available'
    elif shares == 0:
        qty = ('0 shares within {} — price exceeds ticket cap, '
               'do not buy').format(_money_limit(limit))
    else:
        qty = '{} shares within {}'.format(
            shares, _money_limit(limit))
    chase = ('max chase {1} (+{0:g}%, skip if gap >{0:g}%)'.format(
        GAP_SKIP_PCT, _money(ref * (1 + GAP_SKIP_PCT / 100.0)))
        if ref is not None else 'max chase not available')
    level_f = _positive_float(level)
    gtt = ('GTT limit {1} (stop -{0:g}%)'.format(
        (1 - GTT_LIMIT_FACTOR) * 100,
        _money(level_f * GTT_LIMIT_FACTOR))
        if level_f is not None else 'GTT limit not available')
    sleeve = pick.get('sleeve_status') or 'sleeve status not available'
    slots = pick.get('slots_remaining')
    slots_text = ('; manual slots remaining {} of {}'.format(
        slots, MANUAL_SLOTS) if isinstance(slots, int) else '')
    late = ' · late, paper only' if is_late(pick.get('finalized_at')) else ''
    return ('S{} {}: entry reference {} (recheck live price), {}, '
            'indicative stop {}, {}, {}, {}, {}{}{}').format(
                pick.get('strategy'), symbol, _money(pick.get('ref_close')),
                chase, stop_text, gtt, qty, _manual_qty_text(pick),
                sleeve, slots_text, late)


def _calendar():
    if _CALENDAR_CACHE[0] is None:
        try:
            config = json.loads(
                (Path(__file__).resolve().parent
                 / 'config.json').read_text())
            _CALENDAR_CACHE[0] = {
                'holidays': set(config.get('holidays') or []),
                'valid_from': config.get('calendar_valid_from'),
                'valid_through': config.get('calendar_valid_through'),
            }
        except Exception as exc:
            print('signal_digest calendar read failed: %s'
                  % type(exc).__name__, file=sys.stderr)
            _CALENDAR_CACHE[0] = {}
    return _CALENDAR_CACHE[0]


def expected_bar_date(now_day, holidays=None):
    """Previous trading day before now_day (weekends + config
    holidays skipped), or None outside the verified calendar."""
    if isinstance(now_day, datetime):
        now_day = _ist(now_day).date()
    if holidays is None:
        calendar = _calendar()
        holidays = calendar.get('holidays')
        if holidays is None:
            return None
        valid_from = calendar.get('valid_from')
        valid_through = calendar.get('valid_through')
        if valid_from and now_day.isoformat() < str(valid_from):
            return None
        if valid_through and now_day.isoformat() > str(valid_through):
            return None
    day = now_day - timedelta(days=1)
    for _ in range(15):
        if day.weekday() < 5 and day.isoformat() not in holidays:
            return day
        day -= timedelta(days=1)
    return None


def _parse_day(value):
    try:
        return date.fromisoformat(str(value)[:10])
    except (TypeError, ValueError):
        return None


def _finalized_day(pick):
    raw = pick.get('finalized_at')
    if not raw:
        return None
    try:
        dt = datetime.fromisoformat(str(raw).replace('Z', '+00:00'))
    except ValueError:
        return None
    return _ist(dt).date()


def _guard_problem(rows, now_ist):
    """(kind, reason) when FINAL rows must not be sent as FINAL.

    Completeness: all 7 strategies, once each. Freshness: one
    bar_date, equal to the previous trading day, and every row
    finalised today (IST). Returns None when clean.
    """
    strategies = []
    for row in rows:
        try:
            strategies.append(int(row.get('strategy')))
        except (TypeError, ValueError):
            strategies.append(None)
    missing = [s for s in EXPECTED_STRATEGIES if s not in strategies]
    if missing or len(strategies) != len(set(strategies)):
        detail = ('missing strategies {}'.format(
            ', '.join('S%d' % s for s in missing))
            if missing else 'duplicate strategy rows')
        return 'incomplete', detail
    bar_days = {_parse_day(row.get('bar_date')) for row in rows}
    if len(bar_days) != 1 or None in bar_days:
        return 'stale', 'mixed or missing bar_date'
    bar_day = next(iter(bar_days))
    expected = expected_bar_date(now_ist.date())
    if expected is not None:
        if bar_day != expected:
            return 'stale', (
                'bar_date {} is not the previous trading day {}'
                .format(bar_day.isoformat(), expected.isoformat()))
    else:
        age = (now_ist.date() - bar_day).days
        if age < 1 or age > 7:
            return 'stale', 'bar_date {} out of freshness window'.format(
                bar_day.isoformat())
    finalized = {_finalized_day(row) for row in rows}
    if finalized != {now_ist.date()}:
        return 'stale', 'picks were not finalised today'
    return None



def adaptive_label(strategy):
    sid = int(strategy)
    return 'C{}'.format(sid) if sid < 200 else 'A{}'.format(sid - 200)


def load_adaptive_picks(query):
    """Rank-1 adaptive_top_picks rows for the latest bar date, with
    open-sleeve counts from the simulated paper book. Read-only,
    bounded, fail-soft: None when the tables cannot be read (stale /
    blocked adaptive_eod), [] when readable but empty."""
    try:
        rows = query(
            'SELECT bar_date,strategy,symbol,ref_close,'
            'shares_at_limit,fillable FROM adaptive_top_picks '
            'WHERE namespace=? AND rank=1 AND bar_date=('
            'SELECT MAX(bar_date) FROM adaptive_top_picks '
            'WHERE namespace=? AND rank=1) ORDER BY strategy LIMIT 17',
            (ADAPTIVE_NAMESPACE, ADAPTIVE_NAMESPACE)) or []
    except Exception as exc:
        print('signal_digest adaptive picks read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        return None
    picks = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            sid = int(row.get('strategy'))
        except (TypeError, ValueError):
            continue
        if sid not in ADAPTIVE_STRATEGIES:
            continue
        pick = dict(row)
        pick['strategy'] = sid
        picks.append(pick)
    try:
        sleeve = {}
        for r in query(
                'SELECT strategy, COUNT(*) AS n FROM '
                'adaptive_candidate_trades WHERE namespace=? '
                "AND mode='paper' AND exit_date IS NULL "
                'GROUP BY strategy LIMIT 17',
                (ADAPTIVE_PAPER_NAMESPACE,)) or []:
            if isinstance(r, dict) and 'n' in r:
                sleeve[int(r['strategy'])] = int(r['n'])
        for pick in picks:
            pick['sleeve_open'] = sleeve.get(pick['strategy'], 0)
    except Exception as exc:
        print('signal_digest adaptive sleeve read failed: %s'
              % type(exc).__name__, file=sys.stderr)
    return picks


def load_adaptive_positions(query):
    """Open simulated adaptive paper positions (bounded, fail-soft:
    None when unreadable)."""
    try:
        rows = query(
            'SELECT strategy,symbol,qty,entry_price,entry_date FROM '
            'adaptive_candidate_trades WHERE namespace=? '
            "AND mode='paper' AND exit_date IS NULL "
            'ORDER BY strategy,symbol LIMIT 20',
            (ADAPTIVE_PAPER_NAMESPACE,)) or []
    except Exception as exc:
        print('signal_digest adaptive positions read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        return None
    out = []
    for row in rows:
        if not isinstance(row, dict):
            continue
        try:
            sid = int(row.get('strategy'))
        except (TypeError, ValueError):
            continue
        if sid in ADAPTIVE_STRATEGIES:
            out.append(dict(row, strategy=sid))
    return out


def adaptive_picks_lines(adaptive_picks, expected_bar_day):
    """All-17 adaptive section lines. Stale bar_date is labelled and
    the picks are not listed as fillable (the 09:16 fill withholds
    stale picks); missing strategies say no pick, never invented."""
    head = ('Adaptive paper picks (simulated, \u20b915,000/sleeve, '
            '1 slot each; not a hand-buy instruction)')
    if adaptive_picks is None:
        return [head + ': not available yet (adaptive picks '
                'unreadable or adaptive_eod blocked).']
    if not adaptive_picks:
        return [head + ': none available yet.']
    bar_day = _parse_day(adaptive_picks[0].get('bar_date'))
    if expected_bar_day is not None and bar_day != expected_bar_day:
        return [head + ': STALE (bar_date {}), do not fill from '
                'these; wait for fresh adaptive picks.'.format(
                    adaptive_picks[0].get('bar_date'))]
    lines = [head + ' bar_date {}:'.format(
        adaptive_picks[0].get('bar_date'))]
    by_strategy = {p['strategy']: p for p in adaptive_picks}
    for sid in ADAPTIVE_STRATEGIES:
        pick = by_strategy.get(sid)
        label = '{} ({})'.format(adaptive_label(sid), sid)
        if not pick or not pick.get('symbol'):
            lines.append('{}: no pick'.format(label))
            continue
        symbol = str(pick.get('symbol')).replace('-EQ', '')
        shares = pick.get('shares_at_limit')
        qty = ('{} shares within \u20b915,000'.format(shares)
               if isinstance(shares, int) and shares >= 1
               else 'not fillable within \u20b915,000')
        sleeve = pick.get('sleeve_open')
        sleeve_text = ('; sleeve open {}/1'.format(sleeve)
                       if isinstance(sleeve, int) else '')
        lines.append('{} {}: entry reference {}, {}{}'.format(
            label, symbol, _money(pick.get('ref_close')), qty,
            sleeve_text))
    return lines


def build_digest(picks, now=None, env=None,
                 adaptive_picks=_ADAPTIVE_NOT_LOADED):
    """(kind, message) or (None, None) when nothing should be sent.

    kind 'final': complete, fresh, every strategy FINAL.
    kind 'not_final': at/after 09:15 IST some pick is PROVISIONAL.
    kind 'incomplete'/'stale': FINAL rows failed the guard -- a
    warning, never labelled FINAL. Before 09:15 with provisional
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
    problem = _guard_problem(rows, now_ist)
    if problem is not None:
        kind, reason = problem
        return kind, (
            'Signal Atlas picks NOT sent as FINAL ({}): {}. '
            'Do not buy from these picks until a complete, fresh '
            'FINAL digest arrives.').format(day, reason)
    limit = real_money_limit(rows[0], env=env)
    slots = next((p.get('slots_remaining') for p in rows
                  if isinstance(p.get('slots_remaining'), int)), None)
    slots_text = ('Manual slots remaining: {} of {}.'.format(
        slots, MANUAL_SLOTS) if slots is not None else
        'Manual sleeve: up to {} slots within {}.'.format(
            MANUAL_SLOTS, _money_limit(limit)))
    lines = ['Signal Atlas morning picks {} (FINAL). '
             'Paper signals only, buy by hand.'.format(day),
             'Skip if gap >{:g}% above reference. '.format(
                 GAP_SKIP_PCT) + slots_text]
    for pick in sorted(rows, key=lambda p: int(p.get('strategy') or 0)):
        if pick.get('label') == 'NO_SIGNAL' or not pick.get('symbol'):
            reason = pick.get('no_signal_reason') or 'no signal'
            lines.append('S{}: no signal ({})'.format(
                pick.get('strategy'), reason.replace('_', ' ')))
        else:
            lines.append(pick_line(pick, env=env))
    if adaptive_picks is not _ADAPTIVE_NOT_LOADED:
        lines.extend(adaptive_picks_lines(
            adaptive_picks, expected_bar_date(now_ist.date())))
    return 'final', '\n'.join(lines)


def correlation_for_kind(kind):
    """Dedupe correlation split by kind (W53 JM-1)."""
    return {
        'final': 'morning_picks:final',
        'not_final': 'morning_picks:provisional',
        'incomplete': 'morning_picks:incomplete',
        'stale': 'morning_picks:stale',
        'evening': 'evening_action_digest',
    }.get(kind, 'morning_picks:%s' % kind)


def _call_sender(sender, message, kind):
    """Call sender(message, kind) when it accepts kind, else
    sender(message) -- injected test lambdas stay 1-arg."""
    try:
        params = list(inspect.signature(sender).parameters.values())
    except (TypeError, ValueError):
        params = []
    accepts_kind = any(
        p.name == 'kind' or p.kind == inspect.Parameter.VAR_POSITIONAL
        for p in params) or len([
            p for p in params
            if p.kind in (inspect.Parameter.POSITIONAL_ONLY,
                          inspect.Parameter.POSITIONAL_OR_KEYWORD)]) >= 2
    if accepts_kind:
        return sender(message, kind)
    return sender(message)


class DigestSender:
    """Same-day dedupe split by kind: a provisional alert never
    blocks the final digest; the same kind twice sends once."""

    def __init__(self, sender):
        self._sender = sender
        self._sent = set()

    def send(self, picks, now=None, env=None,
             adaptive_picks=_ADAPTIVE_NOT_LOADED):
        kind, message = build_digest(
            picks, now=now, env=env, adaptive_picks=adaptive_picks)
        if kind is None:
            return {'status': 'nothing_to_send', 'kind': None}
        day = _ist(now).date().isoformat()
        key = (day, correlation_for_kind(kind))
        if key in self._sent:
            return {'status': 'already_sent', 'kind': kind}
        ok = bool(_call_sender(self._sender, message, kind))
        if ok:
            self._sent.add(key)
        return {'status': 'sent' if ok else 'failed', 'kind': kind,
                'message': message}


def i22_sender(db, namespace, env=None, transport=None, now=None,
               sleep_fn=None, clock_fn=None):
    """Production adapter (W53 JM-1): FULL multi-line message via
    i22_alert.send_message, dedupe split by kind, ntfy priority
    'default' for digests ('high' for stale/incomplete warnings).
    Never header-only."""
    import i22_alert

    def send(message, kind='final'):
        session_day = _ist(now).date().isoformat()
        result = i22_alert.send_message(
            db, namespace, message, detector='signal_digest',
            correlation_id=correlation_for_kind(kind),
            session_day=session_day, severity='SEV2',
            priority='high' if kind in ('stale', 'incomplete')
            else 'default',
            title='Signal Atlas evening action sheet'
            if kind == 'evening' else 'Signal Atlas morning picks',
            env=env, transport=transport, now=now,
            sleep_fn=sleep_fn, clock_fn=clock_fn)
        return bool(result.get('delivered'))

    return send


def load_picks(query, namespace):
    """Rank-1 pick rows for the latest bar date, as digest dicts.
    Read-only. `query(sql, args)` is db.query in the engine and
    store.execute in the supervisor; both return row dicts."""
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
    except Exception as exc:
        print('signal_digest sleeve read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        sleeve = {}
    slots_remaining = None
    try:
        journal_rows = query(
            "SELECT symbol,"
            "SUM(CASE WHEN upper(side)='BUY' THEN qty"
            " WHEN upper(side)='SELL' THEN -qty ELSE 0 END) AS net"
            " FROM manual_trade_journal GROUP BY symbol LIMIT 500",
            ()) or []
        held = [r for r in journal_rows
                if isinstance(r, dict) and 'net' in r
                and _positive_float(r.get('net')) is not None]
        if all(isinstance(r, dict) and 'net' in r
               for r in journal_rows):
            slots_remaining = max(0, MANUAL_SLOTS - len(held))
    except Exception as exc:
        print('signal_digest slots read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        slots_remaining = None
    picks = []
    for row in rows:
        pick = dict(row)
        try:
            comp = json.loads(row.get('components_json') or '{}')
        except Exception as exc:
            print('signal_digest components parse failed: %s'
                  % type(exc).__name__, file=sys.stderr)
            comp = {}
        pick['indicative_stop'] = comp.get('indicative_stop')
        pick['no_signal_reason'] = comp.get('no_signal_reason')
        n = sleeve.get(int(row.get('strategy') or 0))
        pick['sleeve_status'] = (
            'sleeve {} open'.format(n) if n is not None
            else 'sleeve status not available')
        if slots_remaining is not None:
            pick['slots_remaining'] = slots_remaining
        picks.append(pick)
    return picks


def run_digest_job(query, namespace, now=None, send=None,
                   sender=None, env=None):
    """The scheduled morning digest job (09:15 IST).

    Dry-run by default: send=None means SIGNAL_DIGEST_SEND decides
    (default off); explicit send=True/False overrides. A real send
    needs a sender (production: i22_sender)."""
    picks = load_picks(query, namespace)
    kind, message = build_digest(
        picks, now=now, env=env,
        adaptive_picks=load_adaptive_picks(query))
    if kind is None:
        return {'status': 'nothing_to_send', 'kind': None,
                'sent': False, 'message': None}
    if send is None:
        send = digest_send_enabled(env)
    if not send:
        print(message)
        return {'status': 'dry_run', 'kind': kind, 'sent': False,
                'message': message}
    if sender is None:
        raise ValueError('digest_send_needs_sender')
    ok = bool(_call_sender(sender, message, kind))
    return {'status': 'sent' if ok else 'failed', 'kind': kind,
            'sent': ok, 'message': message}


def build_evening_digest(picks, exits=None, journal=None, now=None,
                         env=None,
                         adaptive_picks=_ADAPTIVE_NOT_LOADED,
                         adaptive_positions=_ADAPTIVE_NOT_LOADED):
    """18:15 evening action-sheet message (W53 JM-1).

    Tomorrow's pending picks (stale bar_date is labelled, never
    presented as tomorrow's), pending exits/GTT updates, and the
    missing manual-journal-entry reminder. journal is
    {'available': bool, 'entries_today': int} or None.
    """
    now_ist = _ist(now)
    rows = [p for p in (picks or []) if isinstance(p, dict)]
    lines = ['Signal Atlas evening action sheet {} (for tomorrow). '
             'Paper signals only, trade by hand.'.format(
                 now_ist.date().isoformat())]
    bar_day = _parse_day(rows[0].get('bar_date')) if rows else None
    if not rows:
        lines.append('Tomorrow pending picks: none available yet.')
    elif bar_day != now_ist.date():
        lines.append(
            'Tomorrow pending picks: STALE (bar_date {}), do not '
            'buy from these; wait for the morning FINAL digest.'
            .format(rows[0].get('bar_date')))
    else:
        lines.append('Tomorrow pending picks (provisional, '
                     'confirm FINAL at 09:15):')
        for pick in sorted(rows,
                           key=lambda p: int(p.get('strategy') or 0)):
            if pick.get('label') == 'NO_SIGNAL' \
                    or not pick.get('symbol'):
                reason = pick.get('no_signal_reason') or 'no signal'
                lines.append('S{}: no signal ({})'.format(
                    pick.get('strategy'), reason.replace('_', ' ')))
            else:
                lines.append(pick_line(pick, env=env))
    exit_rows = [e for e in (exits or []) if isinstance(e, dict)]
    pending = [e for e in exit_rows if e.get('pending_exit')]
    if pending:
        lines.append('Exits/GTT updates needed:')
        for row in pending:
            lines.append(
                '- {} S{} pending paper exit (paper ₹50k ref: {} '
                'sh); check your manual holding and GTT.'.format(
                    row.get('symbol'), row.get('strategy'),
                    row.get('qty')))
    elif exit_rows:
        lines.append(
            'No pending paper exits ({} paper positions open); '
            'check GTT stops/trails on manual holdings.'.format(
                len(exit_rows)))
    else:
        lines.append('No open paper positions; check GTT stops on '
                     'manual holdings.')
    if adaptive_picks is not _ADAPTIVE_NOT_LOADED:
        lines.extend(adaptive_picks_lines(
            adaptive_picks, now_ist.date()))
    if adaptive_positions is not _ADAPTIVE_NOT_LOADED:
        if adaptive_positions:
            lines.append(
                'Adaptive paper open positions (simulated, '
                '{}/17 sleeves):'.format(len(adaptive_positions)))
            for row in adaptive_positions:
                lines.append(
                    '- {} ({}) {} {} sh @ {} entry {}'.format(
                        adaptive_label(row['strategy']),
                        row['strategy'],
                        str(row.get('symbol') or '').replace('-EQ', ''),
                        row.get('qty'), _money(row.get('entry_price')),
                        row.get('entry_date')))
        elif adaptive_positions is None:
            lines.append('Adaptive paper open positions '
                         '(simulated): not available yet.')
        else:
            lines.append('Adaptive paper open positions '
                         '(simulated): none.')
    journal = journal or {}
    if not journal.get('available'):
        lines.append('Manual journal: not available yet.')
    elif int(journal.get('entries_today') or 0) <= 0:
        lines.append('Missing evening journal entry? Log today\'s '
                     'manual fills (symbol, price, qty, broker).')
    else:
        lines.append('Manual journal: {} entr{} logged today.'.format(
            journal['entries_today'],
            'y' if journal['entries_today'] == 1 else 'ies'))
    return 'evening', '\n'.join(lines)


def load_evening_inputs(query, namespace, now=None):
    """(picks, exits, journal) for the evening digest. Read-only;
    missing tables degrade to empty/unavailable, never raise."""
    now_ist = _ist(now)
    try:
        picks = load_picks(query, namespace)
    except Exception as exc:
        print('signal_digest evening picks read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        picks = []
    try:
        exits = query(
            'SELECT symbol,strategy,qty,mark_price,pending_exit'
            ' FROM paper_positions WHERE namespace=? AND qty>0'
            ' ORDER BY symbol LIMIT 100', (namespace,)) or []
    except Exception as exc:
        print('signal_digest evening exits read failed: %s'
              % type(exc).__name__, file=sys.stderr)
        exits = []
    journal = {'available': False, 'entries_today': 0}
    try:
        rows = query(
            'SELECT COUNT(*) AS n FROM manual_trade_journal'
            ' WHERE trade_date=?',
            (now_ist.date().isoformat(),)) or []
        if rows and isinstance(rows[0], dict) and 'n' in rows[0]:
            journal = {'available': True,
                       'entries_today': int(rows[0].get('n') or 0)}
    except Exception as exc:
        print('signal_digest evening journal read failed: %s'
              % type(exc).__name__, file=sys.stderr)
    return picks, exits, journal


def run_evening_digest_job(query, namespace, now=None, send=None,
                           sender=None, env=None):
    """The 18:15 evening_action_digest job. Same send gate as the
    morning digest: SIGNAL_DIGEST_SEND default off, dry-run
    otherwise."""
    picks, exits, journal = load_evening_inputs(query, namespace,
                                                now=now)
    kind, message = build_evening_digest(
        picks, exits=exits, journal=journal, now=now, env=env,
        adaptive_picks=load_adaptive_picks(query),
        adaptive_positions=load_adaptive_positions(query))
    if send is None:
        send = digest_send_enabled(env)
    if not send:
        print(message)
        return {'status': 'dry_run', 'kind': kind, 'sent': False,
                'message': message}
    if sender is None:
        raise ValueError('digest_send_needs_sender')
    ok = bool(_call_sender(sender, message, kind))
    return {'status': 'sent' if ok else 'failed', 'kind': kind,
            'sent': ok, 'message': message}
