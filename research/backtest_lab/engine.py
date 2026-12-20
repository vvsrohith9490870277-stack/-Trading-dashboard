"""TradingView-parity pessimistic bar-by-bar backtest engine.

Rules (stricter than TradingView where stated):
1. Signals compute on adjusted bars <= t; fills, integer qty and
   charges use raw tradable prices at t+1 open +/- slippage.  Entry
   is skipped when open > trigger * config.entry_gap_max_ratio.
2. Same bar stop+target both inside [low, high]: stop fills first.
3. Gap through stop fills at min(stop, open) minus slippage.
4. Circuit-locked / 0-volume / non-EQ series / quarantined bars never
   fill: entries and exits defer to the next tradable bar and
   deferrals are counted.  A delisted holding carries at most
   config.max_carry_sessions, then force-exits at last close plus
   config.delisting_haircut, counted in the result.
5. Optional trailing stop (frozen S7): high-water H starts at the
   entry fill, active stop = (1 - trailing_stop_pct) * H from the
   entry session; H updates only after a completed close
   (H = max(H, close), no intraday/high update, no retroactive
   current-close stop).  Priority at the open: trail_gap
   (open <= prior active stop, fill at open) before a queued
   signal_exit, then trail_touch (low <= active stop, fill at
   stop).  H/stop are tracked in adjusted terms so a split
   mid-holding cannot false-trigger; fills convert to raw.
6. Deterministic: sorted ISIN tie-breaks everywhere, no randomness,
   canonical summary hash (metrics.canonical_hash).

Stop/target/trigger in a SignalIntent are in *adjusted* price terms
(as a strategy sees them); the engine converts to raw terms at the
fill bar via that bar's adjustment factor, so a split between signal
and fill cannot corrupt quantity or P&L.
"""
import math
from dataclasses import dataclass, field

from .config import DEFAULT_CONFIG
from .metrics import canonical_hash


@dataclass(frozen=True)
class BarPoint:
    trade_date: str
    isin: str
    symbol: str
    series: str
    adj_open: float
    adj_high: float
    adj_low: float
    adj_close: float
    raw_open: float
    raw_high: float
    raw_low: float
    raw_close: float
    volume: float
    break_flag: int = 0
    quarantined: bool = False

    @property
    def factor(self):
        """Adjustment factor adj/raw at this bar (1.0 if unknown)."""
        if self.raw_close and self.raw_close > 0:
            return self.adj_close / self.raw_close
        return 1.0

    @property
    def locked(self):
        return (self.raw_open == self.raw_high == self.raw_low
                == self.raw_close)


@dataclass(frozen=True)
class SignalIntent:
    isin: str
    trigger_adj: float
    # None = no stop/target exit (frozen S1-S7 signal exits).  Explicit
    # values keep the pessimistic stop/target logic for unit tests and
    # labelled research strategies.
    stop_adj: float = None
    target_adj: float = None
    # e.g. 0.10 = exit 10% below the close high-water mark (S7).
    trailing_stop_pct: float = None
    risk_inr: float = None
    qty: int = None
    max_hold_sessions: int = None


@dataclass
class Trade:
    isin: str
    symbol: str
    entry_date: str
    entry_price: float
    qty: int
    exit_date: str = None
    exit_price: float = None
    exit_reason: str = None
    gross_pnl: float = None
    charges: float = 0.0
    net_pnl: float = None
    r_multiple: float = None
    mae_pct: float = 0.0
    mfe_pct: float = 0.0
    bars_held: int = 0
    deferrals: int = 0

    def as_dict(self):
        return {k: getattr(self, k) for k in (
            'isin', 'symbol', 'entry_date', 'entry_price', 'qty',
            'exit_date', 'exit_price', 'exit_reason', 'gross_pnl',
            'charges', 'net_pnl', 'r_multiple', 'mae_pct', 'mfe_pct',
            'bars_held', 'deferrals')}


@dataclass
class _Position:
    trade: Trade
    stop_raw: float
    target_raw: float
    initial_risk_per_share: float
    entry_charges: float
    max_hold_sessions: int
    last_bar_date: str
    last_raw_close: float
    sessions_without_bar: int = 0
    pending_signal_exit: bool = False
    trailing_stop_pct: float = None
    high_water_adj: float = None
    trail_stop_adj: float = None


