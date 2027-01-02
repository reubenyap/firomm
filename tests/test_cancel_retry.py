"""Cleanup repeats only cancellations, for a bounded time, on fake exchanges with a fake clock."""

import json
import os
import unittest
from collections import deque
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from math import ceil
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import sleep
from unittest.mock import MagicMock, Mock, patch
from urllib.parse import parse_qs

from websockets.exceptions import InvalidStatus

from firomm import (
    biconomy_trade,
    live_limits,
    mexc_http,
    mexc_trade,
    nonkyc_http,
    nonkyc_trade,
    reads,
    trading,
    venues,
)
from firomm import mexc_private as private
from firomm.execution import (
    Ticket,
    TradingError,
    history,
    outstanding,
    pending,
    reconcile,
    reserve,
)
from firomm.mexc_wire import EXECUTIONS, ORDERS
from firomm.model import EPOCH
from firomm.reads import ReadError
from firomm.trading import OPEN_WARNING, Plan, Session, resolve
from firomm.vault import Entry
from tests.test_mexc_trade import SCOPE
from tests.test_nonkyc_feed import depth
from tests.test_nonkyc_trade import BALANCES, FEES, INFO
from tests.test_trading import BOOK, MANUAL, RANGE, fills, price_book, report

LOST = object()  # The exchange handles the request, but its reply never arrives.


class Stored(tuple):
    """A (status, headers, body) reply the exchange gives after handling the request anyway."""


WAITS = [2, 5, 10, 20, 30, 30, 30, 30]  # Every wait that fits in the 180 second window.
UNSENT = " No cancellation request was sent for the buy or sell."


class Exchange:
    """The stateful half of a fake venue. The repository's fake connection carries its replies."""

    def __init__(self, connection, clock):
        self.clock = clock
        self.opened = clock()
        self.orders = {}  # Client ID to order state.
        self.sides = {}  # Client and exchange IDs to the side they belong to.
        self.requests = []  # Each request handed to the connection, as (kind, side).
        # (kind, side) -> None, an exception raised before anything is sent, LOST,
        # (status, headers, body) answered in place of the exchange, or the same reply as
        # Stored when the exchange handles the request first.
        self.fault = None
        self.dial = None  # () -> an exception when the next connection cannot be opened.
        self.cancel_lag = 0  # Lookups that still show an accepted cancellation as open.
        self._headers, self._body = {}, None
        self._socket = False
        self._response = connection.getresponse.return_value.__enter__.return_value
        self._response.length = 0
        self._response.read.side_effect = self._read
        self._response.getheader.side_effect = lambda name, default=None: self._headers.get(
            name, default
        )
        connection.connect.side_effect = self._connect
        connection.request.side_effect = self._request
        connection.close.side_effect = lambda: setattr(self, "_socket", False)

    def server_ms(self):
        return EPOCH + round((self.clock() - self.opened) * 1000)

    def _connect(self):
        failure = self.dial() if self.dial else None
        if failure is not None:
            raise failure
        self._socket = True

    def _request(self, method, path, body=None, headers=None):
        if not self._socket:
            self._connect()  # Like http.client, which opens the socket on the first send.
        kind, side = self._route(method, path, body)
        self.requests.append((kind, side))
        hit = self.fault(kind, side) if self.fault else None
        if isinstance(hit, Exception):
            raise hit
        if hit is None or hit is LOST or isinstance(hit, Stored):
            status, reply = self._answer(kind, method, path, body)
            self._headers = {}
        if isinstance(hit, tuple):
            status, self._headers, reply = hit
        self._response.status = status
        self._body = TimeoutError() if hit is LOST else reply

    def _read(self, _limit):
        if isinstance(self._body, Exception):
            raise self._body
        return self._body if isinstance(self._body, bytes) else json.dumps(self._body).encode()

    def _place(self, client_id, side, price, qty, **extra):
        order = dict(
            extra,
            id=f"ex{len(self.orders) + 1}",
            client=client_id,
            side=side,
            price=price,
            qty=qty,
            filled=D(0),
            open=True,
            lag=0,
            trades=[],
        )
        self.orders[client_id] = order
        self.sides[order["id"]] = side
        return order

    def _close(self, order_id):
        """Apply a cancellation. A repeated one for a closed order is refused, as exchanges do."""
        order = next(o for o in self.orders.values() if o["id"] == order_id)
        if not order["open"]:
            return None
        order.update(open=False, lag=self.cancel_lag)
        return order

    def _shown(self, order, *, lookup):
        """The state a reply reports. A lagging lookup still shows a cancelled order as open."""
        shown = order["open"] or order["lag"] > 0
        if lookup and order["lag"]:
            order["lag"] -= 1
        return shown, order["filled"], D(order["qty"])

    def fill(self, side, qty):
        order = next(o for o in self.orders.values() if o["side"] == side and o["open"])
        order["filled"] += D(qty)
        order["open"] = order["filled"] < D(order["qty"])
        order["trades"].append(self._trade(order, D(qty)))

    def close(self, side):
        """Somebody else cancels the open order of one side."""
        next(o for o in self.orders.values() if o["side"] == side and o["open"])["open"] = False

    def live(self):
        return sorted(o["side"] for o in self.orders.values() if o["open"])

    def count(self, kind, side=None):
        return sum(k == kind and side in (None, s) for k, s in self.requests)


class NonKycExchange(Exchange):
    def _route(self, method, path, body):
        name = path.partition("?")[0].removeprefix("/api/v2/")
        if name == "createorder":
            data = json.loads(body)
            self.sides[data["userProvidedId"]] = data["side"]
            return "create", data["side"]
        if name == "cancelorder":
            return "cancel", self.sides.get(json.loads(body)["id"])
        for prefix, kind in (("getorderwithtrades/", "fills"), ("getorder/", "lookup")):
            if name.startswith(prefix):
                return kind, self.sides.get(name.removeprefix(prefix))
        if name == "account/orders":
            return ("triggers" if "type=trigger" in path else "orders"), None
        return name.rpartition("/")[2], None

    def _answer(self, kind, method, path, body):
        now = self.server_ms()
        static = {
            "time": {"serverTime": now},
            "info": INFO,
            "orderbook": depth(timestamp=now, marketid=INFO["id"]),
            "triggers": [],
            "balances": BALANCES,
            "tradingfees": FEES,
        }
        if kind in static:
            return 200, static[kind]
        if kind == "orders":
            listed = [o for o in self.orders.values() if o["open"]]
            return 200, [dict(self._row(o), side=o["side"].upper(), symbol="FIRO/USDT") for o in listed]
        if kind == "create":
            data = json.loads(body)
            order = self._place(data["userProvidedId"], data["side"], data["price"], data["quantity"])
            return 200, dict(self._row(order), market=INFO["id"], status="New")
        if kind == "cancel":
            order = self._close(json.loads(body)["id"])
            if order is None:
                return 400, {"error": {"code": 20003, "message": "Order is not active"}}
            return 200, {"success": True, "id": order["id"]}
        order = self.orders.get(path.rpartition("/")[2])
        if order is None:
            return 404, {"error": {"code": 20002, "message": "Order not found"}}
        row = self._row(order, lookup=True)
        if kind == "fills":
            row["trades"] = order["trades"]
        return 200, row

    def _row(self, order, *, lookup=False):
        shown, filled, qty = self._shown(order, lookup=lookup)
        if shown:
            status = "Partly Filled" if filled else "Active"
        else:
            status = "Filled" if filled == qty else "Cancelled"
        return {
            "id": order["id"],
            "userProvidedId": order["client"],
            "market": {"symbol": "FIRO/USDT", "id": INFO["id"]},
            "side": order["side"],
            "type": "limit",
            "price": order["price"],
            "quantity": order["qty"],
            "executedQuantity": str(filled),
            "remainQuantity": str(qty - filled),
            "status": status,
            "isActive": shown,
        }

    def _trade(self, order, qty):
        buy = order["side"] == "buy"
        gross = D(order["price"]) * qty
        fee = gross * D("0.002")
        return {
            "id": f"trade{len(order['trades']) + 1}{order['id']}",
            "side": order["side"],
            "triggeredBy": "sell" if buy else "buy",
            "price": order["price"],
            "quantity": str(qty),
            "fee": str(fee),
            "totalWithFee": str(gross + fee if buy else gross - fee),
            "alternateFeeAsset": None,
            "alternateFee": None,
            "createdAt": self.server_ms(),
        }


