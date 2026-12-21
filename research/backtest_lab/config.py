"""Shared configuration for the W54 local backtest lab.

Every threshold, window definition, charge preset and safety limit used
by the backtest lab lives here (standing rule: zero hardcoding in the
engine, warehouse, publisher or runners).  Nothing in this module reads
the network, Turso or any live database.

Charge presets are *configurable estimates* for research backtests, not
a broker contract note.  Verify a preset against the broker's current
tariff before using its output for a real-money decision.
"""
import hashlib
import json
import os
from dataclasses import asdict, dataclass, field
from datetime import date
from pathlib import Path

# Window labels published to DB2.  Order is part of the contract with
# Junior Muse's JM-W54 branches: ALL, 1Y, 3Y, 5Y, 8Y, 15Y.
WINDOWS = ('ALL', '1Y', '3Y', '5Y', '8Y', '15Y')
WINDOW_YEARS = {'ALL': None, '1Y': 1, '3Y': 3, '5Y': 5, '8Y': 8,
                '15Y': 15}
REGIMES = ('BULL', 'PULLBACK', 'CHOPPY', 'BEAR')

# NSE Bhavcopy format switch: legacy cmDDmmmYYYYbhav.csv.zip through
# 2024-07-05, CM-UDiFF BhavCopy_NSE_CM_... from 2024-07-08 (NSE
# circular 62424).  The ingest layer picks the URL template by date;
# the parser itself auto-detects by header so a mis-dated file still
# parses or fails loudly.
UDIFF_START = date(2024, 7, 8)
# Legacy host is nsearchives, not archives: probed 2026-12-20,
# archives.nseindia.com returns HTTP 403 for pre-2016 legacy zips
# (2015-01-01) while nsearchives serves 2008/2012/2014/2015/2016
# with HTTP 200.  Manifest keys are URLs, so switching host makes a
# reseed re-download manifested days once (idempotent upserts).
LEGACY_BHAVCOPY_URL = (
    'https://nsearchives.nseindia.com/content/historical/EQUITIES/'
    '{year}/{mon}/cm{day}{mon}{year}bhav.csv.zip')
UDIFF_BHAVCOPY_URL = (
    'https://nsearchives.nseindia.com/content/cm/'
    'BhavCopy_NSE_CM_0_0_0_{yyyymmdd}_F_0000.csv.zip')
# Daily index close file (all indices, one row each).  The Nifty 50
# row feeds index_bars for benchmark scaling + regime labels; without
# it both silently degrade to empty (W55 real-data bug).
INDEX_BHAVCOPY_URL = (
    'https://nsearchives.nseindia.com/content/indices/'
    'ind_close_all_{ddmmyyyy}.csv')
# index_bars.index_name -> display name in the index file.
INDEX_DISPLAY_NAMES = {'NIFTY50': 'Nifty 50'}

# The archive DB (paper_v1 / tradinghistory) must never be read from or
# written to by any backtest-lab code.  Matched case-insensitively as
# substrings, mirroring daily_db_sync.ARCHIVE_URL_MARKERS.
FORBIDDEN_DB_MARKERS = ('tradinghistory', 'tradinghistory-rohithvvs',
                        'paper_v1', 'paper-v1')

LOCAL_DB_ENV = 'LOCAL_OHLCV_DB'
DEFAULT_LOCAL_DB = '~/trading-data/nse_18y.sqlite'


@dataclass(frozen=True)
class ChargePreset:
    """Per-leg delivery charge model.  Rates are fractions of turnover.

    brokerage = min(brokerage_cap_inr, brokerage_rate * turnover) when a
    cap is set, else brokerage_rate * turnover.  ``dp_inr`` is charged
    once per sell leg (per ISIN/day in reality; the engine sells a
    position in one leg, so per-leg is the same thing here).
    """
    name: str
    brokerage_rate: float = 0.0
    brokerage_cap_inr: float = None
    stt_rate: float = 0.0
    stt_sides: tuple = ('BUY', 'SELL')
    exchange_rate: float = 0.0
    sebi_rate: float = 0.0
    stamp_rate: float = 0.0
    stamp_sides: tuple = ('BUY',)
    gst_rate: float = 0.0
    dp_inr: float = 0.0


