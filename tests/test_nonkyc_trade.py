"""Exercise real-order transport logic exclusively against a local fake connection."""

import hmac
import json
import os
import unittest
from collections import deque
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from firomm import nonkyc_http as api
from firomm import nonkyc_trade as trade
from firomm import trading
from firomm.execution import Report, Ticket, TradingError, last_report, outstanding, reconcile, reserve
from firomm.model import EPOCH
from firomm.vault import Entry
from tests.test_nonkyc_feed import MARKET, RULES, depth
from tests.test_trading import RANGE

TIME = {"serverTime": EPOCH}
INFO = dict(MARKET, id="firo-market")
BOOK = depth(timestamp=EPOCH, marketid=INFO["id"])
BALANCES = [
    {"asset": "FIRO", "available": "30", "held": "2", "pending": "5"},
    {"asset": "USDT", "available": "50", "held": "1", "pending": "2"},
]
FEES = {"makerFee": "0.15", "takerFee": "0.2"}
BUY = Ticket("NonKYC", "buy", D("0.55"), D(3), "FD" + "a" * 24)
SELL = Ticket("NonKYC", "sell", D("0.56"), D(3), "FD" + "b" * 24)
OPEN = {
    "userProvidedId": BUY.client_id,
    "side": "BUY",
    "symbol": "FIRO/USDT",
    "price": "0.55000",
    "quantity": "3.0000",
    "executedQuantity": "1",
    "status": "Partly Filled",
    "isActive": True,
}
ORDER = {
    "id": "exchange-id",
    "userProvidedId": BUY.client_id,
    "market": {"symbol": "FIRO/USDT", "id": INFO["id"]},
    "side": "buy",
    "type": "limit",
    "price": "0.55",
    "quantity": "3",
    "executedQuantity": "1",
    "remainQuantity": "2",
    "status": "Partly Filled",
    "isActive": True,
}
NEW = dict(ORDER, market=INFO["id"], executedQuantity="0", remainQuantity="3", status="New")
ACK = {"success": True, "id": ORDER["id"]}
FILLED = dict(ORDER, executedQuantity="3", remainQuantity="0", status="Filled", isActive=False)


