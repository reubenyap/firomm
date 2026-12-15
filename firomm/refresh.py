"""Bounded, subscription-local public REST checks for the live price readers."""

from contextlib import contextmanager, suppress
from threading import Thread

from .reads import ReadError


def _refused(status):
    return status in (401, 403, 451) or 300 <= status < 400


def report_failure(feed, venue, status, retry):
    """Invalidate the worker's book before the socket close can block."""
    if feed.cancelled.is_set():
        return retry
    if _refused(status):
        feed.stop_reason = f"{venue} access refused. Market data stopped."
        feed.stop()
        feed.publish(feed.stop_reason)
    elif status in (418, 429):
        feed.publish(f"{venue} rate limit. Market data paused.")
        retry = retry or 60
    else:
        feed.publish(f"{venue} data unavailable or out of sync. Reconnecting.")
    return retry


@contextmanager
def public_read(feed):
    # A pending refresh can outlive the stream that requested it. Stop on
    # refusal under the same lock that guards the next connection's reads.
    with feed.read_lock:
        if feed.cancelled.is_set():
            raise InterruptedError
        try:
            yield
        except ReadError as exc:
            if _refused(exc.status):
                report_failure(feed, exc.venue, exc.status, exc.retry_after)
            raise


def close_stream(ws, sock):
    """A failed close must not mask an access refusal or prevent reconnect."""
    for connection in (ws, sock):
        if connection is not None:
            with suppress(Exception):
                connection.close()


def clock_sample(data, requested, received, previous=None):
    # Charge the entire request time to the earliest possible execution.
    server = data["serverTime"]
    elapsed = received - requested
    if type(server) is not int or not 0 < server < 32503680000000 or not 0 <= elapsed <= 1000:
        raise ValueError("Invalid server time")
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
                "Market refresh failed.",
                status=exc.status,
                retry_after=exc.retry_after,
                timed_out=exc.timed_out,
            )
        except TimeoutError:
            self.reply = TimeoutError("Market refresh timed out.")
        except Exception:  # noqa: BLE001 - never print a transport traceback from a daemon
            self.reply = OSError("Market refresh failed.")

    def applicable(self, ws, book):
        if isinstance(self.reply, ReadError) and _refused(self.reply.status):
            raise self.reply
        if ws.close_code is not None:
            raise OSError("Disconnected during refresh.")
        # An accepted WebSocket change supersedes a pending confirmation,
        # even if the REST response caught up to the new sequence number.
        superseded = self.route == "depth" and self.book is not book
        if isinstance(self.reply, Exception):
            # Always honor access refusals and cooldowns, even for old depth.
            transient = isinstance(self.reply, TimeoutError) or (
                isinstance(self.reply, ReadError)
                and (self.reply.timed_out or self.reply.status in (500, 502, 503, 504))
                and not self.reply.retry_after
            )
            if superseded and transient and book and book.at <= self.clock() <= book.valid_until:
                return False
            raise self.reply
        return not superseded
