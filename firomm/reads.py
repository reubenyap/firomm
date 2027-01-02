"""Bounded HTTPS responses for fixed exchange routes."""

import json
import ssl
import time
from contextlib import closing
from dataclasses import dataclass
from decimal import Decimal as D
from email.utils import parsedate_to_datetime
from http.client import HTTPException

_LIMIT = 2 * 1024 * 1024
_MAX_RETRY = 24 * 60 * 60
# Client errors with which an exchange refuses the request it answered. One on a create is
# believed only once the lookup of that exact order has been answered with one as well, on
# several attempts and never with the order. The order journal keeps its own copy of this
# list. 408, 409, 425, 429 and every server error leave the outcome of an order unknown.
REFUSED_CREATE_STATUSES = frozenset({400, 401, 403, 404, 405, 406, 410, 411, 413, 414, 415, 422})
_REFUSAL_BODY = 4096


class ReadError(ValueError):
    """Only static descriptions, status codes and retry delays may reach the UI."""

    venue: str
    # False for the failure of an unsigned read, which says nothing about an API key.
    signed = True

    def __init__(self, message, *, status=0, retry_after=0, transient=False):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after
        # Set only where it is raised, for a request that got no answer, a server error or a
        # reply too late to use. A session may quote again after one. A rate limit or a
        # refusal never has it.
        self.transient = transient


class _ReadSocket(ssl.SSLSocket):
    """HTTPResponse reads headers, chunks and bodies through SocketIO.recv_into."""

    def recv_into(self, buffer, *args):
        while True:
            self.settimeout(min(0.2, self.remaining()))
            try:
                return super().recv_into(buffer, *args)
            except TimeoutError:
                # Recheck cancellation even when the peer has gone silent.
                continue

    def sendall(self, data, *args):
        self.settimeout(self.remaining())
        return super().sendall(data, *args)


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _retry_after(value):
    value = value.strip()
    if value.isascii() and value.isdigit():
        # Bound the conversion even for an entire header of digits.
        digits = value.lstrip("0") or "0"
        if len(digits) > len(str(_MAX_RETRY)):
            return _MAX_RETRY
        return min(_MAX_RETRY, max(1, int(digits)))
    try:
        date = parsedate_to_datetime(value)
        if date.tzinfo is not None:
            return min(_MAX_RETRY, max(1, int(date.timestamp() - time.time()) + 1))
    except (ValueError, OverflowError, OSError, TypeError):
        pass
    return 60


def wait_retry(cancelled, seconds):
    """Split long server delays into waits supported on every platform."""
    while seconds > 0 and not cancelled.is_set():
        chunk = min(seconds, 3600)
        if cancelled.wait(chunk):
            return
        seconds -= chunk


def _invalid_number(_):
    raise ValueError


def _refusal_code(response):
    """Keep only a small exchange error number. No text from the body is stored or shown."""
    try:
        data = response.read(_REFUSAL_BODY)
        if len(data) >= _REFUSAL_BODY:
            return None  # A reply that fills the whole read may be cut short.
        body = json.loads(
            data.decode("utf8"),
            parse_float=D,
            parse_constant=_invalid_number,
            object_pairs_hook=_unique,
        )
        if not isinstance(body, dict):
            return None
        # MEXC documents a top-level code. NonKYC is expected to nest one in an error object.
        for holder in (body, body.get("error")):
            code = holder.get("code") if isinstance(holder, dict) else None
            if type(code) is int and abs(code) < 10**9:
                return code
        return None
    except Exception:  # noqa: BLE001 - an unreadable reason never changes the refusal itself
        return None


def read_json(open_connection, path, headers, *, error, defer_reads, account_time, lookup=None):
    return _request(
        open_connection, path, headers, error, defer_reads, account_time, "GET", None, lookup=lookup
    )


def mexc_stream_request(open_connection, method, query, headers, *, error, defer_reads, account_time):
    """Manage one private subscription without exposing an order route or listing keys."""
    if method not in ("POST", "PUT", "DELETE"):
        raise error("Unsupported MEXC stream operation.")
    return _request(
        open_connection,
        "/api/v3/userDataStream?" + query,
        headers,
        error,
        defer_reads,
        account_time,
        method,
        None,
    )


def mexc_order_test(open_connection, query, headers, *, error, defer_reads, account_time, send_time):
    """Keep diagnostics on a fixed non-matching route, separate from order submission."""
    return _request(
        open_connection,
        "/api/v3/order/test?" + query,
        headers,
        error,
        defer_reads,
        account_time,
        "POST",
        None,
        send_time=send_time,
    )


def order_json(
    open_connection,
    path,
    headers,
    *,
    error,
    defer_reads,
    account_time,
    method,
    body=None,
    submission=None,
    cancellation=None,
):
    """Only the single-order transports can submit or cancel. Never follow redirects or retry."""
    route = path.partition("?")[0]
    if (error.venue, method, route) not in {
        ("MEXC", "POST", "/api/v3/order"),
        ("MEXC", "DELETE", "/api/v3/order"),
        ("Biconomy", "POST", "/api/v3/trade/order"),
        ("Biconomy", "POST", "/api/v3/trade/cancelOrder"),
        ("NonKYC", "POST", "/api/v2/createorder"),
        ("NonKYC", "POST", "/api/v2/cancelorder"),
    }:
        raise error("Unsupported order operation.")
    if route == "/api/v3/trade/cancelOrder":
        # Biconomy interprets a missing orderId as cancel-all on the symbol.
        try:
            data = json.loads(body, object_pairs_hook=_unique)
            if (
                path != route
                or not isinstance(data, dict)
                or set(data) != {"symbol", "orderId"}
                or data["symbol"] != "FIRO_USDT"
                or type(data["orderId"]) is not int
                or not 0 < data["orderId"] < 2**63
            ):
                raise ValueError
        except (ValueError, TypeError, RecursionError):
            raise error("A single Biconomy order ID is required.") from None
    creating = method == "POST" and route not in ("/api/v2/cancelorder", "/api/v3/trade/cancelOrder")
    if creating != (submission is not None) or (creating and cancellation is not None):
        raise error("Invalid order submission guard.")
    return _request(
        open_connection,
        path,
        headers,
        error,
        defer_reads,
        account_time,
        method,
        body,
        submission,
        cancellation=cancellation,
    )


