"""NonKYC v2/JSON-RPC public feed tests using local example messages only."""

import json
import unittest
from datetime import UTC, datetime
from decimal import Decimal as D
from threading import Event
from unittest.mock import Mock, patch

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from firomm import nonkyc_feed as feed
from firomm import venues
from firomm.model import EPOCH, Book, LiveTrade, Rules
from firomm.refresh import Refresh

MARKET = {
    "symbol": "FIRO/USDT",
    "primaryTicker": "FIRO",
    "isActive": True,
    "isPaused": False,
    "pauseBuys": False,
    "pauseSells": False,
    "priceDecimals": 5,
    "quantityDecimals": 4,
    "minimumQuantity": 0,
    "minQuote": 1,
    "isMinQuoteActive": True,
}
RULES = Rules(D("0.00001"), D("0.0001"), D(0), D(1))


def stamp(at):
    return datetime.fromtimestamp((EPOCH + at) / 1000, UTC).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def level(price, quantity):
    return {"price": price, "quantity": quantity}


def depth(**changes):
    return {
        "symbol": "FIRO/USDT",
        "sequence": "10",
        "bids": [level("0.54999", "100"), level("0.54", "1")],
        "asks": [level("0.56", "10")],
        **changes,
    }


def trade(at, ident="a", **changes):
    return {
        "id": ident,
        "side": "sell",
        "price": "0.54999",
        "quantity": "2.50000000",
        "timestampms": EPOCH + at,
        "timestamp": stamp(at),
        **changes,
    }


def frame(method, data, **extra):
    return json.dumps(dict(jsonrpc="2.0", method=method, params=data, **extra))


def update(seq, at, **changes):
    return frame("updateOrderbook", depth(sequence=seq, timestamp=stamp(at), **changes))


def prints(seq, *rows):
    return frame("updateTrades", {"symbol": "FIRO/USDT", "sequence": seq, "data": rows})


BOOK = frame("snapshotOrderbook", depth(), timestamp=EPOCH, id=1)
TRADES = frame(
    "snapshotTrades", {"symbol": "FIRO/USDT", "sequence": "12", "data": [trade(-100, "old")]}, id=2
)


