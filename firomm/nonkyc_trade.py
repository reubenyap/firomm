"""NonKYC REST v2. FIRO/USDT spot limit orders and exact-order reconciliation."""

import json
import re
from contextlib import contextmanager
from contextvars import Context
from decimal import Decimal as D

from . import nonkyc_http as api
from . import venues
from .execution import Market, Report, Ticket, TradingError, outside_book, validate_ticket
from .model import MAX_FEED_AGE
from .nonkyc_feed import _ms, _rules, _Stream
from .nonkyc_http import NonKycError
from .offline import nonkyc_network
from .reads import _amount, _when, order_json, read_json
from .refresh import clock_sample


def _report(ticket, row, market_id=None):
    # Create returns a bare market ID, lookup returns the populated market.
    market = row["market"]
    if market_id is not None:
        if market != market_id:
            raise ValueError
    elif market["symbol"] != api._PAIR:
        raise ValueError
    filled, left = _amount(row["executedQuantity"]), _amount(row["remainQuantity"])
    active, status = row["isActive"], row["status"]
    if (
        not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", row["id"])
        or row["id"] == "0"
        or row["userProvidedId"] != ticket.client_id
        or row["type"] != "limit"
        or row["side"] != ticket.side
        or _amount(row["price"]) != ticket.price
        or _amount(row["quantity"]) != ticket.qty
        or filled > ticket.qty
        or status not in ("New", "Active", "Partly Filled", "Filled", "Cancelled")
        or active is not (status in ("New", "Active", "Partly Filled"))
        or (status == "Filled") != (filled == ticket.qty)
        or (status == "Partly Filled") != (active and filled > 0)
        or (left != ticket.qty - filled and not (status == "Cancelled" and left == 0))
    ):
        raise ValueError
    return Report(row["id"], filled, not active, status)


def _orders_clear(orders, allow):
    if allow is None:
        return orders == []
    if not isinstance(orders, list) or len(orders) != 1:
        return False
    row = orders[0]
    return (
        row["symbol"] == api._PAIR
        and row["userProvidedId"] == allow.client_id
        and row["side"] == "BUY"
        and row["isActive"] is True
        and row["status"] in ("New", "Active", "Partly Filled")
        and row.get("triggerPrice") is None
        and _amount(row["price"]) == allow.price
        and _amount(row["quantity"]) == allow.qty
        and _amount(row["executedQuantity"]) < allow.qty
    )