@dataclass
class _Pending:
    intent: SignalIntent
    signal_date: str
    sessions_waited: int = 0
    deferrals: int = 0


@dataclass
class BacktestResult:
    trades: list                 # closed Trade list
    open_trades: list            # Trade list, exit fields None
    equity: list                 # [(date, close_eq, intra_eq)]
    daily_exposure: list         # [(date, has_position)]
    counters: dict
    final_cash: float
    config: object = DEFAULT_CONFIG

    def exposure_by_window(self, end_date):
        from .windows import in_window
        result = {}
        for window in self.config.windows:
            days = [has for day, has in self.daily_exposure
                    if in_window(day, end_date, window)]
            result[window] = (100.0 * sum(days) / len(days)
                              if days else None)
        return result

    def summary_hash(self):
        return canonical_hash({
            'trades': [t.as_dict() for t in self.trades],
            'open': [t.as_dict() for t in self.open_trades],
            'counters': self.counters,
            'final_cash': self.final_cash,
        }, self.config)


class HistoryView:
    """Bars <= current date only.  This is the look-ahead barrier:
    a strategy physically cannot see bar t+1 through this view."""

    def __init__(self, bars_by_isin, upto_date, dates_by_isin=None):
        self._bars = bars_by_isin
        self.upto_date = upto_date
        self._dates = dates_by_isin or {
            isin: [b.trade_date for b in bars]
            for isin, bars in bars_by_isin.items()}
        self._count = {}

    def _visible(self, isin):
        if isin not in self._count:
            import bisect
            self._count[isin] = bisect.bisect_right(
                self._dates.get(isin, []), self.upto_date)
        return self._count[isin]

    def isins(self):
        return sorted(self._bars)

    def bars(self, isin):
        return self._bars.get(isin, ())[:self._visible(isin)]

    def tail(self, isin, count):
        if count <= 0:
            return ()
        visible = self._visible(isin)
        return self._bars.get(isin, ())[max(0, visible - count):visible]

    def last(self, isin):
        visible = self._visible(isin)
        return self._bars[isin][visible - 1] if visible else None


def compute_charges(preset, side, turnover):
    """Delivery charges for one leg, rounded to paise."""
    if side not in ('BUY', 'SELL'):
        raise ValueError('side must be BUY or SELL')
    if turnover < 0:
        raise ValueError('turnover must be >= 0')
    brokerage = preset.brokerage_rate * turnover
    if preset.brokerage_cap_inr is not None:
        brokerage = min(brokerage, preset.brokerage_cap_inr)
    stt = preset.stt_rate * turnover if side in preset.stt_sides else 0.0
    exchange = preset.exchange_rate * turnover
    sebi = preset.sebi_rate * turnover
    stamp = preset.stamp_rate * turnover \
        if side in preset.stamp_sides else 0.0
    gst = preset.gst_rate * (brokerage + exchange + sebi)
    dp = preset.dp_inr if side == 'SELL' else 0.0
    return round(brokerage + stt + exchange + sebi + stamp + gst + dp, 2)


def _tradable(bar, config):
    return (bar is not None and bar.volume > 0 and not bar.locked
            and not bar.quarantined
            and bar.series in config.tradeable_series)