class MexcExchange(Exchange):
    def __init__(self, connection, clock, entry):
        super().__init__(connection, clock)
        self.data = deepcopy(venues.FIXTURES["MEXC"])
        self.data["exchangeInfo"]["symbols"][0].update(
            baseAsset="FIRO",
            quoteAsset="USDT",
            tradeSideType="1",
            permissions=["SPOT"],
            maxQuoteAmount="1000",
            quotePrecision=5,
            filters=[],
        )
        self.data.update(
            apiKeyInfo={
                "accessKey": entry.key,
                "status": "VALID",
                "remainingValidity": -999,
                "permissions": SCOPE,
            },
            selfSymbols={"code": 200, "data": ["FIROUSDT"]},
            account={
                "accountType": "SPOT",
                "canTrade": True,
                "balances": [
                    {"asset": "FIRO", "free": "100", "locked": "4"},
                    {"asset": "USDT", "free": "90", "locked": "3"},
                ],
            },
            tradeFee={"code": 0, "data": {"makerCommission": 0, "takerCommission": 0.0005}},
        )

    def _route(self, method, path, body):
        route, _, query = path.partition("?")
        name = route.removeprefix("/api/v3/")
        params = {key: values[0] for key, values in parse_qs(query).items()}
        if name == "myTrades":
            return "fills", self.sides.get(params["orderId"])
        if name != "order":
            return {"openOrders": "orders"}.get(name, name), None
        if method == "POST":
            self.sides[params["newClientOrderId"]] = params["side"].lower()
            return "create", params["side"].lower()
        if method == "GET":
            return "lookup", self.sides.get(params["origClientOrderId"])
        return "cancel", self.sides.get(params["orderId"])

    def _answer(self, kind, method, path, body):
        params = {key: values[0] for key, values in parse_qs(path.partition("?")[2]).items()}
        if kind == "time":
            return 200, {"serverTime": self.server_ms()}
        if kind == "orders":
            return 200, [self._row(o) for o in self.orders.values() if o["open"]]
        if kind == "create":
            order = self._place(
                params["newClientOrderId"],
                params["side"].lower(),
                params["price"],
                params["quantity"],
                type=params["type"],
            )
            return 200, self._row(order)
        if kind == "lookup":
            order = self.orders.get(params["origClientOrderId"])
            if order is None:
                return 400, {"code": -2013, "msg": "Order does not exist."}
            return 200, self._row(order, lookup=True)
        if kind == "cancel":
            if self._close(params["orderId"]) is None:
                return 400, {"code": -2011, "msg": "Unknown order sent."}
            return 200, {}
        if kind == "fills":
            return 200, next(o for o in self.orders.values() if o["id"] == params["orderId"])["trades"]
        return 200, self.data[kind]

    def _row(self, order, *, lookup=False):
        shown, filled, qty = self._shown(order, lookup=lookup)
        if shown:
            status = "PARTIALLY_FILLED" if filled else "NEW"
        elif filled == qty:
            status = "FILLED"
        else:
            status = "PARTIALLY_CANCELED" if filled else "CANCELED"
        row = {
            "orderId": order["id"],
            "symbol": "FIROUSDT",
            "clientOrderId": order["client"],
            "type": order["type"],
            "side": order["side"].upper(),
            "price": order["price"],
            "origQty": order["qty"],
            "status": status,
            "executedQty": str(filled),
        }
        if filled:
            row["cumulativeQuoteQty"] = str(D(order["price"]) * filled)
        return row

    def _trade(self, order, qty):
        return {
            "symbol": "FIROUSDT",
            "orderId": order["id"],
            "clientOrderId": order["client"],
            "id": f"trade{len(order['trades']) + 1}{order['id']}",
            "price": order["price"],
            "qty": str(qty),
            "quoteQty": str(D(order["price"]) * qty),
            "commission": "0",
            "commissionAsset": "USDT",
            "time": self.server_ms(),
            "isBuyer": order["side"] == "buy",
            "isMaker": True,
            "isSelfTrade": False,
        }


class Desk:
    """A real venue client, Session and journal on a fake exchange. One clock drives them all."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("k" * 32, "s" * 32)
        self.stop = Event()
        self.now = 5000.0
        self.pauses, self.lines, self.updates = [], [], []
        self.resting = self.restored = self.meanwhile = None
        self.enterContext(patch("time.monotonic", lambda: self.now))
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.enterContext(patch.object(trading, "_pause", side_effect=self.pause))
        for name in ("socket", "getaddrinfo"):
            self.enterContext(patch("socket." + name, side_effect=AssertionError("no network")))
        self.exchange = self.open_exchange()

    def wait(self, seconds):
        """The session's own waits. Run the scenario once every order of the plan rests."""
        if self.resting and len(self.exchange.live()) == len(self.plan.sides):
            scenario, self.resting = self.resting, None
            scenario()
        self.now += seconds
        return self.stop.is_set()

    def pause(self, seconds):
        """Cleanup's waits between cancellation attempts, as time passing on every clock."""
        self.pauses.append((seconds, len(self.exchange.requests)))
        if self.meanwhile:
            # Something happens on the exchange during the first wait.
            scenario, self.meanwhile = self.meanwhile, None
            scenario()
        self.now += seconds
        if self.restored is not None and self.now >= self.restored:
            self.exchange.fault = self.restored = None

    def waits(self):
        return [seconds for seconds, _ in self.pauses]

    def run_pair(self, resting, *, preview_ms=None):
        """Place the plan's orders, run resting() before the first status check, return the outcome."""
        self.resting = resting
        session = Session(
            self.profile,
            self.entry,
            self.plan,
            self.stop,
            self.lines.append,
            preview_ms=preview_ms,
            on_update=self.updates.append,
        )
        try:
            return session.run()
        except (TradingError, ReadError) as exc:
            return exc

    def outage(self, seconds=None):
        """Every request fails before it is sent, for a while or for good."""

        def cut():
            self.cut_at = len(self.exchange.requests)
            self.exchange.fault = lambda kind, side: OSError("network unreachable")
            # The failed status check is one interval away. The window starts right after it.
            self.restored = None if seconds is None else self.now + trading.INTERVAL + seconds

        return cut

    def throttle(self, seconds):
        """The exchange answers the next status lookup with a rate limit."""

        def limited(kind, side):
            if kind == "lookup":
                self.exchange.fault = None
                return 429, {"Retry-After": str(seconds)}, {}
            return None

        return lambda: setattr(self.exchange, "fault", limited)

    def assert_closed_without_a_second_create(self):
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(self.exchange.count("create"), 2)
        self.assertEqual(self.exchange.count("cancel"), 2)


