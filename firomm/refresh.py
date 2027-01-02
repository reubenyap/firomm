"""Bounded, subscription-local public REST checks for the live price readers."""

from contextlib import suppress
from threading import Lock, Thread

from .reads import ReadError


def access_refused(status):
    return status in (401, 403, 451) or 300 <= status < 400


class PublicReads:
    """Serialize a feed's REST reads across connections, including a late refresh."""

    def __init__(self, cancelled):
        self._lock = Lock()
        self._cancelled = cancelled
        self.refused = False

    def get(self, read, route):
        with self._lock:
            if self._cancelled.is_set() or self.refused:
                raise InterruptedError
            try:
                return read(route)
            except ReadError as exc:
                # recv() or a book timeout can end the listener before it checks
                # the refresh result. Block the next read before releasing the lock.
                self.refused = access_refused(exc.status)
                raise


def close_stream(ws, sock):
    """A failed close must not mask an access refusal or prevent reconnect."""
    for connection in (ws, sock):
        if connection is not None:
            with suppress(Exception):
                connection.close()


class SlowClockSample(ValueError):
    """A valid server timestamp arrived too late to use for pricing."""


def clock_sample(data, requested, received, previous=None):
    # Charge the entire request time to the earliest possible execution.
    server = data["serverTime"]
    elapsed = received - requested
    if type(server) is not int or not 0 < server < 32503680000000 or not 0 <= elapsed:
        raise ValueError("Invalid server time")
    if elapsed > 1000:
        raise SlowClockSample(f"clock check too slow ({elapsed} ms, limit 1000 ms).")
    offset = server - requested
    if previous is not None and abs(offset - previous) > 1000:
        raise ValueError("Unexpected server clock change")
    return offset, elapsed


class Refresh(Thread):
    """One in-flight read per listener. No result queue survives a reconnect."""

    def __init__(self, read, route, requested, book, clock):
        super().__init__(name="market-refresh", daemon=True)
        self.read, self.route = read, route
        self.requested, self.book, self.clock = requested, book, clock

    def run(self):
        try:
            self.reply = self.read(self.route)
            self.received = self.clock()
        except ReadError as exc:
            self.reply = type(exc)(
                "Market refresh failed.", status=exc.status, retry_after=exc.retry_after
            )
            self.reply.signed = exc.signed
        except Exception:  # noqa: BLE001 - never print a transport traceback from a daemon
            self.reply = OSError("Market refresh failed.")

    def applicable(self, ws, book):
        # An accepted WebSocket change supersedes a pending confirmation,
        # even if the REST response caught up to the new sequence number.
        superseded = self.route == "depth" and self.book is not book
        # Access refusals and cooldowns also outrank a concurrent disconnect.
        if isinstance(self.reply, Exception) and not (
            superseded
            and isinstance(self.reply, ReadError)
            and self.reply.status in (500, 502, 503, 504)
            and not self.reply.retry_after
        ):
            raise self.reply
        if ws.close_code is not None:
            raise OSError("Disconnected during refresh.")
        return not superseded