def run_backtest(bars_by_isin, strategy, config=DEFAULT_CONFIG,
                 start_date=None, end_date=None, exit_signal_fn=None):
    """Run ``strategy(date, history, busy_isins) -> [SignalIntent]``.

    ``bars_by_isin`` maps ISIN -> iterable of BarPoint ascending.
    Warm-up bars before start_date feed indicators but cannot fill;
    signals only fire on dates in [start_date, end_date].

    ``exit_signal_fn(day, open_positions)`` is evaluated at each
    close (open_positions: isin -> Trade) and returns ISINs whose
    exit condition fired that session; they fill at the next
    tradable session's open with reason 'signal_exit'.  When not
    passed, a strategy attribute ``exit_dates_by_isin``
    ({isin: {dates}}) is used the same way.  Zero look-ahead: an
    exit condition on t can only fill at t+1 or later (deferrals).
    """
    if exit_signal_fn is None:
        exit_dates = getattr(strategy, 'exit_dates_by_isin', None)
        if exit_dates is not None:
            def exit_signal_fn(day, open_positions,
                               _dates=exit_dates):
                return [isin for isin in open_positions
                        if day in _dates.get(isin, ())]
    bars_by_isin = {isin: tuple(sorted(bars, key=lambda b: b.trade_date))
                    for isin, bars in sorted(bars_by_isin.items())}
    bar_on = {}
    all_dates = set()
    for isin, bars in bars_by_isin.items():
        for bar in bars:
            bar_on[(isin, bar.trade_date)] = bar
            all_dates.add(bar.trade_date)
    dates_by_isin = {isin: [b.trade_date for b in bars]
                     for isin, bars in bars_by_isin.items()}
    dates = sorted(d for d in all_dates
                   if (start_date is None or d >= start_date)
                   and (end_date is None or d <= end_date))
    if not dates:
        raise ValueError('no bars in backtest range')
    preset = config.charge_preset()
    slip = config.slippage_bps / 10000.0
    cash = config.initial_capital
    positions = {}       # isin -> _Position
    pending = []         # [_Pending], signal order, ISIN tie-break
    closed = []
    equity = []
    daily_exposure = []
    counters = {'signals': 0, 'entries': 0, 'skipped_gap': 0,
                'skipped_qty': 0, 'expired_pending': 0,
                'entry_deferrals': 0, 'exit_deferrals': 0,
                'delisting_exits': 0, 'blocked_series': 0}

    def close_position(pos, exit_date, exit_price, reason):
        nonlocal cash
        trade = pos.trade
        charges = compute_charges(preset, 'SELL',
                                  exit_price * trade.qty)
        cash += exit_price * trade.qty - charges
        trade.exit_date = exit_date
        trade.exit_price = exit_price
        trade.exit_reason = reason
        trade.gross_pnl = (exit_price - trade.entry_price) * trade.qty
        trade.charges = round(pos.entry_charges + charges, 2)
        trade.net_pnl = round(trade.gross_pnl - trade.charges, 2)
        risk_total = pos.initial_risk_per_share * trade.qty
        trade.r_multiple = (trade.net_pnl / risk_total
                            if risk_total > 0 else None)
        closed.append(trade)
        del positions[trade.isin]

    for day in dates:
        # 1. Exits / marks for open positions (sorted ISIN).
        for isin in sorted(list(positions)):
            pos = positions[isin]
            bar = bar_on.get((isin, day))
            if bar is None:
                pos.sessions_without_bar += 1
                if pos.sessions_without_bar > config.max_carry_sessions:
                    counters['delisting_exits'] += 1
                    exit_price = pos.last_raw_close * \
                        (1.0 + config.delisting_haircut)
                    close_position(pos, day, exit_price,
                                   'delisting_haircut')
                continue
            pos.sessions_without_bar = 0
            pos.last_bar_date = day
            pos.last_raw_close = bar.raw_close
            trade = pos.trade
            trade.bars_held += 1
            trade.mae_pct = min(trade.mae_pct,
                                bar.raw_low / trade.entry_price - 1.0)
            trade.mfe_pct = max(trade.mfe_pct,
                                bar.raw_high / trade.entry_price - 1.0)
            if not _tradable(bar, config):
                counters['exit_deferrals'] += 1
                trade.deferrals += 1
                continue
            if pos.trail_stop_adj is not None \
                    and bar.adj_open <= pos.trail_stop_adj:
                # Frozen priority: trail_gap at the open beats a
                # queued signal (SMA50) exit at the same open.
                close_position(pos, day,
                               bar.raw_open * (1.0 - slip),
                               'trail_gap')
                continue
            if pos.pending_signal_exit:
                close_position(pos, day,
                               bar.raw_open * (1.0 - slip),
                               'signal_exit')
                continue
            stop, target = pos.stop_raw, pos.target_raw
            if stop is not None and bar.raw_open <= stop:
                fill = min(stop, bar.raw_open) * (1.0 - slip)
                close_position(pos, day, fill, 'gap_stop')
            elif target is not None and bar.raw_open >= target:
                fill = bar.raw_open * (1.0 - slip)
                close_position(pos, day, fill, 'gap_target')
            elif stop is not None and target is not None \
                    and bar.raw_low <= stop and bar.raw_high >= target:
                # Pessimistic: stop before target in the same bar.
                close_position(pos, day, stop * (1.0 - slip), 'stop')
            elif stop is not None and bar.raw_low <= stop:
                close_position(pos, day, stop * (1.0 - slip), 'stop')
            elif pos.trail_stop_adj is not None \
                    and bar.adj_low <= pos.trail_stop_adj:
                close_position(
                    pos, day,
                    pos.trail_stop_adj / bar.factor * (1.0 - slip),
                    'trail_touch')
            elif target is not None and bar.raw_high >= target:
                close_position(pos, day, target * (1.0 - slip),
                               'target')
            elif pos.max_hold_sessions is not None \
                    and trade.bars_held >= pos.max_hold_sessions:
                close_position(pos, day,
                               bar.raw_close * (1.0 - slip), 'time_exit')

        # 2. Pending entries fill at today's open (t+1 after signal).
        still_pending = []
        for pend in sorted(pending, key=lambda p: p.intent.isin):
            intent = pend.intent
            if intent.isin in positions:
                continue
            bar = bar_on.get((intent.isin, day))
            if not _tradable(bar, config):
                pend.sessions_waited += 1
                pend.deferrals += 1
                counters['entry_deferrals'] += 1
                if bar is not None and bar.series \
                        not in config.tradeable_series:
                    counters['blocked_series'] += 1
                if pend.sessions_waited > config.max_defer_sessions:
                    counters['expired_pending'] += 1
                else:
                    still_pending.append(pend)
                continue
            factor = bar.factor
            trigger_raw = intent.trigger_adj / factor
            if bar.raw_open > trigger_raw * config.entry_gap_max_ratio:
                counters['skipped_gap'] += 1
                continue
            entry = bar.raw_open * (1.0 + slip)
            stop_raw = (intent.stop_adj / factor
                        if intent.stop_adj is not None else None)
            target_raw = (intent.target_adj / factor
                          if intent.target_adj is not None else None)
            if (stop_raw is not None and stop_raw >= entry) or \
                    (target_raw is not None and target_raw <= entry):
                counters['skipped_qty'] += 1
                continue
            # Risk distance for sizing / R-multiple: explicit stop,
            # else the trailing stop's initial distance, else the
            # nominal config distance (never activates a stop).
            if stop_raw is not None:
                risk_per_share = entry - stop_raw
            elif intent.trailing_stop_pct is not None:
                risk_per_share = entry * intent.trailing_stop_pct
            else:
                risk_per_share = entry * config.stop_pct
            if intent.qty is not None:
                qty = intent.qty
            else:
                risk = intent.risk_inr \
                    if intent.risk_inr is not None \
                    else config.risk_per_trade_inr
                qty = int(math.floor(min(
                    risk / risk_per_share,
                    config.ticket_cap_inr / entry,
                    cash / entry)))
            while qty >= 1 and qty * entry + compute_charges(
                    preset, 'BUY', qty * entry) > cash:
                qty -= 1
            if qty < 1:
                counters['skipped_qty'] += 1
                continue
            charges = compute_charges(preset, 'BUY', qty * entry)
            cash -= qty * entry + charges
            trade = Trade(
                isin=intent.isin, symbol=bar.symbol, entry_date=day,
                entry_price=entry, qty=qty, charges=charges,
                bars_held=1, deferrals=pend.deferrals,
                mae_pct=min(0.0, bar.raw_low / entry - 1.0),
                mfe_pct=max(0.0, bar.raw_high / entry - 1.0))
            high_water_adj = (entry * factor
                              if intent.trailing_stop_pct is not None
                              else None)
            positions[intent.isin] = _Position(
                trade=trade, stop_raw=stop_raw, target_raw=target_raw,
                initial_risk_per_share=risk_per_share,
                entry_charges=charges,
                max_hold_sessions=intent.max_hold_sessions,
                last_bar_date=day, last_raw_close=bar.raw_close,
                trailing_stop_pct=intent.trailing_stop_pct,
                high_water_adj=high_water_adj,
                trail_stop_adj=(
                    (1.0 - intent.trailing_stop_pct) * high_water_adj
                    if high_water_adj is not None else None))
            counters['entries'] += 1
            # Entry-bar stop/target check (pessimistic, as TV does):
            # the fill was at the open, the rest of the bar is live.
            pos = positions[intent.isin]
            if stop_raw is not None and target_raw is not None \
                    and bar.raw_low <= stop_raw \
                    and bar.raw_high >= target_raw:
                close_position(pos, day, stop_raw * (1.0 - slip), 'stop')
            elif stop_raw is not None and bar.raw_low <= stop_raw:
                close_position(pos, day, stop_raw * (1.0 - slip), 'stop')
            elif pos.trail_stop_adj is not None \
                    and bar.adj_low <= pos.trail_stop_adj:
                # Entry-day stop is active immediately (frozen S7).
                close_position(
                    pos, day,
                    pos.trail_stop_adj / factor * (1.0 - slip),
                    'trail_touch')
            elif target_raw is not None and bar.raw_high >= target_raw:
                close_position(pos, day, target_raw * (1.0 - slip),
                               'target')
        pending = still_pending

        # 3. Equity mark (close and intrabar-low).
        close_eq = cash
        intra_eq = cash
        for isin, pos in positions.items():
            bar = bar_on.get((isin, day))
            mark = bar.raw_close if bar is not None \
                else pos.last_raw_close
            intra = bar.raw_low if bar is not None else mark
            close_eq += pos.trade.qty * mark
            intra_eq += pos.trade.qty * intra
        equity.append((day, close_eq, intra_eq))
        daily_exposure.append((day, 1 if positions else 0))

        # 3a. Trailing high-water updates after the completed
        # close only; the new stop applies from the next session
        # (no intraday/high update, no retroactive stop today).
        for isin, pos in positions.items():
            if pos.trailing_stop_pct is None:
                continue
            bar = bar_on.get((isin, day))
            if bar is None or bar.quarantined or bar.volume <= 0 \
                    or bar.adj_close <= 0:
                continue
            if bar.adj_close > pos.high_water_adj:
                pos.high_water_adj = bar.adj_close
                pos.trail_stop_adj = (1.0 - pos.trailing_stop_pct) \
                    * pos.high_water_adj

        # 3b. Exit conditions at today's close -> fill next open.
        if exit_signal_fn is not None and positions:
            open_trades = {isin: pos.trade
                           for isin, pos in positions.items()}
            for isin in exit_signal_fn(day, open_trades) or []:
                pos = positions.get(isin)
                if pos is not None \
                        and pos.trade.entry_date <= day:
                    pos.pending_signal_exit = True

        # 4. Signals at today's close, history strictly <= today.
        busy = set(positions) | {p.intent.isin for p in pending}
        intents = strategy(
            day, HistoryView(bars_by_isin, day, dates_by_isin), busy) \
            or []
        for intent in sorted(intents, key=lambda i: i.isin):
            if intent.isin in busy:
                continue
            if (intent.stop_adj is not None
                    and intent.stop_adj >= intent.trigger_adj) \
                    or (intent.target_adj is not None
                        and intent.target_adj <= intent.trigger_adj):
                raise ValueError(
                    'bad intent for %s: need stop < trigger < target'
                    % intent.isin)
            if intent.trailing_stop_pct is not None and not (
                    0.0 < intent.trailing_stop_pct < 1.0):
                raise ValueError(
                    'bad intent for %s: trailing_stop_pct must be '
                    'in (0, 1), got %r'
                    % (intent.isin, intent.trailing_stop_pct))
            pending.append(_Pending(intent=intent, signal_date=day))
            busy.add(intent.isin)
            counters['signals'] += 1

    open_trades = [positions[isin].trade for isin in sorted(positions)]
    closed.sort(key=lambda t: (t.exit_date, t.isin, t.entry_date))
    return BacktestResult(trades=closed, open_trades=open_trades,
                          equity=equity, daily_exposure=daily_exposure,
                          counters=counters, final_cash=cash,
                          config=config)


