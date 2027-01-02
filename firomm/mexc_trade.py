"""Opt-in MEXC Spot V3 FIROUSDT limit orders, isolated from the account reader."""

import hmac
import re
import time
from contextlib import contextmanager
from contextvars import Context
from dataclasses import dataclass, replace
from decimal import Decimal as D
from urllib.parse import urlencode

from . import mexc_http as api
from . import venues
from .execution import (
    DAY_MS,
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
    reconcile,
    record_identity,
    validate_ticket,
)
from .mexc_feed import _rules
from .mexc_http import MexcError
from .model import MAX_FEED_AGE
from .offline import mexc_network
from .reads import _amount, _when, mexc_order_test, mexc_stream_request, order_json, read_json
from .risk import accounting_precision

_PERMISSIONS = {"SPOT_ACCOUNT_READ", "SPOT_DEAL_READ", "SPOT_DEAL_WRITE"}
_FILL_LIMIT = 1000
_OPEN_STATUSES = ("NEW", "PARTIALLY_FILLED")
_FILL_STATUSES = ("FILLED", "PARTIALLY_FILLED", "PARTIALLY_CANCELED")
_QUOTE_FIELDS = ("cumulativeQuoteQty", "cummulativeQuoteQty")


def _kind(ticket):
    return "LIMIT_MAKER" if ticket.maker else "LIMIT"


def _check_ticket(ticket):
    if not isinstance(ticket, Ticket) or ticket.venue != "MEXC":
        raise MexcError("Expected a MEXC FIRO/USDT ticket.")


def _identifier(value):
    if (
        type(value) not in (str, int)
        or not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_-]{0,127}", str(value))
        or str(value) == "0"
    ):
        raise MexcError("Unexpected MEXC identifier.")
    return str(value)


def _identity(row, ticket, entry, acknowledgement=None, *, any_type=False):
    # The query documentation names the quantity Qty. Open orders and POST use origQty.
    # MEXC may echo another type for a maker-only order. That never stops a cancellation,
    # and it stops a new order only once its ID is saved.
    if (
        row["symbol"] != api._PAIR
        or (not any_type and row["type"] != _kind(ticket))
        or row["side"] != ticket.side.upper()
        or _amount(row["price"]) != ticket.price
        or _amount(row.get("origQty", row.get("Qty"))) != ticket.qty
        or ("Qty" in row and _amount(row["Qty"]) != ticket.qty)
    ):
        raise MexcError("MEXC order does not match the submitted ticket.")
    order_id = _identifier(row["orderId"])
    if any(value in order_id for value in (entry.key, entry.secret)):
        raise MexcError("Unexpected MEXC order ID.")
    cancellation = acknowledgement == "DELETE" or (
        acknowledgement is None and row.get("status") in ("CANCELED", "PARTIALLY_CANCELED")
    )
    original = row.get("origClientOrderId")
    # A cancellation can have its own ID, with our ID in origClientOrderId.
    if original not in (None, "", ticket.client_id) or not (
        row.get("clientOrderId") == ticket.client_id
        or (cancellation and original == ticket.client_id)
        or (acknowledgement and "clientOrderId" not in row)
    ):
        raise MexcError("MEXC did not confirm the recorded client order ID.")
    return order_id


def _status(row, ticket, order_id, filled, acknowledgement):
    status = row.get("status")
    # A direct write response may omit status. It cannot establish finality.
    if acknowledgement and "status" not in row and filled <= ticket.qty:
        return Report(order_id, filled, False, "Check status")
    if not (
        (status == "NEW" and not filled)
        or (status == "FILLED" and filled == ticket.qty)
        or (status == "CANCELED" and filled < ticket.qty)
        or (status in ("PARTIALLY_CANCELED", "PARTIALLY_FILLED") and 0 < filled < ticket.qty)
    ):
        raise MexcError("MEXC returned an inconsistent order status.")
    return Report(order_id, filled, status not in _OPEN_STATUSES, status)


