"""Biconomy.com V3. Dedicated FIRO_USDT limit orders for approved accounts only."""

import hmac
import json
import re
import time
from collections import deque
from contextlib import contextmanager
from contextvars import Context
from dataclasses import replace
from decimal import Decimal as D
from http.client import HTTPSConnection
from threading import Lock

from . import venues
from .execution import (
    BICONOMY_CREATE_REFUSALS,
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
    outstanding,
    reconcile,
    record_identity,
    validate_ticket,
)
from .model import MAX_FEED_AGE
from .offline import biconomy_network, biconomy_socket, client_tls
from .reads import ReadError, _amount, _ReadSocket, _when, order_json, read_json
from .risk import accounting_precision

_HOST = "api.biconomy.com"
_PAIR = "FIRO_USDT"
_OPEN_STATUSES = ("NEW", "PARTIALLY_FILLED")
_PUBLIC = {"time": "time", "symbols": "symbols", "depth": "depth?symbol=FIRO_USDT&limit=100"}
_lock = Lock()
_recent = {}
_retry_at = 0.0


class BiconomyError(ReadError):
    venue = "Biconomy"


class OrderRejected(BiconomyError):
    """The placement itself failed validation before accepting an order."""

    def __init__(self, code):
        super().__init__(f"Biconomy rejected the order ({code}). Check price, size and balances.")
        self.code = code


class PartialFill(BiconomyError):
    """Known range orders, with at least one confirmed execution."""


class OperationCanceled(BiconomyError):
    """The operator or quote deadline interrupted a check."""


class _NotFound(BiconomyError):
    """Only an explicit 400103 permits falling back from open to historical detail."""


class _InvalidTotals(BiconomyError):
    """Order ID and ticket agree, but its execution fields cannot be trusted."""


def _defer(seconds):
    global _retry_at
    with _lock:
        _retry_at = max(_retry_at, time.monotonic() + seconds)


def _check_cooldown():
    now = time.monotonic()
    if now < _retry_at:
        raise BiconomyError(
            "Biconomy requests paused.", status=429, retry_after=int(_retry_at - now) + 1
        )


def _budget(route, cancellation):
    # V3 limits each endpoint per second. Reserve a clock and exact open and
    # history lookups for each of the two possible emergency cancellations.
    cap = 5 if route == "time" else 10
    if not cancellation and route in ("time", "open", "history"):
        cap -= 2
    with _lock:
        _check_cooldown()
        now = time.monotonic()
        recent = _recent.setdefault(route, deque())
        while recent and recent[0] <= now - 1:
            recent.popleft()
        if len(recent) >= cap:
            raise BiconomyError("Biconomy request limit. Retry later.", status=429, retry_after=1)
        recent.append(now)


class _Connection(HTTPSConnection):
    def connect(self):
        with biconomy_socket(_HOST, timeout=self.timeout, remaining=self.remaining) as raw:
            raw.settimeout(self.remaining())
            self._context.sslsocket_class = _ReadSocket
            self.sock = self._context.wrap_socket(raw, server_hostname=_HOST)
            self.sock.remaining = self.remaining


def _open(remaining):
    return _Connection(_HOST, timeout=remaining(), context=client_tls())


def public_depth(cancelled):
    """Public symbols and depth have separate quotas from orders and cancellations."""
    with _lock:
        _check_cooldown()
        since = time.monotonic() - 1
        if any(_recent.get(k) and _recent[k][-1] > since for k in ("symbols", "depth")):
            raise BiconomyError("Waiting for Biconomy public capacity.", retry_after=1)
    client = Client(None, cancelled)
    with client._operation(public=True):
        rules, _ = _rules(client._request("symbols"))
        book = client._book(rules, (), None)
        return venues.display_depth(book, int(client._depth_at * 1000)), rules


def _check_ticket(ticket):
    if type(ticket) is not Ticket or ticket.venue != "Biconomy" or ticket.maker:
        raise BiconomyError("Expected a Biconomy FIRO_USDT limit order.")