def sma_trend_strategy(config=DEFAULT_CONFIG):
    """Generic labelled research strategy (NOT frozen S1-S7).

    Entry when SMA(fast) crosses above SMA(slow) with adjusted
    close above SMA(fast); stop/target from config percentages.
    """
    def strategy(day, history, busy_isins):
        intents = []
        for isin in history.isins():
            if isin in busy_isins:
                continue
            bars = history.tail(isin, config.sma_slow + 1)
            if len(bars) < config.sma_slow + 1:
                continue
            if bars[-1].trade_date != day or bars[-1].quarantined \
                    or bars[-1].break_flag:
                continue
            closes = [b.adj_close for b in bars]
            sma_fast = sum(closes[-config.sma_fast:]) / config.sma_fast
            sma_slow = sum(closes[-config.sma_slow:]) / config.sma_slow
            prev_fast = sum(closes[-config.sma_fast - 1:-1]) \
                / config.sma_fast
            prev_slow = sum(closes[-config.sma_slow - 1:-1]) \
                / config.sma_slow
            if closes[-1] > sma_fast > sma_slow \
                    and prev_fast <= prev_slow:
                trigger = closes[-1]
                intents.append(SignalIntent(
                    isin=isin, trigger_adj=trigger,
                    stop_adj=trigger * (1.0 - config.stop_pct),
                    target_adj=trigger * (1.0 + config.target_pct)))
        return intents
    return strategy


