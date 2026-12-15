"""NonKYC v2/JSON-RPC public feed tests using local example messages only."""

import json
import unittest
from contextvars import copy_context
from dataclasses import replace
from datetime import UTC, datetime
from decimal import Decimal as D
from threading import Event
from unittest.mock import Mock, patch

from websockets.datastructures import Headers
from websockets.exceptions import InvalidStatus
from websockets.http11 import Response

from firomm import nonkyc_feed as feed
from firomm import venues
from firomm.engine import Engine
from firomm.model import EPOCH, Book, LiveTrade, Rules, preset
from firomm.reads import read_json
from firomm.refresh import Refresh
from firomm.worker import Market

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
        self.timeouts = []
        self.addCleanup(self.assertEqual, self.timeouts, [])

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

    def wait_for_release(self, gate):
        if not gate.wait(5):
            # Refresh.run redacts exceptions. Surface failures on the test thread.
            self.timeouts.append("Refresh did not receive its release signal.")
            raise TimeoutError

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

    def test_superseded_timeout_does_not_interrupt_current_depth(self):
        with patch("firomm.reads.time") as clock, self.assertRaises(feed.NonKycError) as timeout:
            clock.monotonic.side_effect = [0, 0, 5.1]
            read_json(
                Mock(), "/depth", {}, error=feed.NonKycError, defer_reads=Mock(), account_time=None
            )
        self.assertTrue(timeout.exception.timed_out)
        self._supersede_depth(timeout.exception)

    def test_superseded_malformed_response_still_interrupts_current_depth(self):
        self._supersede_depth(feed.NonKycError("invalid response"), interrupts=True)

    def test_superseded_service_cooldown_still_interrupts_the_stream(self):
        self._supersede_depth(
            feed.NonKycError("cooldown", status=503, retry_after=120), interrupts=True
        )
        self.market.cancelled.wait.assert_called_once_with(120)

    def test_superseded_access_denial_still_stops_the_stream(self):
        self._supersede_depth(feed.NonKycError("denied", status=403), interrupts=True)
        self.assertIn("access refused", self.events[-1])

    def _supersede_depth(self, failure=None, *, interrupts=False):
        started, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.rest.side_effect

        def read(name):
            if name != "depth":
                return original(name)
            started.set()
            self.wait_for_release(release)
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
        last = str if interrupts else LiveTrade
        self.assertEqual([type(e) for e in self.events], [Rules, Book, Book, last])
        self.assertEqual(self.events[2].valid_until, 3790)

    def test_refresh_cannot_revive_expired_book(self):
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (2001, self.finish_job)])
        self.assertEqual([type(e) for e in self.events], [Rules, Book, str])

    def test_already_completed_refusal_takes_priority_over_expiry(self):
        def refusal(job):
            job.reply = feed.NonKycError("denied", status=451)

        with patch.object(Refresh, "start", refusal):
            self.drive([(5, TRADES), (10, BOOK), (1010, None), (2001, None)])
        self.assertIn("access refused", self.events[-1])
        self.market.cancelled.wait.assert_not_called()

    def test_refusal_while_closing_expired_stream_prevents_reconnect(self):
        release = Event()
        self.addCleanup(release.set)
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                self.wait_for_release(release)
                raise feed.NonKycError("denied", status=451)
            return original(name)

        def close():
            release.set()
            self.finish_job()

        self.ws.close.side_effect = close
        self.rest.side_effect = read
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (2001, None)])
        self.assertIn("access refused", self.events[-1])
        self.assertEqual(self.market.stop_reason, self.events[-1])
        self.market.cancelled.wait.assert_not_called()

    def test_closed_socket_does_not_hide_completed_refusal(self):
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                self.ws.close_code = 1001
                raise feed.NonKycError("denied", status=403)
            return original(name)

        self.rest.side_effect = read
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (1100, self.finish_job)])
        self.assertIn("access refused", self.events[-1])
        self.market.cancelled.wait.assert_not_called()

    def test_current_book_timeout_still_interrupts(self):
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                raise feed.NonKycError("timeout", timed_out=True)
            return original(name)

        self.rest.side_effect = read
        self.drive([(5, TRADES), (10, BOOK), (1010, None), (1100, self.finish_job)])
        self.assertIn("Reconnecting", self.events[-1])

    def test_late_reply_cannot_publish_after_stop(self):
        started, release = Event(), Event()
        self.addCleanup(release.set)
        original = self.rest.side_effect

        def read(name):
            if name == "depth":
                started.set()
                self.wait_for_release(release)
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
            self.wait_for_release(release[name])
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

    def test_snapshot_cannot_publish_more_than_the_requested_depth(self):
        bids = [level(f"0.{54999 - i}", "1") for i in range(101)]
        self.stream.receive(TRADES, 0)
        with self.assertRaisesRegex(ValueError, "exceeds requested depth"):
            self.stream.receive(frame("snapshotOrderbook", depth(bids=bids), timestamp=EPOCH, id=1), 1)
        self.assertIsNone(self.stream.book)

    def test_gap_invalidates_pending_exit_before_socket_close(self):
        # The worker and feed normally run in separate live-rule contexts.
        with patch.object(feed, "MarketFeed"):
            market = Market("NonKYC", EPOCH, 0)
        self.market.publish = market.publish
        venues.use_live_rules({"NonKYC": RULES})
        self.addCleanup(venues.use_live_rules, {})
        worker = copy_context()
        config = replace(preset("Protected range"), venue="NonKYC", live=True, single=True)
        book = venues._book("NonKYC", [("0.5499", "1000")], [("0.5501", "1000")], EPOCH, 10)
        engine = Engine(config, events=[book])
        engine.start()
        engine.command("pause")
        rows = {"bids": [level("0.5499", "1000")], "asks": [level("0.5501", "1000")]}
        initial = frame("snapshotOrderbook", depth(**rows), timestamp=EPOCH, id=1)

        def delta(seq):
            def receive():
                worker.run(market.update, engine, lambda: self.now / 1000)
                if seq == 13:
                    exit_config = replace(
                        config, exit_confirmed=True, exit_qty=D(10), exit_price=D(".54"), exit_loss=D(1)
                    )
                    engine.command("exit", exit_config)
                    self.assertEqual(engine.broker.active[0].arrival, EPOCH + 2500)
                return update(seq, self.now, **rows)

            return receive

        def close():
            # Let the worker pass the exit deadline while close is still in progress.
            worker.run(market.update, engine, lambda: 2.55)

        self.ws.close.side_effect = close
        self.drive(
            [
                (0, TRADES),
                (0, initial),
                (900, delta(11)),
                (1800, delta(12)),
                (2350, delta(13)),
                (2400, delta(15)),
            ]
        )
        self.assertEqual(self.now, 2400)
        self.assertEqual(engine.now, EPOCH + 2550)
        self.assertEqual(engine.status, "Paused")
        self.assertFalse(
            engine.broker.executions or engine.broker.active or engine.ledgers["NonKYC"].reserves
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
