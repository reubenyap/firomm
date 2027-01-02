"""NonKYC REST v2. FIRO/USDT spot limit orders and exact-order reconciliation."""

import json
import re
from contextlib import contextmanager
from contextvars import Context
from dataclasses import replace
from decimal import Decimal as D

from . import nonkyc_http as api
from . import venues
from .execution import (
    DAY_MS,
    NONKYC_ROUNDING,
    BookRejected,
    Fill,
    Market,
    MissingOrders,
    Report,
    Ticket,
    TradeBatch,
    TradingError,
    last_report,
    outside_book,
    pending,
    reconcile,
    record_identity,
    validate_ticket,
)
from .model import MAX_FEED_AGE
from .nonkyc_feed import _ms, _rules, _Stream
from .nonkyc_http import NonKycError
from .offline import nonkyc_network
from .reads import _amount, _when, order_json, read_json
from .refresh import SlowClockSample, clock_sample
from .risk import accounting_precision

_OPEN_STATUSES = ("New", "Active", "Partly Filled")

# Ordinary calls per operation, excluding the optional public clock retry.
PRICE_REQUESTS = 3  # Clock, market and depth
PREFLIGHT_REQUESTS = PRICE_REQUESTS + 4  # Orders, triggers, balances and fees
ORDER_REQUESTS = PREFLIGHT_REQUESTS + 1  # One submission
_FILL_REQUESTS = 2  # Clock and order history


class PartialFill(NonKycError):
    """An expected resting order filled during the account check."""


class OperationCanceled(NonKycError):
    """An explicit stop, including expiry of a resting quote."""


def public_depth(cancelled):
    """Share the public clock, market identity and depth checks with prices()."""
    # Leave ordinary capacity for an immediate preflight and submission.
    requests = PRICE_REQUESTS + ORDER_REQUESTS
    if delay := api.read_delay(requests):
        raise NonKycError("Waiting for NonKYC public capacity.", retry_after=int(delay) + 1)
    client = Client(None, cancelled)
    with client._session():
        clock, info, rules = client._market_rules(retry_requests=requests)
        book = client._book(clock, info, rules)
        return venues.display_depth(book, client._depth_deadline - MAX_FEED_AGE), rules


def _report(ticket, row, filled):
    left = _amount(row["remainQuantity"])
    active, status = row["isActive"], row["status"]
    if (
        status not in (*_OPEN_STATUSES, "Filled", "Cancelled")
        or active is not (status in _OPEN_STATUSES)
        or (status == "Filled") != (filled == ticket.qty)
        or (status == "Partly Filled") != (active and filled > 0)
        or (left != ticket.qty - filled and not (status == "Cancelled" and left == 0))
    ):
        raise ValueError
    return Report(row["id"], filled, not active, status)