class NonKycFeedTests(unittest.TestCase):
    def setUp(self):
        self.now = 0
        self.enterContext(patch.object(feed, "_ms", side_effect=lambda: self.now))
        self.stream = feed._Stream(RULES, (EPOCH, 30), {})
        self.events = []
        self.market = feed.MarketFeed(self.events.append)
        self.market.cancelled.wait = Mock(side_effect=lambda delay: self.market.stop())
        self.rest = self.enterContext(
            patch.object(
                feed,
                "public_get",
                side_effect={
                    "market": MARKET,
                    "time": {"serverTime": EPOCH},
                    "depth": depth(timestamp=EPOCH + 1000),
                }.__getitem__,
            )
        )
        self.jobs = []

        def track(*args):
            job = Refresh(*args)
            self.jobs.append(job)
            return job

        self.enterContext(patch.object(feed, "Refresh", side_effect=track))
        self.socket = self.enterContext(patch.object(feed.offline, "nonkyc_socket"))
        self.tls = self.enterContext(patch.object(feed.offline, "client_tls"))
        self.connect = self.enterContext(patch.object(feed, "connect"))
        self.ws = self.connect.return_value
        self.ws.close_code = None

    def open(self):
        self.assertIsNone(self.stream.receive(BOOK, 10))
        return self.stream.receive(TRADES, 20)

    def drive(self, frames):
        incoming = iter(frames)

        def receive(timeout):
            self.assertLessEqual(timeout, 0.2)
            try:
                self.now, message = next(incoming)
            except StopIteration:
                self.market.stop()
                raise TimeoutError from None
            if callable(message):
                message = message()
            if message is None:
                raise TimeoutError
            return message

        self.ws.recv.side_effect = receive
        self.market.run()

    def finish_job(self):
        self.jobs[-1].join(2)
        self.assertFalse(self.jobs[-1].is_alive())

    def test_rules_require_active_two_sided_market(self):
        self.assertEqual(feed._rules(MARKET, EPOCH), RULES)
        optional = feed._rules(dict(MARKET, minimumQuantity=D("0.01"), isMinQuoteActive=False), EPOCH)
        self.assertEqual((optional.min_qty, optional.min_value), (D("0.01"), 0))
        for name, value in (
            ("symbol", "BTC/USDT"),
            ("primaryTicker", "BTC"),
            ("isActive", 1),
            ("isPaused", True),
            ("pauseBuys", True),
            ("pauseSells", True),
            ("tradingStartsAt", EPOCH + 1),
            ("priceDecimals", True),
            ("quantityDecimals", 13),
            ("minQuoteActive", False),
            ("minimumQuantity", D("NaN")),
            ("minQuote", -1),
            ("minAllowedPrice", "0.25"),
        ):
            with self.subTest(name=name), self.assertRaises(ValueError):
                feed._rules(dict(MARKET, **{name: value}), EPOCH)

    def test_public_only_transport_and_quiet_checks(self):
        self.drive(
            [
                (5, TRADES),
                (10, BOOK),
                (1010, None),
                (1100, self.finish_job),
                (1300, prints(13, trade(1200))),
            ]
        )
        self.socket.assert_called_once_with("ws.nonkyc.io", timeout=5)
        args, kwargs = self.connect.call_args
        self.assertEqual(args, ("wss://ws.nonkyc.io",))
        self.assertEqual(kwargs["server_hostname"], "ws.nonkyc.io")
        self.assertIsNone(kwargs["proxy"])
        self.assertIs(kwargs["ssl"], self.tls.return_value)
        self.assertIs(kwargs["sock"], self.socket.return_value)
        self.assertEqual(
            [json.loads(c.args[0]) for c in self.ws.send.call_args_list],
            [
                {
                    "id": 1,
                    "method": "subscribeOrderbook",
                    "params": {"symbol": "FIRO/USDT", "limit": 100},
                },
                {"id": 2, "method": "subscribeTrades", "params": {"symbol": "FIRO/USDT"}},
            ],
        )
        self.assertEqual([c.args[0] for c in self.rest.call_args_list], ["market", "time", "depth"])
        self.assertEqual([type(event) for event in self.events], [Rules, Book, Book, LiveTrade])
        self.assertEqual(self.events[2].valid_until, 3000)
        self.assertEqual(self.events[3].executed_at, 1200)
        self.assertIsNone(venues.live_rules("NonKYC"))

    def test_market_opening_uses_received_server_time(self):
        def read(name):
            if name == "market":
                self.now = 2000
                return dict(MARKET, tradingStartsAt=EPOCH + 1500)
            return {"serverTime": EPOCH + 2000}

        self.rest.side_effect = read
        self.drive([])
        self.assertEqual(self.events, [RULES])

    def test_blocked_rest_does_not_hide_timely_socket_delta(self):
        self._supersede_depth()

    def test_superseded_temporary_failure_does_not_interrupt_current_depth(self):
        self._supersede_depth(feed.NonKycError("temporary failure", status=500))

    def test_superseded_service_cooldown_still_interrupts_the_stream(self):
        self._supersede_depth(feed.NonKycError("cooldown", status=503, retry_after=120))
        self.market.cancelled.wait.assert_called_once_with(120)

    def test_superseded_access_denial_still_stops_the_stream(self):
        self._supersede_depth(feed.NonKycError("denied", status=403))
        self.assertIn("access refused", self.events[-1])

    def test_access_denial_still_stops_the_stream_if_the_socket_also_closes(self):
        self._supersede_depth(feed.NonKycError("denied", status=403), disconnect="closed")
        self.assertIn("access refused", self.events[-1])
        self.market.cancelled.wait.assert_not_called()

    def test_access_denial_survives_recv_raising_before_next_refresh_check(self):
        self._supersede_depth(feed.NonKycError("denied", status=403), disconnect="recv")
        self.assertIn("access refused", self.events[-1])
        self.market.cancelled.wait.assert_not_called()

    def _supersede_depth(self, failure=None, *, disconnect=None):
        started, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.rest.side_effect

        def read(name):
            if name != "depth":
                return original(name)
            started.set()
            release.wait()
            if failure:
                raise failure
            # REST caught up to the new sequence but must not reconfirm it.
            return depth(sequence=11, timestamp=EPOCH + 2100)

        def deliver_delta():
            self.assertTrue(started.wait(2))
            self.assertTrue(self.jobs[-1].is_alive())
            return update(11, 1790)

        def release_reply():
            self.assertEqual(self.events[-1].seq, 11)
            release.set()
            self.finish_job()
            if disconnect:
                self.ws.close_code = 1000
                if disconnect == "recv":
                    raise ConnectionClosedError(None, None)

        self.rest.side_effect = read
        self.drive(
            [
                (5, TRADES),
                (10, BOOK),
                (1010, None),
                (1800, deliver_delta),
                (2100, release_reply),
                (2200, prints(13, trade(2150))),
            ]
        )
        self.assertEqual(len(self.jobs), 1)
        last = str if failure and failure.status in (403, 503) else LiveTrade
        self.assertEqual([type(e) for e in self.events], [Rules, Book, Book, last])
        self.assertEqual(self.events[2].valid_until, 3790)

    def test_quiet_book_survives_missed_depth_checks_until_its_own_deadline(self):
        # The book from 10 expires at 2010. A failed read and a cached older
        # answer prove nothing, so ask again instead of reconnecting.
        replies = [
            feed.NonKycError("failed"),
            depth(sequence=9, timestamp=EPOCH + 1260),
            depth(timestamp=EPOCH + 1510),
        ]
        original = self.rest.side_effect

        def read(name):
            if name != "depth":
                return original(name)
            reply = replies.pop(0)
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.rest.side_effect = read
        frames = [(5, TRADES), (10, BOOK)]
        for at in (1010, 1260, 1510):
            frames += [(at, None), (at + 50, self.finish_job)]
        self.drive(frames + [(1600, None)])
        self.assertEqual([job.requested for job in self.jobs], [1010, 1260, 1510])
        self.assertEqual([type(e) for e in self.events], [Rules, Book, Book])
        self.assertEqual(self.events[-1].valid_until, 3510)

    def test_depth_checks_that_never_match_still_expire_the_book(self):
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                raise feed.NonKycError("failed", status=502)
            return original(name)

        self.rest.side_effect = read
        frames = [(5, TRADES), (10, BOOK)]
        for at in (1010, 1260, 1510, 1760):
            frames += [(at, None), (at + 50, self.finish_job)]
        self.drive(frames + [(2011, None)])
        self.assertEqual([job.requested for job in self.jobs], [1010, 1260, 1510, 1760])
        self.assertEqual([type(e) for e in self.events], [Rules, Book, str])
        self.assertIn("Reconnecting", self.events[-1])

    def test_failed_clock_and_rule_reads_still_end_the_stream(self):
        for route in ("time", "market"):
            job = Refresh(Mock(side_effect=feed.NonKycError("failed")), route, 0, None, lambda: 0)
            job.run()
            with self.assertRaises(feed.NonKycError):
                job.applicable(self.ws, None)

    def test_refresh_cannot_revive_expired_book(self):
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (2001, self.finish_job)])
        self.assertEqual([type(e) for e in self.events], [Rules, Book, str])

    def test_late_reply_cannot_publish_after_stop(self):
        started, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                started.set()
                release.wait()
            return original(name)

        def cancel():
            self.assertTrue(started.wait(2))
            self.market.stop()

        self.rest.side_effect = read
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (1100, cancel)])
        self.assertTrue(self.jobs[-1].is_alive())
        release.set()
        self.finish_job()
        self.assertEqual([type(e) for e in self.events], [Rules, Book])

    def test_periodic_market_and_clock_refresh_do_not_block_updates(self):
        release = {"market": Event(), "time": Event()}
        for gate in release.values():
            self.addCleanup(gate.set)
        original = self.rest.side_effect

        def read(name):
            if not self.jobs:
                return original(name)
            release[name].wait()
            if name == "time":
                return {"serverTime": EPOCH + 60050}
            return MARKET

        def complete():
            job = self.jobs[-1]
            self.assertTrue(job.is_alive())
            self.assertEqual(self.events[-1].at, job.requested + 200)
            release[job.route].set()
            self.finish_job()

        self.rest.side_effect = read
        frames = [(5, TRADES), (10, BOOK)]
        seq = 10
        for at in range(1000, 61001, 1000):
            seq += 1
            frames.append((at, update(seq, at)))
            if at in (30000, 60000):
                seq += 1
                frames.append((at + 200, update(seq, at + 200)))
                frames.append((at + 300, complete))
        self.drive(frames)
        self.assertEqual([job.route for job in self.jobs], ["market", "time"])
        self.assertEqual(self.events[-1].at, 61000)

    def test_depth_ordering_replacement_removal_and_gaps(self):
        book = self.open()
        self.assertEqual((book.at, book.seq, book.valid_until), (10, 10, 2000))
        self.assertIsNone(self.stream.receive(update("10", 20), 30))
        delta = update("14", 40, bids=[level("0.54999", 0), level("0.54", "3")], asks=[])
        book = self.stream.receive(delta, 90)
        self.assertEqual(book.bids, ((D("0.54"), D(3)),))
        self.assertEqual(book.valid_until, 2040)
        next_book = self.stream.receive(update(15, 100), 110)
        self.assertEqual(next_book.seq, 15)
        for seq in (10, 15, 17):
            with self.subTest(seq=seq), self.assertRaisesRegex(ValueError, "gap"):
                self.stream.receive(update(seq, 120), 130)

    def test_truncated_side_never_exposes_isolated_deep_update(self):
        with patch.object(feed, "_LIMIT", 2):
            self.open()
            book = self.stream.receive(
                update(11, 40, bids=[level("0.54", "0"), level("0.52", "9")], asks=[]), 50
            )
            self.assertEqual(len(book.bids), 1)
            self.assertEqual(book.bids[0][0], D("0.54999"))
            with self.assertRaisesRegex(ValueError, "exhausted"):
                self.stream.receive(
                    update(12, 60, bids=[level("0.54999", 0), level("0.51", "1")], asks=[]), 70
                )

    def test_quiet_rest_cannot_replace_websocket_or_reset_source_age(self):
        self.open()
        self.assertIsNone(self.stream.confirm(depth(timestamp=EPOCH + 500, sequence=11), 500, 600))
        self.assertEqual(self.stream.book.valid_until, 2000)
        wrong = depth(timestamp=EPOCH + 700, bids=[level("0.52", "1")])
        with self.assertRaisesRegex(ValueError, "disagrees"):
            self.stream.confirm(wrong, 700, 710)
        match = self.stream.confirm(depth(timestamp=EPOCH + 900), 800, 1200)
        self.assertEqual(match.valid_until, 2800)
        with self.assertRaises(TimeoutError):
            self.stream.confirm(depth(timestamp=EPOCH + 2800), 2700, 2801)

    def test_only_new_consistent_trades_after_both_snapshots(self):
        self.open()
        self.assertIsNone(self.stream.receive(prints(12, trade(-100, "old")), 40))
        self.assertIsNone(self.stream.receive(prints(13, trade(20, "early")), 60))
        new = prints(14, trade(50))
        self.assertEqual(
            self.stream.receive(new, 90),
            LiveTrade("NonKYC", "sell", D(".54999"), D("2.5"), 90, 50, 30),
        )
        self.assertIsNone(self.stream.receive(new, 100))
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.stream.receive(prints(14, trade(50, quantity="3")), 110)
        with self.assertRaisesRegex(ValueError, "Regressing"):
            self.stream.receive(prints(14, trade(120, "new")), 130)
        again = feed._Stream(RULES, (EPOCH, 0), self.stream.seen)
        again.receive(TRADES, 140)
        again.receive(BOOK, 150)
        self.assertIsNone(again.receive(new, 160))

    def test_invalid_messages_never_refresh_depth(self):
        self.open()
        for raw in (
            b"bad",
            '{"jsonrpc":"2.0","jsonrpc":"1.0"}',
            TRADES,
            BOOK,
            update(11, 100, symbol="BTC/USDT"),
            update(11, 100, bids=[level("0.56", "1")]),
            update(11, 700),
            update(11, -2200),
            prints(13, trade(90, timestampms=EPOCH + 91)),
            prints(13, trade(95, side="X")),
            prints(13, trade(95, quantity="0.00001")),
            prints(13, trade(95), trade(95, "b")),
            prints(13, trade(900)),
        ):
            with self.subTest(raw=raw), self.assertRaises(ValueError):
                self.stream.receive(raw, 100)
            self.assertEqual(self.stream.book.seq, 10)

    def test_missing_trade_subscription_and_late_book_fail_closed(self):
        self.drive([(5, BOOK), (2100, None)])
        self.assertEqual(len(self.events), 2)
        self.assertIsInstance(self.events[1], str)
        self.market.cancelled.wait.assert_called_once_with(1)

    def test_subscription_rate_limit(self):
        with patch.object(feed, "defer_reads") as defer:
            self.drive([(10, json.dumps({"error": {"code": "429"}}))])
            defer.assert_called_once_with(60)
        self.market.cancelled.wait.assert_called_once_with(60)
        self.assertIn("rate limit", self.events[-1])

    def test_websocket_rejection_preserves_retry_after(self):
        self.connect.side_effect = InvalidStatus(
            Response(429, "Too many requests", Headers({"Retry-After": "90"}))
        )
        with patch.object(feed, "defer_reads") as defer:
            self.market.run()
            defer.assert_called_once_with(90)
        self.market.cancelled.wait.assert_called_once_with(90)

    def test_retry_after_on_service_failure_delays_other_readers(self):
        self.connect.side_effect = InvalidStatus(
            Response(503, "Wait", Headers({"Retry-After": "7200"}))
        )
        with patch.object(feed, "defer_reads") as defer:
            self.market.run()
            defer.assert_called_once_with(7200)
        # The test cancels at the end of the first bounded wait.
        self.market.cancelled.wait.assert_called_once_with(3600)
        self.connect.assert_called_once()

    def test_failed_refresh_start_and_close_do_not_stop_retries(self):
        self.ws.close.side_effect = RuntimeError("private detail")
        with patch.object(Refresh, "start", side_effect=RuntimeError("private detail")):
            self.drive([(5, TRADES), (10, BOOK), (1010, None)])
        self.market.cancelled.wait.assert_called_once_with(1)
        self.socket.return_value.close.assert_called_once()
        self.assertIn("Reconnecting", self.events[-1])
        self.assertNotIn("private detail", str(self.events))

    def test_access_denied_stops_market(self):
        self.rest.side_effect = feed.NonKycError("Refused", status=403)
        self.market.run()
        self.assertTrue(self.market.cancelled.is_set())
        self.socket.assert_not_called()
        self.assertIn("stopped", self.events[-1])

    def test_no_reconnect_after_cancellation(self):
        self.market.stop()
        self.market.run()
        self.rest.assert_not_called()
        self.socket.assert_not_called()