def _rules(rows):
    (item,) = (row for row in rows if row["symbol"] == _PAIR)
    if not (
        item["baseAsset"] == "FIRO"
        and item["quoteAsset"] == "USDT"
        and type(item["status"]) is int
        and item["status"] == 1
        and all(
            type(item[k]) is int and 0 <= item[k] <= 12 for k in ("quantityPrecision", "pricePrecision")
        )
    ):
        raise BiconomyError("Biconomy FIRO_USDT is unavailable.")
    for key in ("tickSize", "minQuantity", "minQuantityBase", "minQuantityQuote"):
        venues._number(item[key], D("1e-12"), zero=key != "tickSize")
    rules = venues.biconomy_rules({"code": 0, "data": [item]})
    if rules.tick % D(1).scaleb(-item["pricePrecision"]):
        raise BiconomyError("Inconsistent Biconomy price tick.")
    return rules, max(_amount(item["limitMakerFee"]), _amount(item["limitTakerFee"]))


def _balances(rows):
    if not isinstance(rows, list):
        raise TypeError
    balances = {}
    for row in rows:
        asset = row["coin"]
        if not isinstance(asset, str) or not asset.strip():
            raise ValueError
        if asset in ("FIRO", "USDT"):
            if asset in balances:
                raise ValueError
            free = _amount(row["available"])
            balances[asset] = free, free + _amount(row["freeze"])
    return balances


def _observed_total(value):
    # One invalid total must not erase the other from an identified fill.
    try:
        return _amount(value)
    except (ValueError, ArithmeticError):
        return None


