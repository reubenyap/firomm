"""Bounded, subscription-local public REST checks for the live price readers."""

from contextlib import suppress
from threading import Thread

from .reads import ReadError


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
                "Market refresh failed.", status=exc.status, retry_after=exc.retry_after
            )
        except Exception:  # noqa: BLE001 - never print a transport traceback from a daemon
            self.reply = OSError("Market refresh failed.")

    def applicable(self, ws, book):
        if ws.close_code is not None:
            raise OSError("Disconnected during refresh.")
        # An accepted WebSocket change supersedes a pending confirmation,
        # even if the REST response caught up to the new sequence number.
        superseded = self.route == "depth" and self.book is not book
        if isinstance(self.reply, Exception):
            # Always honor access refusals and cooldowns, even for old depth.
            if (
                superseded
                and isinstance(self.reply, ReadError)
                and self.reply.status in (500, 502, 503, 504)
                and not self.reply.retry_after
            ):
                return False
            raise self.reply
        return not superseded
