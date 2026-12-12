"""Turso rows-read meter for the Render supervisor (fix/turso-read-budget).

The supervisor process's store counts what it reads:

* rows read as reported by Turso itself: every Hrana execute result
  carries `rows_read` (the number Turso bills), summed by
  TursoHttpStore.rows_read_total() -> source 'turso_response_rows_read';
* when the responses carry no rows_read (an older server, or a local
  SqliteStore in tests/dry-run) the counter falls back to the number of
  read statements dispatched -> source 'query_count_proxy' (a lower
  bound on rows, not rows).

ReadMeter turns that process-lifetime counter into an IST-day total that
survives restarts (persisted in paper_runtime_kv, one small upsert per
/health refresh) and writes one WARN event per day to paper_events when
the day passes RENDER_TURSO_ROWS_READ_WARN (default 8,000,000 rows,
about half of the free plan's 500M/month spread over 31 days).

Scope: the supervisor process only (health refresh, scheduler, lease,
support monitor and agent threads share its store). Engine child
processes (worker, scan, eod...) read through db.mjs/@libsql/client,
which does not expose rows_read; they are not in this number.
"""
import json
import os
import uuid
from datetime import datetime, timezone
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')
WARN_ENV = 'RENDER_TURSO_ROWS_READ_WARN'
DEFAULT_WARN_ROWS = 8_000_000
EVENT_TYPE = 'turso_read_budget_exceeded'
KV_KEY_PREFIX = 'turso_rows_read:'
EVENT_COLUMNS = ('namespace', 'event_id', 'run_id', 'session_day',
                 'source_at', 'recorded_at', 'event_type', 'severity',
                 'outcome', 'data_json')


def warn_rows(env=None):
    env = os.environ if env is None else env
    try:
        return max(1, int(env.get(WARN_ENV, str(DEFAULT_WARN_ROWS))))
    except (TypeError, ValueError):
        return DEFAULT_WARN_ROWS


def store_rows_read(store):
    """(total, source) for the store since the process started, or
    (None, reason) when the store has no counter."""
    total_fn = getattr(store, 'rows_read_total', None)
    source_fn = getattr(store, 'rows_read_source', None)
    if callable(total_fn) and callable(source_fn):
        return int(total_fn()), str(source_fn())
    read_count = getattr(store, 'read_count', None)
    if callable(read_count):
        return int(read_count()), 'query_count_proxy'
    return None, 'store_has_no_read_counter'


class ReadMeter:
    """IST-day rows-read total for one supervisor process."""

    def __init__(self, store, namespace, warn_rows=None):
        self.store = store
        self.namespace = namespace
        self.warn_rows = warn_rows if warn_rows is not None else globals()['warn_rows']()
        self._last_total = 0      # the process counter starts at zero
        self._day = None
        self._today = 0
        self._warned = False
        self._loaded = False

    def _kv_key(self, day):
        return KV_KEY_PREFIX + day

    def _load(self, day):
        """Today's persisted total (from before a restart)."""
        try:
            rows = self.store.execute(
                'SELECT value FROM paper_runtime_kv WHERE scope=? AND key=?',
                (self.namespace, self._kv_key(day)))
        except Exception:
            rows = []
        if rows:
            try:
                value = json.loads(rows[0].get('value') or '{}')
                return int(value.get('rows_read') or 0), bool(value.get('warned'))
            except Exception:
                return 0, False
        return 0, False

    def _save(self, day, source, now):
        value = json.dumps({'rows_read': self._today, 'source': source,
                            'warned': self._warned,
                            'scope': 'render_supervisor_process'},
                           sort_keys=True)
        self.store.execute(
            'INSERT INTO paper_runtime_kv(scope, key, value, updated_at)'
            ' VALUES(?,?,?,?) ON CONFLICT(scope, key) DO UPDATE SET'
            ' value=excluded.value, updated_at=excluded.updated_at',
            (self.namespace, self._kv_key(day), value,
             now.astimezone(timezone.utc).isoformat()))

    def _warn(self, day, source, now):
        at = now.astimezone(timezone.utc).isoformat()
        data = {'rows_read_today': self._today, 'warn_rows': self.warn_rows,
                'source': source, 'scope': 'render_supervisor_process',
                'action': 'Check docs/turso-read-budget.md; Turso bills rows read.'}
        row = (self.namespace, uuid.uuid4().hex, 'render_read_meter', day,
               at, at, EVENT_TYPE, 'WARN', 'over_budget',
               json.dumps(data, sort_keys=True, separators=(',', ':')))
        self.store.execute(
            'INSERT OR IGNORE INTO paper_events(%s) VALUES(%s)'
            % (','.join(EVENT_COLUMNS), ','.join('?' * len(EVENT_COLUMNS))),
            row)
        print(json.dumps({'event': EVENT_TYPE, 'severity': 'WARN',
                          'namespace': self.namespace, 'day': day,
                          'rows_read_today': self._today,
                          'warn_rows': self.warn_rows, 'source': source}),
              flush=True)

    def sample(self, now=None, persist=True):
        """Fold the counter into today's total; persist; WARN once.

        Returns the /health `store_rows_read` dict. Never raises for a
        store write failure (the in-memory total stands). persist=False
        (a supervisor that does not hold the runner lease) keeps the
        total in memory only and never writes the store."""
        now = (now or datetime.now(IST)).astimezone(IST)
        day = now.date().isoformat()
        total, source = store_rows_read(self.store)
        if total is None:
            return {'day': day, 'rows_read_today': None, 'rows_read_source': None,
                    'reason': source, 'warn_rows': self.warn_rows,
                    'over_budget': None, 'scope': 'render_supervisor_process'}
        delta = max(0, total - self._last_total)
        self._last_total = total
        if self._day != day:
            persisted, warned = self._load(day) if persist else (0, False)
            self._day, self._today, self._warned = day, persisted, warned
        self._today += delta
        over = self._today > self.warn_rows
        if persist:
            try:
                if over and not self._warned:
                    self._warn(day, source, now)
                    self._warned = True
                self._save(day, source, now)
            except Exception:
                pass
        return {'day': day, 'rows_read_today': self._today,
                'rows_read_source': source, 'warn_rows': self.warn_rows,
                'over_budget': over, 'scope': 'render_supervisor_process'}


