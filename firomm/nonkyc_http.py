"""Fixed NonKYC v2 reads and request signing shared with the separate trading client."""

import hmac
import re
import time
from collections import deque
from http.client import HTTPSConnection
from math import ceil
from threading import Lock

from .offline import client_tls, nonkyc_network, nonkyc_socket
from .reads import AccountSnapshot, ReadError, _amount, _ReadSocket, _when, read_json

_ORIGIN = "https://api.nonkyc.io"
_HOST = _ORIGIN.partition("://")[2]
_PAIR = "FIRO/USDT"
_MAX_ORDERS = 3000
_MAX_FILLS = 50
_CAPACITY = 25
_WINDOW = 10
# Each side may need a clock sample, lookup, cancellation and final lookup.
_CANCEL_RESERVE = 2 * 4
_PUBLIC = {
    "time": "/time",
    "market": "/market/info?symbol=FIRO%2FUSDT",
    "depth": "/market/orderbook?symbol=FIRO%2FUSDT&limit=100",
}
_PRIVATE = {
    "balances": "/balances?tickerlist=FIRO%2CUSDT",
    "fees": "/tradingfees",
    "orders": f"/account/orders?market=FIRO%2FUSDT&status=active&type=standard&limit={_MAX_ORDERS}",
    "trades": f"/account/trades?market=FIRO%2FUSDT&type=spot&limit={_MAX_FILLS}",
}
_lock = Lock()
_recent = deque()
_retry_at = 0.0
_last_nonce = 0


class NonKycError(ReadError):
    venue = "NonKYC"


def defer_reads(seconds):
    global _retry_at
    with _lock:
        _retry_at = max(_retry_at, time.monotonic() + seconds)


def _check_cooldown(now):
    if now < _retry_at:
        raise NonKycError(
            "NonKYC requests paused. Wait before retrying.",
            status=429,
            retry_after=ceil(_retry_at - now),
        )


def check_cooldown():
    """A concurrent reader can receive a cooldown during order TLS setup."""
    with _lock:
        _check_cooldown(time.monotonic())


def read_delay(count):
    """Wait for ordinary request capacity only. A service cooldown must stop the session."""
    capacity = _CAPACITY - _CANCEL_RESERVE
    if type(count) is not int or not 1 <= count <= capacity:
        raise NonKycError("Invalid NonKYC request count.")
    with _lock:
        now = time.monotonic()
        _check_cooldown(now)
        slot = capacity - count + 1
        return max(0, _recent[-slot] + _WINDOW - now) if len(_recent) >= slot else 0


def _budget(*, cancellation=False):
    # Local ceiling shared by account reads, public snapshots and reconnects.
    limit = _CAPACITY if cancellation else _CAPACITY - _CANCEL_RESERVE
    with _lock:
        now = time.monotonic()
        while _recent and _recent[0] <= now - _WINDOW:
            _recent.popleft()
        earliest = max(_retry_at, _recent[-limit] + _WINDOW) if len(_recent) >= limit else _retry_at
        if now < earliest:
            raise NonKycError(
                "NonKYC requests paused. Wait before retrying.",
                status=429,
                retry_after=ceil(earliest - now),
                # FiroMM's own budget. The exchange asked for no wait.
                transient=now >= _retry_at,
            )
        _recent.append(now)


def _signed_headers(entry, path, timestamp, body=b""):
    global _last_nonce
    with _lock:
        # A second dialog can open while a canceled lookup is still winding down.
        if _last_nonce > timestamp + 5000:
            raise NonKycError("NonKYC server time moved backwards. Try again later.")
        _last_nonce = max(timestamp, _last_nonce + 1)
        nonce = str(_last_nonce)
    message = (entry.key + _ORIGIN + path).encode() + body + nonce.encode()
    return {
        "X-API-KEY": entry.key,
        "X-API-NONCE": nonce,
        "X-API-SIGN": hmac.digest(entry.secret.encode(), message, "sha256").hex(),
    }


class _Connection(HTTPSConnection):
    def connect(self):
        with nonkyc_socket(_HOST, timeout=self.timeout, remaining=self.remaining) as raw:
            raw.settimeout(self.remaining())
            self._context.sslsocket_class = _ReadSocket
            self.sock = self._context.wrap_socket(raw, server_hostname=_HOST)
            self.sock.remaining = self.remaining


def _open(remaining):
    context = client_tls()
    return _Connection(_HOST, timeout=remaining(), context=context)