class Client:
    """A successful fresh preflight can authorize one journaled order POST."""

    def __init__(self, entry, cancelled, profile=None):
        if entry is not None and (
            not re.fullmatch(r"[A-Za-z0-9_+./=-]{1,256}", entry.key) or not entry.secret
        ):
            raise BiconomyError("Use a dedicated Biconomy trading key and its paired secret.")
        self._entry, self._cancelled, self._profile = entry, cancelled, profile
        self._ready = None
        self.post_attempted = False
        self.cancel_attempted = False
        self.cancel_refused = None

    def _deadline(self):
        left = 25 - (time.monotonic() - self._start)
        if not 0 < left <= 25:
            raise BiconomyError("Biconomy request timed out.")
        return left

    def _remaining(self):
        if self._cancelled.is_set():
            raise OperationCanceled("Biconomy request stopped.")
        return self._deadline()

    def _timestamp(self):
        return self._server + int(1000 * (time.monotonic() - self._synced))

    def _day_left(self):
        left = (DAY_MS - self._server % DAY_MS - 1) / 1000 - (time.monotonic() - self._start)
        if left <= 0:
            raise BiconomyError("Biconomy UTC day changed. Preview again.")
        return left

    def _depth_time(self):
        left = MAX_FEED_AGE / 1000 - (time.monotonic() - self._depth_at)
        if not 0 < left <= MAX_FEED_AGE / 1000:
            raise BiconomyError("Biconomy depth expired.")
        return min(left, self._remaining())

    def send_time(self):
        _check_cooldown()
        return min(self._depth_time(), self._day_left())

    @contextmanager
    def _operation(self, *, resume=False, cancellation=False, public=False):
        try:
            with biconomy_network():
                if not resume:
                    self._ready = None
                    self._start = time.monotonic()
                    self._cancellation = cancellation
                    if not public:
                        self._server = _when(self._request("time")["serverTime"])
                        self._synced = time.monotonic()
                        if not 0 <= self._synced - self._start <= 1:
                            raise BiconomyError("Biconomy server time check was too slow.")
                self._remaining()
                yield
        except (TradingError, BiconomyError):
            raise
        except (KeyError, TypeError, AttributeError, ArithmeticError, ValueError):
            raise BiconomyError("Unexpected Biconomy response. Check the exchange.") from None

    def _id(self, value):
        if (
            type(value) is not int
            or not 0 < value < 2**63
            or any(part in str(value) for part in (self._entry.key, self._entry.secret))
        ):
            raise BiconomyError("Invalid Biconomy identifier.")
        return str(value)

    def _request(self, route, *, order_id=None, ticket=None, page=1):
        self._remaining()
        body = None
        if route in _PUBLIC:
            path = _PUBLIC[route]
        elif route == "assets":
            path = "account/assets"
        elif route == "orders":
            path = "trade/openOrders?page=1&pageSize=100&symbol=FIRO_USDT"
        elif route == "create":
            _check_ticket(ticket)
            path = "trade/order"
            body = {
                "symbol": _PAIR,
                "side": ticket.side.upper(),
                "type": "LIMIT",
                "amount": format(ticket.qty.normalize(), "f"),
                "price": format(ticket.price.normalize(), "f"),
            }
        else:
            # Omitting orderId cancels *every* order for the symbol. Never
            # issue a cancellation or a lookup with an ambiguous identifier.
            if not isinstance(order_id, str) or not re.fullmatch("[1-9][0-9]{0,18}", order_id):
                raise BiconomyError("A verified Biconomy order ID is required.")
            self._id(int(order_id))
            if route == "open":
                path = f"trade/openOrder/detail?orderId={order_id}&symbol=FIRO_USDT"
            elif route == "history":
                path = f"trade/historyOrder/detail?orderId={order_id}"
            elif route == "trades" and type(page) is int and 1 <= page <= 10:
                path = f"trade/orderTrades?orderId={order_id}&page={page}&pageSize=100"
            elif route == "cancel":
                path = "trade/cancelOrder"
                body = {"symbol": _PAIR, "orderId": int(order_id)}
            else:
                raise BiconomyError("Unsupported Biconomy operation.")

        _budget(route, self._cancellation)
        path = "/api/v3/" + path
        headers = {"Accept": "application/json", "Connection": "close"}
        if route not in _PUBLIC:
            if self._entry is None:
                raise BiconomyError("Unlock your Biconomy trading entry.")
            # All GET parameters above are already sorted and URL-safe. Sign
            # exactly the JSON bytes sent for POST, never a re-serialization.
            if body:
                headers["Content-Type"] = "application/json"
                body = json.dumps(body, separators=(",", ":")).encode()
            stamp = str(self._timestamp())
            raw = body or path.partition("?")[2].encode()
            payload = (raw + b"&" if raw else b"") + b"timestamp=" + stamp.encode()
            headers["X-API-KEY"] = self._entry.key
            headers["X-API-TIMESTAMP"] = stamp
            if self._cancellation:
                # Five seconds per request plus up to one second of clock lag.
                # Placement keeps its tighter depth and UTC-day deadlines.
                headers["X-API-RECV-WINDOW"] = "6000"
            headers["X-API-SIGN"] = hmac.digest(self._entry.secret.encode(), payload, "sha256").hex()

        options = {"error": BiconomyError, "defer_reads": _defer, "account_time": self._remaining}
        if body:
            # Stop still prevents each write via send_time. Once the POST is
            # sent, keep the bounded read alive to recover the only order ID.
            if route == "create":
                options["account_time"] = self._deadline
            result = order_json(
                _open,
                path,
                headers,
                method="POST",
                body=body,
                submission=self if route == "create" else None,
                cancellation=self if route == "cancel" else None,
                **options,
            )
        else:
            result = read_json(_open, path, headers, **options)
        code = result["code"]
        if type(code) is not int:
            raise ValueError
        if code == 429:
            _defer(1)
            raise BiconomyError("Biconomy rate limit.", status=429, retry_after=1)
        if code == 400103 and route == "open":
            raise _NotFound("No open Biconomy order. Check its history.")
        if (
            route == "create"
            and code in BICONOMY_CREATE_REFUSALS
            and set(result) == {"code", "message", "data"}
            and result["data"] is None
            and isinstance(result["message"], str)
            and result["message"].strip().casefold() not in ("", "success")
        ):
            raise OrderRejected(code)
        if code != 0:
            raise BiconomyError("Biconomy refused the request. Check your account and orders.")
        return result["data"]

    def server_ms(self):
        with self._operation():
            return self._server

    def check_key(self):
        """Check signed account access even when the requested assets are absent."""
        if self._entry is None:
            raise BiconomyError("Unlock your Biconomy trading entry.")
        with self._operation():
            _balances(self._request("assets"))
            self._remaining()

    def _book(self, rules, active, bounds):
        self._depth_at = time.monotonic()
        depth = self._request("depth")
        if set(depth) != {"bids", "asks"} or any(len(depth[k]) > 100 for k in depth):
            raise BiconomyError("Unexpected Biconomy depth response.")

        def parse():
            venues.use_live_rules({"Biconomy": rules})
            return venues._book("Biconomy", depth["bids"], depth["asks"], 0, 1)

        book = Context().run(parse)
        self._depth_time()
        return outside_book(book, active, bounds)

    def prices(self, active=(), bounds=None, *, rules=None):
        with self._operation(public=True):
            if rules is None:
                rules, _ = _rules(self._request("symbols"))
            book = self._book(rules, active, bounds)
            return venues.display_depth(book, int(self._depth_at * 1000))

    @accounting_precision
    def preflight(self, allow=None, bounds=None, *, resting=()):
        with self._operation():
            if allow is not None:
                _check_ticket(allow)
                if allow.side != "buy" or resting:
                    raise BiconomyError("Only the current Biconomy bid may accompany a sell.")
            if resting and (len(resting) != 2 or {t.side for t in resting} != {"buy", "sell"}):
                raise BiconomyError("Expected both Biconomy range orders.")
            active = (allow,) if allow else resting
            if self._profile is not None and set(outstanding(self._profile)) != set(active):
                raise TradingError("Resolve outstanding orders before a new Biconomy preflight.")
            rules, fee = _rules(self._request("symbols"))
            balances = _balances(self._request("assets"))
            firo, total_firo = balances["FIRO"]
            usdt, total_usdt = balances["USDT"]
            self._check_open(active)
            try:
                book = self._book(rules, active, bounds)
            except BookRejected as exc:
                exc.totals = total_firo, total_usdt
                raise
            bid, bid_qty = book.bids[0]
            ask, ask_qty = book.asks[0]
            self._day_left()
            market = Market(
                rules,
                bid,
                ask,
                bid_qty,
                ask_qty,
                firo,
                usdt,
                fee,
                total_firo=total_firo,
                total_usdt=total_usdt,
                server_ms=self._timestamp(),
                depth=venues.display_depth(book, int(self._depth_at * 1000)),
            )
            if not resting:
                self._ready = market, allow
            return market

    def _prior(self, ticket):
        _check_ticket(ticket)
        if (
            self._entry is None
            or self._profile is None
            or ticket not in outstanding(self._profile, self._entry.key)
        ):
            raise TradingError("Need a matching Biconomy reservation and trading key.")
        return last_report(self._profile, ticket)

    def _known(self, ticket):
        prior = self._prior(ticket)
        if prior is None:
            # V3 does not accept client IDs. Never match on price or quantity.
            raise TradingError("No Biconomy order ID. Check and resolve the order on the exchange.")
        return prior

    @accounting_precision
    def _order(self, ticket, row, *, expected=None, history=False):
        order_id = self._id(row["id"])
        if (
            row["symbol"] != _PAIR
            or row["side"] != ticket.side.upper()
            or row["type"] != "LIMIT"
            or _amount(row["price"]) != ticket.price
            or _amount(row["amount"]) != ticket.qty
            or (expected is not None and order_id != expected)
            # No client ID is echoed. Do not pin an old response for a
            # different order that happens to have the same terms.
            or (expected is None and _when(row["createTime"]) < self._server)
        ):
            raise BiconomyError("Biconomy order does not match the recorded ticket.")
        filled = None
        gross = _observed_total(row.get("filledTotal"))
        fee = _observed_total(row.get("fee"))
        try:
            filled = _amount(row["filledAmount"])
            quote = gross
            value = ticket.price * filled
            if (
                quote is None
                or bool(quote) != bool(filled)
                or (quote > value if ticket.side == "buy" else quote < value)
            ):
                quote = None
                raise ValueError
            status = row["status"]
            if (
                fee is None
                or (fee and not filled)
                or (not history and _amount(row["left"]) != ticket.qty - filled)
                or not (
                    (status == "NEW" and not filled)
                    or (status == "PARTIALLY_FILLED" and 0 < filled < ticket.qty)
                    or (status == "FILLED" and filled == ticket.qty)
                    or (status == "CANCELLED" and filled < ticket.qty)
                )
            ):
                raise ValueError
            return Report(order_id, filled, status in ("FILLED", "CANCELLED"), status, quote, fee)
        except (KeyError, ValueError, ArithmeticError, TypeError):
            # A bad quote total or status cannot erase an identified fill.
            if filled and filled <= ticket.qty:
                reconcile(
                    self._profile, ticket, Report(order_id, filled, False, "Check status", quote, fee)
                )
            else:
                # Missing or impossible quantity cannot erase independent
                # totals. Keep a new gross separate from any smaller fill.
                status = row.get("status")
                prior = self._known(ticket) if expected is not None else None
                if (gross or fee or status in ("FILLED", "PARTIALLY_FILLED")) and (
                    not prior or not prior.filled or (gross and gross > (prior.quote or 0))
                ):
                    record_identity(
                        self._profile, ticket, order_id, disputed_quote=gross or D(0), disputed_fee=fee
                    )
                elif prior and prior.terminal and status in _OPEN_STATUSES:
                    # Matching open status alone contradicts closure. Retain
                    # the verified fill and let the next check look up this ID.
                    self._remember(ticket, replace(prior, fee=fee or prior.fee))
                elif fee and (prior.fee is None or fee > prior.fee):
                    reconcile(self._profile, ticket, replace(prior, fee=fee))
                elif expected is None:
                    record_identity(self._profile, ticket, order_id)
            raise _InvalidTotals("Inconsistent Biconomy order. Verify its status.") from None

    def _remember(self, ticket, report):
        # Writes can reveal a fill but only a signed status read can close it.
        if report.terminal:
            report = replace(report, terminal=False, status="Check status")
        reconcile(self._profile, ticket, report)

    def _check_open(self, active):
        expected = {self._known(t).order_id: t for t in active}
        rows = self._request("orders")
        if not isinstance(rows, list):
            raise BiconomyError("Missing Biconomy open orders.")
        matched = set()
        partial = False
        conflict = None
        for row in rows:
            if not isinstance(row, dict) or str(row.get("id")) not in expected:
                continue
            order_id = str(row["id"])
            ticket = expected[order_id]
            try:
                report = self._order(ticket, row, expected=order_id)
                self._remember(ticket, report)
            except TradingError as exc:
                conflict = exc
                continue
            except (KeyError, TypeError, ArithmeticError, ValueError):
                continue  # Keep identifiable executions on the other side.
            if not report.terminal:
                matched.add(order_id)
                partial |= bool(report.filled)
        if conflict:
            raise conflict
        if len(rows) != len(matched) or len(expected) != len(active):
            raise BiconomyError("Biconomy open orders changed. Check orders and fills.")
        missing = tuple(t for order_id, t in expected.items() if order_id not in matched)
        if missing:
            raise MissingOrders(missing)
        if partial:
            raise PartialFill("Biconomy range order partially filled. Check trades.")

    def _lookup(self, ticket, prior):
        if not prior.terminal:
            try:
                row = self._request("open", order_id=prior.order_id)
            except _NotFound:
                pass
            else:
                try:
                    report = self._order(ticket, row, expected=prior.order_id)
                except (_InvalidTotals, TradingError):
                    # Malformed execution fields after exact identity and open
                    # status verification must not prevent the requested cancel.
                    if self._cancellation and row.get("status") in _OPEN_STATUSES:
                        self._cancel_once(ticket, prior)
                    raise
                if report.terminal:
                    self._remember(ticket, report)
                    raise BiconomyError("Unexpected final order in Biconomy open orders.")
                return report, row
        return self._history(ticket, prior.order_id)

    def _history(self, ticket, order_id):
        row = self._request("history", order_id=order_id)
        report = self._order(ticket, row, expected=order_id, history=True)
        if not report.terminal:
            self._remember(ticket, report)
            raise BiconomyError("Biconomy history did not confirm a closed order.")
        return report, row

    def validate(self, ticket):
        _check_ticket(ticket)
        if not self._ready:
            raise BiconomyError("Check Biconomy balances and depth before ordering.")
        market, allow = self._ready
        self.send_time()
        validate_ticket(ticket, market)
        if allow and (
            ticket.side != "sell" or ticket.price <= allow.price or ticket.client_id == allow.client_id
        ):
            raise BiconomyError("Refusing a conflicting Biconomy order.")

    def submit(self, ticket):
        self.validate(ticket)
        self._ready = None
        with self._operation(resume=True):
            if self._prior(ticket) is not None:
                raise TradingError("Biconomy order already acknowledged.")
            ack = self._order(ticket, self._request("create", ticket=ticket))
            self._remember(ticket, ack)
            if ack.fee and not ack.terminal:
                # Cleanup needs its own exact-ID status check. Let it run first.
                return ack
            report, _ = self._lookup(ticket, ack)
            return self._verified(ticket, ack, report)

    def _verified(self, ticket, previous, current):
        if current.filled < previous.filled:
            if current.fee:
                reconcile(self._profile, ticket, current)
            raise BiconomyError("Biconomy order lost a recorded execution.")
        if previous.filled == current.filled and (
            (previous.quote is not None and previous.quote != current.quote)
            or (previous.fee is not None and previous.fee != current.fee)
        ):
            # Record a newly observed fee even when another total conflicts.
            reconcile(self._profile, ticket, current)
            raise BiconomyError("Biconomy changed a recorded execution.")
        return current

    def query(self, ticket):
        prior = self._known(ticket)
        with self._operation():
            report, _ = self._lookup(ticket, prior)
            return self._verified(ticket, prior, report)

    def cancel(self, ticket):
        prior = self._known(ticket)
        with self._operation(cancellation=True):
            report, _ = self._lookup(ticket, prior)
            if report.terminal:
                return self._verified(ticket, prior, report)
            try:
                self._remember(ticket, report)
            except TradingError:
                # This exact order is still open despite a conflicting fill.
                # Permit one cancel, but leave reconciliation pending.
                self._cancel_once(ticket, report)
                raise
            self._cancel_once(ticket, report)
            final, _ = self._history(ticket, report.order_id)
            return self._verified(ticket, self._known(ticket), final)

    def _cancel_once(self, ticket, report):
        try:
            row = self._request("cancel", order_id=report.order_id)
            ack = self._order(ticket, row, expected=report.order_id)
        except TradingError:
            raise  # Never discard a journal conflict.
        except BiconomyError as exc:
            if exc.retry_after or self._cancelled.is_set():
                raise
            return  # A lost reply may be confirmed by history. Never POST again.
        except (KeyError, TypeError, ArithmeticError, ValueError):
            return  # Malformed reply. The caller checks history by the original ID.
        # Even a racing fill or an open status can carry new execution
        # totals. Only signed history can confirm closure.
        self._remember(ticket, ack)

    @accounting_precision
    def fills(self, ticket, report):
        prior = self._known(ticket)
        if (
            not isinstance(report, Report)
            or not report.filled
            or (prior.order_id, prior.filled, prior.terminal)
            != (report.order_id, report.filled, report.terminal)
        ):
            raise BiconomyError("Verify the Biconomy order before reading fills.")
        # Pair cleanup can consume the last two clock slots. Wait for a
        # regular slot before settlement rather than using emergency capacity.
        with _lock:
            clocks = _recent.get("time", ())
            wait = clocks[-3] + 1 - time.monotonic() if len(clocks) >= 3 else 0
        if 0 < wait <= 1 and not self._cancelled.is_set():
            time.sleep(wait)
        with self._operation():
            confirmed, detail = self._lookup(ticket, prior)
            changed = (
                confirmed.filled != prior.filled
                or confirmed.terminal != prior.terminal
                or confirmed.quote != prior.quote
                or confirmed.quote != report.quote
                or (prior.fee is not None and confirmed.fee != prior.fee)
                or (report.fee is not None and confirmed.fee != report.fee)
            )
            if changed or prior.fee is None:
                # Preserve signed evidence before any trade page can fail.
                reconcile(self._profile, ticket, confirmed)
            if changed:
                raise BiconomyError("Biconomy order changed. Retry Check status.")
            history = TradeBatch(self._profile, ticket)
            created = _when(detail["createTime"])
            last = _when(detail["finishTime" if prior.terminal else "updateTime"])
            try:
                self._read_trades(ticket, prior, created, last, history)
            finally:
                # Preserve valid evidence even when a later page fails.
                trades = history.verified(confirmed)
            # A fill after an open order's updateTime requires a fresh lookup.
            if not trades or any(fill.time_ms > last for fill in trades):
                raise BiconomyError("Biconomy fills do not match the order totals and fees.")
            return trades

    def _read_trades(self, ticket, prior, created, last, history):
        for page in range(1, 11):
            rows = self._request("trades", order_id=prior.order_id, page=page)
            history.collect(
                rows,
                lambda row: self._trade(ticket, prior, created, last, row),
                limit=100,
                server_ms=self._timestamp(),
            )
            # Only a full, bounded page can trigger another request.
            if not isinstance(rows, list) or len(rows) != 100:
                break

    def _trade(self, ticket, prior, created, last, row):
        trade_id = self._id(row["id"])
        at = _when(row["time"])
        price, qty, quote = (_amount(row[k]) for k in ("price", "amount", "total"))
        if (
            self._id(row["orderId"]) != prior.order_id
            or at < created
            or (prior.terminal and at > last)
            or row["role"] not in ("MAKER", "TAKER")
            or row.get("symbol", _PAIR) != _PAIR
            or row.get("side", ticket.side.upper()) != ticket.side.upper()
            or not 0 < qty <= ticket.qty
            or not price
            or price * qty != quote
            or (price > ticket.price if ticket.side == "buy" else price < ticket.price)
        ):
            raise ValueError
        # V3 publishes the fee amount but not its currency. A
        # positive fee requires explicit reconciliation in recovery.
        fee = _amount(row["fee"])
        return Fill(
            trade_id,
            at,
            price,
            qty,
            quote,
            fee,
            "UNKNOWN" if fee else "NONE",
            row["role"] == "MAKER",
        )
