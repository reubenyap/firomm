"""NonKYC REST v2. FIRO/USDT spot limit orders and exact-order reconciliation."""

import json
import re
from contextlib import contextmanager
from contextvars import Context
from decimal import Decimal as D

from . import nonkyc_http as api
from . import venues
from .execution import (
    Market,
    Report,
    Ticket,
    TradingError,
    last_report,
    outside_book,
    reconcile,
    validate_ticket,
)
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


class Client:
    """One trading worker. Each fresh preflight can authorize one submission."""

    def __init__(self, entry, cancelled, profile=None):
        if not re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", entry.key) or not entry.secret:
            raise NonKycError("Use a dedicated NonKYC trading key and its paired secret.")
        self._entry, self._cancelled = entry, cancelled
        self._profile = profile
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
    def _session(self, *, new=True, cancellation=False):
        try:
            with nonkyc_network():
                if new:
                    self._market = None
                    self._start = _ms()
                    self._deadline = self._start + 25_000
                    self._remaining()
                    self._clock = api._get(
                        "time", account_time=self._remaining, cancellation=cancellation
                    )
                    self._offset = _when(self._clock["serverTime"]) - self._start
                self._remaining()
                yield
        except (NonKycError, TradingError):
            raise
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
            raise NonKycError("NonKYC returned unexpected order or market data.") from None

    def _signed(self, action, ticket=None, order_id=None, *, cancellation=False):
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
        api._budget(cancellation=cancellation)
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

    def _resting_bid(self, rows, allow):
        if allow is None and rows == []:
            return ()
        if allow is None or not isinstance(rows, list):
            raise NonKycError("Clear existing NonKYC FIRO/USDT orders first.")
        prior = last_report(self._profile, allow) if self._profile is not None else None
        if self._profile is not None and not prior:
            raise TradingError("Cannot verify the resting NonKYC bid.")
        matched = False
        for row in rows:
            if not isinstance(row, dict) or row.get("userProvidedId") != allow.client_id:
                continue
            filled = _amount(row["executedQuantity"])
            if not (
                row["symbol"] == api._PAIR
                and row["side"] == "BUY"
                and row["isActive"] is True
                and row["status"] in ("New", "Active", "Partly Filled")
                and (row["status"] == "Partly Filled") == bool(filled)
                and row.get("triggerPrice") is None
                and _amount(row["price"]) == allow.price
                and _amount(row["quantity"]) == allow.qty
                and filled < allow.qty
            ):
                continue
            if prior:
                # Preserve a verified partial even if another order blocks the ask.
                if row.get("id", prior.order_id) != prior.order_id:
                    raise TradingError("NonKYC open order conflicts with the recorded bid.")
                reconcile(self._profile, allow, Report(prior.order_id, filled, False, row["status"]))
            matched = True
        if len(rows) != 1 or not matched:
            raise NonKycError("Expected only the current NonKYC bid.")
        # Public depth can predate the fill. Strip the entire submitted bid
        # so our own size can never establish the external midpoint.
        return (allow,)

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
            resting = self._resting_bid(signed("orders"), allow)
            if self._signed("triggers") != []:
                raise NonKycError("Clear existing NonKYC FIRO/USDT orders and triggers first.")
            account = api._parse(signed("balances"), signed("fees"), [], [], self._clock["serverTime"])
            firo, usdt = (balance[1] or D(0) for balance in account.balances)
            book = outside_book(self._book(clock, info, rules), resting, bounds)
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

    def _lookup(self, ticket, *, cancellation=False):
        return self._verified(ticket, self._signed("lookup", ticket, cancellation=cancellation))

    def query(self, ticket):
        self._check(ticket)
        with self._session():
            return self._lookup(ticket)

    def cancel(self, ticket):
        self._check(ticket)
        with self._session(cancellation=True):
            before = self._lookup(ticket, cancellation=True)
            if before.terminal:
                return before
            if self._profile is not None:
                prior = last_report(self._profile, ticket)
                if prior and prior.order_id != before.order_id:
                    raise NonKycError("NonKYC cancellation conflicts with the recorded order.")
                try:
                    # A failed POST or final lookup must never erase a verified fill.
                    reconcile(self._profile, ticket, before)
                except TradingError:
                    # Matching identity permits cleanup even on a regressing fill.
                    # Keep the hold until the exchange supplies a consistent report.
                    self._signed("cancel", order_id=before.order_id, cancellation=True)
                    raise
            try:
                self._signed("cancel", order_id=before.order_id, cancellation=True)
            except NonKycError as exc:
                if exc.retry_after or self._cancelled.is_set():
                    raise
            # Only a fresh lookup can confirm a fill racing a failed or lost cancel.
            after = self._lookup(ticket, cancellation=True)
            if after.order_id != before.order_id or after.filled < before.filled:
                raise ValueError
            return after