class NonKycTradeTests(unittest.TestCase):
    def setUp(self):
        self.entry = Entry(os.urandom(24).hex(), os.urandom(32).hex())
        self.stop = Event()
        self.client = trade.Client(self.entry, self.stop)
        self.enterContext(patch.object(api, "_recent", deque()))
        self.enterContext(patch.object(api, "_last_nonce", 0))
        self.enterContext(patch.object(api, "_retry_at", 0))
        self.clock = self.enterContext(patch.object(trade, "_ms", return_value=20_000))
        self.conn = self.enterContext(patch.object(api, "_open")).return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0

    def replies(self, *rows):
        api._recent.clear()
        self.conn.request.reset_mock()
        self.response.read.side_effect = [
            row if isinstance(row, Exception) else json.dumps(row).encode() for row in rows
        ]

    def ready(self, *, orders=None, triggers=None, info=INFO, book=BOOK, fees=FEES):
        self.replies(TIME, info, orders or [], triggers or [], BALANCES, fees, book)

    def writes(self):
        return [call for call in self.conn.request.call_args_list if call.args[0] != "GET"]

    def test_preflight_and_signed_strict_limit_are_single_use(self):
        self.replies(TIME, INFO, [], [], BALANCES, FEES, BOOK, NEW)
        market = self.client.preflight()
        self.assertEqual(market.rules, RULES)
        self.assertEqual((market.firo, market.usdt, market.fee), (D(30), D(50), D("0.002")))
        self.assertEqual((market.bid_qty, market.ask_qty), (D(100), D(10)))
        padded = replace(BUY, price=D("0.5500000000"), qty=D("3.00000000"))
        self.assertEqual(self.client.submit(padded), Report(ORDER["id"], D(0), False, "New"))
        self.assertTrue(self.client.post_attempted)
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertEqual(len(api._recent), 8)
        self.assertIn(
            ("GET", "/api/v2/account/orders?market=FIRO%2FUSDT&status=active&type=trigger&limit=1"),
            [request.args for request in self.conn.request.call_args_list],
        )
        (call,) = self.writes()
        self.assertEqual(call.args, ("POST", "/api/v2/createorder"))
        self.assertEqual(call.kwargs["headers"]["Content-Type"], "application/json")
        self.assertEqual(
            json.loads(call.kwargs["body"]),
            {
                "symbol": "FIRO/USDT",
                "side": "buy",
                "type": "limit",
                "price": "0.55",
                "quantity": "3",
                "userProvidedId": BUY.client_id,
                "strictValidate": True,
            },
        )
        self.check_signatures()

    def check_signatures(self):
        previous = 0
        for call in self.conn.request.call_args_list:
            headers = call.kwargs["headers"]
            self.assertNotIn(self.entry.secret, str(call))
            path = call.args[1]
            if path.startswith(("/api/v2/time", "/api/v2/market/")):
                self.assertNotIn("X-API-KEY", headers)
                continue
            self.assertEqual(headers["X-API-KEY"], self.entry.key)
            nonce = headers["X-API-NONCE"]
            self.assertGreater(int(nonce), previous)
            previous = int(nonce)
            message = (self.entry.key + "https://api.nonkyc.io" + path).encode()
            message += call.kwargs.get("body", b"") + nonce.encode()
            signature = hmac.digest(self.entry.secret.encode(), message, "sha256").hex()
            self.assertEqual(headers["X-API-SIGN"], signature)

    def test_public_prices_do_not_authorize_orders(self):
        self.replies(TIME, INFO, BOOK)
        self.assertEqual(self.client.prices(), (D("0.54999"), D("0.56")))
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertEqual(len(self.conn.request.call_args_list), 3)
        self.assertNotIn(self.entry.key, str(self.conn.request.call_args_list))
        self.replies(TIME, INFO, BOOK)
        with self.assertRaisesRegex(TradingError, "Range crossed"):
            self.client.prices((BUY,), (D(".56"), D(".60")))

    def test_invalid_account_market_or_depth_blocks_submission(self):
        for change in (
            {"orders": [OPEN]},
            {"triggers": [{"id": "stop-order"}]},
            {"info": dict(INFO, isPaused=True)},
            {"info": dict(INFO, pauseSells=True)},
            {"book": dict(BOOK, timestamp=EPOCH - 2001)},
            {"book": dict(BOOK, marketid="other")},
            {
                "book": dict(
                    BOOK,
                    asks=[
                        {"price": str(D("0.56") + D(i) / 1000), "quantity": "10"} for i in range(101)
                    ],
                )
            },
            {"book": dict(BOOK, asks=BOOK["bids"])},
            {"fees": dict(FEES, makerFee="-1")},
        ):
            with self.subTest(change=change):
                self.ready(**change)
                with self.assertRaises(api.NonKycError):
                    self.client.preflight()
                with self.assertRaises(api.NonKycError):
                    self.client.submit(BUY)
                self.assertFalse(self.writes())

    def test_only_one_matching_bid_can_accompany_a_sell(self):
        for orders in (
            [],
            [OPEN, OPEN],
            [dict(OPEN, symbol="BTC/USDT")],
            [dict(OPEN, side="SELL")],
            [dict(OPEN, userProvidedId="other")],
            [dict(OPEN, price="1")],
            [dict(OPEN, quantity="2")],
            [dict(OPEN, triggerPrice="0.56")],
        ):
            with self.subTest(orders=orders):
                self.ready(orders=orders)
                with self.assertRaises(api.NonKycError):
                    self.client.preflight(allow=BUY)
        for conflicting in (
            BUY,
            replace(SELL, price=BUY.price),
            replace(SELL, client_id=BUY.client_id),
        ):
            self.ready(orders=[OPEN])
            self.client.preflight(allow=BUY)
            with self.assertRaises(api.NonKycError):
                self.client.submit(conflicting)
            self.assertFalse(self.writes())
        self.ready(orders=[OPEN])
        self.client.preflight(allow=BUY)
        self.replies(dict(NEW, side="sell", price="0.56", userProvidedId=SELL.client_id))
        self.assertFalse(self.client.submit(SELL).terminal)

    def test_stopped_or_expired_preflight_does_not_send(self):
        self.ready()
        self.client.preflight()
        self.clock.return_value += 2001
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())
        self.ready()
        self.client.preflight()
        self.stop.set()
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())

    def reserve_bid(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        reconcile(profile, BUY, Report(ORDER["id"], D(0), False, "New"))
        return profile

    def test_resting_check_matches_exchange_id_and_keeps_partial_before_other_checks(self):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        self.ready(orders=[dict(OPEN, id="unrelated")])
        with self.assertRaisesRegex(TradingError, "conflicts"):
            client.preflight(allow=BUY)
        self.assertEqual(last_report(profile, BUY).filled, 0)
        self.ready(orders=[dict(OPEN, id=ORDER["id"])], triggers=[{}])
        with self.assertRaises(api.NonKycError):
            client.preflight(allow=BUY)
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.ready(orders=[dict(OPEN, status="Active", executedQuantity="0")])
        with self.assertRaises(TradingError):
            client.preflight(allow=BUY)
        self.assertFalse(self.writes())
        book = dict(BOOK, bids=[{"price": "0.55", "quantity": "7"}])
        self.ready(orders=[OPEN], book=book)
        self.assertEqual(client.preflight(allow=BUY).bid_qty, 4)

    def test_public_depth_can_predate_an_open_order_partial(self):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        book = dict(
            BOOK,
            timestamp=EPOCH + 100,
            bids=[{"price": "0.55", "quantity": "3"}, {"price": "0.40", "quantity": "100"}],
        )
        self.replies({"serverTime": EPOCH + 300}, INFO, [OPEN], [], BALANCES, FEES, book)
        with self.assertRaisesRegex(TradingError, "Range crossed"):
            client.preflight(allow=BUY, bounds=(D(".50"), D(".60")))
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.assertFalse(self.writes())

    def test_range_does_not_rebid_after_open_order_partial_and_stale_zero_fill(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = replace(RANGE, total=D(3), clip=D(3))
        book = dict(BOOK, asks=[{"price": "0.55001", "quantity": "100"}])
        bid = dict(NEW, price="0.54450")
        ask = dict(NEW, id="ask", side="sell", userProvidedId=SELL.client_id, price="0.55550")
        partial = dict(OPEN, id=bid["id"], price=bid["price"])
        stale = dict(bid, market=ORDER["market"])
        sell = dict(ask, market=ORDER["market"])
        # The second preflight observes 1 of the 3 FIRO bought. Subsequent
        # lookups regress to zero, including the one before cancellation.
        self.replies(
            *(TIME, INFO, [], [], BALANCES, FEES, book, bid),
            *(TIME, INFO, [partial], [], BALANCES, FEES, book, ask),
            *(TIME, INFO, book, TIME, stale),
            *(TIME, stale, ACK),
            *(TIME, sell, dict(ACK, id="ask"), dict(sell, status="Cancelled", isActive=False)),
        )
        session = trading.Session(profile, self.entry, plan, self.stop, lambda _: None)
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id]),
            patch.object(self.stop, "wait", side_effect=lambda _: api._recent.clear()),
            self.assertRaisesRegex(TradingError, "Unresolved"),
        ):
            session.run()
        (ticket,) = outstanding(profile)
        self.assertEqual(last_report(profile, ticket).filled, 1)
        self.assertEqual(
            [c.args[1].split("/")[-1] for c in self.writes()],
            ["createorder", "createorder", "cancelorder", "cancelorder"],
        )
        self.replies(TIME, dict(stale, status="Cancelled", isActive=False))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, ticket).filled, 1)

    def test_cancel_checks_persisted_id_and_preserves_new_fill_across_timeout(self):
        profile = self.reserve_bid()
        self.replies(TIME, dict(ORDER, id="unrelated"))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertFalse(self.writes())
        self.replies(TIME, ORDER, ACK, TimeoutError())
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(last_report(profile, BUY).filled, 1)
        stale = dict(
            ORDER, status="Cancelled", isActive=False, executedQuantity="0", remainQuantity="0"
        )
        self.replies(TIME, stale)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.replies(TIME, dict(ORDER, status="Cancelled", isActive=False))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_repeated_status_checks_leave_capacity_to_cancel_both_sides(self):
        bid = dict(NEW, market=ORDER["market"])
        ask = dict(bid, id="ask", userProvidedId=SELL.client_id, side="sell", price="0.56")
        rows = {BUY.client_id: bid, SELL.client_id: ask}
        cancelled = []

        def reply(_):
            request = self.conn.request.call_args
            method, path = request.args
            if method == "POST":
                order_id = json.loads(request.kwargs["body"])["id"]
                cancelled.append(order_id)
                data = dict(ACK, id=order_id)
            elif path.endswith("/time"):
                data = TIME
            else:
                data = rows[path.split("/")[-1]]
                if data["id"] in cancelled:
                    data = dict(data, status="Cancelled", isActive=False)
            return json.dumps(data).encode()

        self.response.read.side_effect = reply
        for checks in (4, 5):
            with self.subTest(checks=checks):
                api._recent.clear()
                cancelled.clear()
                profile = self.reserve_bid()
                reserve(profile, SELL, self.entry.key, BUY)
                reconcile(profile, SELL, Report("ask", D(0), False, "New"))
                for _ in range(checks):
                    with self.assertRaisesRegex(TradingError, "Unresolved"):
                        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertEqual(len(api._recent), min(checks * 4, 17))
                trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                self.assertEqual(cancelled, [ORDER["id"], "ask"])
                self.assertFalse(outstanding(profile))

    def test_amount_checks_block_before_any_write(self):
        for invalid in (
            replace(BUY, qty=D(1)),
            replace(BUY, price=D("0.555555")),
            replace(BUY, qty=D("3.00001")),
            replace(BUY, qty=D("90.9")),  # Fits before fees, exceeds free USDT including fees.
            replace(SELL, qty=D(31)),
        ):
            self.ready()
            self.client.preflight()
            with self.assertRaises(TradingError):
                self.client.submit(invalid)
            self.assertFalse(self.writes())

    def test_expiry_during_tls_stops_before_the_first_possible_post(self):
        self.ready()
        self.client.preflight()
        self.conn.connect.side_effect = lambda: setattr(self.clock, "return_value", 22_001)
        with self.assertRaisesRegex(api.NonKycError, "expired"):
            self.client.submit(BUY)
        self.assertFalse(self.client.post_attempted or self.writes())

    def test_accepts_ack_after_depth_window_if_sent_while_fresh(self):
        self.ready()
        self.client.preflight()
        self.replies(NEW)
        self.conn.request.side_effect = lambda *a, **kw: setattr(self.clock, "return_value", 22_001)
        self.assertEqual(self.client.submit(BUY), Report(ORDER["id"], D(0), False, "New"))
        self.assertTrue(self.client.post_attempted)
        self.assertEqual(len(self.writes()), 1)

    def test_write_cooldown_blocks_followup_and_all_readers(self):
        self.ready()
        self.client.preflight()
        self.response.status = 429
        self.response.getheader.return_value = "60"
        with self.assertRaises(api.NonKycError) as caught:
            self.client.submit(BUY)
        self.assertEqual(caught.exception.retry_after, 60)
        self.assertEqual(len(self.writes()), 1)
        self.conn.request.reset_mock()
        with self.assertRaises(api.NonKycError):
            self.client.query(BUY)
        with self.assertRaises(api.NonKycError):
            api.public_get("time")
        self.conn.request.assert_not_called()

    def test_ambiguous_create_never_retries_and_queries_by_client_id(self):
        for error in (
            TimeoutError(self.entry.secret),
            dict(NEW, market="other"),
            {"error": self.entry.key},
        ):
            self.ready()
            self.client.preflight()
            self.replies(error)
            for _ in range(2):
                with self.assertRaises(api.NonKycError) as caught:
                    self.client.submit(BUY)
                for private in (self.entry.key, self.entry.secret):
                    self.assertNotIn(private, str(caught.exception))
            self.assertEqual(len(self.writes()), 1)
            self.replies(TIME, ORDER)
            self.assertEqual(self.client.query(BUY).filled, D(1))
            self.assertEqual(
                self.conn.request.call_args.args, ("GET", "/api/v2/getorder/" + BUY.client_id)
            )

    def test_cancel_matches_before_sending_and_confirms_final_fills(self):
        self.replies(TIME, ORDER, ACK, FILLED)
        self.assertEqual(self.client.cancel(BUY), Report(ORDER["id"], D(3), True, "Filled"))
        (call,) = self.writes()
        self.assertEqual(call.args, ("POST", "/api/v2/cancelorder"))
        self.assertEqual(json.loads(call.kwargs["body"]), {"id": ORDER["id"], "type": "standard"})
        self.check_signatures()
        self.replies(TIME, dict(ORDER, status="Cancelled", isActive=False))
        self.assertTrue(self.client.cancel(BUY).terminal)
        self.assertFalse(self.writes())
        for end in (
            dict(FILLED, id="other"),
            dict(ORDER, executedQuantity="0", remainQuantity="3", status="Active"),
        ):
            self.replies(TIME, ORDER, ACK, end)
            with self.assertRaises(api.NonKycError):
                self.client.cancel(BUY)
        for ack in (dict(ACK, success=False), dict(ACK, id="other"), TimeoutError()):
            self.replies(TIME, ORDER, ack, FILLED)
            self.assertEqual(self.client.cancel(BUY), Report(ORDER["id"], D(3), True, "Filled"))
            self.assertEqual(len(self.writes()), 1)
        self.replies(TIME, ORDER, TimeoutError(), TimeoutError())
        with self.assertRaises(api.NonKycError):
            self.client.cancel(BUY)
        self.assertEqual(len(self.writes()), 1)
        self.replies(TIME, ORDER, api.NonKycError("Cooldown", retry_after=60))
        with self.assertRaisesRegex(api.NonKycError, "Cooldown"):
            self.client.cancel(BUY)
        self.assertEqual(len(self.conn.request.call_args_list), 3)

    def test_unrelated_or_invalid_order_blocks_cancel(self):
        for field, value in (
            ("id", ""),
            ("userProvidedId", "unrelated"),
            ("market", {"symbol": "BTC/USDT"}),
            ("type", "market"),
            ("side", "sell"),
            ("price", "0.54"),
            ("quantity", "12"),
            ("executedQuantity", "NaN"),
            ("remainQuantity", "3"),
            ("status", "Filled"),
            ("isActive", 1),
        ):
            with self.subTest(field=field):
                self.replies(TIME, dict(ORDER, **{field: value}))
                with self.assertRaises(api.NonKycError):
                    self.client.cancel(BUY)
                self.assertFalse(self.writes())
        with self.assertRaises(api.NonKycError):
            self.client.cancel(replace(BUY, venue="MEXC"))
        self.assertFalse(self.writes())
