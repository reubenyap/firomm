"""Fixed MEXC Spot V3 reads. No generic URL, caller-supplied query or order endpoint."""

import hmac
import json
import re
import ssl
import time
from collections import deque
from dataclasses import dataclass
from decimal import Decimal as D
from http.client import HTTPException, HTTPSConnection
from threading import Lock
from urllib.parse import urlencode

from .offline import mexc_network, mexc_socket, mexc_tls

_HOST = "api.mexc.com"
_PAIR = "FIROUSDT"
_MAX_FILLS = 50
_PUBLIC = {
    "defaultSymbols": ({}, 1),
    "exchangeInfo": ({"symbol": _PAIR}, 25),
    "depth": ({"symbol": _PAIR, "limit": 5000}, 3),
    "time": ({}, 1),
}
_PRIVATE = {
    "apiKeyInfo": ({}, 1),
    "account": ({}, 10),
    "tradeFee": ({"symbol": _PAIR}, 20),
    "openOrders": ({"symbol": _PAIR}, 3),
    "myTrades": ({"symbol": _PAIR, "limit": _MAX_FILLS}, 10),
}
_LIMIT = 2 * 1024 * 1024
_lock = Lock()
_recent = deque()
_retry_at = 0.0


class MexcError(ValueError):
    """Only static error descriptions and HTTP status codes may reach the UI."""

    def __init__(self, message, *, status=0, retry_after=0):
        super().__init__(message)
        self.status = status
        self.retry_after = retry_after


def defer_reads(seconds):
    """Honor HTTP and WebSocket rate limits across reader lifetimes."""
    global _retry_at
    with _lock:
        _retry_at = max(_retry_at, time.monotonic() + seconds)


def _budget(weight):
    # Shared per-process ceiling, including reconnects and account refreshes.
    with _lock:
        now = time.monotonic()
        while _recent and _recent[0][0] <= now - 10:
            _recent.popleft()
        if now < _retry_at or sum(w for _, w in _recent) + weight > 200:
            raise MexcError(
                "MEXC requests paused. Wait before retrying.",
                status=429,
                retry_after=max(1, int(_retry_at - now) + 1),
            )
        _recent.append((now, weight))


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


class _Connection(HTTPSConnection):
    def connect(self):
        with mexc_socket(_HOST, timeout=self.timeout, remaining=self.remaining) as raw:
            raw.settimeout(self.remaining())
            self._context.sslsocket_class = _ReadSocket
            self.sock = self._context.wrap_socket(raw, server_hostname=_HOST)
            self.sock.remaining = self.remaining


def _unique(pairs):
    row = dict(pairs)
    if len(row) != len(pairs):
        raise ValueError
    return row


def _get(name, *, entry=None, timestamp=None, account_time=None):
    routes = _PUBLIC if entry is None else _PRIVATE
    if name not in routes:
        raise MexcError("Unsupported MEXC read.")
    started = time.monotonic()

    def remaining():
        seconds = 5 - (time.monotonic() - started)
        if account_time:
            seconds = min(seconds, account_time())
        if not 0 < seconds <= 5:
            raise MexcError("MEXC read timed out.")
        return seconds

    remaining()
    params, weight = routes[name]
    _budget(weight)
    headers = {"Accept": "application/json", "Connection": "close"}
    query = urlencode(params)
    if entry is not None:
        params = dict(params)
        if name == "apiKeyInfo":
            params["accessKey"] = entry.key
        query = urlencode(dict(params, recvWindow=5000, timestamp=timestamp))
        signature = hmac.digest(entry.secret.encode(), query.encode(), "sha256").hex()
        query += "&signature=" + signature
        headers["X-MEXC-APIKEY"] = entry.key
    path = f"/api/v3/{name}" + ("?" + query if query else "")
    try:
        context = mexc_tls()
        connection = _Connection(_HOST, timeout=remaining(), context=context)
        connection.remaining = remaining
        try:
            # Never follow redirects or include the body/URL in diagnostics.
            remaining()
            connection.request("GET", path, headers=headers)
            remaining()
            with connection.getresponse() as response:
                remaining()
                status = response.status
                if status in (418, 429):
                    delay = response.getheader("Retry-After", "")
                    seconds = int(delay) if re.fullmatch(r"[0-9]{1,9}", delay) else 60
                    defer_reads(seconds)
                    raise MexcError("MEXC rate limit.", status=status, retry_after=seconds)
                if status != 200:
                    raise MexcError(f"MEXC read refused (HTTP {status}).", status=status)
                data = response.read(_LIMIT + 1)
                remaining()
                if len(data) > _LIMIT or response.length:
                    raise ValueError
                return json.loads(data.decode("utf8"), parse_float=D, object_pairs_hook=_unique)
        finally:
            connection.close()
    except MexcError:
        raise
    except (OSError, HTTPException, ValueError, ArithmeticError, RecursionError):
        raise MexcError("MEXC read failed. Check the connection and response format.") from None