class NonKycDesk(Desk):
    venue = "NonKYC"
    plan = replace(RANGE, clip=D(3), fixed_size=True)

    def open_exchange(self):
        self.enterContext(patch.object(nonkyc_http, "_recent", deque()))
        self.enterContext(patch.object(nonkyc_http, "_last_nonce", 0))
        self.enterContext(patch.object(nonkyc_http, "_retry_at", 0))
        self.enterContext(patch.object(nonkyc_trade, "_ms", lambda: int(self.now * 1000)))
        connection = self.enterContext(patch.object(nonkyc_http, "_open")).return_value
        return NonKycExchange(connection, lambda: self.now)

    @staticmethod
    def reported_pause(seconds):
        return seconds  # The local budget reports the rest of the exchange's pause.


class MexcDesk(Desk):
    venue = "MEXC"
    plan = Plan(
        "MEXC",
        "Two-sided range",
        D(10),
        1,
        D(".1"),
        clip=D(10),
        participation=D(10),
        lower=D(".50"),
        upper=D(".60"),
        width=D(100),
        limits=live_limits.Limits(D(50), D(150), D(100), D(5)),
    )

    def open_exchange(self):
        self.enterContext(patch.object(mexc_http, "_recent", deque()))
        self.enterContext(patch.object(mexc_http, "_retry_at", 0))
        self.enterContext(patch.object(mexc_http, "client_tls"))
        connection = self.enterContext(patch.object(mexc_http, "_Connection")).return_value
        return MexcExchange(connection, lambda: self.now, self.entry)

    @staticmethod
    def reported_pause(seconds):
        return seconds + 1  # MEXC's local budget rounds the rest of the pause up.


