"""Fixed MEXC Spot V3 reads. No generic URL, caller-supplied query or order endpoint."""

import hmac
import re
import time
from collections import deque
from http.client import HTTPSConnection
from threading import Lock
from urllib.parse import urlencode

from .offline import client_tls, mexc_network, mexc_socket
from .reads import AccountSnapshot, ReadError, _amount, _ReadSocket, _when, read_json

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
_lock = Lock()
_recent = deque()
_retry_at = 0.0
_WINDOW = 10
_CAPACITY = 200


class MexcError(ReadError):
    venue = "MEXC"


def defer_reads(seconds):
    """Honor HTTP and WebSocket rate limits across reader lifetimes."""
    global _retry_at
    with _lock:
        _retry_at = max(_retry_at, time.monotonic() + seconds)


def _paused(now):
    return MexcError(
        "MEXC requests paused. Wait before retrying.",
        status=429,
        retry_after=max(1, int(_retry_at - now) + 1),
        # FiroMM's own budget. The exchange asked for no wait.
        transient=now >= _retry_at,
    )


def check_cooldown():
    """Recheck an already budgeted order without charging it twice."""
    with _lock:
        now = time.monotonic()
        if now < _retry_at:
            raise _paused(now)


def _budget(weight):
    # Shared per-process ceiling, including reconnects and account refreshes.
    with _lock:
        now = time.monotonic()
        while _recent and _recent[0][0] <= now - _WINDOW:
            _recent.popleft()
        if now < _retry_at or sum(w for _, w in _recent) + weight > _CAPACITY:
            raise _paused(now)
        _recent.append((now, weight))


def depth_delay(*, display=False):
    """Return local capacity delay, giving trading and cancellations priority."""
    needed = _PUBLIC["depth"][1]
    if display:
        # Two full public snapshots fit per window. Leave the remaining
        # capacity for preflight, status, cancellations and fill history.
        needed += _PUBLIC["defaultSymbols"][1] + _PUBLIC["exchangeInfo"][1] + _PUBLIC["time"][1]
        return _request_delay(needed, _CAPACITY // 3)
    return _request_delay(needed, _CAPACITY)


def setup_delay():
    # Preflight costs at most 75 including ticker and selfSymbols.
    # Leave one more unit for the optional test order.
    return _request_delay(76, _CAPACITY)


def _request_delay(needed, capacity):
    with _lock:
        now = time.monotonic()
        if now < _retry_at:
            raise _paused(now)
        for at, weight in reversed(_recent):
            if at <= now - _WINDOW:
                break
            needed += weight
            if needed > capacity:
                return at + _WINDOW - now
        return 0


def can_poll_orders(count):
    """Check spare capacity for an optional private-stream wakeup without spending it."""
    if type(count) is not int or count not in (1, 2):
        return False
    # Per ticket, leave room for a status read (4), cancel and verify (7),
    # and fill history (12). Reserve one listen-key operation (3) and
    # a depth mark after settling a pair (3).
    mark = _PUBLIC["depth"][1] if count == 2 else 0
    with _lock:
        now = time.monotonic()
        used = sum(w for at, w in _recent if at > now - _WINDOW)
        return now >= _retry_at and used + count * (4 + 7 + 12) + 3 + mark <= _CAPACITY


class _Connection(HTTPSConnection):
    def connect(self):
        with mexc_socket(_HOST, timeout=self.timeout, remaining=self.remaining) as raw:
            raw.settimeout(self.remaining())
            self._context.sslsocket_class = _ReadSocket
            self.sock = self._context.wrap_socket(raw, server_hostname=_HOST)
            self.sock.remaining = self.remaining


def _open(remaining):
    context = client_tls()
    return _Connection(_HOST, timeout=remaining(), context=context)


def _get(name, *, entry=None, timestamp=None, account_time=None):
    routes = _PUBLIC if entry is None else _PRIVATE
    if type(name) is not str or name not in routes:
        raise MexcError("Unsupported MEXC read.")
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
        return read_json(
            _open, path, headers, error=MexcError, defer_reads=defer_reads, account_time=account_time
        )
    except MexcError as exc:
        exc.signed = entry is not None
        raise


def public_get(name):
    return _get(name)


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
    return _read_account(entry, cancelled, key_only=False)


def check_key(entry, cancelled):
    """Check the signed key information without requesting an account snapshot."""
    _read_account(entry, cancelled, key_only=True)


def _valid_key(info, key, permissions):
    if not isinstance(info, dict) or not isinstance(info.get("permissions"), str):
        return False
    validity = info.get("remainingValidity")
    return (
        info.get("accessKey", info.get("apikey")) == key
        and info.get("apikey", key) == key
        and info.get("status") == "VALID"
        and type(validity) is int
        and (validity > 0 or validity == -999)
        and {p.strip() for p in info["permissions"].split(",")} == permissions
    )


def _read_account(entry, cancelled, *, key_only):
    if entry is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", entry.key) or not entry.secret:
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

            if not _valid_key(signed("apiKeyInfo"), entry.key, {"SPOT_ACCOUNT_READ", "SPOT_DEAL_READ"}):
                raise MexcError(
                    "Use a valid dedicated key with only SPOT_ACCOUNT_READ and SPOT_DEAL_READ."
                )
            if key_only:
                remaining()
                return
            snapshot = _parse(
                signed("account"), signed("tradeFee"), signed("openOrders"), signed("myTrades"), server
            )
            remaining()
            return snapshot
    except MexcError:
        raise
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        raise MexcError("Unrecognized MEXC account response. No snapshot displayed.") from None
