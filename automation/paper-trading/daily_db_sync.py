"""Daily database sync: mirror recent rows from the live Turso DB into
the previous live DB (DB1), so DB1 stays in line for the 2027-01-01
switch-back (VVS, 2026-12-11).

How it works
------------
- Source: the DB the app currently writes to (DB2, the copy), reached
  through the app's existing TURSO_DATABASE_URL / TURSO_AUTH_TOKEN
  (the same per-call `node db.mjs` path the engine uses). The source
  is only ever read, never written.
- Target: DB1 (the old live DB), reached through NEW env vars the
  routine reads at runtime:
      TURSO_SYNC_TARGET_URL, TURSO_SYNC_TARGET_AUTH_TOKEN
  VVS adds those two on Render himself; they are never in chat, code
  or logs. A second target (DB3, when VVS introduces it) is added by
  setting TURSO_SYNC_TARGET2_URL / TURSO_SYNC_TARGET2_AUTH_TOKEN --
  no code change. When no target env vars are set the routine is a
  no-op that logs "target not configured" and exits 0.
- Window: rows changed in the last 3 days (per-table date column),
  so one missed evening is caught up the next evening. Tables with no
  usable date column are either copied whole when tiny ("small", with
  a row cap) or skipped with a stated reason -- never silently
  full-copied. A table the source has that is not in the plan is
  skipped with reason "not in table plan".
- Writes are idempotent (INSERT OR REPLACE on the primary key) and
  bounded (per-table cap plus a total cap). The target is never read:
  the routine only ever sends it INSERT batches, so DB1's exhausted
  read quota is never touched.
- Reads and writes are paged (PAGE_ROWS rows at a time, keyset
  paging, never OFFSET): peak memory no longer grows with table
  size. Each source page is read ONCE and written to every
  configured target (DB1 and DB3), so two targets never double the
  source read quota. Each page is written in its own target
  batch/transaction,
  so a table that fails midway keeps the pages already written and
  a rerun re-copies the window with INSERT OR REPLACE, completing
  the table with no duplicates and no checkpoint file (idempotent,
  resumable). The 2026-12-14 19:00 run was memory-killed at
  378 MB against the 350 MB supervisor cap because whole table
  windows were loaded at once after the caps were raised.
- Dry-run is the default: without --live (or DAILY_DB_SYNC_LIVE=1)
  the routine reads the source, reports what WOULD be copied per
  table, and writes nothing.
- Market hours (09:15-15:30 IST) are refused with exit code 2.
- The archive DB (tradinghistory / paper_v1) is never touched: any
  target or source URL mentioning it is refused outright.

Exit codes: 0 ok / dry-run / target-not-configured; 1 fatal error;
2 market-hours refusal; 3 partial (a table failed, hit its cap, the
total cap was reached, or a source table is not in the plan and so
was not copied at all -- needs attention, not a silent pass).

No engine import here: the Turso clients are `node db.mjs`
subprocesses, so this module stays importable in bare test
environments. Tests use local temp SQLite only.
"""
import hashlib
import json
import os
import re
import subprocess
import sys
from datetime import datetime, time as dtime, timedelta
from pathlib import Path
from urllib.parse import urlparse
from zoneinfo import ZoneInfo

IST = ZoneInfo('Asia/Kolkata')

# Market-hours guard (IST): the sync never runs 09:15-15:30, the same
# window the manual trigger refuses. The 19:00 slot is outside it;
# this is defence in depth for manual runs.
MARKET_OPEN = dtime(9, 15)
MARKET_CLOSE = dtime(15, 30)

WINDOW_DAYS = 3
WINDOW_DAYS_MIN = 1
WINDOW_DAYS_MAX = 7
# Backstop on the whole run: the copy DB's write quota is the binding
# constraint (36.9% used on 2026-12-11), so a runaway night must stop
# here rather than copy the world into DB1. Measured 3-day volume
# 9-11 Dec 2026 was 184,771 rows (catch-up dry-run, incl. a backfill
# burst in the archive), so the cap sits at ~2x that: high enough
# that a normal night never truncates, still a firm stop.
TOTAL_ROW_CAP = 400000
# Rows per INSERT statement (multi-row VALUES): fewer round-trips
# than one statement per row, same rows written.
BATCH_ROWS = 200
# Rows per source page: at most one page of row dicts (plus that
# page's INSERT statements, PAGE_ROWS / BATCH_ROWS of them) is held
# in memory at a time, however large the table window is. The page
# is written and dropped before the next page is read.
PAGE_ROWS = 2000
# Table names listed per category in the compact summary (the last
# stdout line, which must survive the supervisor's tail): enough to
# name the offenders, bounded so the summary stays compact however
# many tables are capped/unplanned. Full lists stay in the report.
SUMMARY_TABLE_NAMES_MAX = 5

TARGET_URL_ENV = 'TURSO_SYNC_TARGET_URL'
TARGET_TOKEN_ENV = 'TURSO_SYNC_TARGET_AUTH_TOKEN'
TARGET2_URL_ENV = 'TURSO_SYNC_TARGET2_URL'
TARGET2_TOKEN_ENV = 'TURSO_SYNC_TARGET2_AUTH_TOKEN'
LIVE_ENV = 'DAILY_DB_SYNC_LIVE'

# The archive DB must never be a sync source or target (paper_v1
# history, must never be written to). Refuse any URL mentioning it.
# Markers are matched case-insensitively as substrings of the URL.
# NOT a bare 'rohithvvs': that is the Turso account suffix shared by
# EVERY database URL (live DB, copy DB, DB1), so it would refuse the
# real targets too. 'tradinghistory-rohithvvs' is the archive DB's
# own name and is covered by the specific markers below.
ARCHIVE_URL_MARKERS = ('tradinghistory', 'tradinghistory-rohithvvs',
                       'paper_v1', 'paper-v1')
# Back-compat alias for the first marker.
ARCHIVE_HOST_MARKER = ARCHIVE_URL_MARKERS[0]


def is_archive_url(url):
    """True when `url` names the archive DB (paper_v1 /
    tradinghistory-rohithvvs), which is never read from or written to
    by the sync."""
    text = str(url or '').lower()
    return any(marker in text for marker in ARCHIVE_URL_MARKERS)

# -- target identity ------------------------------------------------------
# The report labels targets 'db1' (TURSO_SYNC_TARGET_*) and 'db3'
# (TURSO_SYNC_TARGET2_*), but nothing proved which physical database
# each label points at -- the mapping was inferred, possibly swapped
# (2026-12-24: one target wrote 268,057 rows, the other was BLOCKED,
# and the labels could not be trusted to say which was which). The
# URL host names the database, but DB URLs are treated as sensitive
# in this project, so the host itself is never logged: only a
# truncated salted hash of it (the fingerprint) goes in the report.
# The fingerprint is stable across scheme/port/case/token, so two
# nights' reports can be compared, a label swap shows up as the
# fingerprints exchanging places, and VVS can match a fingerprint
# against a hash computed privately from his Turso dashboard
# without any host or token entering chat or logs. It proves
# sameness/difference of physical databases; which fingerprint
# SHOULD be db1 vs db3 still needs that one private comparison.
_HOST_RE = re.compile(r'^[a-z0-9][a-z0-9._-]*$')


