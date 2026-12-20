"""Full Support Agent on Render (brief: support agent on Render, Nov 2026).

Runs the box Support Agent's v3 production detector suite
(support_agent.run_v3_production_detectors) inside the Render
supervisor next to the worker, reading the paper book from Turso
(SELECT only) and writing hash-chained findings to the append-only
support_findings table.

How it differs from the box version:
- No box files: no engine.jsonl, no audit-*.jsonl, no local snapshot
  sqlite, no report files. Inputs are Turso tables only
  (paper_events, paper_decisions, paper_fills, paper_signals,
  paper_price_bands) plus the repo's config/policy files.
- No virtual-clock replay: one live pass per cycle over the current
  session day. The detectors are idempotent across passes (the box
  replay runs the same suite at five ticks a day and asserts zero
  duplicates), so a repeated cycle adds no duplicate findings.
- No box_metrics / dashboard_probe inputs (None): those detectors
  are skipped on Render.
- The support store and the trading store are the same Turso store
  (different tables); the box agent's _write_support_only guard still
  enforces that only support tables are ever written.
- Findings go to support_findings (hash-chained, append-only, with
  status transitions), NOT to support_monitor_findings (the
  monitor's flat table). The monitor stays the fast watchdog (5 min);
  the agent is the deep pass.
- Interval is 30 minutes by default (15 before the 30 Nov 2026 Turso
  read budget), not the box policy's 5 minutes:
  each agent cycle reads the session day's new events (DetectorReadCache) over Turso
  HTTP (the monitor's cycles are 5 bounded SELECTs), so the longer
  interval keeps the read load bounded. Override with
  SUPPORT_AGENT_INTERVAL_S (clamped to 300-3600).

Read-only on trading state: the only writes are INSERTs into the
support tables (support_findings, support_episodes,
support_checkpoints, support_detector_runs) plus CREATE TABLE IF NOT
EXISTS for those tables. Never INSERT, UPDATE or DELETE any trading
table (positions, fills, signals, decisions, ledger, ohlcv), never
place an order, never call a Fyers order endpoint. No box files are
read (no /workspace/... paths). No new dependency (stdlib + the
repo's support_agent module).

Env:
  SUPPORT_AGENT_ENABLED    '1' (default) to run, '0' to disable.
  SUPPORT_AGENT_INTERVAL_S seconds between cycles (default 1800),
    clamped to [300, 3600].

A cycle never stops the worker: each cycle is try/except, and it
backs off after errors, like the monitor.
"""
import json
import os
import threading
import time
from datetime import datetime, time as dt_time, timedelta
from zoneinfo import ZoneInfo

import i22_alert
import support_agent as sa
import support_monitor as sm

IST = ZoneInfo('Asia/Kolkata')

AGENT_ENABLED_ENV = 'SUPPORT_AGENT_ENABLED'
AGENT_INTERVAL_ENV = 'SUPPORT_AGENT_INTERVAL_S'
DEFAULT_INTERVAL_S = 1800  # Turso read budget (30 Nov 2026): was 900
MIN_INTERVAL_S = 300
MAX_INTERVAL_S = 3600
MAX_BACKOFF_MULTIPLIER = 6  # sleep at most interval * 6 after errors

# The agent window ends at 17:00 IST (not the monitor's close+10min)
# so the 16:35 EOD expectation in the v3 suite is evaluated.
AGENT_WINDOW_END = (17, 0)
# W53 JM-1: alert DELIVERY (not detectors/ops pass) stays open past
# 18:00 IST to 18:45 on weekdays, so the 18:15 evening action-sheet
# push and late sell/SEV1 alerts are not stranded until next morning.
DELIVERY_WINDOW_END = (18, 45)
SESSION_OPEN_MARGIN_MIN = 5  # agent starts 5 min before the open


def agent_enabled(env=None):
    """True unless SUPPORT_AGENT_ENABLED is exactly '0' (default on)."""
    env = os.environ if env is None else env
    return str(env.get(AGENT_ENABLED_ENV, '1')).strip() != '0'


