"""Opt-in MEXC Spot V3 FIROUSDT limit orders, isolated from the account reader."""

import hmac
import re
import time
from contextlib import contextmanager
from contextvars import Context
from decimal import Decimal as D
from urllib.parse import urlencode

from . import mexc_http as api
from . import venues
from .execution import Market, Report, Ticket, TradingError, outside_book, validate_ticket
from .mexc_feed import _rules
from .mexc_http import MexcError
from .model import MAX_FEED_AGE
from .offline import mexc_network
from .reads import _amount, _when, order_json, read_json
from .risk import accounting_precision

_PERMISSIONS = {"SPOT_ACCOUNT_READ", "SPOT_DEAL_READ", "SPOT_DEAL_WRITE"}


def _kind(ticket):
    return "LIMIT_MAKER" if ticket.maker else "LIMIT"


def _check_ticket(ticket):
    if not isinstance(ticket, Ticket) or ticket.venue != "MEXC":
        raise MexcError("Expected a MEXC FIRO/USDT ticket.")


def _identity(row, ticket):
    # The query documentation names the quantity Qty. Open orders and POST use origQty.
    order_id = row["orderId"]
    if (
        type(order_id) not in (str, int)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", str(order_id))
        or str(order_id) == "0"
        or row["symbol"] != api._PAIR
        or row["type"] != _kind(ticket)
        or row["side"] != ticket.side.upper()
        or _amount(row["price"]) != ticket.price
        or _amount(row.get("origQty", row.get("Qty"))) != ticket.qty
        or ("Qty" in row and _amount(row["Qty"]) != ticket.qty)
    ):
        raise MexcError("MEXC order does not match the submitted ticket.")
    return str(order_id)


def _report(row, ticket):
    order_id = _identity(row, ticket)
    status = row["status"]
    canceled = status in ("CANCELED", "PARTIALLY_CANCELED")
    original = row.get("origClientOrderId")
    # A cancellation can have its own ID, with our ID in origClientOrderId.
    if original not in (None, "", ticket.client_id) or (
        row.get("clientOrderId") != ticket.client_id and not (canceled and original == ticket.client_id)
    ):
        raise MexcError("MEXC did not confirm the recorded client order ID.")
    filled = _amount(row["executedQty"])
    if not (
        (status == "NEW" and not filled)
        or (status == "FILLED" and filled == ticket.qty)
        or (status == "CANCELED" and filled < ticket.qty)
        or (status in ("PARTIALLY_CANCELED", "PARTIALLY_FILLED") and 0 < filled < ticket.qty)
    ):
        raise MexcError("MEXC returned an inconsistent order status.")
    return Report(order_id, filled, status not in ("NEW", "PARTIALLY_FILLED"), status)


def _book(rules, data):
    # Run in a separate context so even a malformed response cannot leak live
    # rule changes to another operation on the same thread.
    venues.use_live_rules({"MEXC": rules})
    return venues.Mexc(allow_snapshot=True).ingest(data, 0)