def _quote(row, filled):
    quote = None
    for field in _QUOTE_FIELDS:
        if field in row:
            value = _amount(row[field])
            if bool(value) != bool(filled) or (quote is not None and value != quote):
                raise MexcError("Inconsistent MEXC quote total.")
            quote = value
    return quote


def _fill_hint(row):
    """Retain the strongest usable gross even if another field is corrupt."""
    floor = D(0) if row.get("status") in _FILL_STATUSES else None
    for field in _QUOTE_FIELDS:
        if field in row:
            try:
                value = _amount(row[field])
            except (ArithmeticError, ValueError):
                continue
            if value:
                floor = max(floor or D(0), value)
    return floor


def _book(rules, data):
    # Run in a separate context so even a malformed response cannot leak live
    # rule changes to another operation on the same thread.
    venues.use_live_rules({"MEXC": rules})
    return venues.Mexc(allow_snapshot=True).ingest(data, 0)


def public_depth(cancelled):
    """Read only the fixed public FIROUSDT market and snapshot routes."""
    if delay := api.depth_delay(display=True):
        raise MexcError("Waiting for MEXC public capacity.", retry_after=int(delay) + 1)
    client = Client(None, cancelled)
    with client._operation(public=True):
        rules, _ = client._market_rules()
        book = client._depth(rules)
        return venues.display_depth(book, int(client._depth_at * 1000)), rules


class PartialFill(MexcError):
    """All expected open orders matched, but execution raced the status check."""


class OperationCanceled(MexcError):
    """A cooperative stop requested by the session, distinct from a timeout."""


@dataclass(frozen=True)
class _PriceLimits:
    """Keep the filters with their market snapshot, independent of the client."""

    maximum: D
    ceiling: D | None
    floor: D | None

    @accounting_precision
    def __call__(self, ticket):
        buy = ticket.side == "buy"
        if (
            ticket.price * ticket.qty > self.maximum
            # MEXC excludes LIMIT_MAKER buys from bidMultiplierUp.
            or (buy and not ticket.maker and self.ceiling is not None and ticket.price > self.ceiling)
            or (not buy and self.floor is not None and ticket.price < self.floor)
        ):
            raise MexcError("Order exceeds MEXC price or value limits.")


