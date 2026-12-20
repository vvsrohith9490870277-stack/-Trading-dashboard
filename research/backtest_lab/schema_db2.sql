-- W54 compact backtest summary schema for DB2 (shared contract with
-- Junior Muse JM-W54 branches, must match exactly)
-- Individual backtest trades stay in local SQLite only and are never
-- written to Turso DB1 DB2 or DB3
CREATE TABLE IF NOT EXISTS backtest_runs (
  run_id TEXT PRIMARY KEY,
  strategy_id TEXT NOT NULL,
  config_hash TEXT NOT NULL,
  code_sha TEXT NOT NULL,
  data_snapshot_date TEXT NOT NULL,
  universe TEXT NOT NULL,
  start_date TEXT NOT NULL,
  end_date TEXT NOT NULL,
  initial_capital REAL NOT NULL,
  charges_model TEXT NOT NULL,
  slippage_bps REAL NOT NULL,
  created_at TEXT NOT NULL,
  host_role TEXT NOT NULL,
  summary_hash TEXT NOT NULL,
  pit_confidence_note TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS backtest_runs_strat_created_idx ON backtest_runs(strategy_id, created_at);
CREATE TABLE IF NOT EXISTS backtest_windows (
  run_id TEXT NOT NULL,
  window TEXT NOT NULL,
  net_pnl REAL NOT NULL,
  gross_profit REAL NOT NULL,
  gross_loss REAL NOT NULL,
  profit_factor REAL,
  closed_trades INTEGER NOT NULL,
  win_pct REAL,
  expectancy REAL,
  avg_win REAL,
  avg_loss REAL,
  largest_win REAL,
  largest_loss REAL,
  max_dd_close REAL,
  max_dd_intra REAL,
  max_dd_peak_date TEXT,
  max_dd_trough_date TEXT,
  cagr REAL,
  sharpe REAL,
  sharpe_rf0 REAL,
  sortino REAL,
  calmar REAL,
  exposure_pct REAL,
  avg_bars_held REAL,
  charges_total REAL NOT NULL,
  benchmark_return REAL,
  alpha REAL,
  regime_json TEXT NOT NULL,
  yearly_json TEXT NOT NULL,
  PRIMARY KEY (run_id, window)
);
CREATE TABLE IF NOT EXISTS backtest_equity_monthly (
  run_id TEXT NOT NULL,
  month TEXT NOT NULL,
  equity REAL NOT NULL,
  drawdown REAL NOT NULL,
  benchmark REAL,
  PRIMARY KEY (run_id, month)
);
CREATE TABLE IF NOT EXISTS signal_backtest_snapshots (
  trade_date TEXT NOT NULL,
  symbol TEXT NOT NULL,
  isin TEXT NOT NULL,
  strategy_id TEXT NOT NULL,
  scan_hash TEXT NOT NULL,
  runner_id TEXT NOT NULL,
  strategy_run_id TEXT NOT NULL,
  stock_trades_n INTEGER NOT NULL,
  stock_win_pct REAL,
  stock_avg_r REAL,
  stock_net_pnl_inr REAL,
  stock_max_dd_inr REAL,
  stock_listing_year INTEGER,
  low_sample_flag INTEGER NOT NULL,
  computed_at TEXT NOT NULL,
  PRIMARY KEY (trade_date, symbol, strategy_id, scan_hash)
);
CREATE INDEX IF NOT EXISTS signal_bt_snap_date_idx ON signal_backtest_snapshots(trade_date, strategy_id);