class Client:
    """One worker owns this client. A successful preflight permits at most one POST."""

    def __init__(self, entry, cancelled):
        self._entry = entry
        self._cancelled = cancelled
        self._ready = None
        self.post_attempted = False

    def _remaining(self):
        left = 25 - (time.monotonic() - self._start)
        if self._cancelled.is_set() or not 0 < left <= 25:
            raise MexcError("MEXC order operation canceled or timed out.")
        return left

    def send_time(self):
        left = MAX_FEED_AGE / 1000 - (time.monotonic() - self._depth_at)
        if not 0 < left <= MAX_FEED_AGE / 1000:
            raise MexcError("MEXC order book expired. Check the order status before continuing.")
        return min(left, self._remaining())

    def _timestamp(self):
        return self._server + int(1000 * (time.monotonic() - self._synced))

    def _get(self, name):
        return api._get(
            name, entry=self._entry, timestamp=self._timestamp(), account_time=self._remaining
        )

    @contextmanager
    def _operation(self, *, public=False, resume=False):
        try:
            with mexc_network():
                if not resume:
                    self._ready = None
                    self._start = time.monotonic()
                self._remaining()
                if not public and not resume:
                    self._authorize()
                yield
        except (MexcError, TradingError):
            raise
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
            raise MexcError("Unexpected MEXC trading response. Verify the order on MEXC.") from None

    def _authorize(self):
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", self._entry.key) or not self._entry.secret:
            raise MexcError("A MEXC trading key and secret are required.")
        self._server = _when(api._get("time", account_time=self._remaining)["serverTime"])
        self._synced = time.monotonic()
        info = self._get("apiKeyInfo")
        validity = info.get("remainingValidity")
        if (
            info.get("accessKey", info.get("apikey")) != self._entry.key
            or info.get("apikey", self._entry.key) != self._entry.key
            or info.get("status") != "VALID"
            or type(validity) is not int
            or (validity <= 0 and validity != -999)
            or {p.strip() for p in info["permissions"].split(",")} != _PERMISSIONS
        ):
            raise MexcError("Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE on MEXC.")

    def _signed(self, method, ticket=None, order_id=None):
        route = "order"
        stamp, window = self._timestamp(), 5000
        if method == "GET" and ticket is None:
            route, params = "selfSymbols", {}
        elif method == "GET":
            params = {"symbol": api._PAIR, "origClientOrderId": ticket.client_id}
        elif method == "DELETE" and order_id:
            params = {"symbol": api._PAIR, "orderId": order_id}
        elif method == "POST" and ticket:
            # A slow TLS handshake must not extend the usable lifetime of
            # this depth snapshot. Leave the normal timeout for the response.
            window = int(self.send_time() * 1000)
            if window < 1:
                raise MexcError("MEXC order book expired.")
            params = {
                "symbol": api._PAIR,
                "side": ticket.side.upper(),
                "type": _kind(ticket),
                "quantity": format(ticket.qty, "f"),
                "price": format(ticket.price, "f"),
                "newClientOrderId": ticket.client_id,
                "stpMode": "CANCEL_TAKER",
            }
        else:
            raise MexcError("Missing order parameters.")
        api._budget(2 if method == "GET" and ticket is not None else 1)
        query = urlencode(dict(params, recvWindow=window, timestamp=stamp))
        signature = hmac.digest(self._entry.secret.encode(), query.encode(), "sha256").hex()
        path = f"/api/v3/{route}?{query}&signature={signature}"
        headers = {
            "Accept": "application/json",
            "Connection": "close",
            "X-MEXC-APIKEY": self._entry.key,
        }
        if method == "GET":
            return read_json(
                api._open,
                path,
                headers,
                error=MexcError,
                defer_reads=api.defer_reads,
                account_time=self._remaining,
            )
        return order_json(
            api._open,
            path,
            headers,
            error=MexcError,
            defer_reads=api.defer_reads,
            account_time=self._remaining,
            method=method,
            submission=self if method == "POST" else None,
        )

    @accounting_precision
    def _price_limits(self, row):
        self._max = _amount(row["maxQuoteAmount"])
        self._ceiling = self._floor = None
        if not self._max or not isinstance(row["filters"], list):
            raise ValueError
        if row["filters"]:
            (band,) = row["filters"]
            if band["filterType"] != "PERCENT_PRICE_BY_SIDE":
                raise ValueError
            api._budget(10)
            ticker = read_json(
                api._open,
                "/api/v3/ticker/price?symbol=FIROUSDT",
                {"Connection": "close"},
                error=MexcError,
                defer_reads=api.defer_reads,
                account_time=self._remaining,
            )
            last = _amount(ticker["price"])
            up, down = _amount(band["bidMultiplierUp"]), _amount(band["askMultiplierDown"])
            if ticker["symbol"] != api._PAIR or not last or down > 1:
                raise ValueError
            self._ceiling, self._floor = last * (1 + up), last * (1 - down)

    def _market_rules(self):
        defaults = api._get("defaultSymbols", account_time=self._remaining)
        info = api._get("exchangeInfo", account_time=self._remaining)
        return _rules(defaults, info), info

    def _depth(self, rules):
        self._depth_at = time.monotonic()
        book = Context().run(_book, rules, api._get("depth", account_time=self.send_time))
        self.send_time()
        return book

    def prices(self, active=(), bounds=None):
        with self._operation(public=True):
            rules, _ = self._market_rules()
            book = outside_book(self._depth(rules), active, bounds)
            return book.bids[0][0], book.asks[0][0]

    def preflight(self, allow=None, bounds=None):
        with self._operation():
            if not 0 <= self._synced - self._start <= 1:
                raise MexcError("MEXC server time check was too slow for order entry.")
            if allow is not None:
                _check_ticket(allow)
                if allow.side != "buy":
                    raise MexcError("Only the bot's resting buy may accompany a MEXC sell.")
            rules, info = self._market_rules()
            _rules(self._signed("GET"), info)
            account = self._get("account")
            if account["canTrade"] is not True:
                raise MexcError("MEXC has disabled trading on this account.")
            snapshot = api._parse(account, self._get("tradeFee"), [], [], self._server)
            funds = {asset: free or D(0) for asset, free, _ in snapshot.balances}
            for row in account["balances"]:
                asset = row["asset"]
                if asset in funds and row.get("available") is not None:
                    funds[asset] = min(funds[asset], _amount(row["available"]))
            orders = self._get("openOrders")
            if allow is None:
                clear = orders == []
            else:
                clear = (
                    isinstance(orders, list)
                    and len(orders) == 1
                    and not _report(orders[0], allow).terminal
                )
            if not clear:
                raise MexcError("Resolve all other FIRO/USDT orders on MEXC before trading.")
            self._price_limits(info["symbols"][0])
            book = outside_book(self._depth(rules), (allow,) if allow else (), bounds)
            bid, bid_qty = book.bids[0]
            ask, ask_qty = book.asks[0]
            market = Market(
                rules,
                bid,
                ask,
                bid_qty,
                ask_qty,
                funds["FIRO"],
                funds["USDT"],
                max(snapshot.maker, snapshot.taker),
            )
            self._ready = market, allow
            return market

    def _query(self, ticket, previous=None):
        row = self._signed("GET", ticket)
        report = _report(row, ticket)
        if any(value in report.order_id for value in (self._entry.key, self._entry.secret)):
            raise MexcError("Unexpected MEXC order ID.")
        if previous and (report.order_id != previous.order_id or report.filled < previous.filled):
            raise MexcError("MEXC order changed identity or lost reported fills.")
        return report

    @accounting_precision
    def validate(self, ticket):
        if not self._ready:
            raise MexcError("Check MEXC balances and depth before submitting a new order.")
        market, allow = self._ready
        _check_ticket(ticket)
        self.send_time()
        validate_ticket(ticket, market)
        buy = ticket.side == "buy"
        if allow and (buy or ticket.price <= allow.price or ticket.client_id == allow.client_id):
            raise MexcError("Refusing a conflicting MEXC order.")
        if (
            ticket.price * ticket.qty > self._max
            # MEXC excludes LIMIT_MAKER buys from bidMultiplierUp.
            or (buy and not ticket.maker and self._ceiling is not None and ticket.price > self._ceiling)
            or (not buy and self._floor is not None and ticket.price < self._floor)
        ):
            raise MexcError("Order exceeds MEXC price or value limits.")

    def submit(self, ticket):
        self.validate(ticket)
        self._ready = None
        with self._operation(resume=True):
            row = self._signed("POST", ticket)
            # POST can omit the client ID and fills. Only a matching GET can settle it.
            order_id = _identity(row, ticket)
            report = self._query(ticket)
            if (
                report.order_id != order_id
                or row.get("clientOrderId", ticket.client_id) != ticket.client_id
            ):
                raise MexcError("MEXC acknowledgement does not match the order lookup.")
            return report

    def query(self, ticket):
        _check_ticket(ticket)
        with self._operation():
            return self._query(ticket)

    def cancel(self, ticket):
        _check_ticket(ticket)
        with self._operation():
            previous = self._query(ticket)
            if previous.terminal:
                return previous
            # Only cancel the exchange order just verified against the durable ticket.
            # DELETE acknowledgement does not prove a terminal state or final fills.
            try:
                self._signed("DELETE", order_id=previous.order_id)
            except MexcError as exc:
                # The order could have filled or the acknowledgement could be lost.
                # Only a GET may follow, subject to the same deadline and cooldown.
                if exc.retry_after or self._cancelled.is_set():
                    raise
            return self._query(ticket, previous)