CHARGE_PRESETS = {
    # Zero-cost preset for gross-return diagnostics only.  Never present
    # its output as net P&L.
    'none': ChargePreset(name='none'),
    # Groww equity-delivery estimate: brokerage min(Rs20, 0.1%),
    # STT 0.1% both sides, exchange ~0.00307%, SEBI 0.0001%,
    # stamp 0.015% buy, GST 18% on brokerage+exchange+SEBI,
    # DP Rs13.5 + 18% GST = Rs15.93 on sell. Estimate: verify.
    'groww': ChargePreset(
        name='groww',
        brokerage_rate=0.001, brokerage_cap_inr=20.0,
        stt_rate=0.001, exchange_rate=0.0000307, sebi_rate=0.000001,
        stamp_rate=0.00015, gst_rate=0.18, dp_inr=15.93),
    # Fyers delivery estimate aligned with the repo charge_rates.json
    # fractions (brokerage min(Rs20, 0.3%), STT 0.1% both sides,
    # exchange 0.0030699%, SEBI 0.0001%, stamp 0.015% buy, GST 18%,
    # DP Rs12.50 + 18% GST).  The frozen charge files are NOT read at
    # runtime; this preset is a copy that must be re-checked if the
    # frozen policy version changes.
    'fyers': ChargePreset(
        name='fyers',
        brokerage_rate=0.003, brokerage_cap_inr=20.0,
        stt_rate=0.001, exchange_rate=0.000030699, sebi_rate=0.000001,
        stamp_rate=0.00015, gst_rate=0.18, dp_inr=14.75),
    # Upstox/Angel delivery estimates: brokerage min(Rs20, 0.1%),
    # same statutory rates as Groww, DP estimate incl. GST.
    # Zerodha delivery brokerage is zero; DP estimate incl. GST.
    # All estimates: verify against current tariff before live use.
    'upstox': ChargePreset(
        name='upstox',
        brokerage_rate=0.001, brokerage_cap_inr=20.0,
        stt_rate=0.001, exchange_rate=0.0000307, sebi_rate=0.000001,
        stamp_rate=0.00015, gst_rate=0.18, dp_inr=18.5),
    'angel': ChargePreset(
        name='angel',
        brokerage_rate=0.001, brokerage_cap_inr=20.0,
        stt_rate=0.001, exchange_rate=0.0000307, sebi_rate=0.000001,
        stamp_rate=0.00015, gst_rate=0.18, dp_inr=20.0),
    'zerodha': ChargePreset(
        name='zerodha',
        brokerage_rate=0.0, brokerage_cap_inr=0.0,
        stt_rate=0.001, exchange_rate=0.0000307, sebi_rate=0.000001,
        stamp_rate=0.00015, gst_rate=0.18, dp_inr=15.34),
}

# Broker keys in contract order (Junior UI/API).
BROKER_KEYS = ('groww', 'upstox', 'fyers', 'angel', 'zerodha', 'none')


