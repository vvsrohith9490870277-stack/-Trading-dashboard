"""Turso read budget: additive indexes (B27 read-burn fix, 2 Jan 2027).

Turso bills every row a statement scans, so the hot reads of the big
append-only tables must be index seeks. Every index here is
CREATE INDEX IF NOT EXISTS (additive, never alters a table) and is
also listed in schema.sql (engine init) or render_schema.sql (render
tables), so a fresh database gets them from either path — except
daily_ohlcv_symbol_trade_date_idx, whose table neither schema file
creates (daily_ohlcv comes from the sync/cutover path). Listing it
in either file would break fresh-DB boot/init (CREATE INDEX on a
missing table raises, and both schema files run as one batch); its
only creation path is ensure_read_indexes() via render_state.migrate(),
retried on every supervisor boot.

B27 (DB2 read burn, Dec 27-28M rows/day against a 500M/month free
quota): the daily_ohlcv index was probably never built on DB2 —
building it scans ~430K rows, which cannot finish inside the store's
default 10 s HTTP timeout, and ensure_read_indexes() swallowed the
failure silently, so every scan bar-snapshot chunk (63 chunks of 11
symbols) scanned the whole table (~27M rows per scan build). The
qualifier-states index sat in GATE_G3_DEFERRED_INDEXES and was never
created, so exit-plan walked ~150K qualifier rows in reverse per
dashboard call. Fixes here:

- DDL runs with a 60 s timeout (DDL_TIMEOUT_SECONDS) and one bounded
  retry, instead of the store's 10 s default. ensure runs inside
  render_app.main() migrate(), before the HTTP server starts, so the
  whole ensure is capped by ENSURE_TOTAL_BUDGET_SECONDS (120 s,
  monotonic): 15 indexes x 2 attempts x 60 s could otherwise stall
  boot (and /health) for up to 1800 s. When the budget is spent the
  remaining indexes are skipped with reason 'budget_exhausted' and
  boot continues degraded; they are retried on the next boot. Only
  timeout/connection failures are retried, never a fast SQL error.
- A skipped index is logged by name + error class only (never the
  error message, which could echo a connection string) and kept in
  last_ensure_result() for /health (indexes_ok / indexes_skipped),
  instead of being swallowed.
- The qualifier index moved into READ_BUDGET_INDEXES (Gate G3 opened
  by VVS's B27 approval; building it is a one-time ~150K-row scan).
- paper_events_ns_recorded_idx (namespace, recorded_at, event_id)
  added for support_agent.consume_checkpoint, which otherwise walks
  every event of the namespace (~400K) and sorts, every cycle.

Building an index on an existing table reads that table once and
writes one index row per table row; CREATE INDEX IF NOT EXISTS on an
index that already exists is a metadata check only, so re-running
ensure on every boot is idempotent and cheap once built.
"""
import inspect
import sys
import time

# Ceiling for one CREATE INDEX statement. Building the daily_ohlcv
# index scans ~430K rows on Turso; the store's 10 s default timeout
# is what silently prevented it from ever being built (B27 cause 1).
DDL_TIMEOUT_SECONDS = 60
# One bounded retry per index (2 attempts total) for a transient
# timeout/transport failure. A missing table is deterministic and is
# never retried.
DDL_ATTEMPTS = 2
# Total wall-clock budget for one ensure_read_indexes() call. migrate()
# runs before the HTTP server binds (render_app.main), so without a
# total cap a slow store stalls boot for len(indexes) x attempts x
# per-statement timeout. Each statement's timeout is also clamped to
# the budget remaining, so the last statement cannot overrun it.
ENSURE_TOTAL_BUDGET_SECONDS = 120