def agent_interval_seconds(env=None):
    """Seconds between cycles (default 1800), clamped to [300, 3600]."""
    env = os.environ if env is None else env
    try:
        value = int(env.get(AGENT_INTERVAL_ENV, str(DEFAULT_INTERVAL_S)))
    except (TypeError, ValueError):
        return DEFAULT_INTERVAL_S
    return max(MIN_INTERVAL_S, min(MAX_INTERVAL_S, value))


def _alert_channel_fields():
    """WP-1 /health alert channel fields (names only, no secrets).

    alerts_configured False means no channel can send:
    alerts_status is 'degraded' instead of silently ok. The
    top-level /health status stays the supervisor's (existing
    supervisor tests require 'ok' with no alert env set, and an
    exact top-level key set), so the degraded signal lives here
    in the support_agent dict that /health already carries.
    """
    state = i22_alert.alert_channel_state()
    ntfy = i22_alert.last_delivery_status(channel='ntfy')
    return {'alerts_configured': state['configured'],
            'alert_channel': state['primary'],
            'alert_channels': state['channels'],
            'alerts_status': ('ok' if state['configured']
                              else 'degraded'),
            # W53 JM-1: last ntfy outcome (persisted rows are the
            # restart-proof record; this is the in-process mirror).
            'ntfy_last_delivery_status': ntfy['status'],
            'ntfy_last_delivery_at': ntfy['delivered_at'],
            'ntfy_last_delivery_error': ntfy['error']}


def default_state(enabled=True):
    """The /health support_agent dict when the agent never ran."""
    return {'enabled': bool(enabled), 'last_run_at': None,
            'last_findings_count': 0, 'findings_created_total': 0,
            'runs_total': 0, 'last_error': None,
            'last_session_day': None,
            'alerts_sent_total': 0, 'last_alert_at': None,
            'last_ops_pass_at': None, 'alerts_failed_total': 0,
            'last_alert_error': None, 'last_post_sync_pass_at': None,
            **_alert_channel_fields()}


def in_agent_window(config, now):
    """True inside the agent's active window on a trading day.

    The window is the calendar session widened at the start (5 minutes
    before the open, like the monitor) and extended to 17:00 IST at
    the end so the v3 suite's 16:35 EOD expectation is evaluated.
    Outside it (or on a non-trading day, or outside the verified
    calendar) the agent does not act.
    """
    window = sm.session_window_for(config, now.date())
    if not window:
        return False
    start = (datetime.combine(now.date(), window[0])
             - timedelta(minutes=SESSION_OPEN_MARGIN_MIN))
    end = datetime.combine(
        now.date(),
        dt_time(hour=AGENT_WINDOW_END[0], minute=AGENT_WINDOW_END[1]))
    aware_start = start.replace(tzinfo=IST)
    aware_end = end.replace(tzinfo=IST)
    return aware_start <= now < aware_end


def in_evening_delivery_window(now):
    """True weekdays 18:00-18:45 IST (W53 JM-1 delivery extension).

    Delivery only: the ops pass and v3 detectors keep their own
    windows. Covers the 18:15 evening_action_digest slot plus
    catch-up."""
    if now is None:
        return False
    local = now.astimezone(IST) if getattr(now, 'tzinfo', None) \
        else now.replace(tzinfo=IST)
    if local.weekday() >= 5:
        return False
    return dt_time(18, 0) <= local.time() < dt_time(
        *DELIVERY_WINDOW_END)


class TursoAdapter:
    """Adapts a Render store to the box Support Agent's db interface.

    The box agent only needs two methods: query(sql, args) returning
    a list of dicts, and batch(statements) applying a list of
    (sql, args) pairs. Both map directly onto the Render store's
    execute / execute_many. The box agent's _write_support_only guard
    runs before every batch, so only support tables can be written
    even though the trading store and the support store are the same
    Turso database here.
    """

    def __init__(self, store):
        self.store = store

    def query(self, sql, args=()):
        return self.store.execute(sql, args)

    def batch(self, statements):
        return self.store.execute_many(statements)

    def rows_read_total(self):
        # Delegate the store's rows_read counter so the ops pass can
        # measure its real read delta (read_budget.store_rows_read).
        total_fn = getattr(self.store, 'rows_read_total', None)
        return total_fn() if callable(total_fn) else None

    def rows_read_source(self):
        source_fn = getattr(self.store, 'rows_read_source', None)
        return (source_fn() if callable(source_fn)
                else 'store_has_no_read_counter')