def load_bars(conn, isins, start_date=None, end_date=None):
    """Adjusted+raw BarPoints from the local warehouse, bounded by
    the explicit ISIN list and date range.  Quarantined symbol-dates
    are flagged, never silently dropped."""
    if not isins:
        return {}
    placeholders = ','.join('?' for _ in isins)
    sql = ('SELECT a.trade_date, a.isin, a.symbol, a.series, '
           'a.adj_open, a.adj_high, a.adj_low, a.adj_close, '
           'a.break_flag, r.open AS raw_open, r.high AS raw_high, '
           'r.low AS raw_low, r.close AS raw_close, r.volume '
           'FROM adjusted_bars a JOIN raw_bhavcopy r '
           'ON r.trade_date = a.trade_date AND r.isin = a.isin '
           'AND r.series = a.series '
           'WHERE a.isin IN (%s)' % placeholders)
    args = list(isins)
    if start_date is not None:
        sql += ' AND a.trade_date >= ?'
        args.append(start_date)
    if end_date is not None:
        sql += ' AND a.trade_date <= ?'
        args.append(end_date)
    sql += ' ORDER BY a.isin, a.trade_date'
    quarantined = {(r['isin'], r['trade_date']) for r in conn.execute(
        "SELECT isin, trade_date FROM quarantine_jumps "
        "WHERE status = 'open'")}
    result = {isin: [] for isin in isins}
    for row in conn.execute(sql, args):
        result[row['isin']].append(BarPoint(
            trade_date=row['trade_date'], isin=row['isin'],
            symbol=row['symbol'], series=row['series'],
            adj_open=row['adj_open'], adj_high=row['adj_high'],
            adj_low=row['adj_low'], adj_close=row['adj_close'],
            raw_open=row['raw_open'], raw_high=row['raw_high'],
            raw_low=row['raw_low'], raw_close=row['raw_close'],
            volume=row['volume'], break_flag=row['break_flag'],
            quarantined=(row['isin'], row['trade_date'])
            in quarantined))
    return result


def benchmark_returns(index_bars, end_date, config=DEFAULT_CONFIG):
    """Per-window benchmark return from [(date, close)] index bars."""
    from .windows import in_window
    result = {}
    ordered = sorted(index_bars)
    for window in config.windows:
        points = [close for day, close in ordered
                  if in_window(day, end_date, window)]
        result[window] = (points[-1] / points[0] - 1.0
                          if len(points) >= 2 and points[0] > 0
                          else None)
    return result
