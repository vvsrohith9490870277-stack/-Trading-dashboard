"""Backtest window slicing: ALL, 1Y, 3Y, 5Y, 8Y, 15Y.

Windows slice closed trades by *exit date* (a trade belongs to the
window it closed in) and equity points by date.  Indicator warm-up
uses pre-window bars because the engine always runs the full history
once; windows are a reporting slice, never a re-run, and window rows
must never be summed together.
"""
from datetime import date

from .config import WINDOW_YEARS, WINDOWS, pit_confidence_note


def _as_date(value):
    if isinstance(value, str):
        return date.fromisoformat(value)
    return value


def window_start(end_date, window):
    """First date inside ``window`` ending at ``end_date`` (inclusive).

    ALL returns None (unbounded).  Year windows subtract whole years,
    clamping 29 Feb to 28 Feb.
    """
    if window not in WINDOW_YEARS:
        raise ValueError('unknown window %r (expected %r)'
                         % (window, WINDOWS))
    years = WINDOW_YEARS[window]
    if years is None:
        return None
    end = _as_date(end_date)
    try:
        return end.replace(year=end.year - years)
    except ValueError:  # 29 Feb
        return end.replace(year=end.year - years, day=28)


def in_window(day, end_date, window):
    start = window_start(end_date, window)
    day = _as_date(day)
    if day > _as_date(end_date):
        return False
    return start is None or day > start


def slice_trades(trades, end_date, window):
    """Closed trades whose exit date falls in the window."""
    return [t for t in trades
            if t.exit_date is not None
            and in_window(t.exit_date, end_date, window)]


def slice_equity(equity, end_date, window):
    """Equity points (date, close_equity, intra_equity) in window."""
    return [p for p in equity if in_window(p[0], end_date, window)]


def window_pit_note(trades, equity, end_date, window):
    """PIT confidence note for the data actually inside the window."""
    start = window_start(end_date, window)
    if start is None:
        candidates = [p[0] for p in equity] + \
            [t.entry_date for t in trades]
        if not candidates:
            return pit_confidence_note(end_date)
        return pit_confidence_note(min(candidates))
    return pit_confidence_note(start)