def _request(
    open_connection,
    path,
    headers,
    error,
    defer_reads,
    account_time,
    method,
    body,
    submission=None,
    send_time=None,
    cancellation=None,
    lookup=None,
):
    if submission is not None:
        send_time = submission.send_time
    started = time.monotonic()

    def remaining():
        seconds = 5 - (time.monotonic() - started)
        if send_time is not None:
            seconds = min(seconds, send_time())
        elif account_time:
            seconds = min(seconds, account_time())
        if not 0 < seconds <= 5:
            raise error(f"{error.venue} read timed out.", transient=True)
        return seconds

    try:
        remaining()
        with closing(open_connection(remaining)) as connection:
            connection.remaining = remaining
            if send_time is not None or cancellation is not None:
                # Establish TLS before marking the first possible order write or
                # cancellation. The socket also checks remaining() on each sendall.
                connection.connect()
            remaining()
            if submission is not None:
                submission.post_attempted = True
            if cancellation is not None:
                # After this point a timeout no longer proves that nothing was sent.
                cancellation.cancel_attempted = True
                cancellation.cancel_refused = None
            if body is None:
                connection.request(method, path, headers=headers)
            else:
                connection.request(method, path, body=body, headers=headers)
            send_time = None
            remaining()
            with connection.getresponse() as response:
                # A canceled read can still receive a venue-wide cooldown
                # in the last header. Record it before checking cancellation.
                status = response.status
                if status in (418, 429):
                    seconds = _retry_after(response.getheader("Retry-After", ""))
                    defer_reads(seconds)
                    raise error(f"{error.venue} rate limit.", status=status, retry_after=seconds)
                if status == 503 and (header := response.getheader("Retry-After", "")):
                    seconds = _retry_after(header)
                    defer_reads(seconds)
                    raise error(
                        f"{error.venue} temporarily unavailable.", status=status, retry_after=seconds
                    )
                if status != 200:
                    if submission is not None and status in REFUSED_CREATE_STATUSES:
                        # Only the reply to this create can show that the exchange refused it.
                        # A later lookup, a timeout or an error in a 200 reply proves nothing.
                        submission.post_refused = status
                        submission.post_refused_code = _refusal_code(response)
                    if lookup is not None and status in REFUSED_CREATE_STATUSES:
                        # The exchange itself answered this exact order lookup with a client
                        # error. A refused create and this, seen on several attempts, show that
                        # the order was not placed.
                        lookup.lookup_refused = status
                    if cancellation is not None:
                        # The MEXC and NonKYC clients go on to a final lookup after a
                        # failed cancellation. Keep its status, so that the warning about
                        # an order that is still open can give the reason.
                        cancellation.cancel_refused = status
                    raise error(
                        f"{error.venue} read refused (HTTP {status}).",
                        status=status,
                        transient=status >= 500 and not response.getheader("Retry-After", ""),
                    )
                if lookup is not None:
                    # An answered lookup counts as a sighting of the order, whatever its
                    # body turns out to hold. That errs toward keeping the ticket.
                    lookup.lookup_refused = False
                remaining()
                data = response.read(_LIMIT + 1)
                remaining()
                if len(data) > _LIMIT or response.length:
                    raise ValueError
                result = json.loads(
                    data.decode("utf8"),
                    parse_float=D,
                    parse_constant=_invalid_number,
                    object_pairs_hook=_unique,
                )
                if lookup is not None:
                    # The whole reply arrived and is JSON. Whatever it holds, it is the
                    # exchange's own answer to this lookup, unlike a lost or cut reply.
                    lookup.lookup_read = True
                if (
                    not isinstance(result, (list, dict))
                    or isinstance(result, dict)
                    and "error" in result
                ):
                    raise ValueError
                return result
    except ReadError:
        raise
    except (OSError, HTTPException, ValueError, ArithmeticError, RecursionError) as exc:
        # Do not expose network errors, signed URLs or response content. Only a connection
        # that failed or was cut is transient. A refusal by the network guard and a whole
        # reply that cannot be used, such as an error object, are not.
        lost = isinstance(exc, (OSError, HTTPException)) and not isinstance(exc, PermissionError)
        raise error(
            f"{error.venue} read failed. Check the connection and response format.", transient=lost
        ) from None


@dataclass(frozen=True, repr=False)
class AccountSnapshot:
    at: int
    balances: tuple
    maker: D
    taker: D
    orders: tuple
    fills: tuple


def _amount(value):
    if type(value) not in (str, D, int):
        raise ValueError
    number = D(value)
    if not number.is_finite() or not 0 <= number <= 10**20 or number.as_tuple().exponent < -30:
        raise ValueError
    return number


def _when(value):
    if type(value) is not int or not 0 < value < 32503680000000:
        raise ValueError
    return value