class RetryScenarios:
    """Each scenario runs on both venues through the real client and transport code."""

    def test_an_outage_that_ends_inside_the_window_needs_no_manual_step(self):
        outcome = self.run_pair(self.outage(15))
        # The failed status check ends the quote cycle, not the session. With both closures
        # verified it pauses, places a second pair and ends at its confirmed time.
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.waits(), [2, 5, 10])
        self.assertIn(
            f"Paused. {self.venue} gave no usable answer. FiroMM has no orders on the exchange. Next check in 12 s.",
            self.lines,
        )
        self.assertEqual((self.exchange.count("create"), self.exchange.count("cancel")), (4, 4))
        self.assertEqual(len(self.exchange.orders), 4)  # No client ID was used twice.
        self.assertEqual(self.exchange.live(), [])
        self.assertFalse(outstanding(self.profile))
        retries = [line for line in self.lines if line.startswith("Could not confirm")]
        self.assertEqual(
            retries,
            [
                "Could not confirm cancellation of the buy and sell orders. "
                f"Retrying in {wait} s (attempt {attempt})."
                for attempt, wait in enumerate((2, 5, 10), 2)
            ],
        )
        for side in ("buy", "sell"):
            self.assertIn(f"Closure of the {side} order verified on attempt 4.", self.lines)
        # While it waits the monitor shows the same sentence and the planned wake-up.
        waiting = [u for u in self.updates if u.reason in retries]
        self.assertEqual([u.phase for u in waiting], ["Cancelling"] * 3)
        self.assertEqual([len(u.active) for u in waiting], [2, 2, 2])
        window = self.updates[0].started + trading.INTERVAL  # The first pass ran at the status check.
        self.assertEqual([u.next_check - window for u in waiting], [2, 7, 17])
        self.assertEqual(self.updates[-1].active, ())
        self.assertEqual(self.updates[-1].cancel_unsent, ())

    def test_an_outage_longer_than_the_window_ends_unresolved_after_bounded_attempts(self):
        outcome = self.run_pair(self.outage())
        self.assertIsInstance(outcome, TradingError)
        # The warning names the first failure of the last attempt, in the transport's fixed words.
        failure = f" Reason: {self.venue} read failed. Check the connection and response format."
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + failure)
        self.assertEqual(self.waits(), WAITS)
        # The failed status check, then nine passes that each try both cancellations.
        # Every one of them stops at the clock read, before any signed request.
        self.assertEqual(self.exchange.requests[self.cut_at :], [("time", None)] * (1 + 2 * 9))
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.exchange.count("create"), 2)
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.assertEqual([t.side for t in outstanding(self.profile)], ["buy", "sell"])
        last = self.updates[-1]
        self.assertEqual((last.phase, last.cancel_unsent), ("Cancelling", ("buy", "sell")))
        self.assertEqual(
            last.reason, "No cancellation request was sent for the sell. Check the exchange."
        )
        self.assertIsNone(last.next_check)
        self.assertFalse(any("verified on attempt" in line for line in self.lines))
        # Once the link is back the manual cancellation closes both, as before.
        self.exchange.fault = None
        self.now += 60
        resolve(self.profile, self.entry, self.venue, cancel=True)
        self.assert_closed_without_a_second_create()

    def stop_with_lagging_lookups(self, lookups):
        def stop():
            self.exchange.cancel_lag = lookups
            self.stop.set()

        outcome = self.run_pair(stop)
        # Our own accepted request explains the closure, so it is not an early close.
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(self.exchange.count("create"), 2)

    def test_a_cancel_still_shown_open_is_confirmed_by_the_next_attempt(self):
        self.stop_with_lagging_lookups(1)
        self.assertEqual(self.waits(), [2])
        # The retry only looks. No order receives a second cancellation request.
        self.assertEqual(self.exchange.count("cancel"), 2)
        for side in ("buy", "sell"):
            self.assertIn(f"Closure of the {side} order verified on attempt 2.", self.lines)

    def test_a_repeated_cancel_that_the_exchange_refuses_still_ends_verified(self):
        self.stop_with_lagging_lookups(3)
        self.assertEqual(self.waits(), [2, 5])
        # The second pass still sees both orders open and asks again. The exchange refuses
        # that request for an order it has already cancelled. The third pass sees it closed.
        self.assertEqual(self.exchange.count("cancel"), 4)
        for side in ("buy", "sell"):
            self.assertIn(f"Closure of the {side} order verified on attempt 3.", self.lines)

    def test_a_short_exchange_pause_is_waited_out_before_cancelling(self):
        outcome = self.run_pair(self.throttle(30))
        self.assertIsInstance(outcome, ReadError)
        self.assertIn("rate limit", str(outcome))
        pause = self.reported_pause(30)
        (waited, sent_before), *more = self.pauses
        self.assertEqual((waited, more), (pause + 1, []))
        self.assertIn(
            f"{self.venue} asked for a pause of about {pause} s. Asking again after that.",
            self.lines,
        )
        # The rate-limited lookup was the last request before the pause. The first pass
        # sent nothing, because the local budget refuses every request until the pause ends.
        self.assertEqual(self.exchange.requests[sent_before - 1][0], "lookup")
        self.assert_closed_without_a_second_create()
        for side in ("buy", "sell"):
            self.assertIn(f"Closure of the {side} order verified on attempt 2.", self.lines)

    def test_a_pause_longer_than_the_window_stops_at_once_and_is_named(self):
        outcome = self.run_pair(self.throttle(3600))
        minutes = ceil(self.reported_pause(3600) / 60)
        note = (
            f" {self.venue} is refusing requests for about {minutes} more min."
            " Cancel pending cannot work until then; cancel on the exchange website if you can."
        )
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + note)
        self.assertEqual(self.pauses, [])
        self.assertEqual(self.exchange.requests[-1][0], "lookup")
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.assertEqual(self.exchange.count("create"), 2)
        # Cancel pending now says why it cannot work, and sends nothing either.
        sent = len(self.exchange.requests)
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, self.venue, cancel=True)
        self.assertEqual(str(caught.exception), OPEN_WARNING + UNSENT + note)
        self.assertEqual(len(self.exchange.requests), sent)
        # After the pause a dead link is named instead, in the transport's fixed words.
        self.now += 3700
        self.exchange.fault = lambda kind, side: OSError("network unreachable")
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, self.venue, cancel=True)
        failure = f" Reason: {self.venue} read failed. Check the connection and response format."
        self.assertEqual(str(caught.exception), OPEN_WARNING + UNSENT + failure)
        self.exchange.fault = None
        self.now += 60
        resolve(self.profile, self.entry, self.venue, cancel=True)
        self.assert_closed_without_a_second_create()

    def test_one_side_cancels_at_once_while_the_other_needs_retries(self):
        def stop():
            failures = iter(range(3))

            def flaky(kind, side):
                if (kind, side) == ("lookup", "buy") and next(failures, None) is not None:
                    return OSError("no route to host")
                return None

            self.exchange.fault = flaky
            self.stop.set()

        outcome = self.run_pair(stop)
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.waits(), [2, 5, 10])
        self.assert_closed_without_a_second_create()
        self.assertIn(
            "Could not confirm cancellation of the buy order. Retrying in 2 s (attempt 2).", self.lines
        )
        self.assertIn("Closure of the buy order verified on attempt 4.", self.lines)
        self.assertFalse(any("sell order verified on attempt" in line for line in self.lines))
        # The sell closed on the first pass and is never asked about again.
        first_pause = self.pauses[0][1]
        self.assertNotIn("sell", [side for _, side in self.exchange.requests[first_pause:]])

    def test_a_fill_found_by_a_retried_cancel_is_recorded_once_and_settled(self):
        def stop():
            def racing(kind, side):
                if side != "buy" or kind not in ("cancel", "lookup"):
                    return None
                if kind == "cancel":
                    # One FIRO trades just before the cancellation is applied.
                    self.exchange.fill("buy", 1)
                    return None
                # The confirming lookup gets no reply, so only a retry can see the fill.
                if self.exchange.count("cancel", "buy") == 1 and not self.pauses:
                    return LOST
                return None

            self.exchange.fault = racing
            self.stop.set()

        outcome = self.run_pair(stop)
        self.assertEqual(outcome, "Session ended. Bought 1 FIRO, sold 0 FIRO.")
        self.assertEqual(self.waits(), [2])
        self.assert_closed_without_a_second_create()
        self.assertEqual(self.exchange.count("fills", "buy"), 1)
        self.assertEqual(history(self.profile).count("1 fill, average"), 1)
        settled = [fill for update in self.updates for _, fill in update.settled]
        self.assertEqual([fill.qty for fill in settled], [1])
        self.assertIn("Closure of the buy order verified on attempt 2.", self.lines)

    def test_a_complete_fill_found_by_a_retry_is_reported_as_a_verified_closure(self):
        def stop():
            failures = iter(range(1))

            def flaky(kind, side):
                if (kind, side) == ("lookup", "buy") and next(failures, None) is not None:
                    return OSError("no route to host")
                return None

            self.exchange.fault = flaky
            self.stop.set()

        # The whole bid trades while cleanup waits for its second attempt.
        self.meanwhile = lambda: self.exchange.fill("buy", self.plan.clip)
        outcome = self.run_pair(stop)
        self.assertIn(f"Session ended. Bought {self.plan.clip} FIRO, sold 0 FIRO.", outcome)
        self.assertEqual(self.waits(), [2])
        self.assertEqual(self.exchange.count("cancel", "buy"), 0)
        self.assertEqual(self.exchange.count("fills", "buy"), 1)
        self.assertIsNone(pending(self.profile))
        # Nothing was cancelled here, and the activity line does not claim it.
        self.assertEqual(
            [line for line in self.lines if "on attempt" in line],
            ["Closure of the buy order verified on attempt 2."],
        )

    def test_a_cancel_that_never_left_this_computer_cannot_explain_a_closure(self):
        # A routine refresh, no stop request: the quotes reach their lifetime and are replaced.
        self.plan = replace(self.plan, minutes=4, max_age=60)
        state = {"armed": False, "failing": 0}

        def seen_open(kind, side):
            # Cleanup has just seen the bid open. The next two connections cannot be opened:
            # the one for its cancellation and the one for the confirming lookup.
            cleaning = self.updates[-1].phase == "Cancelling"
            if cleaning and (kind, side) == ("lookup", "buy") and not state["armed"]:
                state.update(armed=True, failing=2)

        def dial():
            if state["failing"]:
                state["failing"] -= 1
                return OSError("no route to host")
            return None

        self.exchange.fault, self.exchange.dial = seen_open, dial
        # Somebody else cancels the bid on the exchange during the first wait.
        self.meanwhile = lambda: self.exchange.close("buy")
        outcome = self.run_pair(None)
        # Nothing of ours reached the exchange for the bid, so its closure is an early one
        # and quoting does not resume.
        self.assertIsInstance(outcome, TradingError)
        self.assertIn("closed early without a verified full fill", str(outcome))
        self.assertEqual(self.waits(), [2])
        self.assertEqual(self.exchange.count("cancel", "buy"), 0)
        self.assertEqual(self.exchange.count("cancel", "sell"), 1)
        self.assertEqual(self.exchange.count("create"), 2)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        # While it waited, the monitor said that no request had gone out for the bid.
        unsent = [u.cancel_unsent for u in self.updates if u.reason.startswith("Could not confirm")]
        self.assertEqual(unsent, [("buy",)])
        self.assertIn("Closure of the buy order verified on attempt 2.", self.lines)

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0, "The superuser can write a read-only file."
    )
    def test_both_cancellations_go_out_at_once_when_the_journal_cannot_be_written(self):
        journal = self.profile / "real-orders.sqlite"

        def stop():
            # The profile can no longer be written, as on a full disk. Reads still work.
            journal.chmod(0o400)
            self.addCleanup(journal.chmod, 0o600)
            self.stop.set()

        outcome = self.run_pair(stop)
        # The first pass sent both cancellations, each for the exact ID the journal holds.
        first_pass = self.exchange.requests[: self.pauses[0][1]]
        self.assertEqual(
            [r for r in first_pass if r[0] == "cancel"], [("cancel", "buy"), ("cancel", "sell")]
        )
        self.assertEqual(self.exchange.live(), [])
        # Closure is real, but it cannot be recorded, so the session still ends unresolved.
        self.assertIsInstance(outcome, TradingError)
        failure = " Reason: Cannot verify the real order journal. Check open orders on the exchange."
        self.assertEqual(str(outcome), OPEN_WARNING + failure)
        self.assertEqual(self.waits(), WAITS)
        self.assertEqual(self.exchange.count("cancel"), 2)
        self.assertEqual(self.exchange.count("create"), 2)
        self.assertEqual([t.side for t in outstanding(self.profile)], ["buy", "sell"])
        # Once the profile can be written again, Cancel pending only has to look.
        journal.chmod(0o600)
        self.now += 60
        resolve(self.profile, self.entry, self.venue, cancel=True)
        self.assert_closed_without_a_second_create()