def public_get(name):
    return _get(name)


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


def _parse(account, fee, orders, trades, at):
    balances = {}
    if account.get("accountType") != "SPOT" or not isinstance(account["balances"], list):
        raise ValueError
    for row in account["balances"]:
        asset = row["asset"]
        if not isinstance(asset, str) or not asset.strip():
            raise ValueError
        if asset in ("FIRO", "USDT"):
            if asset in balances:
                raise ValueError
            balances[asset] = (asset, _amount(row["free"]), _amount(row["locked"]))
    if (
        fee.get("code", 0) != 0
        or fee.get("symbol", _PAIR) != _PAIR
        or fee["data"].get("symbol", _PAIR) != _PAIR
    ):
        raise ValueError
    maker = _amount(fee["data"]["makerCommission"])
    taker = _amount(fee["data"]["takerCommission"])
    if (
        max(maker, taker) >= 1
        or not isinstance(orders, list)
        or not isinstance(trades, list)
        or len(trades) > _MAX_FILLS
    ):
        raise ValueError
    pending, fills = [], []
    for row in orders:
        if row["symbol"] != _PAIR or row["side"] not in ("BUY", "SELL"):
            raise ValueError
        qty, done = _amount(row["origQty"]), _amount(row["executedQty"])
        if done > qty:
            raise ValueError
        pending.append((_when(row["time"]), row["side"], _amount(row["price"]), qty, done))
    for row in trades:
        if row["symbol"] != _PAIR or type(row["isBuyer"]) is not bool:
            raise ValueError
        asset = row["commissionAsset"]
        if not isinstance(asset, str) or not re.fullmatch(r"[A-Z0-9._-]{1,24}", asset):
            raise ValueError
        fills.append(
            (
                _when(row["time"]),
                "BUY" if row["isBuyer"] else "SELL",
                _amount(row["price"]),
                _amount(row["qty"]),
                _amount(row["commission"]),
                asset,
            )
        )
    return AccountSnapshot(
        at,
        tuple(balances.get(a, (a, None, None)) for a in ("FIRO", "USDT")),
        maker,
        taker,
        tuple(sorted(pending, reverse=True)),
        tuple(sorted(fills, reverse=True)),
    )


def read_account(entry, cancelled):
    """Run once in a dedicated reader. Never return the raw account or order identifiers."""
    if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", entry.key) or not entry.secret:
        raise MexcError("Save a MEXC key and its paired secret first.")
    try:
        with mexc_network():
            opened = time.monotonic()

            def remaining():
                seconds = 25 - (time.monotonic() - opened)
                if cancelled.is_set() or not 0 < seconds <= 25:
                    raise MexcError("Account read canceled or timed out.")
                return seconds

            remaining()
            server = _when(_get("time", account_time=remaining)["serverTime"])
            start = time.monotonic()

            def signed(name):
                timestamp = server + int(1000 * (time.monotonic() - start))
                result = _get(name, entry=entry, timestamp=timestamp, account_time=remaining)
                remaining()
                return result

            info = signed("apiKeyInfo")
            validity = info.get("remainingValidity")
            if (
                info.get("accessKey", info.get("apikey")) != entry.key
                or info.get("status") != "VALID"
                or type(validity) is not int
                or (validity <= 0 and validity != -999)
                or {p.strip() for p in info["permissions"].split(",")}
                != {"SPOT_ACCOUNT_READ", "SPOT_DEAL_READ"}
            ):
                raise MexcError(
                    "Use a valid dedicated key with only SPOT_ACCOUNT_READ and SPOT_DEAL_READ."
                )
            snapshot = _parse(
                signed("account"), signed("tradeFee"), signed("openOrders"), signed("myTrades"), server
            )
            remaining()
            return snapshot
    except MexcError:
        raise
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        raise MexcError("Unrecognized MEXC account response. No snapshot displayed.") from None