# ---------------------------------------------------------------------------
# Ops-pass read budget (Good Support Agent, Phase 1).
#
# The 15-minute ops pass (support_agent.run_ops_pass) evaluates its
# detectors against the in-process /health snapshot, so its detection
# reads are normally zero. The cap below bounds the pass's DETECTION
# reads only: a detector that needs a Turso query charges one
# statement per query and the rows it returns. Finding recording
# (append_finding's internal reads) is the agent's standard write
# path and is not charged, so a pass that finds several problems is
# never cut short by its own recording. A detector that charges past
# either cap raises OpsPassBudgetExceeded and the pass stops; the
# findings already recorded stand and the error is stored on the
# pass's support_detector_runs row.
# ---------------------------------------------------------------------------

OPS_PASS_MAX_ROWS = 300
OPS_PASS_MAX_STATEMENTS = 5


class OpsPassBudgetExceeded(RuntimeError):
    """A detector charged more than the ops pass may read."""


class OpsPassBudget:
    """Counts one ops pass's detection reads (statements, rows)."""

    def __init__(self, max_rows=OPS_PASS_MAX_ROWS,
                 max_statements=OPS_PASS_MAX_STATEMENTS):
        self.max_rows = max_rows
        self.max_statements = max_statements
        self.statements = 0
        self.rows = 0

    def charge(self, rows=0):
        """Charge one detection statement returning `rows` rows."""
        self.statements += 1
        self.rows += int(rows)
        if self.statements > self.max_statements:
            raise OpsPassBudgetExceeded(
                f'ops_read_budget_exceeded:statements={self.statements}'
                f'>max={self.max_statements}')
        if self.rows > self.max_rows:
            raise OpsPassBudgetExceeded(
                f'ops_read_budget_exceeded:rows={self.rows}'
                f'>max={self.max_rows}')

    def summary(self):
        return {'statements': self.statements, 'rows': self.rows,
                'max_statements': self.max_statements,
                'max_rows': self.max_rows}


# ---------------------------------------------------------------------------
# Once-a-day post-sync pass read budget (Good Support Agent, Phase 2).
#
# The post-sync pass (support_agent.run_post_sync_pass) runs once a
# day after 17:50 IST and checks the bhavcopy archive and the daily
# bars. Its detectors need more than the 300-row ops-pass cap (one
# daily-bars date scans ~692 rows), so it has its own cap: 3,000
# rows, 10 statements. The rows charged are the rows a statement
# scans (a COUNT(*) over one date charges the date's row count), so
# the cap bounds what Turso bills, not just what is returned.
# ---------------------------------------------------------------------------

POST_SYNC_MAX_ROWS = 3000
POST_SYNC_MAX_STATEMENTS = 10


class PostSyncBudgetExceeded(RuntimeError):
    """A detector charged more than the post-sync pass may read."""


class PostSyncBudget(OpsPassBudget):
    """Counts one post-sync pass's detection reads (statements, rows)."""

    def __init__(self, max_rows=POST_SYNC_MAX_ROWS,
                 max_statements=POST_SYNC_MAX_STATEMENTS):
        super().__init__(max_rows=max_rows, max_statements=max_statements)

    def charge(self, rows=0):
        """Charge one detection statement scanning `rows` rows."""
        self.statements += 1
        self.rows += int(rows)
        if self.statements > self.max_statements:
            raise PostSyncBudgetExceeded(
                f'post_sync_read_budget_exceeded:statements='
                f'{self.statements}>max={self.max_statements}')
        if self.rows > self.max_rows:
            raise PostSyncBudgetExceeded(
                f'post_sync_read_budget_exceeded:rows={self.rows}'
                f'>max={self.max_rows}')