class NonKycRetryTests(NonKycDesk, RetryScenarios, unittest.TestCase):
    pass


class MexcRetryTests(MexcDesk, RetryScenarios, unittest.TestCase):
    pass


class Websocket:
    """A private stream that confirms both subscriptions and then stays silent."""

    def __init__(self):
        self.replies = [json.dumps({"id": 0, "code": 0, "msg": name}) for name in (ORDERS, EXECUTIONS)]
        self.socket = MagicMock()

    def send(self, text):
        pass

    def recv(self, timeout=None):
        if self.replies:
            return self.replies.pop(0)
        sleep(0.001)
        raise TimeoutError

    def close(self):
        pass


class PrivateStreamTests(MexcDesk, unittest.TestCase):
    """A MEXC session with private updates: the real stream thread on the fake exchange."""

    plan = replace(MexcDesk.plan, private_updates=True)

    def setUp(self):
        super().setUp()
        self.exchange.data["userDataStream"] = {"listenKey": "L" * 32}
        self.enterContext(patch.object(private.offline, "mexc_socket"))
        self.enterContext(patch.object(private.offline, "client_tls"))
        self.streams, self.key_requests = [], []
        self.handshake = Websocket
        dialed = Event()
        desk = self

        class Flag(Event):
            """A timed wait on this flag ends once that much time has passed on the fake clock."""

            def __init__(self):
                super().__init__()
                self.waiting = Event()

            def wait(self, timeout=None):
                started = desk.now
                self.waiting.set()
                while not super().wait(0.001):
                    if timeout is not None and desk.now - started >= timeout:
                        return False
                return timeout is None or desk.now - started < timeout

        def dial(*args, **options):
            dialed.set()
            return self.handshake()

        start, key_request = private.PrivateStream.start, mexc_trade.Client.listen_key

        def started(stream):
            stream._closing = Flag()
            self.streams.append(stream)
            start(stream)
            # The fake exchange answers one request at a time. Let the stream fetch its
            # key and reach the handshake before the session sends anything.
            self.assertTrue(dialed.wait(5))

        def requested(client, method, key=None):
            self.key_requests.append(method)
            return key_request(client, method, key)

        self.enterContext(patch.object(private, "connect", dial))
        self.enterContext(patch.object(private.PrivateStream, "start", started))
        self.enterContext(patch.object(mexc_trade.Client, "listen_key", requested))
        # Registered last, so the stream thread has ended before any fake is taken away.
        self.addCleanup(self.join_streams)

    def join_streams(self):
        for stream in self.streams:
            stream.close()
            stream._thread.join(5)
            self.assertFalse(stream._thread.is_alive(), "A private stream thread outlived its test.")

    def test_the_listen_key_is_deleted_after_a_cleanup_that_took_longer_than_a_minute(self):
        def stop():
            # Stop and cancel while the link is down for the next 60 seconds.
            self.exchange.fault = lambda kind, side: OSError("network unreachable")
            self.restored = self.now + 60
            self.stop.set()
            # From here on the stream only waits for the session to close it.
            self.assertTrue(self.streams[0]._closing.waiting.wait(5))

        outcome = self.run_pair(stop)
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        # Five attempts failed over 67 seconds before the sixth closed both quotes.
        self.assertEqual(self.waits(), [2, 5, 10, 20, 30])
        self.assert_closed_without_a_second_create()
        self.assertEqual(self.key_requests, ["POST", "DELETE"])
        self.assertEqual(self.exchange.count("userDataStream"), 2)
        self.assertFalse(self.streams[0].throttled)

    def refuse_handshake(self, seconds):
        """MEXC refuses the stream handshake with a rate limit once both quotes rest."""
        release = Event()

        def refused():
            release.wait(5)
            response = Mock(status_code=429)
            response.headers.get_all.return_value = [str(seconds)]
            raise InvalidStatus(response)

        def throttle():
            # Four FIRO of the bid trade just before the stream is refused.
            self.exchange.fill("buy", 4)
            release.set()
            (stream,) = self.streams
            stream._thread.join(5)
            self.assertTrue(stream.throttled and self.stop.is_set())

        self.handshake = refused
        outcome = self.run_pair(throttle)
        self.assertIsInstance(outcome, TradingError)
        self.assertIn(private.THROTTLED, self.lines)
        # A paused stream never deletes its key. That request would be refused as well.
        self.assertEqual(self.key_requests, ["POST"])
        return str(outcome)

    def test_a_paused_stream_whose_cleanup_verified_every_order_does_not_say_orders_may_be_live(self):
        outcome = self.refuse_handshake(120)
        self.assertEqual(
            outcome,
            "MEXC paused requests during this session. Every tracked order was verified closed. "
            "Session ended. Bought 4 FIRO, sold 0 FIRO.",
        )
        self.assertNotIn("may still be live", outcome)
        # Cleanup waited for the pause to end and then closed both quotes.
        self.assertEqual(self.waits(), [121])
        self.assert_closed_without_a_second_create()
        self.assertEqual(history(self.profile).count("1 fill, average"), 1)

    def test_a_paused_stream_whose_cleanup_could_not_finish_keeps_the_warning(self):
        outcome = self.refuse_handshake(3600)
        note = (
            " MEXC is refusing requests for about 60 more min."
            " Cancel pending cannot work until then; cancel on the exchange website if you can."
        )
        self.assertEqual(outcome, f"{OPEN_WARNING}{UNSENT}{note} {private.THROTTLED}")
        self.assertEqual(self.pauses, [])
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.assertEqual([t.side for t in outstanding(self.profile)], ["buy", "sell"])
        self.assertEqual(self.exchange.count("cancel"), 0)