class Client:
    """One trading worker. Each fresh preflight can authorize one submission."""

    def __init__(self, entry, cancelled):
        if not re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", entry.key) or not entry.secret:
            raise NonKycError("Use a dedicated NonKYC trading key and its paired secret.")
        self._entry, self._cancelled = entry, cancelled
        self._market = None
        self.post_attempted = False

    def _remaining(self):
        left = self._deadline - _ms()
        if self._cancelled.is_set() or not 0 < left <= 25_000:
            raise NonKycError("NonKYC request stopped or timed out.")
        return left / 1000

    def send_time(self):
        left = self._depth_deadline - _ms()
        if not 0 < left <= MAX_FEED_AGE:
            raise NonKycError("NonKYC order book expired.")
        return min(self._remaining(), left / 1000)

    @contextmanager
    def _session(self, *, new=True):
        try:
            with nonkyc_network():
                if new:
                    self._market = None
                    self._start = _ms()
                    self._deadline = self._start + 25_000
                    self._remaining()
                    self._clock = api._get("time", account_time=self._remaining)
                    self._offset = _when(self._clock["serverTime"]) - self._start
                self._remaining()
                yield
        except (NonKycError, TradingError):
            raise
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
            raise NonKycError("NonKYC returned unexpected order or market data.") from None

    def _signed(self, action, ticket=None, order_id=None):
        self._remaining()
        data = None
        if action == "triggers":
            path = "/api/v2/account/orders?market=FIRO%2FUSDT&status=active&type=trigger&limit=1"
        elif action == "lookup":
            path = "/api/v2/getorder/" + ticket.client_id
        elif action == "create":
            path = "/api/v2/createorder"
            data = {
                "symbol": api._PAIR,
                "side": ticket.side,
                "type": "limit",
                "quantity": format(ticket.qty.normalize(), "f"),
                "price": format(ticket.price.normalize(), "f"),
                "strictValidate": True,
                "userProvidedId": ticket.client_id,
            }
        elif action == "cancel" and order_id:
            path = "/api/v2/cancelorder"
            data = {"id": order_id, "type": "standard"}
        else:
            raise NonKycError("Unsupported NonKYC operation.")
        api._budget()
        body = json.dumps(data, separators=(",", ":")).encode() if data else b""
        headers = {"Accept": "application/json", "Connection": "close"}
        headers.update(api._signed_headers(self._entry, path, _ms() + self._offset, body))
        options = {
            "error": NonKycError,
            "defer_reads": api.defer_reads,
            "account_time": self._remaining,
        }
        if data is None:
            return read_json(api._open, path, headers, **options)
        headers["Content-Type"] = "application/json"
        return order_json(
            api._open,
            path,
            headers,
            method="POST",
            body=body,
            submission=self if action == "create" else None,
            **options,
        )

    def _book(self, clock, info, rules):
        requested = _ms()
        data = api._get("depth", account_time=self._remaining)
        if data["marketid"] != info["id"]:
            raise ValueError

        def parse():
            venues.use_live_rules({"NonKYC": rules})
            return _Stream(rules, clock, {})._depth(data, _ms(), venues._integer(data["timestamp"]))

        book = Context().run(parse)
        self._depth_deadline = min(requested + MAX_FEED_AGE, book.valid_until)
        self.send_time()
        return book

    def _market_rules(self):
        clock = clock_sample(self._clock, self._start, _ms())
        info = api._get("market", account_time=self._remaining)
        rules = _rules(info, self._clock["serverTime"])
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", info["id"]):
            raise ValueError
        return clock, info, rules

    def prices(self, active=(), bounds=None):
        """Public REST only, including a fresh clock sample and symbol rules."""
        with self._session():
            book = outside_book(self._book(*self._market_rules()), active, bounds)
            return book.bids[0][0], book.asks[0][0]

    def preflight(self, allow=None, bounds=None):
        self._market = None
        if allow is not None:
            self._check(allow)
            if allow.side != "buy":
                raise NonKycError("Only the current range bid can remain open.")
        with self._session():
            clock, info, rules = self._market_rules()

            def signed(name):
                return api._get(
                    name,
                    entry=self._entry,
                    timestamp=_ms() + self._offset,
                    account_time=self._remaining,
                )

            # NonKYC does not advertise an API-key scope lookup. Reject even
            # conditional orders because the venue can allow self-trades.
            if not _orders_clear(signed("orders"), allow) or self._signed("triggers") != []:
                raise NonKycError("Clear existing NonKYC FIRO/USDT orders and triggers first.")
            account = api._parse(signed("balances"), signed("fees"), [], [], self._clock["serverTime"])
            firo, usdt = (balance[1] or D(0) for balance in account.balances)
            book = outside_book(self._book(clock, info, rules), (allow,) if allow else (), bounds)
            bid, bid_qty = book.bids[0]
            ask, ask_qty = book.asks[0]
            self._allow = allow
            self._market_id = info["id"]
            self._market = Market(
                rules, bid, ask, bid_qty, ask_qty, firo, usdt, max(account.maker, account.taker)
            )
            return self._market

    @staticmethod
    def _check(ticket):
        if type(ticket) is not Ticket or ticket.venue != "NonKYC" or ticket.maker:
            raise NonKycError("Expected a NonKYC limit order.")

    def submit(self, ticket):
        market, self._market = self._market, None
        self._check(ticket)
        if market is None:
            raise NonKycError("A fresh NonKYC preflight is required before submission.")
        if self._allow and (
            ticket.side != "sell"
            or ticket.price <= self._allow.price
            or ticket.client_id == self._allow.client_id
        ):
            raise NonKycError("Expected a new sell order above the current range bid.")
        validate_ticket(ticket, market)
        with self._session(new=False):
            return self._verified(ticket, self._signed("create", ticket), self._market_id)

    def _verified(self, ticket, row, market_id=None):
        report = _report(ticket, row, market_id)
        if any(value in report.order_id for value in (self._entry.key, self._entry.secret)):
            raise NonKycError("Unexpected NonKYC order ID.")
        return report

    def _lookup(self, ticket):
        return self._verified(ticket, self._signed("lookup", ticket))

    def query(self, ticket):
        self._check(ticket)
        with self._session():
            return self._lookup(ticket)

    def cancel(self, ticket):
        self._check(ticket)
        with self._session():
            before = self._lookup(ticket)
            if before.terminal:
                return before
            try:
                self._signed("cancel", order_id=before.order_id)
            except NonKycError as exc:
                if exc.retry_after or self._cancelled.is_set():
                    raise
            # Only a fresh lookup can confirm a fill racing a failed or lost cancel.
            after = self._lookup(ticket)
            if after.order_id != before.order_id or after.filled < before.filled:
                raise ValueError
            return after