READ_BUDGET_INDEXES = (
    # dashboard (server/data.mjs, server/ledger-read.mjs)
    ('paper_runs_ns_at_idx',
     'CREATE INDEX IF NOT EXISTS paper_runs_ns_at_idx'
     ' ON paper_runs(namespace,at,id)'),
    ('paper_runs_ns_kind_at_idx',
     'CREATE INDEX IF NOT EXISTS paper_runs_ns_kind_at_idx'
     ' ON paper_runs(namespace,kind,at,id)'),
    ('paper_quote_audit_ns_observed_idx',
     'CREATE INDEX IF NOT EXISTS paper_quote_audit_ns_observed_idx'
     ' ON paper_quote_audit(namespace,observed_at,id)'),
    ('paper_quote_audit_ns_accepted_idx',
     'CREATE INDEX IF NOT EXISTS paper_quote_audit_ns_accepted_idx'
     ' ON paper_quote_audit(namespace,accepted,observed_at,id)'),
    ('paper_quote_audit_ns_symbol_idx',
     'CREATE INDEX IF NOT EXISTS paper_quote_audit_ns_symbol_idx'
     ' ON paper_quote_audit(namespace,symbol,accepted,id)'),
    # toppicks-performance view (server/ledger-read.mjs): filled signals
    # of a strategy and bar date, so the read is a seek on
    # (namespace,bar_date) instead of a scan of paper_signals.
    ('paper_signals_ns_bar_idx',
     'CREATE INDEX IF NOT EXISTS paper_signals_ns_bar_idx'
     ' ON paper_signals(namespace,bar_date,strategy)'),
    # /health last good quote batch (render_health.LAST_QUOTE_SQL)
    ('paper_events_type_idx',
     'CREATE INDEX IF NOT EXISTS paper_events_type_idx'
     ' ON paper_events(namespace,event_type,recorded_at)'),
    # support agent consume_checkpoint (support_agent.py): events after
    # the stored (recorded_at,event_id) checkpoint, in that order.
    # Without it the query walks every event of the namespace on
    # paper_events_type_idx (namespace only) and sorts (~400K rows).
    ('paper_events_ns_recorded_idx',
     'CREATE INDEX IF NOT EXISTS paper_events_ns_recorded_idx'
     ' ON paper_events(namespace,recorded_at,event_id)'),
    # scheduler / breakers / catch-up (render_jobs, render_full_schedule)
    ('paper_job_runs_day_idx',
     'CREATE INDEX IF NOT EXISTS paper_job_runs_day_idx'
     ' ON paper_job_runs(namespace,session_day)'),
    ('render_job_runs_day_idx',
     'CREATE INDEX IF NOT EXISTS render_job_runs_day_idx'
     ' ON render_job_runs(namespace,trade_date)'),
    # support agent price bands by day
    ('paper_price_bands_date_idx',
     'CREATE INDEX IF NOT EXISTS paper_price_bands_date_idx'
     ' ON paper_price_bands(trade_date)'),
    # support monitor / agent day reads of decisions
    ('paper_decisions_recorded_idx',
     'CREATE INDEX IF NOT EXISTS paper_decisions_recorded_idx'
     ' ON paper_decisions(namespace,recorded_at)'),
    ('paper_decisions_signal_idx',
     'CREATE INDEX IF NOT EXISTS paper_decisions_signal_idx'
     ' ON paper_decisions(namespace,signal_id,decision_type)'),
    # exit-plan latest qualifier state per held (strategy, symbol)
    # (server/exit-plan.mjs loadExitInputs): one
    # ORDER BY bar_date DESC LIMIT 1 seek per pair on this index.
    # B27: moved out of GATE_G3_DEFERRED_INDEXES — never creating it
    # left a ~150K-row reverse walk of the qualifier PK per call.
    ('paper_qualifier_states_ns_strategy_symbol_bar_idx',
     'CREATE INDEX IF NOT EXISTS paper_qualifier_states_ns_strategy_symbol_bar_idx ON paper_qualifier_states(namespace,strategy,symbol,bar_date)'),
    # daily_ohlcv history reads (fix/turso-read-quota-daily-ohlcv):
    # the table's PK is (trade_date, symbol), so the batched
    # symbol-IN history query (engine.read_history / bar_snapshot
    # build, 63 chunks of 11 symbols) and the symbol-first lookups
    # scan the whole ~430K-row table per chunk. This index turns
    # them into per-symbol seeks.
    ('daily_ohlcv_symbol_trade_date_idx',
     'CREATE INDEX IF NOT EXISTS daily_ohlcv_symbol_trade_date_idx'
     ' ON daily_ohlcv(symbol, trade_date)'),
)