class CleanupTests(unittest.TestCase):
    """The loop itself, with a scripted client: the schedule, the window and what it remembers."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("test-key", "test-secret")
        self.stop = Event()
        self.now = 0
        self.pauses, self.lines, self.updates = [], [], []
        self.enterContext(patch.object(trading, "time")).monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.enterContext(patch.object(trading, "_pause", side_effect=self.pause))
        self.client = Mock()
        self.factory = Mock(return_value=self.client)
        clients = dict.fromkeys(("MEXC", "NonKYC", "Biconomy"), self.factory)
        self.enterContext(patch.dict(trading.CLIENTS, clients, clear=True))
        self.client.preflight.return_value = BOOK
        self.client.prices.return_value = price_book()
        self.client.submit.side_effect = self.client.query.side_effect = report
        self.client.fills.side_effect = fills

    def wait(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def pause(self, seconds):
        self.pauses.append(seconds)
        self.now += seconds

    def run_plan(self, plan=MANUAL, notify=None):
        session = Session(
            self.profile,
            self.entry,
            plan,
            self.stop,
            notify or self.lines.append,
            on_update=self.updates.append,
        )
        try:
            return session.run()
        except (TradingError, ReadError) as exc:
            return exc

    def failing(self, *outcomes):
        """Script the cancellation attempts: an exception class or instance, or a fill to close with."""
        script = iter(outcomes)

        def cancel(ticket):
            outcome = next(script)
            if isinstance(outcome, tuple):
                self.client.cancel_attempted, outcome = outcome
            if isinstance(outcome, (BaseException, type)):
                raise outcome
            return report(ticket, outcome, terminal=True)

        self.client.cancel.side_effect = cancel

    def test_waits_follow_the_schedule_until_the_next_one_no_longer_fits(self):
        for venue in ("MEXC", "NonKYC", "Biconomy"):
            with self.subTest(venue=venue), TemporaryDirectory() as folder:
                self.profile, self.now = Path(folder), 0
                self.pauses.clear()
                self.client.reset_mock()
                self.factory.reset_mock()
                self.client.cancel.side_effect = TimeoutError
                outcome = self.run_plan(replace(MANUAL, venue=venue))
                self.assertIsInstance(outcome, TradingError)
                self.assertEqual(str(outcome), OPEN_WARNING)
                self.assertEqual(self.pauses, WAITS)
                self.assertEqual(sum(WAITS), 157)
                self.assertEqual(self.client.cancel.call_count, 9)
                self.client.submit.assert_called_once()
                self.assertEqual(len(outstanding(self.profile)), 1)
                # Every attempt used its own client with a stop flag nobody else can set.
                flags = [c.args[1] for c in self.factory.call_args_list if type(c.args[1]) is Event]
                self.assertEqual(len(flags), 9)
                self.assertFalse(any(flag.is_set() for flag in flags))

    def test_a_cleanup_with_nothing_left_to_retry_reads_no_clock_and_never_waits(self):
        self.client.submit.side_effect = lambda t: self.stop.set() or report(t)
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        session = Session(self.profile, self.entry, MANUAL, self.stop, self.lines.append)
        cleanup = session._cleanup

        def unchanged():
            # A first pass that closes everything behaves exactly as it did before retries.
            with patch.object(trading.time, "monotonic", side_effect=AssertionError("clock read")):
                return cleanup()

        with patch.object(session, "_cleanup", side_effect=unchanged) as cleaned:
            self.assertEqual(session.run(), "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        cleaned.assert_called_once()
        self.client.cancel.assert_called_once()
        self.assertEqual(self.pauses, [])

    def test_time_spent_inside_slow_attempts_counts_toward_the_window(self):
        def slow(ticket):
            self.now += 25  # A whole venue operation that ends in a timeout.
            raise TimeoutError

        self.client.cancel.side_effect = slow
        outcome = self.run_plan()
        self.assertEqual(str(outcome), OPEN_WARNING)
        # Passes start 2, 32, 67, 112 and 167 seconds into the window. Another 30 would end past it.
        self.assertEqual(self.pauses, [2, 5, 10, 20, 30])
        self.assertEqual(self.client.cancel.call_count, 6)

    def test_a_stalled_clock_cannot_keep_cleanup_alive(self):
        self.client.cancel.side_effect = TimeoutError
        with patch.object(trading, "_pause") as frozen:
            outcome = self.run_plan()
        self.assertEqual(str(outcome), OPEN_WARNING)
        self.assertEqual([c.args[0] for c in frozen.call_args_list], WAITS)

    def test_a_stop_request_does_not_shorten_or_skip_the_waits(self):
        def stopped(ticket):
            self.stop.set()
            return report(ticket)

        self.client.submit.side_effect = stopped
        self.failing(TimeoutError, TimeoutError, 0)
        self.assertEqual(self.run_plan(), "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertTrue(self.stop.is_set())
        self.assertEqual(self.pauses, [2, 5])
        self.assertIn("Closure of the buy order verified on attempt 3.", self.lines)
        self.assertIsNone(pending(self.profile))

    def test_a_pause_the_venue_asks_for_replaces_the_step_when_it_fits(self):
        limited = ReadError("Requests paused.", status=429, retry_after=7)
        self.failing((False, limited), TimeoutError, (False, limited), (True, 0))
        outcome = self.run_plan()
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        # Seven seconds and one more, the second normal step, then the pause again.
        self.assertEqual(self.pauses, [8, 5, 8])
        self.assertEqual(
            [line for line in self.lines if "pause" in line or "Retrying" in line],
            [
                "MEXC asked for a pause of about 7 s. Asking again after that.",
                "Could not confirm cancellation of the buy order. Retrying in 5 s (attempt 3).",
                "MEXC asked for a pause of about 7 s. Asking again after that.",
            ],
        )

    def test_only_a_pause_from_the_last_failure_is_named(self):
        limited = ReadError("Requests paused.", status=429, retry_after=45)
        unsent = OPEN_WARNING + " No cancellation request was sent for the buy."
        note = (
            " MEXC is refusing requests for about 45 more s."
            " Cancel pending cannot work until then; cancel on the exchange website if you can."
        )
        # Three pauses of 46 seconds leave 42. A fourth cannot fit, so the retries stop at once.
        self.failing(*[(False, limited)] * 4)
        self.assertEqual(str(self.run_plan()), unsent + note)
        self.assertEqual(self.pauses, [46, 46, 46])
        # A plain failure instead takes the fourth step of 20. The fifth step of 30 no longer fits.
        self.profile, self.now = Path(self.enterContext(TemporaryDirectory())), 0
        self.pauses.clear()
        self.failing(*[(False, limited)] * 3, TimeoutError, TimeoutError)
        self.assertEqual(str(self.run_plan()), unsent)
        self.assertEqual(self.pauses, [46, 46, 46, 20])

    def test_the_warning_names_the_first_fixed_error_of_the_last_attempt(self):
        earlier = TradingError("Order changed. Check the exchange.")
        first = ReadError("MEXC read refused (HTTP 500).", status=500)
        second = TradingError("Cannot verify the real order journal.")
        attempts = []

        def cancel(ticket):
            attempts.append(ticket.side)
            self.client.cancel_attempted = True
            if len(attempts) <= 16:
                raise earlier
            raise first if ticket.side == "buy" else second

        self.client.cancel.side_effect = cancel
        outcome = self.run_plan(replace(RANGE, venue="MEXC"))
        self.assertEqual(self.pauses, WAITS)
        self.assertEqual(str(outcome), OPEN_WARNING + " Reason: MEXC read refused (HTTP 500).")
        self.assertEqual(len(outstanding(self.profile)), 2)

    def test_an_error_without_fixed_text_never_becomes_the_reason(self):
        for last in (RuntimeError(self.entry.secret), OSError("raw socket text"), TimeoutError()):
            with self.subTest(last=last), TemporaryDirectory() as folder:
                self.profile, self.now = Path(folder), 0
                self.pauses.clear()
                # Earlier attempts failed with fixed text. Only the last attempt is named.
                self.failing(*[(True, TradingError("Order changed. Check the exchange."))] * 8, last)
                outcome = self.run_plan()
                self.assertEqual(self.pauses, WAITS)
                self.assertEqual(str(outcome), OPEN_WARNING)

    def test_closure_explained_by_our_own_earlier_request_is_not_an_early_close(self):
        # The request went out, its confirmation was lost, and the retry finds the order closed.
        self.failing((True, TimeoutError), (False, 0))
        self.client.submit.side_effect = lambda t: self.stop.set() or report(t)
        self.assertEqual(self.run_plan(), "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.pauses, [2])
        self.assertIsNone(pending(self.profile))

    def test_an_order_closed_with_no_request_from_us_still_ends_the_session(self):
        self.failing((False, TimeoutError), (False, 0))
        self.client.submit.side_effect = lambda t: self.stop.set() or report(t)
        outcome = self.run_plan()
        self.assertIsInstance(outcome, TradingError)
        self.assertIn("closed early without a verified full fill", str(outcome))
        self.assertIsNone(pending(self.profile))

    def test_an_unsent_side_is_forgotten_once_a_request_goes_out(self):
        self.failing((False, TimeoutError), *[(True, TimeoutError)] * 8)
        outcome = self.run_plan()
        self.assertEqual(str(outcome), OPEN_WARNING)
        unsent = [u.cancel_unsent for u in self.updates if u.phase == "Cancelling"]
        self.assertEqual(unsent[1], ("buy",))
        self.assertEqual(unsent[-1], ())
        self.assertEqual(self.updates[-1].reason, trading._CANCELLING)

    def test_an_open_order_whose_cancellation_never_left_this_computer_is_named(self):
        # The venue client could not send the cancellation and reports the order still open,
        # without raising. The session must say that nothing was sent.
        self.client.cancel_attempted = False
        self.client.cancel.side_effect = report
        outcome = self.run_plan()
        self.assertEqual(str(outcome), OPEN_WARNING + " No cancellation request was sent for the buy.")
        self.assertEqual(self.client.cancel.call_count, 9)
        unsent = [u.cancel_unsent for u in self.updates if u.phase == "Cancelling"]
        self.assertIn(("buy",), unsent)
        self.assertIn(trading._UNSENT.format(side="buy"), [u.reason for u in self.updates])
        self.assertEqual(len(outstanding(self.profile)), 1)

    def test_an_open_order_whose_cancellation_went_out_is_not_named(self):
        self.client.cancel_attempted = True
        self.client.cancel.side_effect = report
        outcome = self.run_plan()
        self.assertEqual(str(outcome), OPEN_WARNING)
        self.assertTrue(all(not u.cancel_unsent for u in self.updates))

    def test_a_failing_activity_line_cannot_interrupt_the_retries(self):
        def notify(line):
            if line.startswith(("Could not confirm", "Closure of")):
                raise RuntimeError("monitor closed")
            self.lines.append(line)

        self.failing(TimeoutError, TimeoutError, 0)
        self.client.submit.side_effect = lambda t: self.stop.set() or report(t)
        self.assertEqual(self.run_plan(notify=notify), "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.pauses, [2, 5])
        self.assertIsNone(pending(self.profile))

    def test_a_biconomy_order_without_an_exchange_id_is_not_asked_about_again(self):
        unknown = TradingError("No Biconomy order ID. Check and resolve the order on the exchange.")

        def lost(ticket):
            if ticket.side == "sell":
                raise TimeoutError  # The create went out and its reply never arrived.
            return report(ticket)

        def cancel(ticket):
            # Without an ID the client cannot even look. The bid needs two more attempts.
            self.client.cancel_attempted = ticket.side == "buy"
            if ticket.side == "sell":
                raise unknown
            if self.client.cancel.call_count < 4:
                raise TimeoutError
            return report(ticket, terminal=True)

        self.client.submit.side_effect = lost
        self.client.cancel.side_effect = cancel
        outcome = self.run_plan(replace(RANGE, venue="Biconomy"))
        reason = f" Reason: {unknown}"
        self.assertEqual(
            str(outcome), OPEN_WARNING + " No cancellation request was sent for the sell." + reason
        )
        # Retries stop as soon as the unknown ask is the only order left.
        self.assertEqual(self.pauses, [2, 5])
        self.assertEqual(
            [c.args[0].side for c in self.client.cancel.call_args_list], ["buy", "sell"] * 3
        )
        self.assertEqual(pending(self.profile).side, "sell")
        # On its own it ends cleanup at once, exactly as before.
        self.profile, self.now = Path(self.enterContext(TemporaryDirectory())), 0
        self.pauses.clear()
        self.client.cancel.reset_mock()
        self.client.cancel_attempted = False
        self.client.submit.side_effect = TimeoutError
        self.client.cancel.side_effect = unknown
        outcome = self.run_plan(replace(MANUAL, venue="Biconomy"))
        self.assertEqual(
            str(outcome), OPEN_WARNING + " No cancellation request was sent for the buy." + reason
        )
        self.assertEqual(self.pauses, [])
        self.client.cancel.assert_called_once()

    def test_a_failure_after_closure_was_recorded_ends_unresolved_as_before(self):
        def notify(line):
            if "order closed" in line:
                raise RuntimeError("monitor closed")

        self.client.submit.side_effect = lambda t: self.stop.set() or report(t)
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        outcome = self.run_plan(notify=notify)
        # The journal holds the closure, so nothing is left to retry or to recover.
        self.assertEqual(str(outcome), OPEN_WARNING)
        self.assertEqual(self.pauses, [])
        self.client.cancel.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_quoting_resumes_only_after_a_retried_cancellation_is_verified(self):
        pair = replace(RANGE, venue="MEXC", max_age=61)
        attempts = []

        def cancel(ticket):
            attempts.append(ticket)
            if len(attempts) == 1:
                raise TimeoutError  # One lost request during the scheduled refresh.
            return report(ticket, terminal=True)

        self.client.cancel.side_effect = cancel
        self.assertIn("Session ended.", self.run_plan(pair))
        self.assertEqual(self.pauses, [2])
        sent = [c.args[0] for c in self.client.submit.call_args_list]
        self.assertEqual([t.side for t in sent], ["buy", "sell", "buy", "sell"])
        self.assertEqual(len({t.client_id for t in sent}), 4)
        # The first bid was asked twice. Every other order closed on its first request.
        self.assertEqual(attempts, [sent[0], sent[1], sent[0], sent[2], sent[3]])
        self.assertIsNone(pending(self.profile))

    def test_quoting_never_resumes_after_an_unverified_cancellation(self):
        pair = replace(RANGE, venue="MEXC", max_age=61)
        self.client.cancel.side_effect = lambda t: report(t, terminal=t.side == "sell")
        outcome = self.run_plan(pair)
        self.assertEqual(str(outcome), OPEN_WARNING)
        self.assertEqual(self.pauses, WAITS)
        self.assertEqual(self.client.submit.call_count, 2)
        self.assertEqual(self.client.cancel.call_count, 2 + 8)
        self.assertEqual(pending(self.profile).side, "buy")


class CancelTransportTests(unittest.TestCase):
    """A cancellation counts as sent only once its connection is open."""

    ROUTES = (
        (mexc_http.MexcError, "DELETE", "/api/v3/order?orderId=1", None),
        (nonkyc_http.NonKycError, "POST", "/api/v2/cancelorder", b'{"id":"ex1","type":"standard"}'),
        (
            biconomy_trade.BiconomyError,
            "POST",
            "/api/v3/trade/cancelOrder",
            b'{"symbol":"FIRO_USDT","orderId":7}',
        ),
    )

    def cancel(self, connection, error, method, path, body):
        client = Mock(cancel_attempted=False)
        with self.assertRaises(ReadError) as caught:
            reads.order_json(
                lambda remaining: connection,
                path,
                {},
                error=error,
                defer_reads=Mock(),
                account_time=None,
                method=method,
                body=body,
                cancellation=client,
            )
        self.assertIn("read failed", str(caught.exception))
        return client

    def test_a_cancel_whose_connection_cannot_be_opened_is_not_marked_as_sent(self):
        for route in self.ROUTES:
            with self.subTest(venue=route[0].venue):
                connection = MagicMock()
                connection.connect.side_effect = OSError("name resolution failed")
                client = self.cancel(connection, *route)
                self.assertIs(client.cancel_attempted, False)
                connection.request.assert_not_called()
                connection.close.assert_called_once()

    def test_a_cancel_is_marked_as_sent_once_its_connection_is_open(self):
        for route in self.ROUTES:
            for stage in ("request", "getresponse"):
                with self.subTest(venue=route[0].venue, stage=stage):
                    connection = MagicMock()
                    getattr(connection, stage).side_effect = TimeoutError("timed out")
                    client = self.cancel(connection, *route)
                    # From here on a timeout no longer proves that nothing was sent.
                    self.assertIs(client.cancel_attempted, True)
                    self.assertEqual(
                        [name for name, _, _ in connection.method_calls][:2], ["connect", "request"]
                    )


class PauseTests(unittest.TestCase):
    def test_the_wait_is_a_plain_sleep_with_no_stop_flag_to_interrupt_it(self):
        with patch.object(trading.time, "sleep") as sleep:
            trading._pause(30)
        sleep.assert_called_once_with(30)


class ResolveTests(unittest.TestCase):
    """Cancel pending and Check status keep the first fixed reason for a failure."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("test-key", "test-secret")
        self.client = Mock()
        self.enterContext(patch.dict(trading.CLIENTS, {"MEXC": Mock(return_value=self.client)}))
        self.enterContext(patch.object(trading, "can_poll_orders", return_value=True))
        buy = Ticket("MEXC", "buy", D(".54"), D(10), "FD" + "a" * 24)
        sell = Ticket("MEXC", "sell", D(".56"), D(8), "FD" + "b" * 24, True)
        reserve(self.profile, buy, self.entry.key)
        reconcile(self.profile, buy, report(buy))
        reserve(self.profile, sell, self.entry.key, buy)

    def failure(self, *, cancel, **errors):
        """Fail each side's lookup or cancellation before anything is sent, and return the warning."""

        def fail(ticket):
            raise errors[ticket.side]

        self.client.cancel_attempted = False
        action = self.client.cancel if cancel else self.client.query
        action.side_effect = fail
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, "MEXC", cancel=cancel)
        self.assertEqual(len(outstanding(self.profile)), 2)
        return str(caught.exception)

    def test_the_first_fixed_error_is_appended_and_other_types_stay_generic(self):
        changed = TradingError("Order changed. Check the exchange.")
        limited = ReadError("Requests paused.", status=429, retry_after=900)
        message = self.failure(cancel=True, buy=changed, sell=limited)
        self.assertEqual(message, OPEN_WARNING + UNSENT + " Reason: Order changed. Check the exchange.")
        message = self.failure(cancel=True, buy=RuntimeError(self.entry.secret), sell=changed)
        self.assertEqual(message, OPEN_WARNING + UNSENT + " Reason: Order changed. Check the exchange.")
        message = self.failure(cancel=True, buy=RuntimeError(self.entry.secret), sell=OSError("raw"))
        self.assertEqual(message, OPEN_WARNING + UNSENT)

    def test_cancel_pending_names_a_side_whose_cancellation_never_left_this_computer(self):
        # The venue client could not send the cancellation and reports the order still open.
        self.client.cancel_attempted = False
        self.client.cancel.side_effect = report
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, "MEXC", cancel=True)
        self.assertEqual(str(caught.exception), OPEN_WARNING + UNSENT)
        # Once a cancellation has gone out, neither side is named.
        self.client.cancel_attempted = True
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, "MEXC", cancel=True)
        self.assertEqual(str(caught.exception), OPEN_WARNING)
        # Check status sends no cancellation and never says that one was missing.
        self.client.cancel_attempted = False
        self.client.query.side_effect = report
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, "MEXC", cancel=False)
        self.assertEqual(str(caught.exception), OPEN_WARNING)
        self.assertEqual(len(outstanding(self.profile)), 2)

    def test_a_pause_is_named_in_hours_minutes_or_seconds(self):
        tail = " Cancel pending cannot work until then; cancel on the exchange website if you can."
        for seconds, left in (
            (86400, "24 more hours"),
            (7201, "3 more hours"),
            (7200, "2 more hours"),
            (7199, "120 more min"),
            (900, "15 more min"),
            (61, "2 more min"),
            (60, "1 more min"),
            (59, "59 more s"),
        ):
            with self.subTest(seconds=seconds):
                limited = ReadError("Requests paused.", status=429, retry_after=seconds)
                message = self.failure(cancel=False, buy=limited, sell=limited)
                note = f" MEXC is refusing requests for about {left}."
                self.assertEqual(message, OPEN_WARNING + note + tail)