@dataclass(frozen=True)
class BacktestConfig:
    """All tunable backtest-lab parameters in one frozen object."""
    # Adjustment / quarantine
    jump_gate: float = 0.35            # >35% adjusted jump quarantines
    # Engine fills
    slippage_bps: float = 5.0
    entry_gap_max_ratio: float = 1.015  # skip entry if open > trigger*this
    max_defer_sessions: int = 20       # circuit / 0-volume deferral cap
    max_carry_sessions: int = 20       # delisting mark carry cap
    delisting_haircut: float = -0.20   # forced-exit haircut on last close
    tradeable_series: tuple = ('EQ',)
    initial_capital: float = 500000.0
    ticket_cap_inr: float = 50000.0
    risk_per_trade_inr: float = 5000.0
    charges_model: str = 'groww'
    # Generic research strategy (morning runner).  This is a labelled
    # proxy trend strategy, NOT a reimplementation of frozen S1-S7.
    sma_fast: int = 20
    sma_slow: int = 50
    stop_pct: float = 0.08
    target_pct: float = 0.16
    max_hold_sessions: int = 60
    # Metrics
    sharpe_rf: float = 0.02            # TradingView default risk-free
    sharpe_min_months: int = 12
    low_sample_min_trades: int = 5     # low_sample_flag if N < this
    hash_float_precision: int = 6
    # Ingest politeness / bounds
    http_throttle_seconds: float = 1.0
    http_timeout_seconds: float = 60.0
    seed_start: str = '2008-01-01'
    delta_default_days: int = 7
    # Fail fast when this many consecutive weekdays error (e.g. an
    # upstream 403 block) instead of churning the whole range.
    max_consecutive_errors: int = 10
    progress_every_weekdays: int = 25
    # Publisher / morning runner bounds (Turso read/write discipline)
    max_publish_rows_per_run: int = 260
    max_snapshot_rows_per_run: int = 100
    max_candidate_signals: int = 49    # <50 Turso reads for candidates
    max_lab_symbols: int = 100          # bounded lab universe per run
    min_lab_bars: int = 60              # EQ bars needed for universe
    # A day where more than this fraction of equity rows are malformed
    # is a column-mapping/header break, not isolated bad rows: raise.
    max_skipped_bad_row_fraction: float = 0.5
    index_name: str = 'NIFTY50'
    windows: tuple = field(default=WINDOWS)

    def __post_init__(self):
        if not 0 < self.jump_gate < 1:
            raise ValueError('jump_gate must be in (0, 1)')
        if self.slippage_bps < 0:
            raise ValueError('slippage_bps must be >= 0')
        if self.entry_gap_max_ratio < 1:
            raise ValueError('entry_gap_max_ratio must be >= 1')
        if self.max_defer_sessions < 0 or self.max_carry_sessions < 0:
            raise ValueError('defer/carry session caps must be >= 0')
        if not -1 < self.delisting_haircut <= 0:
            raise ValueError('delisting_haircut must be in (-1, 0]')
        if self.initial_capital <= 0 or self.ticket_cap_inr <= 0:
            raise ValueError('capital and ticket cap must be > 0')
        if self.risk_per_trade_inr <= 0:
            raise ValueError('risk_per_trade_inr must be > 0')
        if self.charges_model not in CHARGE_PRESETS:
            raise ValueError('unknown charges_model: %r'
                             % (self.charges_model,))
        if self.sma_fast < 1 or self.sma_slow <= self.sma_fast:
            raise ValueError('need 1 <= sma_fast < sma_slow')
        if not 0 < self.stop_pct < 1 or self.target_pct <= 0:
            raise ValueError('stop_pct in (0,1), target_pct > 0 required')
        if self.sharpe_min_months < 2:
            raise ValueError('sharpe_min_months must be >= 2')
        if self.low_sample_min_trades < 1:
            raise ValueError('low_sample_min_trades must be >= 1')
        if tuple(self.windows) != WINDOWS:
            raise ValueError('windows contract is fixed: %r' % (WINDOWS,))
        if self.max_consecutive_errors < 1:
            raise ValueError('max_consecutive_errors must be >= 1')
        if self.progress_every_weekdays < 1:
            raise ValueError('progress_every_weekdays must be >= 1')
        if self.http_throttle_seconds < 0:
            raise ValueError('http_throttle_seconds must be >= 0')
        if self.min_lab_bars < 1:
            raise ValueError('min_lab_bars must be >= 1')
        if not 0 <= self.max_skipped_bad_row_fraction < 1:
            raise ValueError(
                'max_skipped_bad_row_fraction must be in [0, 1)')

    def charge_preset(self):
        return CHARGE_PRESETS[self.charges_model]


DEFAULT_CONFIG = BacktestConfig()


def config_hash(config=DEFAULT_CONFIG):
    """Canonical SHA-256 of the config (sorted keys, stable floats)."""
    payload = asdict(config)
    payload['charge_preset'] = asdict(config.charge_preset())
    text = json.dumps(payload, sort_keys=True, separators=(',', ':'),
                      default=str)
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def resolve_local_db(cli_value=None, env=None):
    """Local warehouse path: CLI > $LOCAL_OHLCV_DB > default."""
    env = os.environ if env is None else env
    raw = cli_value or env.get(LOCAL_DB_ENV) or DEFAULT_LOCAL_DB
    return Path(raw).expanduser()


def pit_confidence_note(start_date):
    """Honest point-in-time universe confidence for a backtest start.

    Nifty 500 PIT membership is clean from 2015, snapshot-anchored and
    usable 2013-2014, and indicative only 2008-2012 (press-release
    walk-back with cardinality drift).  Never claim a bias-free
    2008 universe.
    """
    if isinstance(start_date, str):
        start_date = date.fromisoformat(start_date)
    if start_date >= date(2015, 1, 1):
        return 'PIT universe strong (2015+)'
    if start_date >= date(2013, 1, 1):
        return 'PIT universe usable (2013-2014 snapshot-anchored)'
    return 'PIT universe indicative only (2008-2012 walk-back, drift)'


def assert_db_url_allowed(url):
    """Fail closed on the archive DB.  Returns the url unchanged."""
    text = str(url or '').lower()
    for marker in FORBIDDEN_DB_MARKERS:
        if marker in text:
            raise ValueError(
                'forbidden database (archive/paper_v1): refusing %r'
                % (marker,))
    return url
