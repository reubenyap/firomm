"""Public depth snapshots using only a local HTTPS double and simulated clocks."""

import json
import unittest
from collections import deque
from copy import deepcopy
from decimal import Decimal as D
from threading import Event
from unittest.mock import MagicMock, patch

from firomm import biconomy_trade, mexc_http, nonkyc_http, venues
from firomm.market_data import read_depth
from firomm.model import EPOCH, TRADING_VENUES
from firomm.reads import ReadError
from tests.test_biconomy_trade import DEPTH, SYMBOL
from tests.test_nonkyc_trade import BOOK, INFO, TIME


class MarketDataTests(unittest.TestCase):
    def setUp(self):
        self.stop = Event()
        self.clock = self.enterContext(patch("time.monotonic", return_value=100.0))
        self.wall = self.enterContext(patch("time.time", side_effect=lambda: self.clock.return_value))
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        self.conn = MagicMock()
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0
        for api in (mexc_http, nonkyc_http, biconomy_trade):
            self.enterContext(patch.object(api, "_open", return_value=self.conn))
            recent = {} if api is biconomy_trade else deque()
            self.enterContext(patch.object(api, "_recent", recent))
            self.enterContext(patch.object(api, "_retry_at", 0))
        data = deepcopy(venues.FIXTURES["MEXC"])
        data["exchangeInfo"]["symbols"][0].update(
            baseAsset="FIRO", quoteAsset="USDT", tradeSideType="1", permissions=["SPOT"]
        )
        self.mexc = data["defaultSymbols"], data["exchangeInfo"], data["depth"]
        self.rules = []

    def fetch(self, venue, *rows):
        self.clock.return_value += 12
        self.conn.request.reset_mock()
        self.response.read.side_effect = [json.dumps(r).encode() for r in rows]
        return read_depth(venue, self.stop, on_rules=self.rules.append)

    def check_routes(self, *paths):
        requests = self.conn.request.call_args_list
        self.assertEqual([c.args for c in requests], [("GET", p) for p in paths])
        for call in requests:
            self.assertEqual(
                call.kwargs, {"headers": {"Accept": "application/json", "Connection": "close"}}
            )

    def test_mexc_unsigned_sorted_depth_is_display_only(self):
        depth = self.mexc[-1]
        depth["asks"].extend([[f"0.6{n}", "10"] for n in reversed(range(8))])
        before = venues.live_rules("MEXC")
        book = self.fetch("MEXC", *self.mexc)
        self.check_routes(
            "/api/v3/defaultSymbols",
            "/api/v3/exchangeInfo?symbol=FIROUSDT",
            "/api/v3/depth?symbol=FIROUSDT&limit=5000",
        )
        self.assertEqual((book.venue, book.at, book.valid_until), ("MEXC", 112000, 114000))
        self.assertEqual((len(book.asks), book.asks[-1]), (8, (D(".62"), D(10))))
        self.assertEqual(self.rules[0].step, D(".01"))
        self.assertIs(venues.live_rules("MEXC"), before)
        self.assertEqual([w for _, w in mexc_http._recent], [1, 25, 3])

    def test_mexc_timestamped_public_depth_uses_only_the_public_clock(self):
        symbols, info, depth = self.mexc
        book = self.fetch(
            "MEXC", symbols, info, dict(depth, timestamp=EPOCH - 500), {"serverTime": EPOCH}
        )
        self.assertEqual(book.valid_until, 113500)
        self.check_routes(
            "/api/v3/defaultSymbols",
            "/api/v3/exchangeInfo?symbol=FIROUSDT",
            "/api/v3/depth?symbol=FIROUSDT&limit=5000",
            "/api/v3/time",
        )
        with self.assertRaises(ReadError):
            self.fetch(
                "MEXC", symbols, info, dict(depth, timestamp=EPOCH - 3000), {"serverTime": EPOCH}
            )

    def test_nonkyc_age_includes_server_delay(self):
        book = self.fetch("NonKYC", TIME, INFO, dict(BOOK, timestamp=EPOCH - 500))
        self.check_routes(
            "/api/v2/time",
            "/api/v2/market/info?symbol=FIRO%2FUSDT",
            "/api/v2/market/orderbook?symbol=FIRO%2FUSDT&limit=100",
        )
        self.assertEqual(book.valid_until, 113500)
        self.assertEqual(book.bids[0], (D(".54999"), D(100)))
        self.assertEqual(self.rules[0].tick, D(".00001"))
        for change in ({"marketid": "other"}, {"timestamp": EPOCH - 2001}):
            with self.assertRaises(ReadError):
                self.fetch("NonKYC", TIME, INFO, dict(BOOK, **change))
        self.assertEqual(len(self.rules), 1)

    def test_biconomy_full_public_snapshot_has_no_order_access(self):
        symbols = {"code": 0, "data": [SYMBOL]}
        book = self.fetch("Biconomy", symbols, {"code": 0, "data": DEPTH})
        self.check_routes("/api/v3/symbols", "/api/v3/depth?symbol=FIRO_USDT&limit=100")
        self.assertEqual(book.bids[0], (D(".5499"), D(120)))
        self.assertEqual(self.rules[0].tick, D(".0001"))
        with self.assertRaises(ReadError):
            self.fetch("Biconomy", symbols, {"code": 0, "data": dict(DEPTH, asks=[])})

    def test_invalid_crossed_duplicate_and_empty_books_never_yield_rules(self):
        for rows in ([], [[".60", "1"]], [["0.60", "1"]], [["0.53", "1"], ["0.53", "2"]]):
            with self.subTest(rows=rows), self.assertRaises(ReadError):
                self.fetch("MEXC", *self.mexc[:2], dict(self.mexc[-1], bids=rows))
        self.assertFalse(self.rules)

    def test_expiry_sleep_or_cancellation_discards_a_late_reply(self):
        def delay():
            self.clock.return_value += 2

        def sleep():
            self.wall.side_effect = lambda: self.clock.return_value + 10

        def update_after_depth():
            if self.conn.request.call_count == 3:
                action()
            return self.conn.getresponse.return_value

        self.conn.getresponse.side_effect = update_after_depth
        for action in (delay, sleep, self.stop.set):
            with self.subTest(action=action), self.assertRaises(ReadError):
                self.fetch("MEXC", *self.mexc)
        self.assertFalse(self.rules)

    def test_unknown_venue_and_previous_cancellation_never_connect(self):
        with self.assertRaises(ReadError):
            read_depth("Unlisted", self.stop)
        self.stop.set()
        for venue in TRADING_VENUES:
            with self.assertRaises(ReadError):
                read_depth(venue, self.stop)
        self.conn.request.assert_not_called()

    def test_market_reads_yield_to_preflight_and_cancel_capacity(self):
        mexc_http._budget(40)
        for _ in range(7):
            nonkyc_http._budget()
        biconomy_trade._budget("depth", False)
        for venue in TRADING_VENUES:
            with self.assertRaises(ReadError) as paused:
                read_depth(venue, self.stop)
            self.assertGreater(paused.exception.retry_after, 0)
        self.conn.request.assert_not_called()
        self.assertTrue(mexc_http.can_poll_orders(2))
        self.assertEqual(nonkyc_http.read_delay(8), 0)
        biconomy_trade._budget("cancel", True)

    def test_venue_cooldown_and_access_refusal_are_preserved(self):
        self.response.status = 429
        self.response.getheader.return_value = "30"
        for venue in TRADING_VENUES:
            with self.assertRaises(ReadError) as caught:
                read_depth(venue, self.stop)
            self.assertEqual((caught.exception.status, caught.exception.retry_after), (429, 30))
            with self.assertRaises(ReadError):
                read_depth(venue, self.stop)
        self.assertEqual(self.conn.request.call_count, len(TRADING_VENUES))
        self.clock.return_value += 31
        self.response.status = 403
        with self.assertRaises(ReadError) as refused:
            read_depth("MEXC", self.stop)
        self.assertEqual(refused.exception.status, 403)

    def test_nonkyc_refusal_header_survives_cancellation_before_the_body(self):
        def headers():
            self.stop.set()
            return self.response

        self.conn.getresponse.return_value.__enter__.side_effect = headers
        for status in (301, 401, 403, 451):
            with self.subTest(status=status):
                self.stop.clear()
                self.response.status = status
                with self.assertRaises(ReadError) as refused:
                    self.fetch("NonKYC")
                self.assertEqual(refused.exception.status, status)
                self.assertFalse(self.rules)
                self.response.read.assert_not_called()
