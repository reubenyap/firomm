"""Opt-in, one-shot public prices for display. No account or order access."""

import time

from .biconomy_trade import public_depth as _biconomy
from .mexc_trade import public_depth as _mexc
from .model import Book
from .nonkyc_trade import public_depth as _nonkyc
from .reads import ReadError
from .refresh import access_refused

_READERS = {"MEXC": _mexc, "NonKYC": _nonkyc, "Biconomy": _biconomy}


class _Window:
    """Cancel work across requests if the worker stalls or the computer sleeps."""

    def __init__(self, cancelled):
        self.cancelled = cancelled
        self.started = time.monotonic()
        self.wall = time.time()

    def is_set(self):
        elapsed = time.monotonic() - self.started
        return (
            self.cancelled.is_set()
            or not 0 <= elapsed < 6
            or abs(time.time() - self.wall - elapsed) > 1
        )


def read_depth(venue, cancelled, *, on_rules=None) -> Book:
    """Return the best eight levels per side with a monotonic millisecond deadline.

    The caller must recheck valid_until when displaying a queued result. These
    prices never replace the separate account and market checks for real orders.
    """
    if type(venue) is not str or venue not in _READERS:
        raise ReadError("Unsupported public market.")
    window = _Window(cancelled)
    if window.is_set():
        raise ReadError("Market check stopped.")
    try:
        book, rules = _READERS[venue](window)
    except ReadError as exc:
        if access_refused(exc.status):
            message = f"{venue} refused public market access."
        elif exc.retry_after:
            message = f"{venue} market requests paused."
        else:
            message = f"Could not verify {venue} market data."
        raise ReadError(message, status=exc.status, retry_after=exc.retry_after) from None
    if window.is_set() or not book.at <= int(time.monotonic() * 1000) < book.valid_until:
        raise ReadError("Market check stopped or prices expired.")
    if on_rules is not None:
        on_rules(rules)
    return book