def ensure_support_tables(adapter):
    """CREATE TABLE IF NOT EXISTS for the box agent's support tables.

    Idempotent: the tables already exist in Turso (created by the box
    agent); this only guarantees they exist before the first cycle.
    """
    sa.init(adapter, include_extended=True)
    return True


class Agent:
    """The agent runner: one detector pass per interval, own thread.

    Holds the mutable state (runs_total, findings counts, backoff)
    and the /health state dict. A cycle never raises: every failure
    is caught and recorded as last_error, and the next sleep backs
    off. The thread never touches the worker.
    """

    def __init__(self, store, namespace, config, now_fn=None,
                 state_fn=None, transport_fn=None,
                 health_snapshot_fn=None):
        self.store = store
        self.adapter = TursoAdapter(store)
        # Turso read budget: incremental trading-table reads across
        # cycles (same detector inputs, only appended rows re-read).
        self.read_cache = sa.DetectorReadCache()
        self.namespace = namespace
        self.config = config
        self.now_fn = now_fn or (lambda: datetime.now(IST))
        self.state_fn = state_fn
        # I22 delivery transport (brief 5 Dec 2026): None means the
        # real urllib transport; tests inject a fake. Never required
        # for the detector pass itself.
        self.transport_fn = transport_fn
        # Good Support Agent, Phase 1: the in-process /health snapshot
        # the ops pass reads (zero Turso reads). None means no ops
        # pass; on Render this is lambda: supervisor.last_snapshot.
        self.health_snapshot_fn = health_snapshot_fn
        self.enabled = agent_enabled()
        self.interval_s = agent_interval_seconds()
        self.runs_total = 0
        self.last_run_at = None
        self.last_findings_count = 0
        self.findings_created_total = 0
        self.last_error = None
        self.last_session_day = None
        self.alerts_sent_total = 0
        self.last_alert_at = None
        # Phase 1 /health counters: last ops pass, failed deliveries,
        # last delivery error. last_ops_pass_at is loaded from the
        # last support_detector_runs row on the first ops pass.
        self.alerts_failed_total = 0
        self.last_alert_error = None
        self._last_ops_pass_at = None
        self._ops_loaded = False
        self._ops_not_before = None
        self._ops_blocked_reported = set()
        # Phase 2 post-sync pass: last run (DB-backed, restart-proof)
        # and the retry gate after a budget stop.
        self._last_post_sync_pass_at = None
        self._postsync_loaded = False
        self._postsync_not_before = None
        self._backoff = 0
        self._tables_ensured = False

    def state(self):
        """The /health support_agent dict (replaced wholesale)."""
        return {'enabled': self.enabled,
                'last_run_at': (
                    self.last_run_at.isoformat()
                    if self.last_run_at is not None else None),
                'last_findings_count': self.last_findings_count,
                'findings_created_total': self.findings_created_total,
                'runs_total': self.runs_total,
                'last_error': self.last_error,
                'last_session_day': self.last_session_day,
                'alerts_sent_total': self.alerts_sent_total,
                'last_alert_at': (
                    self.last_alert_at.isoformat()
                    if self.last_alert_at is not None else None),
                'last_ops_pass_at': (
                    self._last_ops_pass_at.isoformat()
                    if self._last_ops_pass_at is not None else None),
                'alerts_failed_total': self.alerts_failed_total,
                'last_alert_error': self.last_alert_error,
                'last_post_sync_pass_at': (
                    self._last_post_sync_pass_at.isoformat()
                    if self._last_post_sync_pass_at is not None
                    else None),
                **_alert_channel_fields()}

    def _publish(self):
        if self.state_fn is not None:
            try:
                self.state_fn(self.state())
            except Exception:
                pass

    def _deliver_findings(self, findings, session_day, now):
        """Deliver I22 alerts for a findings list (one cycle batch).

        WP-1: the whole batch (today + yesterday, OPEN + RESOLVED)
        is handed to i22_alert in one call each, so a batch of due
        findings goes out as one aggregated, paced message per
        channel instead of one POST per finding. Returns
        (delivered_count, error_or_None); a delivered finding is
        marked notified append-only (evidence row), and every failed
        delivery is counted in alerts_failed_total with the last
        redacted error in last_alert_error.
        """
        try:
            results = i22_alert.deliver_open_findings(
                self.adapter, self.namespace, session_day, findings,
                transport=self.transport_fn, now=now)
            resolved = i22_alert.deliver_resolved_findings(
                self.adapter, self.namespace, session_day, findings,
                transport=self.transport_fn, now=now)
            results = results + resolved
        except Exception:
            return 0, 'i22_alert_error'
        delivered = 0
        failed = 0
        last_error = None
        for res in results:
            if res.get('status') == 'failed':
                failed += 1
                if res.get('error'):
                    last_error = res.get('error')
            if not res.get('delivered'):
                continue
            delivered += 1
            try:
                sa.update_finding_evidence(
                    self.adapter, self.namespace, res['finding_id'],
                    {'i22_notified_at': res.get('delivered_at'),
                     'i22_channel': res.get('channel'),
                     'i22_dedupe_key': res.get('dedupe_key')},
                    recorded_at=(now.isoformat()
                                 if hasattr(now, 'isoformat') else None))
            except Exception:
                pass
        if failed:
            self.alerts_failed_total += failed
            self.last_alert_error = last_error
        return delivered, ('i22_alert_error' if failed else None)

    def _deliver_open_findings(self, session_day, now):
        """Deliver I22 alerts for OPEN SEV1/SEV2 findings (brief 5 Dec).

        Uses sa.current_findings, so a finding created in an earlier
        cycle is still delivered in this one. Delivery is a separate
        step from detection: observation_only stays True, and a
        delivery failure never stops the cycle. Returns
        (delivered_count, error_or_None).
        """
        try:
            findings = sa.current_findings(
                self.adapter, self.namespace, session_day)
        except Exception:
            return 0, 'i22_alert_error'
        return self._deliver_findings(findings, session_day, now)

    @staticmethod
    def _delivery_days(day):
        """Today and yesterday: yesterday catches 17:00-18:00 and
        holiday findings, whose session day never gets an in-window
        delivery of its own."""
        days = [day]
        try:
            prev = (datetime.fromisoformat(str(day)).date()
                    - timedelta(days=1)).isoformat()
        except ValueError:
            prev = None
        if prev:
            days.append(prev)
        return days

    def _deliver_sell_alerts(self, session_day, now):
        """WP-1 sell messages for recorded/pending paper exits.

        One aggregated "consider selling" message per cycle, once
        per exit, never repeated (position_alerts). Message only,
        no orders. Returns (delivered_count, error_or_None); a
        failure is counted like a finding delivery failure but
        never stops the cycle.
        """
        try:
            import position_alerts
            results = position_alerts.deliver_sell_alerts(
                self.adapter, self.namespace, session_day,
                transport=self.transport_fn, now=now)
        except Exception:
            return 0, 'sell_alert_error'
        delivered = sum(1 for r in results if r.get('delivered'))
        failed = [r for r in results if r.get('status') == 'failed']
        if failed:
            self.alerts_failed_total += len(failed)
            for res in failed:
                if res.get('error'):
                    self.last_alert_error = res['error']
        return delivered, ('sell_alert_error' if failed else None)

    def _deliver_for_days(self, now, days):
        """Deliver open SEV1/SEV2 findings for each day in `days`.

        WP-1: findings for all days are gathered first and
        delivered as one cycle batch (one aggregated message per
        channel), then sell messages for paper exits go out in the
        same cycle. Returns (delivered_count, error_or_None) and
        updates alerts_sent_total / last_alert_at. Delivery is
        deduped (table + process memory), so delivering a day twice
        is a no-op; a still-open finding is only re-sent as a
        reminder after its interval (SEV1 2 h, SEV2 4 h).
        """
        findings = []
        seen = set()
        error = None
        for day in days:
            try:
                day_findings = sa.current_findings(
                    self.adapter, self.namespace, day)
            except Exception:
                error = 'i22_alert_error'
                continue
            for finding in day_findings:
                finding_id = finding.get('finding_id')
                if finding_id in seen:
                    continue
                seen.add(finding_id)
                findings.append(finding)
        delivered_total, delivery_error = self._deliver_findings(
            findings, days[0], now)
        if delivery_error:
            error = delivery_error
        sell_delivered, sell_error = self._deliver_sell_alerts(
            days[0], now)
        delivered_total += sell_delivered
        if sell_error and error is None:
            error = sell_error
        if delivered_total:
            self.alerts_sent_total += delivered_total
            self.last_alert_at = now
        return delivered_total, error

    def _maybe_run_ops_pass(self, now=None):
        """Run the Phase 1 ops pass when due (15 min, weekdays 07:45-18:00).

        Due-gated, so it is cheap to call from every cycle and from
        the sleep loop. Returns the pass result dict, or None when the
        pass did not run. Never raises. A pass that stopped early on
        the read budget does not advance last_ops_pass_at (its
        staleness is the Rule C signal) and is not retried for one
        interval.
        """
        if not self.enabled or self.health_snapshot_fn is None:
            return None
        now = now or self.now_fn()
        if not sa.in_ops_pass_window(now):
            return None
        if not self._ops_loaded:
            self._ops_loaded = True
            try:
                stored = sa.last_ops_pass_at(self.adapter, self.namespace)
                if stored:
                    parsed = datetime.fromisoformat(str(stored))
                    if getattr(parsed, 'tzinfo', None) is None:
                        parsed = parsed.replace(tzinfo=IST)
                    self._last_ops_pass_at = parsed
            except Exception:
                pass
        last = self._last_ops_pass_at
        if (last is not None
                and now - last < timedelta(seconds=sa.OPS_PASS_INTERVAL_S)):
            return None
        if self._ops_not_before is not None and now < self._ops_not_before:
            return None
        try:
            snapshot = self.health_snapshot_fn()
        except Exception:
            return None
        if not isinstance(snapshot, dict):
            return None
        if not self._tables_ensured:
            try:
                ensure_support_tables(self.adapter)
                self._tables_ensured = True
            except Exception:
                return None
        try:
            result = sa.run_ops_pass(self.adapter, self.namespace,
                                     snapshot, self.config, now=now)
        except Exception:
            self._ops_not_before = (
                now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
            return None
        if result.get('ran'):
            error = str(result.get('error') or '')
            if 'ops_read_budget_exceeded' in error:
                self._ops_not_before = (
                    now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
            else:
                self._last_ops_pass_at = now
        else:
            self._ops_not_before = (
                now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
        self._publish()
        return result

    def _maybe_run_post_sync_pass(self, now=None):
        """Run the Phase 2 post-sync pass when due (once a day after
        18:10 IST on a trading day).

        Due-gated on the DB-backed last run time, so a restart never
        re-runs the day's pass. Returns the pass result dict, or None
        when the pass did not run. Never raises. A pass that stopped
        early on the read budget does not advance
        last_post_sync_pass_at and is retried after one ops interval.
        """
        if not self.enabled:
            return None
        now = now or self.now_fn()
        if not sa.in_post_sync_window(now, self.config):
            return None
        if not self._postsync_loaded:
            self._postsync_loaded = True
            try:
                stored = sa.last_post_sync_pass_at(self.adapter,
                                                   self.namespace)
                if stored:
                    parsed = datetime.fromisoformat(str(stored))
                    if getattr(parsed, 'tzinfo', None) is None:
                        parsed = parsed.replace(tzinfo=IST)
                    self._last_post_sync_pass_at = parsed
            except Exception:
                pass
        if (self._postsync_not_before is not None
                and now < self._postsync_not_before):
            return None
        last = self._last_post_sync_pass_at
        if (last is not None
                and last.astimezone(IST).date()
                >= now.astimezone(IST).date()):
            return None
        if not self._tables_ensured:
            try:
                ensure_support_tables(self.adapter)
                self._tables_ensured = True
            except Exception:
                return None
        try:
            result = sa.run_post_sync_pass(self.adapter, self.namespace,
                                           self.config, now=now)
        except Exception:
            self._postsync_not_before = (
                now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
            return None
        if result.get('ran'):
            error = str(result.get('error') or '')
            if 'post_sync_read_budget_exceeded' in error:
                self._postsync_not_before = (
                    now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
            else:
                self._last_post_sync_pass_at = now
        else:
            self._postsync_not_before = (
                now + timedelta(seconds=sa.OPS_PASS_INTERVAL_S))
        self._publish()
        return result

    def _report_turso_read_blocked(self, ex, now):
        """Record a SEV1 turso_read_blocked finding from a cycle error.

        Best effort and in-memory deduped per session day: a quota
        error that fails every cycle must not mint a finding (and an
        alert) every 30 minutes. Only exception text matching a
        Turso block signal produces a finding.

        Fix round 1, gap 2: the alert is sent FIRST, from the
        in-memory finding, before any database write. The old path
        only recorded the finding; delivery then re-read it from the
        database (current_findings) — the very database that is
        blocked — so the alert could never go out. Sending first
        uses the same send-before-write order as
        i22_alert.send_alert, so the alert goes out even when Turso
        is down; the finding row and the delivery row are best
        effort afterwards.
        """
        try:
            session_day = (now.date().isoformat()
                           if now is not None else '')
            finding = sa.detect_turso_read_blocked(
                '%s: %s' % (type(ex).__name__, ex), session_day)
            if finding is None:
                return
            if finding['correlation_id'] in self._ops_blocked_reported:
                return
            stamp = (now.isoformat()
                     if hasattr(now, 'isoformat') else None)
            # Send from memory first: no DB read or write is needed
            # to send, and the DB is the thing that is blocked. The
            # finding_id is the same hash append_finding will use
            # (detector + correlation_id + first_event_at), so the
            # delivery row lines up with the finding row.
            alert_finding = dict(finding)
            alert_finding['session_day'] = session_day
            alert_finding['finding_id'] = sa.finding_id(
                finding['detector'], finding['correlation_id'], stamp)
            sent = False
            result = {'status': 'failed', 'delivered': False,
                      'error': 'send_error'}
            try:
                import i22_alert
                result = i22_alert.send_alert(
                    self.adapter, self.namespace, alert_finding,
                    transport=self.transport_fn, now=now)
            except Exception:
                pass
            if result.get('delivered'):
                sent = True
                self.alerts_sent_total += 1
                self.last_alert_at = now
            elif result.get('status') == 'failed':
                self.alerts_failed_total += 1
                self.last_alert_error = result.get('error')
            self._ops_blocked_reported.add(finding['correlation_id'])
            if not self._tables_ensured:
                try:
                    ensure_support_tables(self.adapter)
                    self._tables_ensured = True
                except Exception:
                    return
            created = sa.append_finding(
                self.adapter, self.namespace, finding['detector'],
                finding['correlation_id'], stamp, session_day,
                severity='SEV1', status='OPEN',
                details=finding['details'], observation_only=True,
                notified=False, recorded_at=stamp)
            if sent:
                # Mark the finding notified, as the normal delivery
                # path does; best effort (the DB may still be down).
                try:
                    sa.update_finding_evidence(
                        self.adapter, self.namespace,
                        created['finding_id'],
                        {'i22_notified_at': stamp,
                         'i22_channel': result.get('channel'),
                         'i22_dedupe_key': result.get('dedupe_key')},
                        recorded_at=stamp)
                except Exception:
                    pass
        except Exception:
            pass

    def cycle(self, now=None):
        """Run one detector pass. Returns the state dict. Never raises."""
        if not self.enabled:
            return self.state()
        now = now or self.now_fn()
        # Phase 1 ops pass: runs on its own window (weekdays 07:45-18:00)
        # even when the v3 agent window is closed, and before the v3
        # pass so its findings are delivered in this cycle.
        self._maybe_run_ops_pass(now)
        # Phase 2 post-sync pass: once a day after 18:10 IST, on its
        # own window and budget, also before the v3 pass.
        self._maybe_run_post_sync_pass(now)
        try:
            if not in_agent_window(self.config, now):
                # Fix round 1, gap 1: findings raised outside the
                # agent window (the ops pass runs weekdays 07:45-
                # 18:00) were recorded but never sent, because
                # delivery only ran inside the window. Deliver them
                # here too, for today and yesterday (yesterday
                # catches 17:00-18:00 and holiday findings), while
                # the ops pass is in its window and the support
                # tables exist. The v3 suite still does not run
                # outside its window (runs_total is untouched), and
                # nothing is delivered at night (before 07:45 or
                # after 18:45; W53 JM-1 extends delivery past
                # 18:00 for the 18:15 evening push).
                if (sa.in_ops_pass_window(now)
                        or in_evening_delivery_window(now)) \
                        and self._tables_ensured:
                    _delivered, delivery_error = self._deliver_for_days(
                        now, self._delivery_days(now.date().isoformat()))
                    self.last_error = delivery_error
                return self.state()
            if not self._tables_ensured:
                try:
                    ensure_support_tables(self.adapter)
                    self._tables_ensured = True
                except Exception as ex:
                    self.last_error = type(ex).__name__
                    self._backoff += 1
                    self._publish()
                    return self.state()
            session_day = now.date().isoformat()
            out = sa.run_v3_production_detectors(
                self.adapter, self.namespace, session_day,
                now_at=now.isoformat(), trading_db=self.adapter,
                observation_only=True, read_cache=self.read_cache)
            results = out.get('results') or []
            created = sum(1 for r in results if r.get('created'))
            self.runs_total += 1
            self.last_run_at = now
            self.last_findings_count = len(results)
            self.findings_created_total += created
            self.last_session_day = session_day
            # I22 delivery (brief 5 Dec 2026): SEV1/SEV2 OPEN findings
            # are alerted in the same cycle, with persistent dedupe in
            # support_alert_deliveries. Unconfigured channel means no
            # alert and no error; a delivery failure is recorded in
            # last_error but never stops the worker or the agent.
            # Today and yesterday: yesterday catches 17:00-18:00 and
            # holiday findings (fix round 1, gap 1).
            delivered, delivery_error = self._deliver_for_days(
                now, self._delivery_days(session_day))
            self.last_error = delivery_error
            self._backoff = 0
        except Exception as ex:
            self.last_error = type(ex).__name__
            self._backoff += 1
            # Phase 1: a Turso read blocked by quota is a SEV1
            # finding, raised from the exception text.
            self._report_turso_read_blocked(ex, now)
        self._publish()
        return self.state()

    def serve_forever(self, stop_fn, sleep_fn=None):
        """Thread loop: cycle, then sleep the interval in 1 s slices.

        The 1 s slices honour the stop flag promptly (SIGTERM), like
        the supervisor's main loop. After an error the sleep backs
        off (interval x 2**failures, capped at interval x 6).
        """
        if sleep_fn is None:
            sleep_fn = time.sleep
        while not stop_fn():
            self.cycle()
            if stop_fn():
                break
            mult = min(2 ** self._backoff, MAX_BACKOFF_MULTIPLIER)
            total = self.interval_s * mult
            for second in range(total):
                if stop_fn():
                    break
                sleep_fn(1)
                # Phase 1: the ops pass runs every 15 min between
                # cycles, so a snapshot-only problem is caught even
                # when the next v3 cycle is 30 min away. Due-gated,
                # so this is a no-op when the pass is not due.
                if (second + 1) % 60 == 0:
                    self._maybe_run_ops_pass()
                    # Phase 2: the post-sync pass is due-gated once
                    # a day after 18:10, so this is a no-op until then.
                    self._maybe_run_post_sync_pass()


def start_agent_thread(store, namespace, config, state_fn, stop_fn,
                       health_snapshot_fn=None):
    """Start the agent in a daemon thread; returns (Agent, Thread)
    or (None, None) when disabled. The caller owns `stop_fn`.
    `health_snapshot_fn` is the in-process /health snapshot getter
    (Phase 1 ops pass); None means no ops pass."""
    if not agent_enabled():
        return None, None
    agent = Agent(store, namespace, config, state_fn=state_fn,
                  health_snapshot_fn=health_snapshot_fn)
    thread = threading.Thread(
        target=agent.serve_forever, args=(stop_fn,), daemon=True)
    thread.start()
    return agent, thread