# Gate G3 was opened by VVS's B27 approval (2 Jan 2027): the one
# deferred index (qualifier states) is now in READ_BUDGET_INDEXES
# above and ensured at boot like the rest. The empty tuple stays so
# existing imports keep working; nothing may be added here without a
# new gate decision.
GATE_G3_DEFERRED_INDEXES = ()

# Result of the most recent ensure_read_indexes() in this process, for
# /health. None until the first ensure runs (indexes_ok is then null
# in /health: unknown, never a made-up true).
_LAST_RESULT = None


def last_ensure_result():
    """Copy of the last ensure result, or None if it never ran here."""
    if _LAST_RESULT is None:
        return None
    return {'created_or_present': list(_LAST_RESULT['created_or_present']),
            'skipped': dict(_LAST_RESULT['skipped'])}


def _execute_ddl(store, sql, timeout):
    """One DDL statement with the DDL timeout when the store supports
    a per-call timeout (TursoHttpStore/SqliteStore do); duck-typed
    stores without the parameter are called the old way."""
    execute = store.execute
    try:
        params = inspect.signature(execute).parameters
    except (TypeError, ValueError):
        params = {}
    if 'timeout' in params or any(
            p.kind is inspect.Parameter.VAR_KEYWORD
            for p in params.values()):
        return execute(sql, timeout=timeout)
    return execute(sql)


def _is_retryable(ex):
    """True only for timeout/connection failures. A fast SQL error
    (missing table, syntax, constraint, Turso 'turso_error:...') is
    deterministic: retrying it only burns boot budget."""
    if isinstance(ex, (TimeoutError, ConnectionError)):
        return True
    name = type(ex).__name__.lower()
    if 'timeout' in name or 'connection' in name:
        return True
    msg = str(ex)
    # TursoHttpStore wraps transport failures; 502/503/504 are
    # gateway/connection-class, other statuses and turso_error are not.
    return (msg.startswith('turso_http_transport_failed')
            or msg in ('turso_http_status_502', 'turso_http_status_503',
                       'turso_http_status_504'))


def ensure_read_indexes(store, timeout=DDL_TIMEOUT_SECONDS,
                        budget=ENSURE_TOTAL_BUDGET_SECONDS,
                        clock=time.monotonic):
    """Create every read-budget index; never raises, never stalls boot.

    Total time is capped at `budget` seconds on a monotonic clock:
    each statement gets min(timeout, budget remaining), a retry is
    only attempted for a timeout/connection failure while budget
    remains, and once the budget is spent every remaining index is
    skipped with reason 'budget_exhausted' so migrate()/boot
    continues. Returns {'created_or_present': [...],
    'skipped': {name: reason}}; a reason is an error class name,
    'missing_table' or 'budget_exhausted' only, never an error
    message (which could echo a connection string). Every skipped
    index is logged by name + reason, and the result is kept for
    /health via last_ensure_result()."""
    global _LAST_RESULT
    done, skipped = [], {}
    deadline = clock() + budget
    for name, sql in READ_BUDGET_INDEXES:
        reason = None
        for attempt in range(DDL_ATTEMPTS):
            remaining = deadline - clock()
            if remaining <= 0:
                reason = 'budget_exhausted'
                break
            try:
                _execute_ddl(store, sql, min(timeout, remaining))
                reason = None
                break
            except Exception as ex:  # noqa: BLE001 - boot must not fail
                reason = ('missing_table'
                          if 'no such table' in str(ex).lower()
                          else type(ex).__name__)
                if (reason == 'missing_table' or not _is_retryable(ex)
                        or attempt + 1 >= DDL_ATTEMPTS):
                    break
        if reason is None:
            done.append(name)
        else:
            skipped[name] = reason
            # stderr, not stdout: render_ctl migrate prints its result
            # as JSON on stdout and must stay parseable.
            print('read_index_skipped name=%s error=%s' % (name, reason),
                  file=sys.stderr, flush=True)
    result = {'created_or_present': done, 'skipped': skipped}
    _LAST_RESULT = {'created_or_present': list(done),
                    'skipped': dict(skipped)}
    return result
