"""Turso read budget (fix/turso-read-budget): additive indexes.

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

ensure_read_indexes() is called by render_state.migrate() because the
Render supervisor never runs the engine's init: it creates each index
in its own statement and never raises, so a table that does not exist
yet (a fresh trial DB) or a database that is refusing reads/writes at
the moment (Turso quota block) cannot stop the supervisor from booting.
Building an index on an existing table reads that table once and
writes one index row per table row; see docs/turso-read-budget.md.
Indexes that must not be built yet live in GATE_G3_DEFERRED_INDEXES
below (defined only, never ensured) until VVS opens Gate G3.
"""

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
    # daily_ohlcv history reads (fix/turso-read-quota-daily-ohlcv):
    # the table's PK is (trade_date, symbol), so the batched
    # symbol-IN history query (engine.read_history) and the
    # symbol-first lookups scan the whole 421K-row table. This
    # index turns them into per-symbol seeks.
    ('daily_ohlcv_symbol_trade_date_idx',
     'CREATE INDEX IF NOT EXISTS daily_ohlcv_symbol_trade_date_idx'
     ' ON daily_ohlcv(symbol, trade_date)'),
)


# GATE_G3 deferred indexes (WP-52.5): DEFINED ONLY. These are NOT in
# READ_BUDGET_INDEXES and ensure_read_indexes() must never create them:
# building one reads and writes the whole table once, so creation waits
# for VVS's Gate G3 decision (after the 1 Jan 2027 quota reset), applied
# as its own reviewed step. Until then the dashboard queries that will
# use them are correct without them, just not seek-priced.
GATE_G3_DEFERRED_INDEXES = (
    # exit-plan latest qualifier state per held (strategy, symbol)
    # (server/exit-plan.mjs loadExitInputs): one
    # ORDER BY bar_date DESC LIMIT 1 seek per pair on this index
    # instead of the old correlated MAX(bar_date) scan (H1).
    ('paper_qualifier_states_ns_strategy_symbol_bar_idx',
     'CREATE INDEX IF NOT EXISTS paper_qualifier_states_ns_strategy_symbol_bar_idx ON paper_qualifier_states(namespace,strategy,symbol,bar_date)'),
)


def ensure_read_indexes(store):
    """Create every read-budget index; never raises.

    Returns {'created_or_present': [...], 'skipped': {name: reason}}.
    A reason is an error class name or 'missing_table' only, never an
    error message (which could echo a connection string)."""
    done, skipped = [], {}
    for name, sql in READ_BUDGET_INDEXES:
        try:
            store.execute(sql)
            done.append(name)
        except Exception as ex:  # noqa: BLE001 - boot must not fail here
            msg = str(ex).lower()
            skipped[name] = ('missing_table' if 'no such table' in msg
                             else type(ex).__name__)
    return {'created_or_present': done, 'skipped': skipped}
