"""Real MEXC request framing and order checks against a fake HTTPS connection."""

import hmac
import json
import unittest
from collections import deque
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from threading import Event
from unittest.mock import patch
from urllib.parse import parse_qs

from firomm import mexc_http as api
from firomm import mexc_trade, venues
from firomm.execution import Report, Ticket, TradingError
from firomm.mexc_trade import Client, MexcError
from firomm.model import EPOCH
from tests.test_mexc_http import sample

BUY = Ticket("MEXC", "buy", D(".54"), D(10), "FD" + "a" * 24)
SELL = Ticket("MEXC", "sell", D(".56"), D(8), "FD" + "b" * 24, True)
SCOPE = "SPOT_DEAL_READ, SPOT_ACCOUNT_READ, SPOT_DEAL_WRITE"


def order(ticket=BUY, **changes):
    return {
        "orderId": "MEXC123",
        "symbol": "FIROUSDT",
        "clientOrderId": ticket.client_id,
        "type": "LIMIT_MAKER" if ticket.maker else "LIMIT",
        "side": ticket.side.upper(),
        "price": str(ticket.price),
        "origQty": str(ticket.qty),
        "status": "NEW",
        "executedQty": "0",
        **changes,
    }


class TradingTests(unittest.TestCase):
    def setUp(self):
        self.entry = sample()
        self.cancelled = Event()
        self.client = Client(self.entry, self.cancelled)
        self.now = 1
        clock = self.enterContext(patch.object(mexc_trade, "time"))
        clock.monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(api, "_recent", deque()))
        self.enterContext(patch.object(api, "_retry_at", 0))
        self.enterContext(patch.object(api, "client_tls"))
        self.http = self.enterContext(patch.object(api, "_Connection")).return_value
        response = self.http.getresponse.return_value.__enter__.return_value
        response.status, response.length = 200, 0
        response.read.side_effect = self.reply
        self.orders = deque()
        self.data = deepcopy(venues.FIXTURES["MEXC"])
        self.row = self.data["exchangeInfo"]["symbols"][0]
        self.row.update(
            baseAsset="FIRO",
            quoteAsset="USDT",
            tradeSideType="1",
            permissions=["SPOT"],
            maxQuoteAmount="1000",
            quotePrecision=5,
            filters=[
                {
                    "filterType": "PERCENT_PRICE_BY_SIDE",
                    "bidMultiplierUp": "0.2",
                    "askMultiplierDown": "0.2",
                }
            ],
        )
        self.data.update(
            time={"serverTime": EPOCH},
            apiKeyInfo={
                "accessKey": self.entry.key,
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
                    {"asset": "USDT", "free": "90", "available": "70", "locked": "3"},
                ],
            },
            tradeFee={"code": 0, "data": {"makerCommission": 0, "takerCommission": 0.0005}},
            openOrders=[],
            **{"ticker/price": {"symbol": "FIROUSDT", "price": "0.55"}},
        )

    def reply(self, _limit):
        method, path = self.http.request.call_args.args
        route = path.partition("?")[0].removeprefix("/api/v3/")
        if route == "order":
            result = self.orders.popleft()
            if isinstance(result, Exception):
                raise result
            if method == "POST":
                self.now += 3  # Signed expiry applies to dispatch, not the reply.
        else:
            self.assertEqual(method, "GET")
            result = self.data[route]
        return json.dumps(result).encode()

    def writes(self):
        return [call for call in self.http.request.call_args_list if call.args[0] != "GET"]

    def test_preflight_and_exact_signed_limit_only_once(self):
        before = venues.live_rules("MEXC")
        market = self.client.preflight()
        self.assertEqual((market.firo, market.usdt, market.fee), (100, 70, D(".0005")))
        self.assertEqual((market.bid, market.ask), (D(".5499"), D(".5501")))
        self.assertEqual((market.bid_qty, market.ask_qty), (100, 100))
        self.assertEqual(market.rules.tick, D(".00001"))
        self.assertIs(venues.live_rules("MEXC"), before)
        ack = order()
        for key in ("status", "executedQty", "clientOrderId"):
            del ack[key]
        query = order(executedQty="4.5", status="PARTIALLY_FILLED")
        query["Qty"] = query.pop("origQty")
        self.orders.extend((ack, query))
        self.now += 0.5
        self.client.validate(BUY)
        self.assertEqual(
            self.client.submit(BUY), Report("MEXC123", D("4.5"), False, "PARTIALLY_FILLED")
        )
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertEqual(len(self.writes()), 1)
        for call in self.http.request.call_args_list:
            method, path = call.args
            headers = call.kwargs["headers"]
            self.assertNotIn(self.entry.secret, str(call))
            self.assertNotIn("body", call.kwargs)
            if "X-MEXC-APIKEY" not in headers:
                self.assertEqual(method, "GET")
                self.assertNotIn("signature=", path)
                continue
            self.assertEqual(headers["X-MEXC-APIKEY"], self.entry.key)
            route, query = path.split("?")
            message, signature = query.split("&signature=")
            self.assertEqual(
                signature, hmac.digest(self.entry.secret.encode(), message.encode(), "sha256").hex()
            )
            if route == "/api/v3/order":
                expected = {"symbol": ["FIROUSDT"]}
                if method == "POST":
                    expected.update(
                        side=["BUY"],
                        type=["LIMIT"],
                        quantity=["10"],
                        price=["0.54"],
                        newClientOrderId=[BUY.client_id],
                        stpMode=["CANCEL_TAKER"],
                        recvWindow=["1500"],
                        timestamp=[str(EPOCH + 500)],
                    )
                else:
                    expected.update(
                        origClientOrderId=[BUY.client_id],
                        recvWindow=["5000"],
                        timestamp=[str(EPOCH + 3500)],
                    )
                self.assertEqual(parse_qs(message), expected)

    def test_public_prices_only_use_current_rules_and_no_authorization(self):
        self.assertEqual(self.client.prices(), (D(".5499"), D(".5501")))
        self.assertEqual(len(self.http.request.call_args_list), 3)
        self.assertNotIn(self.entry.key, str(self.http.request.call_args_list))
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        with self.assertRaisesRegex(TradingError, "Range crossed"):
            self.client.prices((BUY,), (D(".56"), D(".60")))
        self.data["depth"]["bids"][0][0] = "0.57"
        with self.assertRaises(MexcError):
            self.client.prices()
        self.assertFalse(self.writes())

    def test_bad_permissions_stop_even_recovery_before_any_other_private_call(self):
        info = self.data["apiKeyInfo"]
        for patch_info in (
            {"permissions": SCOPE + ",SPOT_WITHDRAW_WRITE"},
            {"permissions": "SPOT_ACCOUNT_READ,SPOT_DEAL_READ"},
            {"accessKey": "another"},
            {"apikey": "another"},
            {"remainingValidity": True},
            {"remainingValidity": 0},
            {"status": "FROZEN"},
        ):
            self.data["apiKeyInfo"] = dict(info, **patch_info)
            for operation in (
                self.client.preflight,
                lambda: self.client.query(BUY),
                lambda: self.client.cancel(BUY),
            ):
                self.http.reset_mock()
                with self.subTest(change=patch_info), self.assertRaises(MexcError):
                    operation()
                self.assertEqual(self.http.request.call_count, 2)
                self.assertFalse(self.writes())

    def test_rules_and_funds_must_authorize_submission(self):
        for values, key, value in (
            (self.data["account"], "canTrade", 1),
            (self.data["selfSymbols"], "data", ["OTHER"]),
            (self.row, "tradeSideType", "2"),
            (self.row, "isSpotTradingAllowed", False),
            (self.data["ticker/price"], "symbol", "OTHER"),
            (self.row, "filters", [{"filterType": "UNKNOWN"}]),
            (self.data, "openOrders", [order()]),
            (self.row, "maxQuoteAmount", "0"),
        ):
            api._recent.clear()
            with (
                self.subTest(field=key),
                patch.dict(values, {key: value}),
                self.assertRaises(MexcError),
            ):
                self.client.preflight()
            with self.assertRaises(MexcError):
                self.client.submit(BUY)
        api._recent.clear()
        self.client.preflight()
        for ticket in (
            replace(BUY, price=D(".67")),
            replace(SELL, price=D(".43"), maker=False),
            replace(BUY, qty=D("0.01")),
            replace(BUY, qty=D(150)),
            replace(SELL, qty=D(101)),
            replace(BUY, price=D(".56"), maker=True),
            replace(BUY, venue="NonKYC"),
        ):
            with self.subTest(ticket=ticket), self.assertRaises((TradingError, MexcError)):
                self.client.validate(ticket)
        self.row["maxQuoteAmount"] = "5"
        self.client.preflight()
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())

    def test_bid_multiplier_only_caps_regular_limit_buys(self):
        self.data["ticker/price"]["price"] = "0.44"
        self.client.preflight()
        with self.assertRaises(MexcError):
            self.client.validate(BUY)
        self.client.validate(replace(BUY, maker=True))
        with self.assertRaises(TradingError):
            self.client.validate(replace(BUY, price=D(".56"), maker=True))
        self.assertFalse(self.writes())

    def test_only_one_matching_bot_buy_can_coexist_with_a_higher_maker_sell(self):
        resting = replace(BUY, maker=True)
        self.data["openOrders"] = [order(resting)]
        self.client.preflight(allow=resting)
        with self.assertRaises(MexcError):
            self.client.validate(BUY)
        self.orders.extend([order(SELL), order(SELL)])
        self.assertFalse(self.client.submit(SELL).terminal)
        (call,) = self.writes()
        self.assertIn("type=LIMIT_MAKER", call.args[1])
        self.assertIn("side=SELL", call.args[1])
        for rows in (
            [],
            [order(resting), order(SELL)],
            [order(resting, clientOrderId="other")],
            [order(resting, origQty="11")],
            [order(resting, status="CANCELED")],
        ):
            api._recent.clear()
            self.data["openOrders"] = rows
            with self.assertRaises(MexcError):
                self.client.preflight(allow=resting)

    def test_stale_or_interrupted_preflight_cannot_authorize_writes(self):
        self.client.preflight()
        self.now += 2
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertFalse(self.client.post_attempted)
        self.client.preflight()
        self.cancelled.set()
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())

    def test_stop_during_tls_does_not_mark_the_post_attempted(self):
        self.client.preflight()
        self.http.connect.side_effect = self.cancelled.set
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.http.connect.assert_called_once()
        self.assertFalse(self.client.post_attempted or self.writes())

    def test_slow_server_time_or_depth_rejected_before_arming(self):
        for route in ("time", "depth"):

            def delay(method, path, route=route, **kwargs):
                if path.partition("?")[0] == "/api/v3/" + route:
                    self.now += 3

            self.http.request.side_effect = delay
            with self.subTest(route=route), self.assertRaises(MexcError):
                self.client.preflight()
            with self.assertRaises(MexcError):
                self.client.submit(BUY)
        self.assertFalse(self.writes())

    def test_order_redirect_and_throttle_never_replay_signed_writes(self):
        response = self.http.getresponse.return_value.__enter__.return_value
        for status in (307, 429):
            self.client.preflight()
            with patch.object(response, "status", status), self.assertRaises(MexcError):
                response.getheader.return_value = "30"
                self.client.submit(BUY)
            with self.assertRaises(MexcError):
                self.client.submit(BUY)
        self.assertEqual(len(self.writes()), 2)
        with self.assertRaises(MexcError):
            self.client.query(BUY)
        self.assertEqual(self.http.request.call_args.args[0], "POST")

    def test_uncertain_post_requires_query_and_never_retries(self):
        self.client.preflight()
        self.orders.extend([TimeoutError(self.entry.secret), order(status="FILLED", executedQty="10")])
        with self.assertRaises(MexcError) as caught:
            self.client.submit(BUY)
        self.assertNotIn(self.entry.secret, str(caught.exception))
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertEqual(self.client.query(BUY), Report("MEXC123", D(10), True, "FILLED"))
        self.assertEqual(len(self.writes()), 1)

    def test_cancel_matches_original_ticket_and_rechecks_late_fills(self):
        self.orders.extend(
            [
                order(orderId=123),
                {"status": "CANCELED"},
                order(
                    orderId=123,
                    origClientOrderId=BUY.client_id,
                    clientOrderId="cancel1",
                    executedQty="3",
                    status="PARTIALLY_CANCELED",
                ),
            ]
        )
        self.assertEqual(self.client.cancel(BUY), Report("123", D(3), True, "PARTIALLY_CANCELED"))
        (call,) = self.writes()
        self.assertEqual(call.args[0], "DELETE")
        self.assertTrue(call.args[1].startswith("/api/v3/order?symbol=FIROUSDT&orderId=123&"))
        self.orders.append(order(status="FILLED", executedQty="10"))
        self.assertEqual(self.client.cancel(BUY).filled, 10)
        self.assertEqual(len(self.writes()), 1)

    def test_cancel_timeout_rechecks_status_without_a_second_delete(self):
        self.orders.extend([order(), TimeoutError(), order(status="CANCELED")])
        self.assertTrue(self.client.cancel(BUY).terminal)
        self.assertEqual([call.args[0] for call in self.writes()], ["DELETE"])
        self.assertEqual(self.http.request.call_args.args[0], "GET")

    def test_missing_or_conflicting_identity_blocks_cancel(self):
        for invalid in (
            {"clientOrderId": "other"},
            {"orderId": ""},
            {"orderId": self.entry.key},
            {"orderId": "reflected_" + self.entry.secret},
            {"orderId": "never&symbol=OTHER"},
            {"type": "MARKET"},
            {"price": "0.53"},
            {"side": "SELL"},
            {"symbol": "OTHER"},
            {"executedQty": 1, "status": "FILLED"},
            {"executedQty": "11"},
            {"status": "UNKNOWN"},
            {"Qty": "11"},
            {"origQty": "12"},
        ):
            self.orders.append(order(**invalid))
            with self.subTest(invalid=invalid), self.assertRaises(MexcError):
                self.client.cancel(BUY)
        self.assertFalse(self.writes())

    def test_order_lookup_must_match_ack_and_never_lose_fills(self):
        self.client.preflight()
        self.orders.extend([order(), order(orderId="OTHER")])
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.orders.extend(
            [order(executedQty=3, status="PARTIALLY_FILLED"), {}, order(status="CANCELED")]
        )
        with self.assertRaises(MexcError):
            self.client.cancel(BUY)