def _url_host(url):
    """Lowercased host of a DB URL, or None. Scheme, port, userinfo
    (which could carry a token), path and query are all dropped:
    on Turso the host alone names the database, and the same DB
    reached as libsql:// or https:// must fingerprint identically."""
    text = str(url or '').strip()
    if not text:
        return None
    parsed = urlparse(text if '://' in text else '//' + text)
    host = (parsed.hostname or '').strip().lower().rstrip('.')
    if not host or not _HOST_RE.match(host):
        return None
    return host


def host_fingerprint(url):
    """Non-secret identity of the database a URL points at: the
    first 12 hex chars of a salted SHA-256 of its host only. None
    when the URL has no valid host. Never contains the host, the
    token, or any other part of the URL."""
    host = _url_host(url)
    if host is None:
        return None
    digest = hashlib.sha256(
        ('daily-db-sync-host-v1:' + host).encode('utf-8')).hexdigest()
    return digest[:12]


def validate_target_identities(source_url, configs):
    """Fail-closed identity check over target_configs() output.
    Returns an error string (labels + fingerprints only, never a
    host or token) or None when every target is provably a
    different database from the source and from each other:
    - a target URL with no valid host cannot be identified: refuse;
    - two targets with one fingerprint are the same physical DB
      under two labels: refuse (the second write would be a
      duplicate, and the report would lie about coverage);
    - a target fingerprint equal to the source fingerprint is a
      self-sync: refuse, whatever scheme/token spelling differs.
    An unset/unparseable source URL yields no source fingerprint
    and skips only the self-sync comparison (injected-store tests
    and the archive/source checks in run_sync cover the rest)."""
    seen = {}
    source_fp = host_fingerprint(source_url)
    for cfg in configs:
        fp = cfg.get('fingerprint') or host_fingerprint(cfg.get('url'))
        if fp is None:
            return ('sync target %s URL has no valid host; refusing'
                    ' to sync to an unidentifiable database'
                    % cfg.get('name'))
        if source_fp is not None and fp == source_fp:
            return ('sync target %s is the source database'
                    ' (fingerprint %s); refusing self-sync'
                    % (cfg.get('name'), fp))
        if fp in seen:
            return ('sync targets %s and %s are the same database'
                    ' (fingerprint %s); refusing duplicate target'
                    % (seen[fp], cfg.get('name'), fp))
        seen[fp] = cfg.get('name')
    return None


# db.mjs reads PAPER_ENV_FILE when it exists and then ignores the
# process env. The target child must use the target env vars, never
# the box .env file (which holds the copy-DB creds), so point it at a
# path that cannot exist. _target_env() fails closed if it ever does.
_TARGET_ENV_FILE = '/nonexistent-daily-db-sync-target.env'

_NAME_RE = re.compile(r'^[a-z_][a-z_0-9]*$')