class Client:
    """One trading worker. Each fresh preflight can authorize one submission."""

    def __init__(self, entry, cancelled, profile=None):
        if entry is not None and (
            not re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", entry.key) or not entry.secret
        ):
            raise NonKycError("Use a dedicated NonKYC trading key and its paired secret.")
        self._entry, self._cancelled = entry, cancelled
        self._profile = profile
        self._market = None
        self.on_partial = None
        self.last_depth = None
        self.post_attempted = False
        self.post_refused = self.post_refused_code = None
        self.cancel_attempted = False
        self.cancel_refused = None
        self.lookup_refused = None
        self.lookup_read = False

    def _remaining(self):
        left = self._deadline - _ms()
        if self._cancelled.is_set():
            raise OperationCanceled("NonKYC request stopped.")
        if not 0 < left <= 25_000:
            raise NonKycError("NonKYC request timed out.", transient=True)
        return left / 1000

    def _day_left(self):
        # Include the full round trip of the clock request and millisecond rounding.
        left = DAY_MS - self._clock["serverTime"] % DAY_MS - (_ms() - self._start) - 1
        if left <= 0:
            raise NonKycError("NonKYC UTC day may have changed. Preview again.")
        return left / 1000

    def send_time(self):
        left = self._depth_deadline - _ms()
        if not 0 < left <= MAX_FEED_AGE:
            raise NonKycError("NonKYC order book expired.", transient=True)
        api.check_cooldown()
        return min(self._remaining(), self._day_left(), left / 1000)

    def server_ms(self):
        """Check the exchange day for manual recovery without sending credentials."""
        with self._session():
            clock_sample(self._clock, self._start, _ms())
            self._day_left()
            return self._clock["serverTime"]

    def check_key(self):
        """Verify signed read access only, without authorizing a submission."""
        self._market = None
        api.check_key(self._entry, self._cancelled)

    def _read_clock(self, *, cancellation=False):
        self._remaining()
        self._start = _ms()
        self._clock = api._get("time", account_time=self._remaining, cancellation=cancellation)
        self._offset = _when(self._clock["serverTime"]) - self._start
        self._remaining()

    @contextmanager
    def _session(self, *, new=True, cancellation=False):
        try:
            with nonkyc_network():
                if new:
                    self._market = None
                    self._deadline = _ms() + 25_000
                    self._read_clock(cancellation=cancellation)
                else:
                    self._remaining()
                yield
        except (NonKycError, TradingError):
            raise
        except SlowClockSample as exc:
            raise NonKycError(f"NonKYC {exc} Wait a moment and check again.") from None
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
            raise NonKycError("NonKYC returned unexpected order or market data.") from None

    def _signed(self, action, ticket=None, order_id=None, *, cancellation=False):
        self._remaining()
        if self._entry is None:
            raise NonKycError("Use a dedicated NonKYC trading key.")
        data = lookup = None
        if action == "triggers":
            path = "/api/v2/account/orders?market=FIRO%2FUSDT&status=active&type=trigger&limit=1"
        elif action == "lookup":
            path = "/api/v2/getorder/" + ticket.client_id
            # Only the reply to this exact lookup can show that NonKYC holds no such order.
            lookup, self.lookup_refused, self.lookup_read = self, None, False
        elif action == "fills":
            path = "/api/v2/getorderwithtrades/" + ticket.client_id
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
            return read_json(api._open, path, headers, lookup=lookup, **options)
        headers["Content-Type"] = "application/json"
        return order_json(
            api._open,
            path,
            headers,
            method="POST",
            body=body,
            submission=self if action == "create" else None,
            cancellation=self if action == "cancel" else None,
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
        # Compare complete exchange levels before removing our own orders.
        # A refreshed timestamp does not establish a new market version.
        if self.last_depth is not None:
            market_id, previous = self.last_depth
            if (
                market_id != info["id"]
                or book.seq < previous.seq
                or (
                    book.seq == previous.seq
                    and (book.bids, book.asks) != (previous.bids, previous.asks)
                )
            ):
                raise NonKycError(
                    "NonKYC depth changed inconsistently. Stop and preview again.",
                    # An older book of the same market. A session waits for a newer one.
                    transient=market_id == info["id"] and book.seq < previous.seq,
                )
        self.last_depth = info["id"], book
        return book

    def _market_clock(self, retry_requests):
        # Retry only the public clock, before any signed requests. A new sample
        # changes the offset, never the deadline or the permitted UTC day.
        try:
            return clock_sample(self._clock, self._start, _ms())
        except SlowClockSample as exc:
            self._day_left()
            day = self._clock["serverTime"] // DAY_MS
            if delay := api.read_delay(retry_requests):
                raise NonKycError(
                    f"NonKYC {exc} Check stopped. Wait for request capacity and preview again.",
                    retry_after=int(delay) + 1,
                    transient=True,
                ) from None
            if notify := getattr(self._cancelled, "notify", None):
                notify(f"NonKYC {exc} Retrying the public clock once.")
        self._read_clock()
        if self._clock["serverTime"] // DAY_MS != day:
            raise NonKycError("NonKYC UTC day changed. Preview again.")
        try:
            return clock_sample(self._clock, self._start, _ms())
        except SlowClockSample as exc:
            raise NonKycError(
                f"NonKYC {exc} Check stopped after one retry. Wait a moment and preview again.",
                transient=True,
            ) from None

    def _market_rules(self, *, retry_requests=PRICE_REQUESTS):
        clock = self._market_clock(retry_requests)
        info = api._get("market", account_time=self._remaining)
        rules = _rules(info, self._clock["serverTime"])
        if not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", info["id"]):
            raise ValueError
        return clock, info, rules

    def prices(self, active=(), bounds=None, *, rules=None):
        """Public REST only, including a fresh clock sample and symbol rules."""
        with self._session():
            clock, info, current = self._market_rules()
            if rules is not None and rules != current:
                raise NonKycError("NonKYC market rules changed. Preview again.")
            book = outside_book(self._book(clock, info, current), active, bounds)
            return venues.display_depth(book, self._depth_deadline - MAX_FEED_AGE)

    def _identifier(self, value):
        if (
            not re.fullmatch(r"[a-zA-Z0-9_-]{1,128}", value)
            or value == "0"
            or any(part in value for part in (self._entry.key, self._entry.secret))
        ):
            raise NonKycError("Unexpected NonKYC order or trade ID.")
        return value

    def _check_open(self, rows, active):
        if not isinstance(rows, list) or len(rows) > api._MAX_ORDERS:
            raise NonKycError("Missing NonKYC open orders.")
        expected = {t.client_id: t for t in active}
        matched = {}
        partial = unread = False
        conflict = None
        for row in rows:
            try:
                ticket = expected.get(row.get("userProvidedId"))
                if ticket is None:
                    continue
                if not (
                    row["symbol"] == api._PAIR
                    and row["side"] == ticket.side.upper()
                    and row.get("triggerPrice") is None
                    and row.get("triggerType") is None
                    and _amount(row["price"]) == ticket.price
                    and _amount(row["quantity"]) == ticket.qty
                ):
                    continue
                order_id = self._identifier(row["id"])
                if self._profile is not None:
                    prior = last_report(self._profile, ticket)
                    if not prior or prior.order_id != order_id:
                        raise TradingError("NonKYC open order conflicts with the recorded order.")
                filled = self._quantity(ticket, row, order_id)
                if self._profile is not None:
                    # Keep a partial even if another row or a trigger blocks the next quote.
                    if filled:
                        self._save_active(ticket, Report(order_id, filled, False, "Check status"))
                    elif prior.filled:
                        raise TradingError("NonKYC open order lost a recorded fill.")
                if not (
                    row["isActive"] is True
                    and row["status"] in _OPEN_STATUSES
                    and (row["status"] == "Partly Filled") == bool(filled)
                    and filled < ticket.qty
                ):
                    unread = True  # Our own order, in a state that is not a known open one.
                    continue
                matched[ticket.client_id] = order_id
                partial |= bool(filled)
            except TradingError as exc:
                conflict = exc
            except (AttributeError, KeyError, TypeError, ArithmeticError, ValueError):
                continue
        if conflict:
            raise conflict
        if unread:
            raise NonKycError(
                "NonKYC lists a FiroMM order in a state FiroMM cannot read. Check the exchange."
            )
        if len(rows) != len(matched) or len(set(matched.values())) != len(rows):
            raise NonKycError("Resolve all other NonKYC FIRO/USDT orders first.")
        missing = tuple(t for t in active if t.client_id not in matched)
        if missing:
            return missing
        if partial:
            raise PartialFill("NonKYC range order partly filled. Check fills.")
        return ()

    @accounting_precision
    def preflight(self, allow=None, bounds=None, *, resting=()):
        self._market = None
        self.post_attempted = False
        self.post_refused = self.post_refused_code = None
        if allow is not None:
            self._check(allow)
            if allow.side != "buy":
                raise NonKycError("Only the current range bid can remain open.")
        if resting:
            for ticket in resting:
                self._check(ticket)
            if (
                allow is not None
                or len(resting) != 2
                or {t.side for t in resting} != {"buy", "sell"}
                or resting[0].client_id == resting[1].client_id
            ):
                raise NonKycError("Expected both resting NonKYC range orders.")
        active = (allow,) if allow is not None else resting
        with self._session():
            requests = ORDER_REQUESTS if allow is not None else PREFLIGHT_REQUESTS
            clock, info, rules = self._market_rules(retry_requests=requests)
            self._day_left()

            def signed(name):
                return api._get(
                    name,
                    entry=self._entry,
                    timestamp=_ms() + self._offset,
                    account_time=self._remaining,
                )

            # NonKYC does not advertise an API-key scope lookup. Reject even
            # conditional orders because the venue can allow self-trades.
            missing = self._check_open(signed("orders"), active)
            if self._signed("triggers") != []:
                raise NonKycError("Clear existing NonKYC FIRO/USDT orders and triggers first.")
            if missing:
                if self._profile is None or not all(last_report(self._profile, t) for t in missing):
                    raise NonKycError("Cannot confirm the missing NonKYC order identity.")
                raise MissingOrders(missing)
            account = api._parse(signed("balances"), signed("fees"), [], [], self._clock["serverTime"])
            firo, usdt = (balance[1] or D(0) for balance in account.balances)
            # Held funds remain ours. Pending deposits are unconfirmed and cannot fund a quote.
            totals = tuple(
                free + held if free is not None else None for _, free, held, _ in account.balances
            )
            try:
                book = outside_book(self._book(clock, info, rules), active, bounds)
            except BookRejected as exc:
                exc.totals = totals
                raise
            bid, bid_qty = book.bids[0]
            ask, ask_qty = book.asks[0]
            market = Market(
                rules,
                bid,
                ask,
                bid_qty,
                ask_qty,
                firo,
                usdt,
                max(account.maker, account.taker),
                total_firo=totals[0],
                total_usdt=totals[1],
                server_ms=_ms() + self._offset,
                depth=venues.display_depth(book, self._depth_deadline - MAX_FEED_AGE),
            )
            self._day_left()
            if not resting:
                self._allow = allow
                self._market_id = info["id"]
                self._market = market
            return market

    @staticmethod
    def _check(ticket):
        if type(ticket) is not Ticket or ticket.venue != "NonKYC" or ticket.maker:
            raise NonKycError("Expected a NonKYC limit order.")

    def validate(self, ticket):
        market = self._market
        self._check(ticket)
        if market is None:
            raise NonKycError("A fresh NonKYC preflight is required before submission.")
        if None in (market.total_firo, market.total_usdt):
            raise NonKycError("Missing NonKYC FIRO or USDT balance.")
        if self._allow and (
            ticket.side != "sell"
            or ticket.price <= self._allow.price
            or ticket.client_id == self._allow.client_id
        ):
            raise NonKycError("Expected a new sell order above the current range bid.")
        validate_ticket(ticket, market)
        self.send_time()

    def submit(self, ticket):
        try:
            self.validate(ticket)
        finally:
            self._market = None
        with self._session(new=False):
            return self._verified(ticket, self._signed("create", ticket), self._market_id)

    def _identity(self, ticket, row, market_id=None):
        # Create returns a bare market ID, lookup returns the populated market.
        market = row["market"]
        if (
            (market != market_id if market_id is not None else market["symbol"] != api._PAIR)
            or row["userProvidedId"] != ticket.client_id
            or row["type"] != "limit"
            or row["side"] != ticket.side
            or _amount(row["price"]) != ticket.price
            or _amount(row["quantity"]) != ticket.qty
        ):
            raise NonKycError("NonKYC order does not match the ticket.")
        return self._identifier(row["id"])

    def _verified(self, ticket, row, market_id=None):
        order_id = self._identity(ticket, row, market_id)
        return self._execution(ticket, row, order_id, creating=market_id is not None)

    def _save_active(self, ticket, report):
        """Publish fill evidence after recording it, before waiting on cancellation."""
        reconcile(self._profile, ticket, report)
        if report.filled and self.on_partial is not None:
            self.on_partial(ticket, report)

    def _quantity(self, ticket, row, order_id, *, creating=False):
        """Only call after matching identity, including for open-order snapshots."""
        indicates_fill = row.get("status") in ("Filled", "Partly Filled")
        try:
            filled = _amount(row["executedQuantity"])
            if filled > ticket.qty or (indicates_fill and not filled):
                raise ValueError
            return filled
        except (KeyError, TypeError, ArithmeticError, ValueError):
            if self._profile is not None and (creating or indicates_fill):
                record_identity(
                    self._profile, ticket, order_id, disputed_quote=D(0) if indicates_fill else None
                )
                if indicates_fill and self.on_partial is not None:
                    self.on_partial(ticket, Report(order_id, D(0), False, "Disputed fill"))
            raise

    def _execution(self, ticket, row, order_id, *, creating=False):
        filled = None
        try:
            filled = self._quantity(ticket, row, order_id, creating=creating)
            report = _report(ticket, row, filled)
        except (KeyError, TypeError, ArithmeticError, ValueError):
            # A bad status cannot establish closure or erase a verified fill.
            if self._profile is not None:
                prior = last_report(self._profile, ticket)
                if (
                    prior is not None
                    and prior.terminal
                    and (row.get("isActive") is True or row.get("status") in _OPEN_STATUSES)
                ):
                    # Either activity marker can contradict closure even when
                    # another field is missing, malformed or regresses.
                    self._save_active(
                        ticket,
                        Report(order_id, max(prior.filled, filled or D(0)), False, "Check status"),
                    )
                elif filled:
                    self._save_active(ticket, Report(order_id, filled, False, "Check status"))
                elif creating and filled is not None:
                    record_identity(self._profile, ticket, order_id)
            raise
        if creating and self._profile is not None:
            reconcile(self._profile, ticket, Report(order_id, filled, False, "Check status"))
        if creating and report.terminal and not filled:
            # A create response cannot prove an unfilled order was canceled.
            raise NonKycError("Unexpected NonKYC order closure. Check the exchange.")
        return report

    def _lookup(self, ticket, *, cancellation=False):
        return self._verified(ticket, self._signed("lookup", ticket, cancellation=cancellation))

    def query(self, ticket):
        self._check(ticket)
        with self._session():
            return self._lookup(ticket)

    @accounting_precision
    def fills(self, ticket, report):
        """Verify one order's full execution list, including net USDT paid or received."""
        self._check(ticket)
        if not isinstance(report, Report) or not 0 < report.filled <= ticket.qty:
            raise NonKycError("Verify the NonKYC order before reading fills.")
        if report.terminal and self._profile is not None and (delay := api.read_delay(_FILL_REQUESTS)):
            # Two cancellations can consume the remaining ordinary budget.
            # Never make an unresolved live order wait for settlement capacity.
            first = pending(self._profile)
            prior = first and last_report(self._profile, first)
            if prior and prior.terminal and self._cancelled.wait(delay):
                raise OperationCanceled("NonKYC settlement interrupted.")
        with self._session():
            # A slow clock request must not add its round trip to the allowed
            # fill skew. Advance the exchange sample only from receipt.
            received = _ms()
            row = self._signed("fills", ticket)
            server_ms = self._clock["serverTime"] + (_ms() - received)
            order_id = self._identity(ticket, row)
            if order_id != report.order_id:
                raise NonKycError("NonKYC trade history belongs to another order.")
            history = TradeBatch(self._profile, ticket)
            history.collect(
                row.get("trades"),
                lambda trade: self._trade(ticket, report, trade),
                # This endpoint returns the complete order history. The
                # transport bounds its response bytes independently of rows.
                limit=None,
                server_ms=server_ms,
            )
            # The summary and the list advance independently. If the status
            # is invalid, matching trades can still raise the known quantity.
            observed = replace(report, terminal=False, status="Check status")
            changed = False
            try:
                observed = self._execution(ticket, row, order_id)
                changed = observed.filled != report.filled or observed.terminal != report.terminal
                if changed and not report.terminal:
                    observed = replace(observed, terminal=False, status="Check status")
            finally:
                trades = history.verified(observed, changed=changed)
            if not trades:
                raise NonKycError("NonKYC order changed or trades do not match. Retry Check status.")
            return trades

    def _trade(self, ticket, report, trade):
        trade_id = self._identifier(trade["id"])
        taker = trade["triggeredBy"]
        price = api._positive(trade["price"])
        qty = api._positive(trade["quantity"])
        fee = _amount(trade["fee"])
        gross = price * qty
        buy = ticket.side == "buy"
        # NonKYC reports alternate fee currencies by opaque asset ID.
        # A self-trade or alternate payment cannot prove both asset deltas.
        if (
            trade["side"] != ticket.side
            or trade.get("orderid", report.order_id) != report.order_id
            or taker not in ("buy", "sell")
            or (price > ticket.price if buy else price < ticket.price)
            or qty > ticket.qty
            or trade["alternateFeeAsset"] is not None
            or trade["alternateFee"] is not None
        ):
            raise ValueError
        net = _amount(trade["totalWithFee"])
        if net != (gross + fee if buy else gross - fee):
            # NonKYC keeps eight decimals, and a price times a quantity can have nine. Book
            # what it paid or received before its fee, if only its rounding explains the gap.
            booked = net - fee if buy else net + fee
            if abs(booked - gross) >= NONKYC_ROUNDING:
                raise ValueError
            gross = booked
        return Fill(
            trade_id,
            _when(trade["createdAt"]),
            price,
            qty,
            gross,
            fee,
            "USDT",
            taker != ticket.side,
        )

    def _send_cancel(self, order_id):
        """One cancellation request. Only a pause or a stop replaces what the caller reports."""
        try:
            self._signed("cancel", order_id=order_id, cancellation=True)
        except NonKycError as exc:
            if exc.retry_after or self._cancelled.is_set():
                raise

    def cancel(self, ticket):
        self._check(ticket)
        with self._session(cancellation=True):
            row = self._signed("lookup", ticket, cancellation=True)
            order_id = self._identity(ticket, row)
            prior = last_report(self._profile, ticket) if self._profile is not None else None
            if prior and (prior.order_id != order_id or prior.terminal):
                raise NonKycError("NonKYC cancellation conflicts with the recorded order.")
            try:
                before = self._execution(ticket, row, order_id)
            except (KeyError, TypeError, ArithmeticError, ValueError):
                # The journal holds this exact ID and the reply matches the ticket. Cancel
                # unless a known status shows the order closed. Another wording of an open
                # order, or a status that contradicts its quantities, must not leave it live.
                if prior and row.get("status") not in ("Filled", "Cancelled"):
                    self._send_cancel(order_id)
                raise
            if before.terminal:
                return before
            if self._profile is not None:
                try:
                    # A failed POST or final lookup must never erase a verified fill.
                    self._save_active(ticket, before)
                except TradingError:
                    # The journal already holds this exact order ID. Cancel it even when
                    # the new report cannot be saved, for example on a full disk or after
                    # a regressing fill. Keep the hold until a consistent report is saved.
                    if prior:
                        self._send_cancel(before.order_id)
                    raise
            self._send_cancel(before.order_id)
            # Only a fresh lookup can confirm a fill racing a failed or lost cancel.
            after = self._lookup(ticket, cancellation=True)
            if after.order_id != before.order_id or after.filled < before.filled:
                raise ValueError
            return after