def _get(name, *, entry=None, timestamp=None, account_time=None, cancellation=False):
    routes = _PUBLIC if entry is None else _PRIVATE
    if type(name) is not str or name not in routes:
        raise NonKycError("Unsupported NonKYC read.")
    _budget(cancellation=cancellation and name == "time")
    path = "/api/v2" + routes[name]
    headers = {"Accept": "application/json", "Connection": "close"}
    if entry is not None:
        headers.update(_signed_headers(entry, path, timestamp))
    try:
        return read_json(
            _open, path, headers, error=NonKycError, defer_reads=defer_reads, account_time=account_time
        )
    except NonKycError as exc:
        exc.signed = entry is not None
        raise


def public_get(name):
    return _get(name)


def _positive(value):
    number = _amount(value)
    if not number:
        raise ValueError
    return number


def _balances(balances):
    if not isinstance(balances, list):
        raise TypeError
    amounts = {}
    for row in balances:
        asset = row["asset"]
        if asset not in ("FIRO", "USDT") or asset in amounts:
            raise ValueError
        amounts[asset] = (
            asset,
            _amount(row["available"]),
            _amount(row["held"]),
            _amount(row["pending"]),
        )
    return tuple(amounts.get(a, (a, None, None, None)) for a in ("FIRO", "USDT"))


def _parse(balances, fees, orders, trades, at):
    if (
        not isinstance(orders, list)
        or not isinstance(trades, list)
        or len(orders) > _MAX_ORDERS
        or len(trades) > _MAX_FILLS
    ):
        raise ValueError
    amounts = _balances(balances)
    # NonKYC expresses both rates in percent. The desk uses fractions.
    maker, taker = (_amount(fees[key]) / 100 for key in ("makerFee", "takerFee"))
    if max(maker, taker) >= 1:
        raise ValueError
    pending, fills = [], []
    for row in orders:
        if (
            row["symbol"] != _PAIR
            or row["isActive"] is not True
            or row["side"] not in ("BUY", "SELL")
            or row.get("status") not in (None, "Active", "Partly Filled")
            or row.get("triggerPrice") is not None
        ):
            raise ValueError
        qty, done = _positive(row["quantity"]), _amount(row["executedQuantity"])
        if done >= qty:
            raise ValueError
        pending.append((_when(row["timestamp"]), row["side"], _positive(row["price"]), qty, done))
    for row in trades:
        if (
            row["market"]["symbol"] != _PAIR
            or row.get("pool") is not None
            or row["side"] not in ("Buy", "Sell", "Buy&Sell")
        ):
            raise ValueError
        fee = _amount(row["fee"])
        asset = "USDT"
        if row.get("alternateFeeAsset") is not None:
            # The API supplies an asset ID here, not a ticker. Never print that ID.
            if not isinstance(row["alternateFeeAsset"], str) or not row["alternateFeeAsset"]:
                raise ValueError
            fee, asset = _amount(row["alternateFee"]), "Alternate"
        elif row.get("alternateFee") is not None:
            raise ValueError
        fills.append(
            (
                _when(row["timestamp"]),
                row["side"].upper(),
                _positive(row["price"]),
                _positive(row["quantity"]),
                fee,
                asset,
            )
        )
    return AccountSnapshot(
        at,
        amounts,
        maker,
        taker,
        tuple(sorted(pending, reverse=True)),
        tuple(sorted(fills, reverse=True)),
    )


def read_account(entry, cancelled):
    """Read once with a user-confirmed read-only key. NonKYC exposes no scope lookup."""
    return _read_account(entry, cancelled, key_only=False)


def check_key(entry, cancelled):
    """Verify a signed balance read. NonKYC exposes no scope lookup."""
    _read_account(entry, cancelled, key_only=True)


def _read_account(entry, cancelled, *, key_only):
    if entry is None or not re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", entry.key) or not entry.secret:
        raise NonKycError("Save a NonKYC key and its paired secret first.")
    try:
        with nonkyc_network():
            opened = time.monotonic()

            def remaining():
                seconds = 25 - (time.monotonic() - opened)
                if cancelled.is_set() or not 0 < seconds <= 25:
                    raise NonKycError("Account read canceled or timed out.")
                return seconds

            remaining()
            server = _when(_get("time", account_time=remaining)["serverTime"])
            start = time.monotonic()

            def signed(name):
                timestamp = server + int(1000 * (time.monotonic() - start))
                result = _get(name, entry=entry, timestamp=timestamp, account_time=remaining)
                remaining()
                return result

            if key_only:
                _balances(signed("balances"))
                remaining()
                return
            snapshot = _parse(
                signed("balances"), signed("fees"), signed("orders"), signed("trades"), server
            )
            remaining()
            return snapshot
    except NonKycError:
        raise
    except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
        raise NonKycError("Unrecognized NonKYC account response. No snapshot displayed.") from None
