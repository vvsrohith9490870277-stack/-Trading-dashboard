-- SM-8 (W53): isolated live forward shadow-paper tables for the Rs15k
-- multi-week swing sleeve.  Shared schema contract with Junior Muse's
-- JM-7 read-only dashboard tab: table/column names are exact, do not
-- rename.  Strictly additive; writes go ONLY to swing15k_shadow_*.
-- Track A / paper_v2 tables are never touched by this sleeve.

CREATE TABLE IF NOT EXISTS swing15k_shadow_runs (
    run_date TEXT PRIMARY KEY,
    regime TEXT,
    sleeve_capital_inr REAL,
    cash_inr REAL,
    open_risk_inr REAL,
    realized_pnl_inr REAL,
    unrealized_pnl_inr REAL,
    drawdown_inr REAL,
    paused_for_dd INTEGER,
    candidate_count INTEGER,
    notes TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS swing15k_shadow_candidates (
    run_date TEXT,
    symbol TEXT,
    strategy_id TEXT,
    score REAL,
    entry_ref REAL,
    stop_price REAL,
    gap_skip_ceiling REAL,
    gtt_limit_price REAL,
    qty INTEGER,
    ticket_inr REAL,
    risk_inr REAL,
    sector TEXT,
    status TEXT,
    skip_reason TEXT,
    PRIMARY KEY (run_date, symbol, strategy_id)
);

CREATE TABLE IF NOT EXISTS swing15k_shadow_positions (
    position_id TEXT PRIMARY KEY,
    symbol TEXT,
    strategy_id TEXT,
    sector TEXT,
    entry_date TEXT,
    entry_price REAL,
    stop_price REAL,
    trail_stop REAL,
    qty INTEGER,
    risk_inr REAL,
    days_held INTEGER,
    last_close REAL,
    unrealized_pnl_inr REAL,
    status TEXT,
    updated_at TEXT
);

CREATE TABLE IF NOT EXISTS swing15k_shadow_trades (
    trade_id TEXT PRIMARY KEY,
    symbol TEXT,
    strategy_id TEXT,
    entry_date TEXT,
    exit_date TEXT,
    entry_price REAL,
    exit_price REAL,
    qty INTEGER,
    gross_pnl_inr REAL,
    charges_groww_inr REAL,
    net_pnl_groww_inr REAL,
    r_multiple REAL,
    exit_reason TEXT
);