# -- Table plan -----------------------------------------------------------
# One entry per table the routine may copy. `col` is the date column
# the 3-day window applies to; `bound` says whether the column holds a
# 'YYYY-MM-DD' date ('date') or an ISO timestamp ('ts'). `extra_or`
# is an optional OR fragment (its `?` placeholders take the same
# window bound) for rows whose change is recorded elsewhere, e.g. a
# signal whose status changed when its fill landed. `mode` 'small'
# copies a tiny table whole (row-capped); 'skip' never copies it, for
# the stated reason. Any table on the source that has no entry here is
# skipped as "not in table plan" -- nothing is ever copied by default.
# `page_by` is the keyset paging order: 'rowid' (default, insertion
# order) or 'col' for the two tables whose window column has an
# index seek worth keeping (paper_price_bands, daily_ohlcv).
#
# Caps are per-table upper bounds for one run, set with safe
# headroom above the measured 3-day window volume (9-11 Dec 2026
# catch-up dry-run: paper_quote_audit 41,798, paper_events 41,272,
# bhavcopy_series_archive 78,027 recorded during backfill,
# paper_qualifier_states 9,688, daily_ohlcv 2,074; a day is ~700
# daily_ohlcv rows and a few hundred decisions). The original caps
# were below real volume for quote_audit/events/archive, and
# because the window query orders ascending, a cap hit drops the
# NEWEST rows. A cap hit is reported and the run exits 3 (partial),
# never silently short.
_TABLE_PLAN = [
    # -- the paper book (mutating tables use their last-change column)
    {'table': 'paper_signals', 'mode': 'window', 'col': 'created_at',
     'bound': 'ts', 'cap': 20000,
     'extra_or': 'id IN (SELECT signal_id FROM paper_fills'
                 ' WHERE filled_at >= ?)',
     'note': 'status changes land with the fill, so signals filled'
             ' in the window are copied even when created earlier'},
    {'table': 'paper_positions', 'mode': 'window', 'col': 'updated_at',
     'bound': 'ts', 'cap': 5000},
    {'table': 'paper_fills', 'mode': 'window', 'col': 'filled_at',
     'bound': 'ts', 'cap': 20000},
    {'table': 'paper_watermarks', 'mode': 'window', 'col': 'bar_date',
     'bound': 'date', 'cap': 20000},
    {'table': 'paper_pnl', 'mode': 'window', 'col': 'day',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_runs', 'mode': 'window', 'col': 'at',
     'bound': 'ts', 'cap': 20000},
    {'table': 'paper_quote_audit', 'mode': 'window',
     'col': 'observed_at', 'bound': 'ts', 'cap': 150000,
     'note': 'measured 41,798 rows in the 9-11 Dec 2026 3-day'
             ' window (~14k/day); the old 10,000 cap truncated'
             ' every night and dropped the newest rows'},
    {'table': 'paper_data_audit', 'mode': 'window', 'col': 'bar_date',
     'bound': 'date', 'cap': 20000},
    {'table': 'paper_meta', 'mode': 'small', 'cap': 1000},
    {'table': 'paper_charge_policies', 'mode': 'small', 'cap': 100},
    {'table': 'paper_fill_costs', 'mode': 'window', 'col': 'day',
     'bound': 'date', 'cap': 20000},
    {'table': 'paper_dp_debits', 'mode': 'window', 'col': 'day',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_entry_cohorts', 'mode': 'window',
     'col': 'entry_at', 'bound': 'ts', 'cap': 20000},
    {'table': 'paper_scan_batches', 'mode': 'window', 'col': 'bar_date',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_qualifier_states', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 50000,
     'note': 'measured 9,688 rows in the 9-11 Dec 2026 window'
             ' (which included a weekend); raised from 20,000 so'
             ' a full 3-trading-day window keeps safe headroom'},
    {'table': 'paper_monitor_health', 'mode': 'skip',
     'reason': 'process heartbeat state of this machine; recreated'
               ' by the monitor on the target'},
    {'table': 'paper_eod', 'mode': 'window', 'col': 'day',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_prefilter_policies', 'mode': 'small', 'cap': 100},
    {'table': 'paper_prefilter_states', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 20000},
    {'table': 'paper_entry_gate_proofs', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 20000},
    {'table': 'paper_history_gap_checks', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 20000},
    {'table': 'paper_input_policies', 'mode': 'small', 'cap': 100},
    {'table': 'paper_input_evidence', 'mode': 'small', 'cap': 100},
    {'table': 'paper_entry_input_proofs', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 20000},
    {'table': 'paper_events', 'mode': 'window', 'col': 'session_day',
     'bound': 'date', 'cap': 100000,
     'note': 'measured 41,272 rows in the 9-11 Dec 2026 3-day'
             ' window (~14k/day); the old 20,000 cap truncated'
             ' every night and dropped the newest rows'},
    {'table': 'paper_guardian_health', 'mode': 'skip',
     'reason': 'guardian heartbeat state of this machine; recreated'
               ' on the target'},
    {'table': 'paper_decisions', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 50000,
     'note': 'hash-chained: a cap hit breaks the chain on the target'
             ' until the Jan 1 full copy, so the cap is set high and'
             ' a hit exits 3'},
    {'table': 'paper_shadow_positions', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 5000},
    {'table': 'paper_shadow_costs', 'mode': 'window', 'col': 'filled_at',
     'bound': 'ts', 'cap': 20000},
    {'table': 'paper_shadow_signals', 'mode': 'window',
     'col': 'created_at', 'bound': 'ts', 'cap': 20000,
     'extra_or': 'id IN (SELECT signal_id FROM paper_shadow_costs'
                 ' WHERE filled_at >= ?)',
     'note': 'shadow status changes land with the shadow fill'},
    {'table': 'paper_untradeable_flags', 'mode': 'window',
     'col': 'last_evaluated_session', 'bound': 'date', 'cap': 5000},
    {'table': 'paper_sector_cap_skips', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 20000},
    {'table': 'paper_top_picks', 'mode': 'window', 'col': 'bar_date',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_price_bands', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 20000,
     'page_by': 'col',
     'note': 'trade_date index seek: page by (trade_date, rowid)'
             ' so the seek stays (rowid paging would scan)'},
    {'table': 'paper_upper_circuit_blocks', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000},
    {'table': 'paper_circuit_locks', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000},
    {'table': 'paper_corporate_actions', 'mode': 'window',
     'col': 'ex_date', 'bound': 'date', 'cap': 5000},
    {'table': 'paper_state_scales', 'mode': 'window', 'col': 'ex_date',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_cash_credits', 'mode': 'window', 'col': 'ex_date',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_indicator_state', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 20000},
    {'table': 'paper_manual_reviews', 'mode': 'window', 'col': 'ex_date',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_equity_closes', 'mode': 'window', 'col': 'day',
     'bound': 'date', 'cap': 5000},
    {'table': 'paper_closed_trades', 'mode': 'window',
     'col': 'closed_at', 'bound': 'ts', 'cap': 20000},
    {'table': 'paper_pause_state', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 1000},
    {'table': 'paper_pause_overrides', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 5000},
    # -- support agent
    {'table': 'support_findings', 'mode': 'window',
     'col': 'session_day', 'bound': 'date', 'cap': 20000},
    {'table': 'support_checkpoints', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 1000},
    # -- shared market data
    {'table': 'daily_prefilter_universe', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 20000},
    {'table': 'bhavcopy_series_archive', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 160000,
     'note': 'window is on recorded_at, not trade_date: the backfill'
             ' fills OLD dates, so only recorded_at catches newly'
             ' filled dates whenever they land. Measured 78,027 rows'
             ' recorded in the 9-11 Dec 2026 window during backfill;'
             ' cap is 2x that burst (steady-state daily top-up is'
             ' far smaller)'},
    {'table': 'daily_ohlcv', 'mode': 'window', 'col': 'trade_date',
     'bound': 'date', 'cap': 20000, 'page_by': 'col',
     'note': 'primary-key (trade_date, symbol) seek: page by'
             ' (trade_date, symbol) so the seek stays and no sort'
             ' is needed (rowid paging would scan)'},
    # -- adaptive engine (shadow only)
    {'table': 'adaptive_tracks', 'mode': 'window', 'col': 'updated_at',
     'bound': 'ts', 'cap': 5000},
    {'table': 'adaptive_spawns', 'mode': 'window', 'col': 'spawned_at',
     'bound': 'ts', 'cap': 20000,
     'extra_or': '(decided_at IS NOT NULL AND decided_at >= ?)',
     'note': 'a spawn decided later in the window is copied too'},
    {'table': 'adaptive_daily_returns', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 20000},
    {'table': 'adaptive_gate_evaluations', 'mode': 'window',
     'col': 'decision_day', 'bound': 'date', 'cap': 20000},
    {'table': 'adaptive_calibration_runs', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 20000},
    {'table': 'adaptive_holdout_vault', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 5000},
    {'table': 'adaptive_probation', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 5000},
    {'table': 'adaptive_decision_logs', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 20000},
    {'table': 'paper_outages', 'mode': 'window', 'col': 'session_day',
     'bound': 'date', 'cap': 5000},
    # -- scheduler / runner state (rows, not live state)
    {'table': 'paper_job_runs', 'mode': 'window', 'col': 'session_day',
     'bound': 'date', 'cap': 20000},
    {'table': 'render_job_runs', 'mode': 'window', 'col': 'trade_date',
     'bound': 'date', 'cap': 20000},
    {'table': 'paper_runner_lease', 'mode': 'skip',
     'reason': 'writer-lease state is per-database; the target'
               ' acquires its own lease when it becomes live'},
    {'table': 'paper_runtime_kv', 'mode': 'skip',
     'reason': 'per-database runtime state (read-budget counters,'
               ' active-runner flag); copying it would corrupt the'
               ' target\'s own counters'},
    # -- tables created in code, not in schema.sql / render_schema.sql
    # (support_agent.EXTENDED_SUPPORT_SCHEMA, adaptive_logging.SCHEMA,
    # automation.OUTAGE_CHECKS_SCHEMA). 'optional': a source that has
    # not created the table yet is a clean skip, not a failed table
    # (which would make every night exit 3).
    {'table': 'paper_outage_checks', 'mode': 'window',
     'col': 'session_day', 'bound': 'date', 'cap': 5000,
     'optional': True},
    {'table': 'support_episodes', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 5000,
     'optional': True},
    {'table': 'support_detector_runs', 'mode': 'window',
     'col': 'ran_at', 'bound': 'ts', 'cap': 20000,
     'optional': True},
    {'table': 'support_alert_deliveries', 'mode': 'window',
     'col': 'delivered_at', 'bound': 'ts', 'cap': 5000,
     'optional': True},
    {'table': 'support_approvals', 'mode': 'small', 'cap': 1000,
     'optional': True},
    {'table': 'adaptive_eod_markers', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    {'table': 'adaptive_parity', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    # -- W54 backtest lab compact summaries (SM-W54-3): summary rows
    # only, individual trades stay in local SQLite and are never in
    # Turso. 'optional': tables exist only after the publisher's
    # ensure_schema, so a source without them is a clean skip.
    # backtest_windows / backtest_equity_monthly have no date column
    # in the shared schema contract, so they copy whole as 'small'
    # under a hard cap; a cap hit exits 3 (partial) instead of
    # silently truncating, and the cap must be revisited if run
    # volume grows (6 window rows + ~216 equity rows per 18y run).
    {'table': 'backtest_runs', 'mode': 'window', 'col': 'created_at',
     'bound': 'ts', 'cap': 5000, 'optional': True},
    {'table': 'backtest_windows', 'mode': 'small', 'cap': 20000,
     'optional': True,
     'note': 'no date column in schema contract; whole-table copy '
             'under cap, cap hit exits partial'},
    {'table': 'backtest_equity_monthly', 'mode': 'small',
     'cap': 50000, 'optional': True,
     'note': 'no date column in schema contract; whole-table copy '
             'under cap, cap hit exits partial'},
    {'table': 'signal_backtest_snapshots', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    # -- 2026-12-25 classification of the tables the plan did not
    # name (they were skipped as "not in table plan"). DDL read in
    # repo per table; window only where a real PK makes INSERT OR
    # REPLACE idempotent and a real date/timestamp column bounds the
    # copy. All window entries are 'optional': these tables are
    # created in code / by sidecar runners, so a source without one
    # yet is a clean skip, not a failed table every night. Deletes
    # on the source are never propagated by this sync (any table).
    # live/candidate_shadow.py init(): PK(namespace,strategy,
    # trade_date). Window on trade_date, NOT recorded_at: run_shadow
    # rewrites the whole daily history with a fresh stamp each run,
    # so a recorded_at window would recopy all history nightly.
    {'table': 'adaptive_candidate_daily', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000,
     'optional': True,
     'note': 'recorded_at is restamped on full-history replay'
             ' rewrites, so it cannot bound the window'},
    # live/candidate_shadow.py init(): PK(namespace,strategy,symbol,
    # entry_date). Same restamp problem as daily, so window on
    # entry_date plus exits landing in the window (morning fill
    # closes set exit_date to the session day and bump recorded_at;
    # a shadow close rewrites the same PK with exit_date set).
    {'table': 'adaptive_candidate_trades', 'mode': 'window',
     'col': 'entry_date', 'bound': 'date', 'cap': 20000,
     'optional': True,
     'extra_or': '(exit_date IS NOT NULL AND exit_date >= ?)',
     'note': 'entries in window plus trades closed in window;'
             ' recorded_at restamped on replay rewrites'},
    # live/candidate_shadow.py POSITIONS_DDL (explicit-apply only):
    # PK(namespace,strategy,symbol,entry_date), recorded_at NOT
    # NULL is the only change column (entry_date would miss stop /
    # mark updates to an old position).
    {'table': 'adaptive_candidate_positions', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 5000,
     'optional': True},
    # live/adaptive_top_picks.py DDL: PK(namespace,bar_date,strategy,
    # rank); bar_date NOT NULL (computed_at is nullable in DDL).
    {'table': 'adaptive_top_picks', 'mode': 'window',
     'col': 'bar_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    # live/adaptive_daily.py: PK(namespace,trade_date,strategy),
    # one row per strategy per day.
    {'table': 'adaptive_live_track_a_equity', 'mode': 'window',
     'col': 'trade_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    # automation/paper-trading/adaptive_sim_trades.py TABLE_SQL:
    # PK(namespace,spawn_id,symbol,entry_date,exit_date). Window on
    # session_day, NOT recorded_at: persist_sim_trades rewrites a
    # spawn's whole closed tape with a fresh stamp, so recorded_at
    # would recopy the tape nightly; an old-session rerun restating
    # history is caught by the full copy, not this window.
    {'table': 'adaptive_sim_trades', 'mode': 'window',
     'col': 'session_day', 'bound': 'date', 'cap': 20000,
     'optional': True,
     'note': 'recorded_at restamped when a spawn tape is rewritten'},
    # live/circuit_bands.py SCHEMA: PK(trade_date,symbol). Window on
    # recorded_at like bhavcopy_series_archive: a backfill ingest
    # fills OLD trade_dates, only recorded_at catches them.
    {'table': 'nse_price_band_archive', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 20000,
     'optional': True,
     'note': 'window is on recorded_at, not trade_date: backfill'
             ' ingests fill old dates'},
    # automation/paper-trading/support_finding_verify.py SCHEMA:
    # PK(namespace,finding_id,verifier_id), recorded_at NOT NULL.
    {'table': 'support_finding_verifications', 'mode': 'window',
     'col': 'recorded_at', 'bound': 'ts', 'cap': 5000,
     'optional': True},
    # live/adaptive_summary.py DDL / server/dashboard-summary.mjs:
    # PK(book,view,trade_date), computed_at NOT NULL and always
    # stamped by the writer, so a recompute of an older trade_date
    # is still caught.
    {'table': 'dashboard_daily_summary', 'mode': 'window',
     'col': 'computed_at', 'bound': 'ts', 'cap': 1000,
     'optional': True},
    # live/regime_daily.py MARKET_REGIME_DDL: PK(trade_date); the
    # writer always stamps computed_at (DDL nullable, writer is
    # not), so a recompute of an older date is still caught.
    {'table': 'market_regime_daily', 'mode': 'window',
     'col': 'computed_at', 'bound': 'ts', 'cap': 1000,
     'optional': True},
    # automation/paper-trading/swing15k_shadow_schema.sql +
    # swing15k_shadow_runner.py (bumps updated_at on every position
    # mutation; run/candidate rows are per run_date; a trade row is
    # inserted once at close with exit_date = close day).
    {'table': 'swing15k_shadow_runs', 'mode': 'window',
     'col': 'run_date', 'bound': 'date', 'cap': 1000,
     'optional': True},
    {'table': 'swing15k_shadow_candidates', 'mode': 'window',
     'col': 'run_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    {'table': 'swing15k_shadow_positions', 'mode': 'window',
     'col': 'updated_at', 'bound': 'ts', 'cap': 5000,
     'optional': True},
    {'table': 'swing15k_shadow_trades', 'mode': 'window',
     'col': 'exit_date', 'bound': 'date', 'cap': 5000,
     'optional': True},
    # -- deliberately NOT copied (explicit, so the report says why)
    {'table': 'support_heartbeats', 'mode': 'skip',
     'reason': 'support agent heartbeat state of this machine;'
               ' recreated on the target'},
    {'table': 'support_exports', 'mode': 'skip',
     'reason': 'rows point at export files on this machine\'s disk;'
               ' meaningless on the target'},
    {'table': 'support_monitor_findings', 'mode': 'skip',
     'reason': 'monitor\'s append-only sink with no primary key; an'
               ' INSERT OR REPLACE copy would duplicate rows every'
               ' night'},
    # No CREATE TABLE for index_ohlcv exists in production code
    # (only a test fixture assuming daily_ohlcv's shape,
    # tests/render_mem_fixture.py): its live PK is unverified, and
    # INSERT OR REPLACE without a PK/unique key would duplicate
    # rows every night. Classify as window only after the live
    # DDL (PRAGMA table_info/index_list) proves a PK.
    {'table': 'index_ohlcv', 'mode': 'skip',
     'reason': 'no production CREATE TABLE / verified primary key'
               ' in repo (box-created table); INSERT OR REPLACE'
               ' could duplicate nightly -- verify live DDL first'},
    # server/demo-schema.sql: dummy rows only by CHECK constraint
    # (namespace paper_demo_v1, is_test=1, MANUAL_TEST_NOT_LIVE).
    {'table': 'paper_demo_trades', 'mode': 'skip',
     'reason': 'demo/test-only rows (paper_demo_v1, is_test=1,'
               ' MANUAL_TEST_NOT_LIVE); never mirror dummy trades'
               ' into a standby book'},
    # schema.sql: id INTEGER PRIMARY KEY AUTOINCREMENT. The id is
    # only unique inside one database: INSERT OR REPLACE by id
    # could overwrite a DIFFERENT journal row on the target once
    # the sequences diverge, and client_request_id is a partial
    # unique index (nullable), not a stable key for every row.
    # VVS's real-fill journal needs a natural-key upsert design,
    # not this window copy. Fail closed until then.
    {'table': 'manual_trade_journal', 'mode': 'skip',
     'reason': 'AUTOINCREMENT id is per-database: INSERT OR REPLACE'
               ' by id could overwrite a different journal row on'
               ' the target; no stable natural key on every row'
               ' (client_request_id nullable) -- needs a natural-key'
               ' upsert design, not a window copy'},
    # schema.sql / manual_trigger.py AUDIT_DDL: same AUTOINCREMENT
    # collision, and run_id has no unique constraint, so there is
    # no proven natural key either. Audit rows must never be
    # silently overwritten on the target.
    {'table': 'paper_manual_trigger_audit', 'mode': 'skip',
     'reason': 'AUTOINCREMENT id is per-database: INSERT OR REPLACE'
               ' by id could overwrite a different audit row on the'
               ' target; run_id is not unique in the DDL, so no'
               ' proven natural key -- needs an append-only design'},
]


def _validate_plan():
    """Fail fast on a malformed plan entry (bad name, mode or cap)."""
    for entry in _TABLE_PLAN:
        table = entry.get('table') or ''
        if not _NAME_RE.match(table):
            raise ValueError('bad table name in sync plan: %r' % (table,))
        if entry.get('mode') not in ('window', 'small', 'skip'):
            raise ValueError('bad mode for %s' % table)
        if entry.get('mode') in ('window', 'small'):
            if not isinstance(entry.get('cap'), int) or entry['cap'] < 1:
                raise ValueError('bad cap for %s' % table)
            if entry['mode'] == 'window':
                if not _NAME_RE.match(entry.get('col') or ''):
                    raise ValueError('bad date column for %s' % table)
                if entry.get('bound') not in ('date', 'ts'):
                    raise ValueError('bad bound kind for %s' % table)
        if entry.get('page_by', 'rowid') not in ('rowid', 'col'):
            raise ValueError('bad page_by for %s' % table)
        if entry.get('page_by') == 'col' and entry.get('extra_or'):
            # Col keyset would skip extra_or rows older than the
            # cursor; those tables page by rowid instead.
            raise ValueError('page_by col with extra_or for %s'
                             % table)


_validate_plan()
PLAN = {e['table']: e for e in _TABLE_PLAN}


def window_bounds(now, window_days=WINDOW_DAYS):
    """(date bound, timestamp bound) for `now`: the start of the
    window, `window_days` days back. Date columns compare against the
    date; timestamp columns against midnight at the window start.
    Both are plain ISO strings, so lexicographic >= is correct."""
    start = (now.astimezone(IST).date()
             - timedelta(days=window_days))
    return start.isoformat(), start.isoformat() + 'T00:00:00'


def in_market_hours(now):
    """True when `now` (IST) is inside 09:15-15:30 -- the sync must
    never run then."""
    t = now.astimezone(IST).time()
    return MARKET_OPEN <= t < MARKET_CLOSE


# -- stores ---------------------------------------------------------------
# A source store needs .query(sql, args) -> [dict]; a target store
# needs only .batch(statements). run_sync never calls .query on a
# target, so the target's read quota is never touched -- and a target
# that offers only .batch still works.


class TursoError(RuntimeError):
    """A Turso call failed; the message is the sanitised code only."""


_SAFE_CODE_RE = re.compile(r'^[A-Za-z0-9_.:-]{1,64}$')


def _sanitised_code(code):
    """Allowlisted short error-code token only; anything else (URLs,
    tokens, raw stderr) collapses to the generic failure code."""
    code = str(code)
    return code if _SAFE_CODE_RE.match(code) else 'turso_operation_failed'


def _error_label(ex):
    """Report label for a failure: TursoError keeps its sanitised
    code (root cause visible); any other exception keeps only its
    type name, never raw str(ex) which could carry secrets."""
    if isinstance(ex, TursoError):
        return 'TursoError:%s' % _sanitised_code(str(ex))
    return type(ex).__name__


def _run_node(root, payload, env, timeout_s):
    """One `node db.mjs` call (the engine's existing per-call path):
    the request JSON on stdin, the response JSON on stdout. Raises
    TursoError with the sanitised code from db.mjs, never raw output
    (which could carry connection detail)."""
    try:
        proc = subprocess.run(
            ['node', 'db.mjs'], input=json.dumps(payload),
            text=True, capture_output=True, cwd=str(root),
            env=env, timeout=timeout_s)
    except subprocess.TimeoutExpired:
        # Bounded, no retry: a timed-out write outcome is unknown.
        raise TursoError('HELPER_TIMEOUT') from None
    if proc.returncode != 0:
        code = 'turso_operation_failed'
        try:
            err = json.loads((proc.stderr or '').strip()
                             .splitlines()[-1])
            if isinstance(err, dict) and err.get('code'):
                code = _sanitised_code(err['code'])
        except Exception:
            pass
        raise TursoError(code)
    try:
        return json.loads(proc.stdout)
    except Exception:
        raise TursoError('turso_bad_response')


class TursoStore:
    """One Turso database through `node db.mjs`.

    Source use: default env (the app's TURSO_*). Target use: pass
    `env_overrides` with the target URL/token; the child env then
    also points PAPER_ENV_FILE at a path that cannot exist, so the
    box .env file can never redirect the target client at the live
    DB. The constructor fails closed when the target URL is the
    archive DB, or identical to the source URL.
    """

    def __init__(self, root=None, env_overrides=None, source_url=None,
                 runner=None):
        self.root = Path(root or Path(__file__).resolve().parent)
        self.env_overrides = dict(env_overrides or {})
        self._runner = runner or _run_node
        if env_overrides:
            url = self.env_overrides.get('TURSO_DATABASE_URL') or ''
            if is_archive_url(url):
                raise ValueError(
                    'sync target must never be the archive DB')
            if source_url and (
                    url == source_url
                    or (host_fingerprint(url) is not None
                        and host_fingerprint(url)
                        == host_fingerprint(source_url))):
                raise ValueError(
                    'sync target must not be the source DB')

    def _env(self):
        env = dict(os.environ)
        env.update(self.env_overrides)
        if self.env_overrides:
            if Path(_TARGET_ENV_FILE).exists():
                raise ValueError(
                    'sync target env file unexpectedly exists')
            env['PAPER_ENV_FILE'] = _TARGET_ENV_FILE
        return env

    def query(self, sql, args=()):
        out = self._runner(
            self.root, {'action': 'query', 'sql': sql,
                        'args': list(args)},
            self._env(), timeout_s=120)
        if not isinstance(out, list):
            raise TursoError('turso_bad_response')
        return out

    def batch(self, statements):
        """statements: [{'sql': ..., 'args': [...]}]. One node call
        per batch; db.mjs runs it as a single write transaction."""
        if not statements:
            return
        self._runner(
            self.root, {'action': 'batch', 'statements': statements},
            self._env(), timeout_s=300)


class WriteOnlyStore:
    """A target store that only exposes .batch: run_sync physically
    cannot SELECT from the target through this view."""

    def __init__(self, store):
        self._store = store

    def batch(self, statements):
        return self._store.batch(statements)


# -- core -----------------------------------------------------------------

# Alias the rowid is selected under so the keyset cursor can be
# read off each page's last row; stripped before writing, so the
# written column list is exactly the table's own columns.
_ROWID_ALIAS = '_sync_rowid'

# Tie-break column for 'col' paging when it is not rowid:
# daily_ohlcv's primary key is (trade_date, symbol), so paging in
# that order follows the index exactly (seek, no sort). Every other
# 'col' table pages by (window column, rowid), which is the order
# of its window-column index entries.
_COL_TIEBREAK = {'daily_ohlcv': 'symbol'}


def _page_sql(entry, bound, cursor, limit):
    """One page of the SELECT for a planned table.

    Keyset paging only (never OFFSET, which would make Turso scan
    the skipped rows again on every page): `cursor` is None for the
    first page, else the last row of the previous page as
    (key, tiebreak) -- (rowid, None) for rowid paging, (window
    column value, tiebreak value) for col paging. `limit` is this
    page's row limit (the caller never asks past cap+1 in total, so
    a cap hit stays visible exactly as before).

    Rowid order is insertion order: a cap hit drops the last rows
    inserted, and paper_decisions (hash-chained) is copied in
    ascending insertion order, so a partial copy stays a valid
    prefix of the chain. The two 'col' tables keep their existing
    index seek on the window column instead of scanning.

    The first page carries NO rowid lower bound: rowids can be
    zero or negative (explicit-id inserts), and a `rowid > 0`
    start silently dropped those rows (42,000 seeded quote-audit
    rows with ids 0..41999 copied 41,999). Later pages seek with
    `rowid > <last rowid seen>`, which is exact for any rowid.
    """
    table = entry['table']
    if entry['mode'] == 'small':
        if cursor is None:
            where, args = '1', []
        else:
            where, args = 'rowid > ?', [cursor[0]]
        order = 'rowid'
    elif entry.get('page_by') == 'col':
        col = entry['col']
        tie = _COL_TIEBREAK.get(table, 'rowid')
        where = '%s >= ?' % col
        args = [bound]
        if cursor is not None:
            where += (' AND (%s > ? OR (%s = ? AND %s > ?))'
                      % (col, col, tie))
            args += [cursor[0], cursor[0], cursor[1]]
        order = '%s, %s' % (col, tie)
    else:
        where = '%s >= ?' % entry['col']
        args = [bound]
        if entry.get('extra_or'):
            where = '(%s OR (%s))' % (where, entry['extra_or'])
            args += [bound] * entry['extra_or'].count('?')
        if cursor is not None:
            where += ' AND rowid > ?'
            args.append(cursor[0])
        order = 'rowid'
    return ('SELECT rowid AS %s, * FROM %s WHERE %s'
            ' ORDER BY %s LIMIT ?'
            % (_ROWID_ALIAS, table, where, order),
            tuple(args + [limit]))


def _page_cursor(entry, row):
    """Keyset cursor after `row` (a page's last row, still carrying
    the rowid alias)."""
    if entry['mode'] != 'small' and entry.get('page_by') == 'col':
        tie = _COL_TIEBREAK.get(entry['table'], 'rowid')
        tie_value = (row[_ROWID_ALIAS] if tie == 'rowid'
                     else row[tie])
        return (row[entry['col']], tie_value)
    return (row[_ROWID_ALIAS], None)


def _upsert_sql(table, columns):
    """INSERT OR REPLACE with one multi-row VALUES list; the caller
    fills in the placeholders per chunk. Columns come from the source
    rows themselves, so the plan never hard-codes a column list that
    can drift from the schema."""
    cols = ', '.join(columns)
    return 'INSERT OR REPLACE INTO %s(%s) VALUES ' % (table, cols)


def _chunked_upserts(table, rows, remaining):
    """(statements, written) for `rows`, truncated to `remaining`
    (the total-cap budget left). One statement per BATCH_ROWS rows."""
    rows = rows[:remaining]
    if not rows:
        return [], 0
    columns = list(rows[0].keys())
    base = _upsert_sql(table, columns)
    statements = []
    for i in range(0, len(rows), BATCH_ROWS):
        chunk = rows[i:i + BATCH_ROWS]
        placeholders = ', '.join(
            '(%s)' % ', '.join('?' * len(columns)) for _ in chunk)
        args = []
        for row in chunk:
            args.extend(row[c] for c in columns)
        statements.append({'sql': base + placeholders, 'args': args})
    return statements, len(rows)


def discover_source_tables(source):
    """Table names on the source (read-only), minus sqlite internals."""
    rows = source.query(
        "SELECT name FROM sqlite_master WHERE type='table'"
        " AND name NOT LIKE 'sqlite_%' ORDER BY name")
    return [r['name'] for r in rows if isinstance(r.get('name'), str)]


def sync_targets(source, targets, now, window_days=WINDOW_DAYS,
                 dry_run=True, total_cap=TOTAL_ROW_CAP):
    """Mirror the window from `source` into every target in
    `targets` [(name, WriteOnlyStore), ...], reading each source
    page ONCE and writing it to every target (WP-52.4: with DB1+DB3
    configured the old per-target loop read the whole window twice).

    Per-target semantics are unchanged from the single-target sync:
    each target keeps its own total-cap budget, capped/failed lists
    and report; a target whose batch fails stops writing that table
    (its read count freezes at the failure page) while the other
    targets keep receiving pages; a target that hits the total cap
    is skipped for later tables, and source reads for a table stop
    only when no target still needs it. Never raises for a single
    table or target. Returns {name: per-target report dict}."""
    date_bound, ts_bound = window_bounds(now, window_days)
    states = [{'name': name, 'store': store, 'tables': {},
               'written_total': 0, 'capped': [], 'failed': [],
               'total_cap_hit': False, 'total_cap_stop': False,
               'write_fail_streak': 0, 'write_fail_error': None,
               'dead_error': None}
              for name, store in targets]
    try:
        source_tables = set(discover_source_tables(source))
    except Exception as ex:  # noqa: BLE001 - a dead source fails all
        return {st['name']: {'status': 'failed',
                             'error': _error_label(ex),
                             'tables': {}, 'read': 0, 'written': 0,
                             'skipped': 0, 'capped': [],
                             'unplanned': [],
                             'failed': ['<source tables>']}
                for st in states}
    for entry in _TABLE_PLAN:
        table = entry['table']
        active = []
        for st in states:
            if st['dead_error'] is not None and entry['mode'] != 'skip':
                # Fail-fast (2026-12-22): every planned table failed
                # to write with the same error and 0 written, yet the
                # run kept trying all ~40 tables for 8 minutes. After
                # 3 same-error failures with nothing written the
                # target is dead (auth/URL/scope), not table-specific.
                st['tables'][table] = {
                    'read': 0, 'written': 0, 'skipped': 0,
                    'reason': 'target dead, earlier write failed: %s'
                              % st['dead_error']}
                st['failed'].append(table)
            elif st['total_cap_stop']:
                st['tables'][table] = {'read': 0, 'written': 0,
                                       'skipped': 0,
                                       'reason': 'total cap reached'}
            elif entry['mode'] == 'skip':
                st['tables'][table] = {'read': 0, 'written': 0,
                                       'skipped': 0,
                                       'reason': entry['reason']}
            elif table not in source_tables:
                if entry.get('optional'):
                    st['tables'][table] = {
                        'read': 0, 'written': 0, 'skipped': 0,
                        'reason': 'optional table not on source'}
                else:
                    st['tables'][table] = {
                        'read': 0, 'written': 0, 'skipped': 0,
                        'reason': 'table missing on source'}
                    st['failed'].append(table)
            else:
                active.append({'st': st, 'fetched': 0, 'intended': 0,
                               'wrote': 0, 'write_error': None,
                               'done': False,
                               'budget_at_start':
                                   total_cap - st['written_total']})
        if not active:
            continue
        bound = (date_bound if entry.get('bound') == 'date'
                 else ts_bound)
        cap = entry['cap']
        # Paged copy, read once: read one page, write that page to
        # every still-active target (one target's statements at a
        # time, dropped before the next), drop the page, read the
        # next. At most PAGE_ROWS row dicts plus one target's page
        # statements are held at a time, however many targets there
        # are. Each page is its own target batch/transaction: a page
        # that fails on one target leaves earlier pages written
        # there, marks that table failed for that target only, and a
        # rerun re-copies the window with INSERT OR REPLACE,
        # completing the table with no duplicates (idempotent,
        # resumable, no checkpoint). Reading continues to cap+1 rows
        # even once a target's total-cap budget is used up, so
        # read/capped reporting is unchanged; only its writes stop.
        # Dry-run reads and counts the same way, writes nothing.
        fetched = 0        # rows read once, incl. the cap+1th
        cursor = None
        read_error = None
        while fetched <= cap and any(not a['done'] for a in active):
            limit = min(PAGE_ROWS, cap + 1 - fetched)
            sql, args = _page_sql(entry, bound, cursor, limit)
            try:
                page = source.query(sql, args)
            except Exception as ex:  # noqa: BLE001 - per-table
                read_error = _error_label(ex)
                break
            if not page:
                break
            page_len = len(page)
            cursor = _page_cursor(entry, page[-1])
            fetched += len(page)
            # Rows of this page inside the per-table cap (the cap+1th
            # row is read only to make the cap hit visible, never
            # written).
            page_rows = page[:max(0, cap - (fetched - len(page)))]
            for row in page_rows:
                row.pop(_ROWID_ALIAS, None)
            for a in active:
                if a['done']:
                    continue
                a['fetched'] = fetched
                st = a['st']
                budget = total_cap - st['written_total'] - a['intended']
                statements, n = _chunked_upserts(
                    table, page_rows, max(0, budget))
                a['intended'] += n
                if statements and not dry_run:
                    try:
                        st['store'].batch(statements)
                        a['wrote'] += n
                    except Exception as ex:  # noqa: BLE001 - per-target
                        a['write_error'] = _error_label(ex)
                        a['done'] = True
                statements = None
            page = None
            page_rows = None
            if page_len < limit:
                break  # short page: the window is exhausted
        for a in active:
            st = a['st']
            hit_cap = a['fetched'] > cap
            if hit_cap:
                st['capped'].append(table)
            if a['write_error'] is not None:
                st['tables'][table] = {
                    'read': a['fetched'], 'written': a['wrote'],
                    'skipped': a['fetched'] - a['wrote'],
                    'reason': 'write failed: %s' % a['write_error']}
                st['failed'].append(table)
                st['written_total'] += a['wrote']
                if st['write_fail_error'] == a['write_error']:
                    st['write_fail_streak'] += 1
                else:
                    st['write_fail_error'] = a['write_error']
                    st['write_fail_streak'] = 1
                if (st['write_fail_streak'] >= 3
                        and st['written_total'] == 0):
                    st['dead_error'] = a['write_error']
                continue
            if read_error is not None:
                st['tables'][table] = {
                    'read': a['fetched'], 'written': a['wrote'],
                    'skipped': a['fetched'] - a['wrote'],
                    'reason': 'read failed: %s' % read_error}
                st['failed'].append(table)
                st['written_total'] += a['wrote']
                continue
            if a['budget_at_start'] <= 0:
                # Budget was already used up before this table: it
                # was still read (cap reporting above), nothing
                # written, and later tables are skipped for this
                # target.
                st['total_cap_hit'] = True
                st['total_cap_stop'] = True
                st['tables'][table] = {'read': a['fetched'],
                                       'written': 0,
                                       'skipped': a['fetched'],
                                       'reason': 'total cap reached'}
                continue
            if min(a['fetched'], cap) > a['intended']:
                # Truncated by the total cap: later tables skipped
                # for this target (other targets keep syncing).
                st['total_cap_hit'] = True
                st['total_cap_stop'] = True
            # Dry-run counts what WOULD be written against the same
            # total cap, so a dry-run reports a total-cap hit too.
            if a['wrote'] > 0:
                st['write_fail_streak'] = 0
                st['write_fail_error'] = None
            st['written_total'] += a['intended'] if dry_run else a['wrote']
            st['tables'][table] = {
                'read': a['fetched'],
                'written': a['wrote'],
                'skipped': a['fetched'] - a['intended'],
                'capped': hit_cap,
                'would_write': a['intended'] if dry_run else 0}
    # Fail-closed on an incomplete plan: a source table with no plan
    # entry is never copied, so the target silently falls behind on
    # it -- and once its rows age out of the window the gap is
    # permanent. That must surface as partial/exit 3 the same night
    # (2026-12-21/22 plan gaps), not hide behind an ok status with
    # only a per-table reason nobody is alerted on. Planned tables
    # still copy exactly as before; only the verdict changes.
    unplanned = sorted(source_tables - set(PLAN))
    reports = {}
    for st in states:
        tables = st['tables']
        for table in unplanned:
            tables[table] = {'read': 0, 'written': 0, 'skipped': 0,
                             'reason': 'not in table plan -- add an'
                             ' explicit entry before copying'}
        status = 'ok'
        if (st['failed'] or st['capped'] or st['total_cap_hit']
                or unplanned):
            status = 'partial'
        if dry_run and status == 'ok':
            status = 'dry_run'
        reports[st['name']] = {
            'status': status, 'tables': tables,
            'read': sum(t['read'] for t in tables.values()),
            'written': sum(t['written'] for t in tables.values()),
            'skipped': sum(t['skipped'] for t in tables.values()),
            'capped': st['capped'], 'failed': st['failed'],
            'unplanned': list(unplanned),
            'total_cap_hit': st['total_cap_hit']}
    return reports


def sync_target(source, target, now, window_days=WINDOW_DAYS,
                dry_run=True, total_cap=TOTAL_ROW_CAP):
    """Single-target sync (kept for existing callers/tests): the
    read-once multi-target core with one target."""
    return sync_targets(source, [('target', target)], now,
                        window_days, dry_run, total_cap)['target']


def target_configs(env=None):
    """Configured targets from the env: DB1 first, DB3 (when VVS
    introduces it) second. A target counts only when BOTH its URL
    and its token are set; a half-set pair is reported, not used."""
    env = os.environ if env is None else env
    targets = []
    half = []
    for name, url_env, token_env in (
            ('db1', TARGET_URL_ENV, TARGET_TOKEN_ENV),
            ('db3', TARGET2_URL_ENV, TARGET2_TOKEN_ENV)):
        url = (env.get(url_env) or '').strip()
        token = (env.get(token_env) or '').strip()
        if url and token:
            targets.append({'name': name, 'url': url, 'token': token,
                            'fingerprint': host_fingerprint(url)})
        elif url or token:
            half.append(name)
    return targets, half


def run_sync(now=None, window_days=WINDOW_DAYS, dry_run=True,
             source=None, targets=None, env=None):
    """Run the sync for every configured target.

    `source` / `targets` are injectable stores (tests pass SQLite
    fakes); otherwise TursoStores are built from the env. Returns
    (report dict, exit code). Never writes the source. The report
    carries no credential: target configs are named, never echoed.
    """
    now = (now or datetime.now(IST)).astimezone(IST)
    if not WINDOW_DAYS_MIN <= window_days <= WINDOW_DAYS_MAX:
        return ({'status': 'failed',
                 'error': 'window_days out of range',
                 'window_days': window_days}, 1)
    if in_market_hours(now):
        return ({'status': 'market_hours_refused',
                 'at_IST': now.isoformat(),
                 'window': '09:15-15:30 IST',
                 'window_days': window_days}, 2)
    date_bound, ts_bound = window_bounds(now, window_days)
    configs, half = target_configs(env)
    source_url = (env or os.environ).get('TURSO_DATABASE_URL', '')
    identity_error = validate_target_identities(source_url, configs)
    if identity_error is not None:
        return ({'status': 'failed', 'error': identity_error,
                 'window_days': window_days,
                 'window_start': date_bound,
                 'source_fingerprint': host_fingerprint(source_url),
                 'target_fingerprints': {
                     c['name']: c['fingerprint'] for c in configs},
                 'half_configured': half}, 1)
    if not configs:
        return ({'status': 'target_not_configured',
                 'note': 'set %s and %s on Render to enable the sync'
                         % (TARGET_URL_ENV, TARGET_TOKEN_ENV),
                 'half_configured': half,
                 'window_days': window_days,
                 'window_start': date_bound}, 0)
    if source is None:
        if is_archive_url(source_url):
            return ({'status': 'failed',
                     'error': 'source must never be the archive DB'},
                    1)
        source = TursoStore()
    if targets is None:
        targets = []
        for cfg in configs:
            try:
                store = TursoStore(env_overrides={
                    'TURSO_DATABASE_URL': cfg['url'],
                    'TURSO_AUTH_TOKEN': cfg['token']},
                    source_url=source_url)
            except ValueError as ex:
                return ({'status': 'failed', 'error': str(ex),
                         'target': cfg['name']}, 1)
            targets.append((cfg['name'], WriteOnlyStore(store)))
    else:
        targets = [(name, WriteOnlyStore(t))
                   for name, t in targets]
    # Read each source window page once, write it to every target
    # (WP-52.4): DB1+DB3 configured must not double the source reads.
    reports = sync_targets(source, targets, now, window_days, dry_run)
    for cfg in configs:
        if cfg['name'] in reports:
            reports[cfg['name']]['target_fingerprint'] = \
                cfg['fingerprint']
    worst = 0
    for rep in reports.values():
        if rep['status'] == 'failed':
            worst = max(worst, 1)
        elif rep['status'] == 'partial':
            worst = max(worst, 3)
    status = ('partial' if worst == 3 else
              ('failed' if worst == 1 else
               ('dry_run' if dry_run else 'ok')))
    report = {'status': status, 'window_days': window_days,
              'window_start': date_bound,
              'window_start_ts': ts_bound,
              'dry_run': dry_run, 'targets': reports,
              'source_fingerprint': host_fingerprint(source_url),
              'half_configured': half}
    # Summary LAST (2026-12-22): the full report is far longer than
    # the supervisor's 2000-char stdout tail, so the per-table
    # 'write failed: TursoError:<code>' reasons at the start were
    # truncated away and two failed nights named no error at all.
    # The compact summary at the end survives the tail.
    report['summary'] = report_summary(report)
    return (report, worst)


def report_summary(report):
    """Compact per-target outcome (<500 chars for two targets):
    status, read/written, failed count, first failed table and its
    sanitised error. Safe to print as the last stdout line."""
    out = {'status': report.get('status'),
           'dry_run': report.get('dry_run'),
           'source_fingerprint': report.get('source_fingerprint'),
           'targets': {}}
    for name, rep in (report.get('targets') or {}).items():
        first_table = None
        first_error = rep.get('error')
        for table in rep.get('failed') or []:
            reason = ((rep.get('tables') or {}).get(table)
                      or {}).get('reason') or ''
            if 'failed:' in reason:
                first_table = table
                first_error = reason.split('failed:', 1)[1].strip()
                break
            if first_table is None:
                first_table = table
        # Capped/unplanned tables named here too: a partial caused
        # only by a cap hit or an unplanned table previously left
        # the surviving summary line saying "partial" with no table
        # named, so the cause was invisible in the job record tail.
        capped = list(rep.get('capped') or [])
        unplanned = list(rep.get('unplanned') or [])
        entry = {
            'target_fingerprint': rep.get('target_fingerprint'),
            'status': rep.get('status'), 'read': rep.get('read'),
            'written': rep.get('written'),
            'failed_count': len(rep.get('failed') or []),
            'first_failed_table': first_table,
            'first_error': first_error}
        # Only when non-empty: the summary line has a <500-char
        # budget for two targets, so empty categories add nothing.
        if capped:
            entry['capped_count'] = len(capped)
            entry['capped_tables'] = \
                capped[:SUMMARY_TABLE_NAMES_MAX]
        if unplanned:
            entry['unplanned_count'] = len(unplanned)
            entry['unplanned_tables'] = \
                unplanned[:SUMMARY_TABLE_NAMES_MAX]
        out['targets'][name] = entry
    if report.get('error'):
        out['error'] = report['error']
    return out


# -- CLI ------------------------------------------------------------------

def run_cli(argv=None, env=None, now=None, source=None, targets=None):
    """`engine.py db-sync` entry point. Returns (report, exit code);
    the caller prints the report JSON and exits with the code."""
    import argparse
    parser = argparse.ArgumentParser(
        description='Daily DB sync (DB2 -> DB1): dry-run by default.')
    parser.add_argument('--live', action='store_true',
                        help='actually write to the target DB')
    parser.add_argument('--dry-run', action='store_true',
                        help='read only, report what would be copied')
    parser.add_argument('--window-days', type=int,
                        default=WINDOW_DAYS)
    args = parser.parse_args(argv)
    env = os.environ if env is None else env
    live = (args.live or (env.get(LIVE_ENV) or '') == '1') \
        and not args.dry_run
    try:
        return run_sync(now=now, window_days=args.window_days,
                        dry_run=not live, source=source,
                        targets=targets, env=env)
    except Exception as ex:  # noqa: BLE001 - CLI fails closed
        return ({'status': 'failed', 'error': _error_label(ex)}, 1)


if __name__ == '__main__':
    report, code = run_cli(argv=sys.argv[1:])
    print(json.dumps(report))
    sys.exit(code)
