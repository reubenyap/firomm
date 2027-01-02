"""Real MEXC request framing and order checks against a fake HTTPS connection."""

import hmac
import json
import unittest
from collections import deque
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from unittest.mock import MagicMock, patch
from urllib.parse import parse_qs

from firomm import live_limits, mexc_trade, venues
from firomm import mexc_http as api
from firomm.execution import (
    BookRejected,
    Fill,
    MissingOrders,
    Report,
    Ticket,
    TradingError,
    can_verify,
    history,
    last_report,
    outstanding,
    reconcile,
    reserve,
    verify_closed,
)
from firomm.mexc_trade import Client, MexcError
from firomm.model import EPOCH
from firomm.trading import Plan, Session, preview, resolve, setup_preflight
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


def trade(ticket=BUY, **changes):
    return {
        "symbol": "FIROUSDT",
        "orderId": "MEXC123",
        "clientOrderId": ticket.client_id,
        "id": "fill1",
        "price": str(ticket.price),
        "qty": "2",
        "quoteQty": str(2 * ticket.price),
        "commission": "0.001",
        "commissionAsset": "USDT",
        "time": EPOCH,
        "isBuyer": ticket.side == "buy",
        "isMaker": ticket.maker,
        "isSelfTrade": False,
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
        # Cleanup waits between cancellation attempts. A scripted exchange never sleeps.
        self.enterContext(patch("firomm.trading._pause"))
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
        if route in ("order", "order/test"):
            result = self.orders.popleft()
            if isinstance(result, Exception):
                raise result
            if method == "POST" and route == "order":
                self.now += 3  # Signed expiry applies to dispatch, not the reply.
        else:
            self.assertEqual(method, "GET")
            result = self.data[route]
        return json.dumps(result).encode()

    def writes(self):
        return [call for call in self.http.request.call_args_list if call.args[0] != "GET"]

    def test_captured_market_reaches_preflight_and_timestamp_cannot_hide_a_depth_change(self):
        self.data.update(
            json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        )
        depth = self.data["depth"]
        self.data["time"]["serverTime"] = depth["timestamp"]
        prices = self.client.prices()
        self.assertEqual(prices.asks[0], (D(".5835"), D("12.07")))
        depth["timestamp"] += 1
        market = self.client.preflight()
        self.assertEqual((market.bid, market.ask), (D(".5790"), D(".5835")))
        self.assertEqual(market.depth.valid_until, 3000)
        depth["timestamp"] += 1
        depth["asks"][0][1] = "12.08"
        with self.assertRaisesRegex(MexcError, "MEXC depth"):
            self.client.preflight()
        self.assertFalse(self.writes())

    def test_timestamped_depth_ages_from_the_earlier_of_exchange_and_request_time(self):
        self.data.update(
            json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        )
        depth = self.data["depth"]
        for age in (86400000, -86400000):
            api._recent.clear()  # Independent time samples, each in a new request window.
            depth["timestamp"] = EPOCH - age
            with self.subTest(age=age), self.assertRaisesRegex(MexcError, "expired|ahead"):
                self.client.preflight()
        depth["timestamp"] = EPOCH - 750
        market = self.client.preflight()
        self.assertEqual(market.depth.valid_until, 2250)
        self.assertEqual(self.client.send_time(), 1.25)
        self.assertFalse(self.writes())

    def test_rapid_mexc_setup_checks_wait_before_consuming_partial_capacity(self):
        self.data.update(
            json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        )
        self.data["time"]["serverTime"] = self.data["depth"]["timestamp"]
        clock = self.enterContext(patch.object(api, "time"))
        clock.monotonic.side_effect = lambda: self.now
        control = MagicMock()

        def advance(seconds):
            self.assertEqual(sum(w for _, w in api._recent), 150)
            self.now += seconds
            return False

        control.wait.side_effect = advance
        for _ in range(3):
            market = setup_preflight("MEXC", self.client, control)
            self.assertEqual(market.bid, D(".5790"))
        self.assertEqual(control.notify.call_count, 10)
        self.assertIn("10s", control.notify.call_args_list[0].args[0])
        self.assertEqual(self.now, 11)
        self.assertFalse(self.writes())
        api.defer_reads(30)
        with self.assertRaisesRegex(MexcError, "paused"):
            setup_preflight("MEXC", self.client, control)
        self.assertEqual(control.wait.call_count, 10)

    def test_preflight_and_exact_signed_limit_only_once(self):
        before = venues.live_rules("MEXC")
        market = self.client.preflight()
        self.assertEqual((market.firo, market.usdt, market.fee), (100, 70, D(".0005")))
        self.assertEqual((market.total_firo, market.total_usdt, market.server_ms), (104, 93, EPOCH))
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

    def test_public_exchange_time_never_reads_private_data_or_accepts_ambiguous_day(self):
        client = Client(None, self.cancelled)
        self.assertEqual(client.server_ms(), EPOCH)
        (call,) = self.http.request.call_args_list
        self.assertEqual(call.args, ("GET", "/api/v3/time"))
        self.assertNotIn("X-MEXC-APIKEY", call.kwargs["headers"])

        delay = 1.25

        def delayed(*args, **kwargs):
            self.now += delay

        self.http.request.side_effect = delayed
        with self.assertRaisesRegex(MexcError, "slow"):
            client.server_ms()
        delay = 0.5
        self.data["time"]["serverTime"] = EPOCH - 400
        with self.assertRaisesRegex(MexcError, "UTC"):
            client.server_ms()
        self.data["time"]["serverTime"] = True
        with self.assertRaises(MexcError):
            client.server_ms()

    def test_submission_stops_on_utc_rollover_before_signing_or_during_tls(self):
        self.data["time"]["serverTime"] = EPOCH - 500
        self.client.preflight()
        with (
            patch.object(mexc_trade.Client, "_timestamp", return_value=EPOCH),
            self.assertRaisesRegex(MexcError, "UTC"),
        ):
            self.client.submit(BUY)
        self.client.preflight()

        def rollover():
            self.now += 0.5

        self.http.connect.side_effect = rollover
        with self.assertRaisesRegex(MexcError, "UTC"):
            self.client.submit(BUY)
        self.assertFalse(self.client.post_attempted or self.writes())

    def test_signed_order_expires_before_midnight_allowing_for_time_sync_latency(self):
        self.data["time"]["serverTime"] = EPOCH - 800

        def delay_sync(method, path, **kwargs):
            if path == "/api/v3/time":
                self.now += 0.25

        self.http.request.side_effect = delay_sync
        self.client.preflight()
        self.orders.extend((order(), order()))
        self.client.submit(BUY)
        (call,) = self.writes()
        params = parse_qs(call.args[1].partition("?")[2])
        self.assertEqual(int(params["timestamp"][0]), EPOCH - 800)
        self.assertTrue(0 < int(params["recvWindow"][0]) < 550)

    def test_total_balance_preserves_precision_and_missing_is_unknown(self):
        usdt = self.data["account"]["balances"].pop()
        usdt.update(free="10.000000000000000000000000000001", locked="0.125")
        self.data["account"]["balances"] = [usdt]
        market = self.client.preflight()
        self.assertEqual(market.total_usdt, D("10.125000000000000000000000000001"))
        self.assertEqual(market.firo, 0)
        self.assertIsNone(market.total_firo)

    def test_diagnostic_signs_only_the_test_route_and_exhausts_preflight(self):
        self.client.preflight()
        self.orders.append({})

        def delayed_budget(weight):
            self.assertEqual(weight, 1)
            self.now += 0.5

        with patch.object(api, "_budget", side_effect=delayed_budget):
            self.client.test_order(SELL)
        for operation in (self.client.test_order, self.client.submit):
            with self.assertRaises(MexcError):
                operation(SELL)
        self.assertFalse(self.client.post_attempted)
        (call,) = self.writes()
        self.assertEqual(call.args[0], "POST")
        self.assertEqual(call.kwargs["headers"]["X-MEXC-APIKEY"], self.entry.key)
        self.assertNotIn(self.entry.secret, str(call))
        route, query = call.args[1].split("?")
        self.assertEqual(route, "/api/v3/order/test")
        message, signature = query.split("&signature=")
        self.assertEqual(
            signature, hmac.digest(self.entry.secret.encode(), message.encode(), "sha256").hex()
        )
        self.assertEqual(
            parse_qs(message),
            {
                "symbol": ["FIROUSDT"],
                "side": ["SELL"],
                "type": ["LIMIT_MAKER"],
                "quantity": ["8"],
                "price": ["0.56"],
                "newClientOrderId": [SELL.client_id],
                "stpMode": ["CANCEL_TAKER"],
                "recvWindow": ["1500"],
                "timestamp": [str(EPOCH + 500)],
            },
        )

    def test_diagnostic_checks_book_until_write_but_accepts_later_reply(self):
        self.client.preflight()
        self.now += 1.75
        self.orders.append({})

        def delay(*args, **kwargs):
            self.now += 0.5

        self.http.request.side_effect = delay
        self.client.test_order(BUY)
        self.http.request.side_effect = None
        self.client.preflight()
        self.now += 1.75
        self.http.connect.side_effect = delay
        with self.assertRaises(MexcError):
            self.client.test_order(BUY)
        self.assertEqual(len(self.writes()), 1)
        self.assertFalse(self.client.post_attempted)

        # A later reply must still obey cancellation and the operation deadline.
        self.http.connect.side_effect = None
        api._recent.clear()
        self.client.preflight()
        self.http.request.side_effect = lambda *a, **kw: self.cancelled.set()
        with self.assertRaises(MexcError):
            self.client.test_order(BUY)
        self.assertEqual(len(self.writes()), 2)
        self.assertFalse(self.client.post_attempted)

    def test_diagnostic_rejection_or_timeout_never_submits_or_retries(self):
        for result in ([], order(), {"code": 0}, TimeoutError(self.entry.secret)):
            api._recent.clear()
            self.client.preflight()
            self.http.reset_mock()
            self.orders.append(result)
            with self.subTest(result=type(result)), self.assertRaises(MexcError) as caught:
                self.client.test_order(BUY)
            self.assertNotIn(self.entry.secret, str(caught.exception))
            with self.assertRaises(MexcError):
                self.client.submit(BUY)
            (call,) = self.http.request.call_args_list
            self.assertEqual(call.args[0], "POST")
            self.assertTrue(call.args[1].startswith("/api/v3/order/test?"))
            self.assertFalse(self.client.post_attempted)

    def test_diagnostic_checks_expiry_and_order_constraints_before_post(self):
        self.client.preflight()
        with self.assertRaises(TradingError):
            self.client.test_order(replace(SELL, price=D(".53")))
        with self.assertRaises(MexcError):
            self.client.submit(SELL)
        self.client.preflight()
        self.now += 2
        with self.assertRaises(MexcError):
            self.client.test_order(BUY)
        self.assertFalse(self.writes())

    def test_public_prices_only_use_current_rules_and_no_authorization(self):
        book = self.client.prices()
        self.assertEqual(book.at, int(self.now * 1000))
        self.assertEqual((book.bids[0][0], book.asks[0][0]), (D(".5499"), D(".5501")))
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

    def test_key_check_only_reads_trading_scopes_and_disarms_previous_preflight(self):
        with self.assertRaises(MexcError):
            Client(None, self.cancelled).check_key()
        self.http.request.assert_not_called()
        self.client.preflight()
        self.http.request.reset_mock()
        self.assertIsNone(self.client.check_key())
        with self.assertRaises(MexcError):
            self.client.validate(BUY)
        calls = self.http.request.call_args_list
        self.assertEqual(
            [(call.args[0], call.args[1].partition("?")[0]) for call in calls],
            [("GET", "/api/v3/time"), ("GET", "/api/v3/apiKeyInfo")],
        )
        self.assertTrue("&signature=" in self.http.request.call_args.args[1])
        self.cancelled.set()
        with self.assertRaises(MexcError):
            self.client.check_key()
        self.assertEqual(self.http.request.call_count, 2)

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
                self.client.check_key,
                self.client.preflight,
                lambda: self.client.query(BUY),
                lambda: self.client.cancel(BUY),
                lambda: self.client.fills(BUY, Report("MEXC123", D(10), True, "FILLED")),
            ):
                self.http.reset_mock()
                with self.subTest(change=patch_info), self.assertRaises(MexcError):
                    operation()
                self.assertEqual(self.http.request.call_count, 2)
                self.assertFalse(self.writes())

    def test_a_key_that_may_not_trade_the_pair_is_named_as_the_cause(self):
        with (
            patch.dict(self.data["selfSymbols"], data=["OTHER"]),
            self.assertRaisesRegex(MexcError, "key is not set to trade FIRO/USDT"),
        ):
            self.client.preflight()
        # A reply that reports a failure of its own keeps the general text.
        api._recent.clear()
        with (
            patch.dict(self.data["selfSymbols"], code=700002, data=[]),
            self.assertRaisesRegex(MexcError, "Unexpected MEXC trading response"),
        ):
            self.client.preflight()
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

    def test_rejected_first_ticket_does_not_set_or_tighten_daily_limits(self):
        self.check_rejected_pair("5")

    def test_ineligible_ask_rejects_preview_and_session_before_posting_bid(self):
        # The 5.445 USDT bid fits, but the 5.555 USDT ask already exceeds the cap.
        self.check_rejected_pair("5.5")

    def check_rejected_pair(self, maximum):
        self.row["maxQuoteAmount"] = maximum
        plan = self.range_plan()
        for previous in (None, replace(plan.limits, daily_usdt=D(150))):
            with self.subTest(previous=previous), TemporaryDirectory() as temp:
                profile = Path(temp)
                api._recent.clear()
                market = self.client.preflight()
                if previous:
                    live_limits.assess(profile, previous, market, (), market.fee, commit=True)
                with self.assertRaisesRegex(MexcError, "price or value"):
                    preview(plan, market, profile)
                api._recent.clear()
                session = Session(profile, self.entry, plan, self.cancelled, lambda _: None)
                with self.assertRaisesRegex(MexcError, "price or value"):
                    session.run()
                self.assertEqual(live_limits.saved(profile), previous)
                self.assertFalse(history(profile))
                self.assertFalse(self.writes())

    def test_preview_uses_the_price_limits_of_its_own_snapshot(self):
        plan = self.range_plan()
        self.row["maxQuoteAmount"] = "5.555"
        allowed = self.client.preflight()
        # A new last price raises the sell floor to 0.56, above the proposed ask.
        self.data["ticker/price"]["price"] = "0.70"
        restricted = self.client.preflight()
        reads = self.http.request.call_count
        self.assertIn("Two-sided range", preview(plan, allowed))
        with self.assertRaisesRegex(MexcError, "price or value"):
            preview(plan, restricted)
        self.assertEqual(self.http.request.call_count, reads)
        self.client.validate(BUY)  # Preview did not consume the preflight.

    def test_paced_preview_checks_a_viable_slice_instead_of_the_entire_clip(self):
        plan = replace(self.range_plan(), mode="Buyback", limit=D(".54"), minutes=60)
        self.row["maxQuoteAmount"] = "1.1"
        self.assertIn("Waiting", preview(plan, self.client.preflight()))
        self.row["maxQuoteAmount"] = "0.99"
        with self.assertRaisesRegex(MexcError, "price or value"):
            preview(plan, self.client.preflight())
        self.assertFalse(self.writes())

    def test_rejected_first_ticket_still_latches_a_saved_loss_stop(self):
        self.row["maxQuoteAmount"] = "5"
        plan = self.range_plan()
        profile = Path(self.enterContext(TemporaryDirectory()))
        # At 104 FIRO the fall from 0.60 to 0.5499 exceeds the 5 USDT stop.
        opening = replace(self.client.preflight(), bid=D(".60"), ask=D(".61"))
        live_limits.assess(profile, plan.limits, opening, (), opening.fee, commit=True)
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            Session(profile, self.entry, plan, self.cancelled, lambda _: None).run()
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            live_limits.assess(profile, plan.limits, opening, (), opening.fee)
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

    def test_cooldown_during_order_tls_blocks_dispatch_without_spending_weight_twice(self):
        self.client.preflight()
        before = len(api._recent)
        self.orders.append(order(BUY))
        self.http.connect.side_effect = lambda: api.defer_reads(60)
        with self.assertRaises(MexcError) as raised:
            self.client.submit(BUY)
        self.assertEqual(raised.exception.status, 429)
        self.http.connect.assert_called_once()
        self.assertFalse(self.client.post_attempted or self.writes())
        self.assertEqual(len(api._recent), before + 1)

    def test_private_key_throttle_during_tls_disarms_either_leg(self):
        for leg in ("buy", "sell"):
            with self.subTest(leg=leg), TemporaryDirectory() as td:
                self.http.reset_mock()
                self.cancelled.clear()
                api._recent.clear()
                self.data["openOrders"] = []
                with patch.object(api, "_retry_at", 0):
                    self._throttle_at_dispatch(Path(td), leg)

    def _throttle_at_dispatch(self, profile, leg):
        release = Event()
        worker = MagicMock()

        def open_connection(remaining):
            return worker if current_thread().name == "mexc-private" else self.http

        def private_response():
            _, path = worker.request.call_args.args
            route = path.partition("?")[0].removeprefix("/api/v3/")
            response = worker.getresponse.return_value.__enter__.return_value
            if route == "userDataStream":
                self.assertTrue(release.wait(3))
                response.status = 429
                response.getheader.return_value = "60"
            else:
                response.status, response.length = 200, 0
                response.read.return_value = json.dumps(self.data[route]).encode()
            return worker.getresponse.return_value

        def handshake():
            ticket = outstanding(profile)[-1]
            if ticket.side == leg:
                release.set()
                self.assertTrue(self.cancelled.wait(3))
            else:
                row = order(ticket)
                self.orders.extend([row, row])
                self.data["openOrders"].append(row)

        worker.getresponse.side_effect = private_response
        self.http.connect.side_effect = handshake
        events = []
        plan = replace(self.range_plan(), private_updates=True)
        session = Session(profile, self.entry, plan, self.cancelled, events.append)
        with patch.object(api, "_open", open_connection), self.assertRaises(TradingError) as failure:
            session.run()
        # The bid was never sent, so cleanup leaves nothing that may still be live.
        warning = "Every tracked order was verified closed" if leg == "buy" else "MEXC requests paused"
        self.assertIn(warning, str(failure.exception))
        self.assertTrue(any("Check MEXC directly" in event for event in events))
        self.assertFalse(any("Continuing with REST" in event for event in events))
        self.assertTrue(release.is_set())
        self.assertGreater(api._retry_at, api.time.monotonic())
        # The throttle blocks cancellation of a previously dispatched bid.
        expected = [] if leg == "buy" else ["buy"]
        self.assertEqual([t.side for t in outstanding(profile)], expected)
        self.assertEqual([c.args[0] for c in self.writes()], ["POST"] * len(expected))

    def test_cooldown_inside_order_write_preserves_uncertain_order(self):
        wrote = Event()

        def write(method, path, **kwargs):
            if method == "POST":
                api.defer_reads(60)
                self.http.remaining()  # The socket rechecks this before every sendall.
                wrote.set()

        self.http.request.side_effect = write
        with TemporaryDirectory() as td:
            profile = Path(td)
            session = Session(profile, self.entry, self.range_plan(), self.cancelled, lambda _: None)
            with self.assertRaisesRegex(TradingError, "may still be live"):
                session.run()
            self.assertFalse(wrote.is_set())
            self.assertEqual(len(outstanding(profile)), 1)
            self.assertEqual(len(self.writes()), 1)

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

    def test_query_preserves_aggregate_quote_and_rejects_inconsistent_totals(self):
        executed = order(status="FILLED", executedQty="10")
        for name in ("cumulativeQuoteQty", "cummulativeQuoteQty"):
            self.orders.append({**executed, name: "5.4"})
            self.assertEqual(self.client.query(BUY).quote, D("5.4"))
        for row in (
            dict(executed, cumulativeQuoteQty="-1"),
            dict(executed, cumulativeQuoteQty=None),
            dict(executed, cumulativeQuoteQty="5.4", cummulativeQuoteQty="5.0"),
            dict(executed, cumulativeQuoteQty="0"),
            order(cumulativeQuoteQty="1"),
        ):
            self.orders.append(row)
            with self.assertRaises(MexcError):
                self.client.query(BUY)

    def test_fill_lookup_by_order_preserves_execution_price_and_fee_currency(self):
        report = Report("MEXC123", D(4), False, "PARTIALLY_FILLED")
        self.data["myTrades"] = [
            trade(price="0.53", quoteQty="1.06", commissionAsset="FIRO"),
            trade(id=321, clientOrderId=None, isMaker=True, commissionAsset="MX"),
        ]
        self.assertEqual(
            self.client.fills(BUY, report),
            (
                Fill("fill1", EPOCH, D(".53"), D(2), D("1.06"), D(".001"), "FIRO", False),
                Fill("321", EPOCH, D(".54"), D(2), D("1.08"), D(".001"), "MX", True),
            ),
        )
        self.assertEqual([w for _, w in api._recent], [1, 1, 10])
        self.assertFalse(self.writes())
        call = self.http.request.call_args
        self.assertEqual(call.kwargs["headers"]["X-MEXC-APIKEY"], self.entry.key)
        self.assertNotIn(self.entry.secret, str(call))
        route, query = call.args[1].split("?")
        self.assertEqual(route, "/api/v3/myTrades")
        message, signature = query.split("&signature=")
        self.assertEqual(
            signature, hmac.digest(self.entry.secret.encode(), message.encode(), "sha256").hex()
        )
        self.assertEqual(
            parse_qs(message),
            {
                "symbol": ["FIROUSDT"],
                "orderId": [report.order_id],
                "limit": ["1000"],
                "recvWindow": ["5000"],
                "timestamp": [str(EPOCH)],
            },
        )

    def test_invalid_dates_never_raise_the_durable_quantity_on_a_damaged_page(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key, server_ms=EPOCH)
        closed = Report("MEXC123", D(2), True, "PARTIALLY_CANCELED")
        reconcile(profile, BUY, closed)
        for stamp in (EPOCH // 1000, EPOCH - 2_001, EPOCH + 2_001):
            with self.subTest(stamp=stamp):
                api._recent.clear()
                self.data["myTrades"] = [trade(), trade(id="bad", time=stamp)]
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    resolve(profile, self.entry, "MEXC", cancel=False)
                self.assertEqual(last_report(profile, BUY).filled, 2)
                self.assertTrue(last_report(profile, BUY).terminal)
        api._recent.clear()
        self.data["myTrades"] = [trade()]
        resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_mismatched_fills_and_ambiguous_history_are_not_returned(self):
        report = Report("MEXC123", D(2), True, "PARTIALLY_CANCELED")
        for changes in (
            {"symbol": "OTHER"},
            {"orderId": "different"},
            {"clientOrderId": "other"},
            {"isBuyer": True},
            {"isBuyer": 0},
            {"isMaker": False},
            {"isMaker": 1},
            {"isSelfTrade": True},
            {"isSelfTrade": 0},
            {"isSelfTrade": "false"},
            {"time": 0},
            {"id": " "},
            {"id": False},
            {"commissionAsset": "MX\n"},
            {"commission": "-1"},
            {"price": "0.55"},
            {"quoteQty": 0},
            {"qty": "3"},
            {"id": self.entry.key},
            {"id": "id_" + self.entry.secret},
        ):
            api._recent.clear()
            self.data["myTrades"] = [trade(SELL, **changes)]
            with self.subTest(field=next(iter(changes))), self.assertRaises(MexcError) as caught:
                self.client.fills(SELL, report)
            self.assertNotIn(self.entry.secret, str(caught.exception))
            self.assertNotIn(self.entry.key, str(caught.exception))
        valid = trade(SELL)
        for rows in (
            [],
            {},
            [valid, valid],
            [valid, trade(SELL, commission="0")],
            [trade(SELL, id=i) for i in range(1, 1002)],
            [{k: v for k, v in valid.items() if k != "commission"}],
        ):
            api._recent.clear()
            self.data["myTrades"] = rows
            with self.assertRaises(MexcError):
                self.client.fills(SELL, report)
        self.assertFalse(self.writes())

    def test_damaged_trade_history_retains_distinct_fills_and_forces_a_fresh_lookup(self):
        first, second = trade(), trade(id="fill2")
        for rows, conflicting_identity in (
            ([first, second, second], False),
            ([first, trade(qty="4", quoteQty="2.16")], True),
            ([trade(qty="4", quoteQty="2.16"), first], True),
            ([first, second, {}], False),
            ([first, first, second], False),
            ([first, trade(id="other", orderId="unrelated"), second], False),
            ([first, trade(id="oversized", qty="11", quoteQty="5.94"), second], False),
            ([first, second, *([{}] * 999)], False),
        ):
            with self.subTest(length=len(rows), sample=rows[:3]), TemporaryDirectory() as folder:
                api._recent.clear()
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                prior = Report("MEXC123", D(2), True, "PARTIALLY_CANCELED", D("1.08"))
                reconcile(profile, BUY, prior)
                self.data["myTrades"] = rows
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=False)
                bound = Report("MEXC123", D(4), False, "Check status", D("2.16"))
                self.assertEqual(last_report(profile, BUY), bound)
                self.assertNotIn("USDT gross", history(profile))

                # Restart with a stale report and only the first trade. A shorter
                # history alone must not be able to clear the larger observation.
                stale = order(status="PARTIALLY_CANCELED", executedQty="2")
                self.orders.append(stale)
                self.data["myTrades"] = [first]
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=False)
                self.assertFalse(self.orders)
                self.assertEqual(last_report(profile, BUY), bound)
                self.orders.append(dict(stale, executedQty="4", cumulativeQuoteQty="2.16"))
                self.data["myTrades"] = [first, second]
                if conflicting_identity:
                    # Reusing fill1 for different executions remains unresolved
                    # even after a later response omits the contradiction.
                    with self.assertRaisesRegex(TradingError, "Unresolved"):
                        resolve(profile, self.entry, "MEXC", cancel=False)
                    self.assertEqual(outstanding(profile), (BUY,))
                    self.assertEqual(
                        last_report(profile, BUY),
                        Report("MEXC123", D(6), False, "Check status", D("3.24")),
                    )
                    self.assertNotIn("USDT gross", history(profile))
                    self.assertFalse(can_verify(profile, BUY))
                else:
                    resolve(profile, self.entry, "MEXC", cancel=False)
                    self.assertFalse(outstanding(profile))
                    self.assertIn("2.16 USDT gross", history(profile))
                self.assertFalse(self.writes())

    def range_plan(self):
        return Plan(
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

    def test_first_armed_preflight_must_not_regress_from_the_preview(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        depth = self.data["depth"]
        depth["lastUpdateId"] = 102
        preview = self.client.preflight()
        for seq in (101, 102):
            api._recent.clear()
            depth["lastUpdateId"] = seq
            depth["bids"][0][1] = "90"
            lines = []
            session = Session(
                profile,
                self.entry,
                self.range_plan(),
                self.cancelled,
                lines.append,
                preview_ms=preview.server_ms,
                preview_depth=self.client.last_depth,
            )
            with self.subTest(seq=seq):
                if seq < 102:
                    # An older book pauses the session. Nothing is priced from it. The wait
                    # ends here as a stop request would end it.
                    with patch.object(self.cancelled, "wait", return_value=True):
                        self.assertIn("Session ended.", session.run())
                    self.assertTrue(lines[-1].startswith("Paused. MEXC gave no usable answer."))
                else:
                    with self.assertRaisesRegex(MexcError, "MEXC depth"):
                        session.run()
            self.assertFalse(self.writes() or outstanding(profile))

    def test_regressing_second_preflight_cancels_bid_without_posting_ask(self):
        # An older book before the ask pauses the session once the bid is verified closed.
        # The wait ends here as a stop request would end it.
        with patch.object(self.cancelled, "wait", return_value=True):
            self.check_second_preflight_rejected(self.data["depth"], "lastUpdateId", 101, None)

    def test_changed_quote_limit_after_bid_is_rechecked_before_posting_ask(self):
        self.check_second_preflight_rejected(self.row, "maxQuoteAmount", "5.5", "price or value")

    def check_second_preflight_rejected(self, target, field, value, error):
        profile = Path(self.enterContext(TemporaryDirectory()))
        self.data["depth"]["lastUpdateId"] = 102

        def exchange(method, path, **kwargs):
            if method == "POST":
                (bid,) = outstanding(profile)
                row = order(bid)
                self.orders.extend((row, row, row, {}, dict(row, status="CANCELED")))
                self.data["openOrders"] = [row]
                target[field] = value

        self.http.request.side_effect = exchange
        lines = []
        session = Session(profile, self.entry, self.range_plan(), self.cancelled, lines.append)
        if error:
            with self.assertRaisesRegex(MexcError, error):
                session.run()
        else:
            self.assertIn("Session ended.", session.run())
            self.assertTrue(lines[-1].startswith("Paused. MEXC gave no usable answer."))
        self.assertEqual([call.args[0] for call in self.writes()], ["POST", "DELETE"])
        self.assertFalse(self.orders)
        self.assertFalse(outstanding(profile))

    def test_depth_repeats_compare_raw_levels_across_price_and_account_checks(self):
        depth = self.data["depth"]
        depth["lastUpdateId"] = 102
        bid = replace(BUY, price=D(".5499"), maker=True)
        self.client.preflight()
        # The same snapshot can produce a different external book.
        self.now += 1
        self.assertEqual(self.client.prices((bid,)).bids[0][1], D(90))
        depth["bids"][0][1] = "90"
        with self.assertRaisesRegex(MexcError, "MEXC depth"):
            self.client.preflight()
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        api._recent.clear()
        depth["lastUpdateId"] = 103
        self.client.prices()
        depth["lastUpdateId"] = 102
        with self.assertRaisesRegex(MexcError, "MEXC depth"):
            self.client.preflight()
        self.assertFalse(self.writes())

    def test_next_preflight_has_its_own_submission_attempt_flag(self):
        self.client.preflight()
        self.orders.extend((order(), order(status="CANCELED")))
        self.client.submit(BUY)
        self.assertTrue(self.client.post_attempted)
        api._recent.clear()
        self.client.preflight()
        self.cancelled.set()
        with self.assertRaises(MexcError):
            self.client.submit(BUY)
        self.assertFalse(self.client.post_attempted)
        self.assertEqual(len(self.writes()), 1)

    def test_range_check_strips_both_orders_and_cannot_arm_another_submission(self):
        bid = replace(BUY, price=D(".5499"), maker=True)
        ask = replace(SELL, price=D(".5501"))
        pair = (bid, ask)
        buy, sell = order(bid, orderId="bid"), order(ask, orderId="ask")
        self.data["openOrders"] = [sell, buy]
        before = self.data["depth"]
        market = self.client.preflight(resting=pair)
        self.assertEqual(market.bid_qty, D(before["bids"][0][1]) - bid.qty)
        self.assertEqual(market.ask_qty, D(before["asks"][0][1]) - ask.qty)
        self.assertEqual(market.depth.bids[0], (market.bid, market.bid_qty))
        self.assertEqual(market.depth.asks[0], (market.ask, market.ask_qty))
        self.assertEqual(market.depth.valid_until, int(self.now * 1000) + 2000)
        with self.assertRaises(MexcError):
            self.client.submit(ask)
        for rows in (
            [buy],
            [sell, sell],
            [buy, sell, sell],
            [sell, dict(buy, orderId="bid", origQty="11")],
        ):
            api._recent.clear()
            self.data["openOrders"] = rows
            with self.assertRaises(MexcError):
                self.client.preflight(resting=pair)
        api._recent.clear()
        self.data["openOrders"] = [sell, buy]
        self.row["maxQuoteAmount"] = "1"
        with self.assertRaisesRegex(MexcError, "price or value"):
            self.client.preflight(resting=pair)
        self.assertFalse(self.writes())

    def test_rejected_range_keeps_the_external_bid_and_preflight_totals(self):
        bid = replace(BUY, price=D(".5499"), maker=True)
        self.data["openOrders"] = [order(bid)]
        self.data["depth"]["bids"] = [["0.5499", "8"], ["0.44", "100"]]
        with self.assertRaises(BookRejected) as rejected:
            self.client.preflight(allow=bid, bounds=(D(".50"), D(".60")))
        self.assertEqual(rejected.exception.bid, D(".44"))
        self.assertEqual(rejected.exception.totals, (D(104), D(93)))
        self.assertFalse(self.writes())

    def test_resting_check_rejects_changed_ids_and_preserves_racing_fills(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        bid = replace(BUY, maker=True)
        reserve(profile, bid, self.entry.key)
        reconcile(profile, bid, Report("bid", D(0), False, "NEW"))
        reserve(profile, SELL, self.entry.key, bid)
        reconcile(profile, SELL, Report("ask", D(0), False, "NEW"))
        self.data["openOrders"] = [order(bid, orderId="bid"), order(SELL, orderId="changed")]
        with self.assertRaises(TradingError):
            client.preflight(resting=(bid, SELL))
        self.data["openOrders"][1] = order(
            SELL, orderId="ask", status="PARTIALLY_FILLED", executedQty="1"
        )
        with self.assertRaisesRegex(MexcError, "partly filled"):
            client.preflight(resting=(bid, SELL))
        self.assertEqual(last_report(profile, SELL).filled, D(1))
        self.assertFalse(can_verify(profile, SELL))
        self.assertFalse(self.writes())

    def test_missing_quote_requires_an_otherwise_exact_open_list(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        bid = replace(BUY, maker=True)
        reserve(profile, bid, self.entry.key)
        reconcile(profile, bid, Report("bid", D(0), False, "NEW"))
        reserve(profile, SELL, self.entry.key, bid)
        reconcile(profile, SELL, Report("ask", D(0), False, "NEW"))
        row = order(bid, orderId="bid")
        for rows in (
            [row, row],
            [dict(row, clientOrderId="other")],
            [None],
            [dict(row, status="FILLED")],
        ):
            api._recent.clear()
            self.data["openOrders"] = rows
            with self.subTest(rows=rows), self.assertRaises(MexcError):
                client.preflight(resting=(bid, SELL))
        self.data["openOrders"] = [row]
        with self.assertRaises(MissingOrders) as missing:
            client.preflight(resting=(bid, SELL))
        self.assertEqual(missing.exception.tickets, (SELL,))
        with self.assertRaises(MexcError):
            client.submit(SELL)
        self.assertFalse(self.writes())

    def test_full_bid_disappearing_before_ask_replans_on_captured_book(self):
        self.data.update(
            json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        )
        server = self.data["time"]["serverTime"] = self.data["depth"]["timestamp"]
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = replace(self.range_plan(), fixed_size=True, total=D(20), width=D(60))
        posted = []

        def exchange(method, path, **kwargs):
            if method == "POST":
                (ticket,) = outstanding(profile)
                posted.append(ticket)
                self.assertEqual((ticket.side, ticket.qty, ticket.price), ("buy", 10, D(".5777")))
                row = order(ticket, orderId=f"bid{len(posted)}")
                # The bid is live at submission, absent from openOrders and fully filled at cleanup.
                self.orders.extend((row, row, dict(row, status="FILLED", executedQty="10")))
            elif path.startswith("/api/v3/myTrades?"):
                n = len(posted)
                self.data["myTrades"] = [
                    trade(
                        posted[-1],
                        orderId=f"bid{n}",
                        id=f"fill{n}",
                        qty="10",
                        quoteQty="5.777",
                        commission="0",
                        time=server,
                    )
                ]
                base, cash = self.data["account"]["balances"]
                base["free"] = str(100 + 10 * n)
                cash["free"] = str(90 - D("5.777") * n)

        def advance(seconds):
            self.now += seconds

        self.http.request.side_effect = exchange
        session = Session(profile, self.entry, plan, self.cancelled, lambda _: None)
        with (
            patch("firomm.trading.time", mexc_trade.time),
            patch.object(api, "time", mexc_trade.time),
            patch.object(self.cancelled, "wait", side_effect=advance),
        ):
            session.run()
        self.assertEqual(session.filled, {"buy": 20, "sell": 0})
        self.assertEqual(len(self.writes()), 2)
        self.assertFalse(outstanding(profile))

    def test_inconsistent_pair_snapshot_keeps_each_identifiable_partial(self):
        bid = replace(BUY, maker=True)
        buy = order(bid, orderId="bid", status="PARTIALLY_FILLED", executedQty="1")
        disputed = dict(buy, status="INVALID")
        sell = order(SELL, orderId="ask", status="PARTIALLY_FILLED", executedQty="1")
        for rows in (
            [buy, sell],
            [sell],
            [None, sell],
            [disputed, sell],
            [dict(buy, orderId="changed"), sell],
            [buy, sell, order()],
            [sell, sell],
        ):
            with self.subTest(rows=rows), TemporaryDirectory() as td:
                api._recent.clear()
                profile = Path(td)
                client = Client(self.entry, self.cancelled, profile)
                reserve(profile, bid, self.entry.key)
                reconcile(profile, bid, Report("bid", D(0), False, "NEW"))
                reserve(profile, SELL, self.entry.key, bid)
                reconcile(profile, SELL, Report("ask", D(0), False, "NEW"))
                self.data["openOrders"] = rows
                with self.assertRaises((MexcError, TradingError)):
                    client.preflight(resting=(bid, SELL))
                self.assertFalse(can_verify(profile, SELL))
                self.assertEqual(last_report(profile, SELL).filled, 1)
                self.assertEqual(last_report(profile, bid).filled, int(buy in rows or disputed in rows))
                if disputed in rows:
                    self.assertEqual(last_report(profile, bid).status, "Check status")
                    self.assertFalse(can_verify(profile, bid))
        self.assertFalse(self.writes())

    def test_range_session_replans_after_partial_between_status_and_open_orders(self):
        for side, conflict in (("buy", None), ("sell", None), ("buy", "changed"), ("sell", "missing")):
            with self.subTest(side=side, conflict=conflict), TemporaryDirectory() as td:
                self.check_snapshot_fill(Path(td), side, conflict)

    def check_snapshot_fill(self, profile, side, conflict):
        self.orders.clear()
        api._recent.clear()
        posted = {}
        working = {}
        polled = {}
        events = []

        def advance(seconds):
            self.now += seconds
            return False

        def exchange(method, path, **kwargs):
            route, _, query = path.partition("?")
            params = parse_qs(query)
            if method == "POST":
                ticket = outstanding(profile)[-1]
                oid = f"id{len(posted)}"
                posted[oid] = ticket
                working[oid] = order(ticket, orderId=oid)
                self.orders.extend((working[oid], working[oid]))
                events.append("post")
            elif method == "DELETE":
                row = working.pop(params["orderId"][0])
                canceled = "PARTIALLY_CANCELED" if row["executedQty"] != "0" else "CANCELED"
                self.orders.extend(({}, dict(row, status=canceled)))
                events.append("cancel")
            elif route == "/api/v3/order" and not self.orders:
                cid = params["origClientOrderId"][0]
                row = next(r for r in working.values() if r["clientOrderId"] == cid)
                self.orders.append(row)
                polled[row["side"]] = row["status"]
            elif route == "/api/v3/openOrders":
                rows = list(working.values())
                if len(posted) == len(rows) == 2:
                    # Both status reads returned NEW. Only the later snapshot saw the fill.
                    self.assertEqual(polled, {"BUY": "NEW", "SELL": "NEW"})
                    i = 0 if side == "buy" else 1
                    rows[i].update(status="PARTIALLY_FILLED", executedQty="2")
                    if conflict == "missing":
                        rows.pop(1 - i)
                    elif conflict == "changed":
                        rows[1 - i] = dict(rows[1 - i], orderId="other")
                self.data["openOrders"] = rows
            elif route == "/api/v3/myTrades":
                oid = params["orderId"][0]
                ticket = posted[oid]
                self.data["myTrades"] = [trade(ticket, orderId=oid)]
                sign = 1 if side == "buy" else -1
                base, cash = self.data["account"]["balances"]
                base["free"] = str(100 + sign * 2)
                cash["free"] = str(90 - sign * 2 * ticket.price - D(".001"))
                events.append("settle")

        self.http.request.side_effect = exchange
        session = Session(profile, self.entry, self.range_plan(), self.cancelled, lambda _: None)
        with (
            patch("firomm.trading.time", mexc_trade.time),
            patch.object(api, "time", mexc_trade.time),
            patch.object(self.cancelled, "wait", side_effect=advance),
            patch.dict(self.data, account=deepcopy(self.data["account"])),
        ):
            if conflict == "missing":
                with self.assertRaisesRegex(TradingError, "without a verified full fill"):
                    session.run()
            elif conflict == "changed":
                with self.assertRaisesRegex(TradingError, "Inconsistent order"):
                    session.run()
            else:
                session.run()
                replacements = {t.side: t.qty for t in list(posted.values())[2:]}
                expected = {"buy": 10, "sell": 10}
                expected[side] = 8
                self.assertEqual(replacements, expected)
        cycle = ["post", "post", "cancel", "cancel"]
        self.assertEqual(events, cycle + ["settle"] + ([] if conflict else cycle))
        self.assertEqual(session.filled[side], 2)
        self.assertEqual(history(profile).count("fees 0.001 USDT"), 1)
        self.assertFalse(outstanding(profile))

    def test_newer_bid_fill_prevents_ask_even_when_account_totals_are_unchanged(self):
        profile = Path(self.enterContext(TemporaryDirectory()))

        def exchange(method, path, **kwargs):
            if method == "POST":
                (ticket,) = outstanding(profile)
                row = order(ticket)
                # The POST and lookup see no fills. During preflight of the
                # ask the balance response precedes a fill seen by openOrders.
                self.orders.extend((row, row, TimeoutError()))
                self.data["openOrders"] = [
                    dict(
                        row,
                        status="PARTIALLY_FILLED",
                        executedQty="0.5",
                        cumulativeQuoteQty=str(ticket.price * D("0.5")),
                    )
                ]

        self.http.request.side_effect = exchange
        session = Session(profile, self.entry, self.range_plan(), self.cancelled, lambda _: None)
        # Even when the cleanup query times out, preserve the observed partial.
        with self.assertRaises(TradingError):
            session.run()
        (bid,) = outstanding(profile)
        self.assertEqual(bid.side, "buy")
        self.assertEqual(last_report(profile, bid).filled, D("0.5"))
        self.assertFalse(can_verify(profile, bid))
        self.assertEqual([c.args[0] for c in self.writes()], ["POST"])

    def test_range_session_cancels_both_legs_before_settling_late_fills(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = self.range_plan()
        tickets = {}

        def exchange(method, path, **kwargs):
            route, _, query = path.partition("?")
            if method == "POST":
                ticket = outstanding(profile)[-1]
                params = parse_qs(query)
                self.assertEqual(params["newClientOrderId"], [ticket.client_id])
                self.assertEqual(params["side"], [ticket.side.upper()])
                tickets[ticket.side] = ticket
                row = order(ticket, orderId=ticket.side)
                self.orders.extend((row, row))
                self.data["openOrders"].append(row)
            elif route == "/api/v3/myTrades":
                self.assertEqual(
                    [c.args[0] for c in self.writes()], ["POST", "POST", "DELETE", "DELETE"]
                )
                side = parse_qs(query)["orderId"][0]
                row = trade(tickets[side], orderId=side, id="fill_" + side, isSelfTrade=None)
                if side == "sell":
                    del row["isSelfTrade"]
                self.data["myTrades"] = [row]

        def stop_after_pair(_):
            if len(tickets) == 2 and not self.cancelled.is_set():
                self.cancelled.set()
                for side, ticket in tickets.items():
                    row = order(ticket, orderId=side)
                    final = dict(
                        row,
                        status="PARTIALLY_CANCELED",
                        executedQty="2",
                        cumulativeQuoteQty=str(ticket.price * 2),
                    )
                    self.orders.extend((row, {}, final))

        self.http.request.side_effect = exchange
        session = Session(profile, self.entry, plan, self.cancelled, stop_after_pair, preview_ms=EPOCH)
        session.run()
        writes = self.writes()
        self.assertEqual([c.args[0] for c in writes], ["POST", "POST", "DELETE", "DELETE"])
        self.assertCountEqual(
            [parse_qs(c.args[1].partition("?")[2])["orderId"][0] for c in writes[2:]],
            ["buy", "sell"],
        )
        self.assertEqual(sum(weight for _, weight in api._recent), 194)
        self.assertEqual(session.filled, {"buy": D(2), "sell": D(2)})
        self.assertFalse(outstanding(profile))
        self.assertEqual(history(profile).count("fees 0.001 USDT"), 2)

        # The next preflight must match two fills at 0.5445 and 0.5555, less both fees.
        api._recent.clear()
        self.data["openOrders"].clear()
        self.data["account"]["balances"][1]["free"] = "90.020"
        market = Client(self.entry, Event()).preflight()
        exposure = live_limits.assess(profile, plan.limits, market, (), D(".001"))
        self.assertEqual((exposure.firo, exposure.usdt, exposure.used), (104, D("93.020"), D("2.20")))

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

    def test_a_create_reply_of_another_type_is_refused_once_its_id_is_saved(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        client.preflight()
        reserve(profile, SELL, self.entry.key)
        # The lookup that would follow echoes the type that was sent. It is never asked.
        self.orders.extend([order(SELL, type="LIMIT"), order(SELL)])
        with self.assertRaisesRegex(MexcError, "does not match the submitted ticket"):
            client.submit(SELL)
        self.assertEqual(len(self.orders), 1)
        self.assertEqual(last_report(profile, SELL), Report("MEXC123", D(0), False, "Unknown"))

    def test_a_create_reply_of_another_type_keeps_the_fill_it_reports(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        client.preflight()
        reserve(profile, SELL, self.entry.key)
        self.orders.append(order(SELL, type="LIMIT", status="PARTIALLY_FILLED", executedQty="2"))
        with self.assertRaisesRegex(MexcError, "does not match the submitted ticket"):
            client.submit(SELL)
        # The ID and the fill were saved before the type was refused.
        self.assertEqual(last_report(profile, SELL), Report("MEXC123", D(2), False, "PARTIALLY_FILLED"))

    def test_cancel_accepts_another_type_in_every_reply_for_a_maker_only_order(self):
        # The reply to DELETE can repeat the order, so all three replies echo LIMIT here.
        echo = order(SELL, type="LIMIT")
        self.orders.extend([echo, dict(echo, status="CANCELED"), dict(echo, status="CANCELED")])
        self.assertEqual(self.client.cancel(SELL), Report("MEXC123", D(0), True, "CANCELED"))
        self.assertEqual([call.args[0] for call in self.writes()], ["DELETE"])

    def test_a_status_check_and_the_open_orders_check_still_refuse_another_type(self):
        # Only a cancellation goes by identity alone. An order of another type is not the
        # maker-only order that was confirmed.
        resting = replace(BUY, maker=True)
        echo = order(resting, type="LIMIT")
        self.orders.append(echo)
        with self.assertRaisesRegex(MexcError, "does not match the submitted ticket"):
            self.client.query(resting)
        self.data["openOrders"] = [echo]
        with self.assertRaisesRegex(MexcError, "Resolve all other FIRO/USDT orders on MEXC"):
            self.client.preflight(allow=resting)
        self.assertFalse(self.writes())

    def test_manual_status_poll_leaves_capacity_for_both_cancellations(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        reconcile(profile, BUY, Report("bid", D(0), False, "NEW"))
        reserve(profile, SELL, self.entry.key, BUY)
        reconcile(profile, SELL, Report("ask", D(0), False, "NEW"))
        api._budget(186)  # exactly two cancel and verify operations remain
        with self.assertRaisesRegex(TradingError, "capacity"):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.http.request.assert_not_called()
        for ticket, name in ((BUY, "bid"), (SELL, "ask")):
            before = order(ticket, orderId=name)
            self.orders.extend((before, {}, dict(before, status="CANCELED")))
        resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertEqual([c.args[0] for c in self.writes()], ["DELETE", "DELETE"])
        self.assertFalse(outstanding(profile))

    def test_cancel_ack_fill_is_a_durable_lower_bound_until_confirmed(self):
        ack = order(
            origClientOrderId=BUY.client_id,
            clientOrderId="cancel1",
            status="PARTIALLY_CANCELED",
            executedQty="2",
            cumulativeQuoteQty="1.08",
        )
        for before, final in (
            (order(), TimeoutError()),
            (order(), order(status="CANCELED")),
            (order(), dict(ack, cumulativeQuoteQty="1.07")),
            # The initial quote error still permits a verified cancellation.
            (order(status="PARTIALLY_FILLED", executedQty="1", cumulativeQuoteQty="bad"), None),
        ):
            with self.subTest(final=final), TemporaryDirectory() as folder:
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                self.orders.extend((before, ack))
                if final is not None:
                    self.orders.append(final)
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=True)
                self.assertEqual([c.args[0] for c in self.writes()], ["DELETE"])
                self.assertFalse(can_verify(profile, BUY))
                observed = last_report(profile, BUY)
                self.assertEqual(
                    (observed.filled, observed.quote, observed.terminal), (2, D("1.08"), False)
                )
                self.orders.append(ack)
                self.data["myTrades"] = [trade()]
                resolve(profile, self.entry, "MEXC", cancel=False)
                self.assertFalse(outstanding(profile))
                self.assertIn("1.08 USDT gross", history(profile))

    def test_cancel_ack_without_status_can_identify_the_original_client_order(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        ack = order(origClientOrderId=BUY.client_id, clientOrderId="cancel1", executedQty="2")
        del ack["status"]
        self.orders.extend((order(), ack, order(status="CANCELED")))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertEqual(last_report(profile, BUY).filled, 2)
        self.assertFalse(can_verify(profile, BUY))

    def test_stale_positive_gross_cannot_erase_a_larger_cancel_fill(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        before = order(status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty="1.08")
        ack = dict(before, status="PARTIALLY_CANCELED", executedQty="4")
        self.orders.extend((before, ack))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertEqual(last_report(profile, BUY), Report("MEXC123", D(4), False, "Check status"))
        self.orders.append(dict(before, status="PARTIALLY_CANCELED"))
        self.data["myTrades"] = [trade()]
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, D(4))
        self.orders.append(dict(ack, cumulativeQuoteQty="2.16"))
        self.data["myTrades"].append(trade(id="fill2"))
        resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_conflicting_cancel_ack_cannot_attribute_a_fill_to_this_ticket(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        self.orders.extend((order(), order(orderId="other", status="CANCELED", executedQty="2")))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertEqual(last_report(profile, BUY), Report("MEXC123", D(0), False, "NEW"))
        self.assertEqual([c.args[0] for c in self.writes()], ["DELETE"])

    def test_submit_rejects_lookup_below_acknowledged_quantity_without_journal(self):
        self.client.preflight()
        self.orders.extend(
            (
                order(status="PARTIALLY_FILLED", executedQty="4"),
                order(status="PARTIALLY_FILLED", executedQty="2"),
            )
        )
        with self.assertRaisesRegex(MexcError, "lost reported fills"):
            self.client.submit(BUY)

    def test_cancel_stores_partial_before_delete_and_rejects_changed_quote(self):
        for failure in (
            TimeoutError(),
            order(status="PARTIALLY_CANCELED", executedQty="2", cumulativeQuoteQty="1.04"),
        ):
            with self.subTest(failure=type(failure)), TemporaryDirectory() as folder:
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                partial = order(status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty="1.08")
                self.orders.extend((partial, {}, failure))
                self.data["myTrades"] = [trade(price="0.52", quoteQty="1.04")]
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=True)
                self.assertEqual([c.args[0] for c in self.writes()], ["DELETE"])
                self.assertFalse(can_verify(profile, BUY))
                self.assertEqual(
                    last_report(profile, BUY),
                    Report("MEXC123", D(2), False, "PARTIALLY_FILLED", D("1.08")),
                )
                self.orders.append(dict(partial, status="PARTIALLY_CANCELED"))
                self.data["myTrades"] = [trade()]
                resolve(profile, self.entry, "MEXC", cancel=False)
                self.assertFalse(outstanding(profile))
                self.assertIn("1.08 USDT gross", history(profile))

    def test_cancel_cannot_use_the_other_sides_order_id_after_a_lost_ack(self):
        for response in (
            order(SELL),
            order(SELL, status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty="bad"),
            order(SELL, status="NEW", executedQty="2"),
        ):
            with self.subTest(response=response), TemporaryDirectory() as folder:
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                prior = Report("MEXC123", D(0), False, "NEW")
                reconcile(profile, BUY, prior)
                reserve(profile, SELL, self.entry.key, allow=BUY)
                # The lookup matches the sell terms but reuses the buy's exchange ID.
                self.http.reset_mock()
                self.orders.append(response)
                with self.assertRaisesRegex(TradingError, "already belongs"):
                    Client(self.entry, self.cancelled, profile).cancel(SELL)
                self.assertFalse(self.writes())
                self.assertEqual(last_report(profile, BUY), prior)
                self.assertIsNone(last_report(profile, SELL))

    def test_cancel_pending_identifies_only_the_side_with_no_request(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        reconcile(profile, BUY, Report("MEXC123", D(0), False, "NEW"))
        reserve(profile, SELL, self.entry.key, allow=BUY)
        reconcile(profile, SELL, Report("MEXC456", D(0), False, "NEW"))
        self.orders.extend(
            (order(status="NEW", executedQty="2"), TimeoutError(), order(SELL, orderId="wrong"))
        )
        with self.assertRaises(TradingError) as caught:
            resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertIn("No cancellation request was sent for the sell.", str(caught.exception))
        self.assertIn("check the exchange directly", str(caught.exception))
        (request,) = self.writes()
        self.assertIn("orderId=MEXC123&", request.args[1])
        self.assertEqual(outstanding(profile), (BUY, SELL))

    def test_quote_errors_keep_hold_without_preventing_cancellation(self):
        for quote in (None, "0", "bad", "1.04"):
            with self.subTest(quote=quote), TemporaryDirectory() as folder:
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                if quote == "1.04":
                    reconcile(
                        profile, BUY, Report("MEXC123", D(2), False, "PARTIALLY_FILLED", D("1.08"))
                    )
                self.orders.extend(
                    (order(status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty=quote), {})
                )
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=True)
                (call,) = self.writes()
                self.assertEqual(call.args[0], "DELETE")
                self.assertIn("orderId=MEXC123&", call.args[1])
                self.assertEqual(last_report(profile, BUY).filled, D(2))
                self.assertFalse(can_verify(profile, BUY))

    def test_fill_evidence_without_a_quantity_blocks_stale_closure_and_survives_retry(self):
        for method in ("POST", "DELETE"):
            for evidence in (
                {"status": "CANCELED", "executedQty": "0", "cumulativeQuoteQty": "1.08"},
                {"status": "CANCELED", "cummulativeQuoteQty": "1.08"},
                {"status": "CANCELED", "executedQty": "11", "cumulativeQuoteQty": "1.08"},
                {"status": "FILLED", "executedQty": "11"},
                {"status": "FILLED"},
                {"status": "PARTIALLY_FILLED"},
                {"status": "PARTIALLY_CANCELED", "executedQty": "0"},
            ):
                with self.subTest(method=method, evidence=evidence), TemporaryDirectory() as td:
                    api._recent.clear()
                    self.http.reset_mock()
                    profile = Path(td)
                    reserve(profile, BUY, self.entry.key)
                    client = Client(self.entry, self.cancelled, profile)
                    ack = order(**evidence)
                    if "executedQty" not in evidence:
                        del ack["executedQty"]
                    if method == "POST":
                        client.preflight()
                        self.orders.append(ack)
                        with self.assertRaises(MexcError):
                            client.submit(BUY)
                    else:
                        self.orders.extend((order(), ack))
                        with self.assertRaises(MexcError):
                            client.cancel(BUY)
                    self.assertEqual([c.args[0] for c in self.writes()], [method])

                    # New clients see the hold even through an open report and
                    # a later zero closure. Neither can enable a second order.
                    for row in (order(), order(status="CANCELED", cumulativeQuoteQty="0")):
                        self.orders.append(row)
                        with self.assertRaises(TradingError):
                            resolve(profile, self.entry, "MEXC", cancel=False)
                        self.assertEqual(last_report(profile, BUY).status, "Disputed fill")
                        self.assertFalse(can_verify(profile, BUY))
                        with self.assertRaises(TradingError):
                            reserve(profile, SELL, self.entry.key, allow=BUY)
                    api._recent.clear()
                    final = order(status="PARTIALLY_CANCELED", executedQty="2")
                    self.orders.append(final)
                    self.data["myTrades"] = []
                    with self.assertRaises(TradingError):
                        resolve(profile, self.entry, "MEXC", cancel=False)
                    self.assertEqual(outstanding(profile), (BUY,))
                    self.orders.append(final)
                    self.data["myTrades"] = [trade()]
                    resolve(profile, self.entry, "MEXC", cancel=False)
                    self.assertFalse(outstanding(profile))
                    self.assertIn("1.08 USDT gross", history(profile))
                    self.assertFalse(self.orders)

    def test_lower_positive_trade_total_cannot_clear_disputed_mexc_gross(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        self.orders.extend((order(), order(status="CANCELED", cumulativeQuoteQty="1.08")))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=True)
        self.orders.append(order(status="PARTIALLY_CANCELED", executedQty="1"))
        self.data["myTrades"] = [trade(qty="1", quoteQty="0.54")]
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertEqual(last_report(profile, BUY).status, "Disputed fill")
        self.orders.append(order(status="PARTIALLY_CANCELED", executedQty="2"))
        self.data["myTrades"] = [
            trade(qty="1", quoteQty="0.54"),
            trade(id="fill2", qty="1", quoteQty="0.54"),
        ]
        resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_lost_lookup_retains_ack_identity_for_cancel_and_second_preflight(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        client.preflight()
        reserve(profile, BUY, self.entry.key)
        ack = order()
        for field in ("status", "executedQty", "clientOrderId"):
            del ack[field]
        self.orders.extend((ack, TimeoutError()))
        with self.assertRaises(MexcError):
            client.submit(BUY)
        self.assertEqual(last_report(profile, BUY), Report("MEXC123", D(0), False, "Unknown"))
        changed = order(orderId="MEXC456")
        self.data["openOrders"] = [changed]
        with self.assertRaises(TradingError):
            client.preflight(allow=BUY)
        self.orders.append(changed)
        with self.assertRaises(MexcError):
            client.cancel(BUY)
        self.assertEqual([c.args[0] for c in self.writes()], ["POST"])
        self.assertEqual(last_report(profile, BUY).order_id, "MEXC123")

    def test_lost_lookup_does_not_erase_positive_ack_quantity(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        client = Client(self.entry, self.cancelled, profile)
        client.preflight()
        reserve(profile, BUY, self.entry.key)
        self.orders.extend(
            (
                order(status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty="1.08"),
                TimeoutError(),
            )
        )
        with self.assertRaises(MexcError):
            client.submit(BUY)
        self.assertFalse(can_verify(profile, BUY))
        self.assertEqual(
            last_report(profile, BUY), Report("MEXC123", D(2), False, "PARTIALLY_FILLED", D("1.08"))
        )

    def test_partial_submit_ack_with_optional_fields_absent_keeps_quantity(self):
        for field in ("status", "clientOrderId"):
            with self.subTest(field=field), TemporaryDirectory() as folder:
                profile = Path(folder)
                client = Client(self.entry, self.cancelled, profile)
                client.preflight()
                reserve(profile, BUY, self.entry.key)
                ack = order(status="PARTIALLY_FILLED", executedQty="2", cumulativeQuoteQty="1.08")
                del ack[field]
                self.orders.extend((ack, TimeoutError()))
                with self.assertRaises(MexcError):
                    client.submit(BUY)
                self.assertFalse(can_verify(profile, BUY))
                self.assertEqual(last_report(profile, BUY).filled, 2)
                self.orders.append(order(status="CANCELED"))
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=False)

    def test_missing_or_conflicting_identity_blocks_cancel(self):
        for invalid in (
            {"clientOrderId": "other"},
            {"orderId": ""},
            {"orderId": self.entry.key},
            {"orderId": "reflected_" + self.entry.secret},
            {"orderId": "never&symbol=OTHER"},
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

    def assert_dispute_and_recover(self, profile, *, gross=None):
        # Fresh clients read the durable evidence after the original operation failed.
        self.assertEqual(outstanding(profile), (BUY,))
        bound = Report("MEXC123", D(2), False, "Check status", gross)
        self.assertEqual(last_report(profile, BUY), bound)
        self.assertFalse(can_verify(profile, BUY))
        with self.assertRaisesRegex(TradingError, "Known MEXC fills"):
            verify_closed(profile, self.entry.key, BUY, "CLOSED " + BUY.client_id)
        self.orders.append(order(status="CANCELED"))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertEqual(last_report(profile, BUY), bound)
        self.orders.append(
            order(status="PARTIALLY_CANCELED", executedQty="2", cumulativeQuoteQty="1.08")
        )
        self.data["myTrades"] = []
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertEqual(outstanding(profile), (BUY,))
        self.data["myTrades"] = [trade()]
        resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(outstanding(profile))
        self.assertIn("1.08 USDT gross", history(profile))

    def test_conflicting_fill_status_survives_session_cleanup(self):
        plan = Plan(
            "MEXC",
            "Limit buy",
            BUY.qty,
            1,
            D("0.2"),
            limit=BUY.price,
            limits=live_limits.Limits(D(0), D(120), D(20), D(10)),
        )
        disputed = order(status="NEW", executedQty="2", cumulativeQuoteQty="1.08")
        for stage in ("POST", "GET"):
            with self.subTest(stage=stage), TemporaryDirectory() as folder:
                api._recent.clear()
                self.http.reset_mock()
                profile = Path(folder)
                if stage == "GET":
                    self.orders.append(order())
                self.orders.extend([disputed, order(status="CANCELED")])
                with (
                    patch("firomm.trading.new_id", return_value=BUY.client_id),
                    self.assertRaisesRegex(TradingError, "Unresolved real order"),
                ):
                    Session(profile, self.entry, plan, self.cancelled, lambda _: None).run()
                self.assertFalse(self.orders)
                self.assertEqual([call.args[0] for call in self.writes()], ["POST"])
                self.orders.append(
                    order(status="PARTIALLY_CANCELED", executedQty="2", cumulativeQuoteQty="1.02")
                )
                self.data["myTrades"] = [trade(price=".51", quoteQty="1.02")]
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=False)
                self.assert_dispute_and_recover(profile, gross=D("1.08"))

    def test_conflicting_fill_status_during_cancellation_survives_retry(self):
        disputed = order(status="FILLED", executedQty="2")
        cancel_ack = dict(disputed, origClientOrderId=BUY.client_id, clientOrderId="cancel1")
        for replies in ([disputed], [order(), cancel_ack], [order(), {}, disputed]):
            with self.subTest(replies=replies), TemporaryDirectory() as folder:
                api._recent.clear()
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                self.orders.extend(replies)
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=True)
                self.assertFalse(self.orders)
                self.assert_dispute_and_recover(profile)
                self.assertEqual(len(self.writes()), int(len(replies) > 1))

    def test_contradictory_open_lookup_allows_one_exact_cancel_and_keeps_hold(self):
        for ack in ({}, TimeoutError()):
            with self.subTest(ack=ack), TemporaryDirectory() as folder:
                self.http.reset_mock()
                api._recent.clear()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                reconcile(profile, BUY, Report("MEXC123", D(0), False, "NEW"))
                self.orders.extend([order(status="NEW", executedQty="2"), ack])
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    resolve(profile, self.entry, "MEXC", cancel=True)
                self.assertNotIn("No cancellation request", str(caught.exception))
                (request,) = self.writes()
                self.assertEqual(request.args[0], "DELETE")
                self.assertIn("symbol=FIROUSDT&orderId=MEXC123&", request.args[1])
                self.assertFalse(self.orders)
                self.assert_dispute_and_recover(profile)
                self.assertEqual(len(self.writes()), 1)

    def test_disputed_cancel_requires_acknowledged_identity_and_no_known_closure(self):
        for changes, sent in (
            ({"clientOrderId": "other"}, False),
            ({"orderId": "other"}, False),
            ({"origQty": "9"}, False),
            # A known closed status sends nothing, although the quantities contradict it.
            ({"status": "FILLED"}, False),
            ({"status": "CANCELED", "executedQty": "10"}, False),
            ({"status": "PARTIALLY_CANCELED", "executedQty": "0"}, False),
            # Nor does an order whose exchange ID the journal does not hold.
            (None, False),
            # Whatever else the reply says about its state, the matched order is cancelled.
            ({"status": "UNKNOWN"}, True),
            ({"executedQty": "10"}, True),
            ({"executedQty": "11"}, True),
            ({"executedQty": "NaN"}, True),
            ({"executedQty": "bad"}, True),
        ):
            with self.subTest(changes=changes), TemporaryDirectory() as folder:
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                if changes is not None:
                    reconcile(profile, BUY, Report("MEXC123", D(0), False, "NEW"))
                self.orders.extend([dict(order(executedQty="2"), **(changes or {})), {}][: 1 + sent])
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    resolve(profile, self.entry, "MEXC", cancel=True)
                unsent = "No cancellation request was sent for the buy" in str(caught.exception)
                self.assertEqual((unsent, len(self.writes())), (not sent, int(sent)))
                self.assertFalse(self.orders)
                self.assertEqual(outstanding(profile), (BUY,))

    def test_disputed_status_cannot_repeat_delete_on_ack_or_final_lookup(self):
        dispute = order(status="NEW", executedQty="2")
        for replies in ([order(), dispute], [order(), {}, dispute]):
            with self.subTest(replies=replies), TemporaryDirectory() as folder:
                self.http.reset_mock()
                profile = Path(folder)
                reserve(profile, BUY, self.entry.key)
                reconcile(profile, BUY, Report("MEXC123", D(0), False, "NEW"))
                self.orders.extend(replies)
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=True)
                self.assertFalse(self.orders)
                self.assertEqual([c.args[0] for c in self.writes()], ["DELETE"])
                self.assertEqual(
                    last_report(profile, BUY), Report("MEXC123", D(2), False, "Check status")
                )

    def test_dispute_allows_cancelling_identified_open_remainder(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        self.orders.append(order(status="NEW", executedQty="2"))
        with self.assertRaises(TradingError):
            resolve(profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(can_verify(profile, BUY))
        self.orders.extend(
            (
                order(status="PARTIALLY_FILLED", executedQty="2"),
                {},
                order(status="PARTIALLY_CANCELED", executedQty="2"),
            )
        )
        self.data["myTrades"] = [trade()]
        resolve(profile, self.entry, "MEXC", cancel=True)
        self.assertFalse(outstanding(profile))
        self.assertIn("1.08 USDT gross", history(profile))
        self.assertEqual([call.args[0] for call in self.writes()], ["DELETE"])

    def test_disputed_status_requires_matching_identity_and_bounded_quantity(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        prior = Report("MEXC123", D(0), False, "NEW")
        reconcile(profile, BUY, prior)
        disputed = order(executedQty="2")
        for changes in (
            {"symbol": "OTHER"},
            {"clientOrderId": "other"},
            {"origClientOrderId": "other"},
            {"orderId": "other"},
            {"executedQty": "11"},
            {"executedQty": "-1"},
            {"executedQty": "NaN"},
        ):
            with self.subTest(changes=changes):
                self.orders.append(dict(disputed, **changes))
                with self.assertRaises(TradingError):
                    resolve(profile, self.entry, "MEXC", cancel=False)
                self.assertEqual(last_report(profile, BUY), prior)
        self.assertFalse(self.writes())