class Client:
    """One worker owns this client. A successful preflight permits at most one order POST."""

    def __init__(self, entry, cancelled, profile=None):
        self._profile = profile
        self._entry = entry
        self._cancelled = cancelled
        self._ready = None
        self.last_depth = None
        self._clock_at = None
        self._listen_key = None
        self.post_attempted = False
        self.post_refused = self.post_refused_code = None
        self.cancel_attempted = False
        self.cancel_refused = None
        self.lookup_refused = None
        self.lookup_read = False

    def _remaining(self):
        left = 25 - (time.monotonic() - self._start)
        if not 0 < left <= 25:
            raise MexcError("MEXC order operation timed out.", transient=True)
        if self._cancelled.is_set():
            raise OperationCanceled("MEXC order operation canceled.")
        return left

    def _day_left(self):
        # The server sampled its clock between the start of our time request and
        # receipt of the reply. Budget the full round trip and 1 ms of rounding.
        left = (DAY_MS - self._server % DAY_MS - 1) / 1000 - (time.monotonic() - self._start)
        if left <= 0:
            raise MexcError("MEXC UTC day may have changed. Check daily limits and preview again.")
        return left

    def send_time(self):
        # Another reader can receive a rate limit while we establish TLS.
        # This guard runs again before dispatch and on every socket write.
        remaining = min(self._depth_time(), self._day_left())
        api.check_cooldown()
        return remaining

    def _depth_time(self):
        left = MAX_FEED_AGE / 1000 - (time.monotonic() - self._depth_at)
        if not 0 < left <= MAX_FEED_AGE / 1000:
            raise MexcError(
                "MEXC order book expired. Check the order status before continuing.", transient=True
            )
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

    def _sync(self):
        requested = time.monotonic()
        self._server = _when(api._get("time", account_time=self._remaining)["serverTime"])
        self._synced = time.monotonic()
        self._clock_at = requested

    def _check_sync(self):
        if not 0 <= self._synced - self._start <= 1:
            raise MexcError("MEXC server time check was too slow.", transient=True)
        self._day_left()

    def listen_key(self, method, key=None):
        """Only renew or close the private stream this client created."""
        if method == "POST" and key is None and self._listen_key is None:
            params = {}
        elif method in ("PUT", "DELETE") and type(key) is str and key == self._listen_key:
            params = {"listenKey": key}
        else:
            raise MexcError("Invalid MEXC private stream operation.")
        with self._operation():
            query, headers = self._sign(params)
            reply = mexc_stream_request(
                api._open,
                method,
                query,
                headers,
                error=MexcError,
                defer_reads=api.defer_reads,
                account_time=self._remaining,
            )
            value = reply.get("listenKey")
            if (
                type(value) is not str
                or not re.fullmatch(r"[A-Za-z0-9_-]{16,256}", value)
                or set(reply) != {"listenKey"}
                or (key is not None and value != key)
                or any(part in value for part in (self._entry.key, self._entry.secret))
            ):
                raise MexcError("Unexpected MEXC private stream response.")
            self._listen_key = None if method == "DELETE" else value
            return value

    def server_ms(self):
        """Verify the current exchange day without accessing account data."""
        with self._operation(public=True):
            self._sync()
            self._check_sync()
            return self._server

    def check_key(self):
        """A fresh private operation already verifies the key and its exact trading scopes."""
        with self._operation():
            self._remaining()

    def _authorize(self):
        entry = self._entry
        if entry is None or not re.fullmatch(r"[A-Za-z0-9_-]{1,256}", entry.key) or not entry.secret:
            raise MexcError("A MEXC trading key and secret are required.")
        self._sync()
        if not api._valid_key(self._get("apiKeyInfo"), entry.key, _PERMISSIONS):
            raise MexcError("Use only SPOT_ACCOUNT_READ, SPOT_DEAL_READ and SPOT_DEAL_WRITE on MEXC.")

    def _sign(self, params, *, weight=1, use_depth=False):
        api._budget(weight)
        # Sample the timestamp before the remaining book lifetime so a stall
        # cannot extend the signed deadline of a submission or test.
        stamp = self._timestamp()
        if use_depth and stamp // DAY_MS != self._server // DAY_MS:
            raise MexcError("MEXC UTC day changed. Check daily limits and preview again.")
        window = int(self.send_time() * 1000) if use_depth else 5000
        if window < 1:
            raise MexcError("MEXC order book expired.", transient=True)
        query = urlencode(dict(params, recvWindow=window, timestamp=stamp))
        signature = hmac.digest(self._entry.secret.encode(), query.encode(), "sha256").hex()
        headers = {
            "Accept": "application/json",
            "Connection": "close",
            "X-MEXC-APIKEY": self._entry.key,
        }
        return f"{query}&signature={signature}", headers

    def _order_query(self, ticket):
        return self._sign(
            {
                "symbol": api._PAIR,
                "side": ticket.side.upper(),
                "type": _kind(ticket),
                "quantity": format(ticket.qty, "f"),
                "price": format(ticket.price, "f"),
                "newClientOrderId": ticket.client_id,
                "stpMode": "CANCEL_TAKER",
            },
            use_depth=True,
        )

    def _signed(self, method, ticket=None, order_id=None):
        route = "order"
        lookup = None
        if method == "GET" and order_id is not None:
            route = "myTrades"
            query, headers = self._sign(
                {"symbol": api._PAIR, "orderId": order_id, "limit": _FILL_LIMIT}, weight=10
            )
        elif method == "GET" and ticket is None:
            route = "selfSymbols"
            query, headers = self._sign({})
        elif method == "GET":
            # Only the reply to this exact lookup can show that MEXC holds no such order.
            lookup, self.lookup_refused, self.lookup_read = self, None, False
            query, headers = self._sign(
                {"symbol": api._PAIR, "origClientOrderId": ticket.client_id}, weight=2
            )
        elif method == "DELETE" and order_id:
            query, headers = self._sign({"symbol": api._PAIR, "orderId": order_id})
        elif method == "POST" and ticket:
            query, headers = self._order_query(ticket)
        else:
            raise MexcError("Missing order parameters.")
        path = f"/api/v3/{route}?{query}"
        if method == "GET":
            return read_json(
                api._open,
                path,
                headers,
                error=MexcError,
                defer_reads=api.defer_reads,
                account_time=self._remaining,
                lookup=lookup,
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
            cancellation=self if method == "DELETE" else None,
        )

    @accounting_precision
    def _price_limits(self, row):
        maximum = _amount(row["maxQuoteAmount"])
        ceiling = floor = None
        if not maximum or not isinstance(row["filters"], list):
            raise ValueError
        if row["filters"]:
            (band,) = row["filters"]
            if band["filterType"] != "PERCENT_PRICE_BY_SIDE":
                raise ValueError
            api._budget(10)
            try:
                ticker = read_json(
                    api._open,
                    "/api/v3/ticker/price?symbol=FIROUSDT",
                    {"Connection": "close"},
                    error=MexcError,
                    defer_reads=api.defer_reads,
                    account_time=self._remaining,
                )
            except MexcError as exc:
                exc.signed = False  # A public read. Its failure says nothing about the key.
                raise
            last = _amount(ticker["price"])
            up, down = _amount(band["bidMultiplierUp"]), _amount(band["askMultiplierDown"])
            if ticker["symbol"] != api._PAIR or not last or down > 1:
                raise ValueError
            ceiling, floor = last * (1 + up), last * (1 - down)
        return _PriceLimits(maximum, ceiling, floor)

    def _market_rules(self):
        defaults = api._get("defaultSymbols", account_time=self._remaining)
        info = api._get("exchangeInfo", account_time=self._remaining)
        return _rules(defaults, info), info

    def _depth(self, rules):
        self._depth_at = time.monotonic()
        data = api._get("depth", account_time=self._depth_time)
        book = Context().run(_book, rules, data)
        if "timestamp" in data:
            # Preflight has already sampled the venue clock. Standalone
            # public reads need their own sample for timestamped responses.
            if self._clock_at is None or self._depth_at - self._clock_at > 60:
                self._sync()
            sampled = self._clock_at + (data["timestamp"] - self._server) / 1000
            if sampled > time.monotonic() + 0.25:
                raise MexcError("MEXC depth timestamp is ahead of the exchange clock.")
            self._depth_at = min(self._depth_at, sampled)
        self._depth_time()
        # Compare full levels by sequence before removing our working orders.
        # The optional response timestamp can change even for the same version.
        prior = self.last_depth
        if prior and (book.seq < prior.seq or (book.seq == prior.seq and book != prior)):
            raise MexcError(
                "MEXC depth changed inconsistently. Stop and preview again.",
                # An older book. A session waits for a newer one.
                transient=book.seq < prior.seq,
            )
        self.last_depth = book
        return book

    def prices(self, active=(), bounds=None, *, rules=None):
        with self._operation(public=True):
            # After a pair closes, fetch only a fresh mark under the last
            # verified rules. Replacements still need a full preflight.
            if rules is None:
                rules, _ = self._market_rules()
            book = outside_book(self._depth(rules), active, bounds)
            return venues.display_depth(book, int(self._depth_at * 1000))

    @accounting_precision
    def preflight(self, allow=None, bounds=None, *, resting=()):
        self.post_attempted = False
        self.post_refused = self.post_refused_code = None
        with self._operation():
            self._check_sync()
            if allow is not None:
                _check_ticket(allow)
                if allow.side != "buy":
                    raise MexcError("Only the bot's resting buy may accompany a MEXC sell.")
            if resting:
                if (
                    allow is not None
                    or len(resting) != 2
                    or {t.side for t in resting} != {"buy", "sell"}
                ):
                    raise MexcError("Expected both resting MEXC range orders.")
                for ticket in resting:
                    _check_ticket(ticket)
            rules, info = self._market_rules()
            own = self._signed("GET")
            if (
                own["code"] in (0, 200)
                and isinstance(own["data"], list)
                and api._PAIR not in own["data"]
            ):
                raise MexcError(
                    "This MEXC API key is not set to trade FIRO/USDT. "
                    "Add the pair to the key's trading pairs on MEXC."
                )
            _rules(own, info)
            account = self._get("account")
            if account["canTrade"] is not True:
                raise MexcError("MEXC has disabled trading on this account.")
            snapshot = api._parse(account, self._get("tradeFee"), [], [], self._server)
            funds = {asset: free or D(0) for asset, free, _ in snapshot.balances}
            # Available can be lower than free. An omitted asset has no spendable
            # funds and no confirmed balance for inventory reconciliation.
            totals = {
                asset: free + locked if free is not None else None
                for asset, free, locked in snapshot.balances
            }
            for row in account["balances"]:
                asset = row["asset"]
                if asset in funds and row.get("available") is not None:
                    funds[asset] = min(funds[asset], _amount(row["available"]))
            active = (allow,) if allow else resting
            self._check_open(active)
            check_order_limits = self._price_limits(info["symbols"][0])
            for ticket in active:
                check_order_limits(ticket)
            try:
                book = outside_book(self._depth(rules), active, bounds)
            except BookRejected as exc:
                exc.totals = totals["FIRO"], totals["USDT"]
                raise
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
                total_firo=totals["FIRO"],
                total_usdt=totals["USDT"],
                server_ms=self._timestamp(),
                depth=venues.display_depth(book, int(self._depth_at * 1000)),
                check_order_limits=check_order_limits,
            )
            self._day_left()
            # A maintenance check can never authorize another submission.
            if not resting:
                self._ready = market, allow
            return market

    def _check_open(self, active):
        rows = self._get("openOrders")
        if not isinstance(rows, list):
            raise MexcError("Missing MEXC open orders.")
        # A fill on either side can race the account read. Preserve every
        # identifiable observation, even if another row invalidates the set.
        expected = {t.client_id: t for t in active}
        verified = set()
        conflict = None
        partial = False
        for row in rows:
            try:
                ticket = expected.get(row.get("clientOrderId"))
                if ticket is None:
                    continue
                observed = self._order(row, ticket)
                if observed.terminal:
                    if observed.filled:
                        self._report(
                            row,
                            ticket,
                            replace(observed, terminal=False, status="Check status"),
                            remember=True,
                        )
                    continue
                self._report(row, ticket, observed, remember=True)
                verified.add(ticket.client_id)
                partial |= bool(observed.filled)
            except TradingError as exc:
                conflict = exc
            except (AttributeError, KeyError, TypeError, ArithmeticError, ValueError):
                continue
        if conflict:
            raise conflict
        if len(rows) != len(verified) or len(expected) != len(active):
            raise MexcError("Resolve all other FIRO/USDT orders on MEXC before trading.")
        missing = tuple(t for t in active if t.client_id not in verified)
        if missing:
            if self._profile is None or not all(last_report(self._profile, t) for t in missing):
                raise MexcError("Cannot confirm the missing MEXC order identity.")
            raise MissingOrders(missing)
        if partial:
            raise PartialFill("Range order partly filled during the MEXC check. Check fills.")

    def _order(self, row, ticket, *, acknowledgement=None, previous=None, any_type=False):
        """Check identity before trusting any execution evidence from a response."""
        order_id = _identity(row, ticket, self._entry, acknowledgement, any_type=any_type)
        if previous is not None and order_id != previous.order_id:
            raise MexcError("MEXC order changed identity.")
        return self._execution(row, ticket, order_id, acknowledgement)

    def _execution(self, row, ticket, order_id, acknowledgement=None):
        filled = None
        try:
            if "executedQty" in row:
                filled = _amount(row["executedQty"])
            if not filled:
                # A zero or absent quantity must agree with both gross fields
                # and cannot explain an explicit fill status.
                _quote(row, D(0))
                if filled is None:
                    if acknowledgement and row.get("status") not in _FILL_STATUSES:
                        return Report(order_id, D(0), False, "Unknown")
                    raise MexcError("Missing MEXC execution quantity.")
            return _status(row, ticket, order_id, filled, acknowledgement)
        except (ArithmeticError, ValueError):
            # A contradictory status cannot establish closure. Keep the quantity
            # as a lower bound until a matching lookup and trades resolve it.
            if self._profile is not None:
                if filled and filled <= ticket.qty:
                    self._report(
                        row, ticket, Report(order_id, filled, False, "Check status"), remember=True
                    )
                elif (floor := _fill_hint(row)) is not None:
                    record_identity(self._profile, ticket, order_id, disputed_quote=floor)
                elif acknowledgement == "POST":
                    record_identity(self._profile, ticket, order_id)
            raise

    def _report(self, row, ticket, order, *, remember=False):
        try:
            quote = _quote(row, order.filled)
        except (ArithmeticError, ValueError):
            if self._profile is not None and order.filled:
                # Keep the known quantity. A bad total cannot establish finality.
                reconcile(self._profile, ticket, replace(order, terminal=False, status="Check status"))
            raise MexcError("Inconsistent MEXC quote total.") from None
        report = replace(order, quote=quote)
        if remember and self._profile is not None:
            reconcile(self._profile, ticket, report)
        return report

    def _query(self, ticket, previous=None, *, any_type=False):
        row = self._signed("GET", ticket)
        order = self._order(row, ticket, previous=previous, any_type=any_type)
        if previous and order.filled < previous.filled:
            raise MexcError("MEXC order lost reported fills.")
        return self._report(row, ticket, order)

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
        market.check_order_limits(ticket)

    def test_order(self, ticket):
        """Consume one preflight, even if the diagnostic is rejected or times out."""
        try:
            self.validate(ticket)
        finally:
            self._ready = None
        with self._operation(resume=True):
            query, headers = self._order_query(ticket)
            result = mexc_order_test(
                api._open,
                query,
                headers,
                error=MexcError,
                defer_reads=api.defer_reads,
                account_time=self._remaining,
                send_time=self.send_time,
            )
            if result != {}:
                raise MexcError("MEXC did not confirm the test order.")

    def submit(self, ticket):
        self.validate(ticket)
        self._ready = None
        with self._operation(resume=True):
            row = self._signed("POST", ticket)
            # POST can omit the client ID and fills. Only a matching GET can settle it.
            # The type is compared once the ID is saved. Another type is not the order that
            # was confirmed, but it is on the exchange, and cleanup matches it by this ID.
            ack = self._order(row, ticket, acknowledgement="POST", any_type=True)
            if ack.filled:
                # Save the ID and known amount atomically, pending confirmation.
                if ack.terminal:
                    ack = replace(ack, terminal=False, status="Check status")
                self._report(row, ticket, ack, remember=True)
            elif self._profile is not None:
                record_identity(self._profile, ticket, ack.order_id)
            _identity(row, ticket, self._entry, "POST")
            return self._query(ticket, ack)

    def query(self, ticket):
        _check_ticket(ticket)
        with self._operation():
            return self._query(ticket)

    @accounting_precision
    def fills(self, ticket, report):
        """Read executions only for the exchange order matched to this ticket."""
        _check_ticket(ticket)
        with self._operation():
            if (
                not isinstance(report, Report)
                or _identifier(report.order_id) != report.order_id
                or any(value in report.order_id for value in (self._entry.key, self._entry.secret))
                or not 0 < report.filled <= ticket.qty
            ):
                raise MexcError("Verify the MEXC order before reading fills.")
            rows = self._signed("GET", order_id=report.order_id)
            if not isinstance(rows, list) or not rows:
                raise MexcError("Missing or excessive MEXC fills. Check the exchange.")
            history = TradeBatch(self._profile, ticket)
            history.collect(
                rows,
                lambda row: self._trade(ticket, report, row),
                limit=_FILL_LIMIT,
                server_ms=self._timestamp(),
            )
            trades = history.verified(report)
            if not trades:
                raise MexcError("MEXC fills do not match the order totals. Retry Check status.")
            return trades

    def _trade(self, ticket, report, row):
        trade_id = _identifier(row["id"])
        asset = row["commissionAsset"]
        maker = row["isMaker"]
        price = _amount(row["price"])
        qty = _amount(row["qty"])
        quote = _amount(row["quoteQty"])
        if (
            row["symbol"] != api._PAIR
            or _identifier(row["orderId"]) != report.order_id
            or row.get("clientOrderId") not in (None, ticket.client_id)
            or row["isBuyer"] is not (ticket.side == "buy")
            or (row.get("isSelfTrade") is not None and row["isSelfTrade"] is not False)
            or type(maker) is not bool
            or (ticket.maker and not maker)
            or not price
            or (price > ticket.price if ticket.side == "buy" else price < ticket.price)
            or not 0 < qty <= ticket.qty
            or not quote
            or quote != price * qty
            or not re.fullmatch(r"[A-Z0-9._-]{1,24}", asset)
            or any(
                value in field
                for value in (self._entry.key, self._entry.secret)
                for field in (trade_id, asset)
            )
        ):
            raise MexcError("Inconsistent MEXC trade history. Check the exchange.")
        return Fill(
            trade_id,
            _when(row["time"]),
            price,
            qty,
            quote,
            _amount(row["commission"]),
            asset,
            maker,
        )

    def _cancel_once(self, ticket, previous):
        try:
            row = self._signed("DELETE", order_id=previous.order_id)
        except MexcError as exc:
            # A failed or lost acknowledgement permits a GET, never a second DELETE.
            if exc.retry_after or self._cancelled.is_set():
                raise
            return previous
        if "executedQty" not in row and _fill_hint(row) is None:
            return previous
        ack = self._order(row, ticket, acknowledgement="DELETE", previous=previous, any_type=True)
        if ack.filled < previous.filled:
            raise MexcError("MEXC cancellation conflicts with the recorded order.")
        if not ack.filled:
            return previous
        # DELETE can reveal a fill racing cancellation. Preserve its lower bound
        # even if the final GET fails, without accepting the ack as final status.
        return self._report(
            row, ticket, replace(ack, terminal=False, status="Check status"), remember=True
        )

    def cancel(self, ticket):
        _check_ticket(ticket)
        with self._operation():
            row = self._signed("GET", ticket)
            order_id = _identity(row, ticket, self._entry, any_type=True)
            prior = last_report(self._profile, ticket) if self._profile is not None else None
            if prior and (prior.order_id != order_id or prior.terminal):
                raise MexcError("MEXC cancellation conflicts with the recorded order.")
            try:
                order = self._execution(row, ticket, order_id)
            except (ArithmeticError, ValueError):
                # The journal holds this exact ID and the reply matches the ticket. Cancel
                # unless a known status shows the order closed. Another wording of an open
                # order, or a status that contradicts its quantities, must not leave it live.
                if prior and row.get("status") not in ("FILLED", "CANCELED", "PARTIALLY_CANCELED"):
                    self._cancel_once(ticket, prior)
                raise
            if order.terminal:
                return self._report(row, ticket, order)
            try:
                # Preserve the verified observation before DELETE or the final
                # lookup can time out. A new fill must not be cleared manually.
                previous = self._report(row, ticket, order, remember=True)
            except (TradingError, MexcError):
                # A bad quote can still leave a verified ID in the journal.
                # A conflicting ID must never cancel the other side's order.
                if self._profile is not None:
                    saved = last_report(self._profile, ticket)
                    if saved and saved.order_id == order.order_id and not saved.terminal:
                        self._cancel_once(ticket, saved)
                raise
            previous = self._cancel_once(ticket, previous)
            return self._query(ticket, previous, any_type=True)
