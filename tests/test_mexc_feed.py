"""Deterministic public feed checks. Never resolve or contact a venue."""

import json
import unittest
from copy import deepcopy
from decimal import Decimal as D
from pathlib import Path
from threading import Event
from unittest.mock import Mock, patch

from websockets.datastructures import Headers
from websockets.exceptions import ConnectionClosedError, InvalidStatus
from websockets.http11 import Response

from firomm import mexc_feed as feed
from firomm import mexc_http, venues
from firomm.mexc_http import MexcError
from firomm.mexc_wire import DEALS, DEPTH, MAX_FRAME, SYMBOL, PublicPush, decode
from firomm.model import EPOCH, Book, LiveTrade, Rules, Trade

# Fixed Protobuf fixtures pin the wire numbers independently of the decoder.
PRINT = bytes.fromhex(
    "0a3073706f74407075626c69632e61676772652e6465616c732e76332e6170692e7062403130306d73404649524f55534454"
    "1a084649524f5553445430e9e79af7a234d2131a0a180a05302e353533120131180120e8e79af7a2342a03666f6f"
)
UPDATE = bytes.fromhex(
    "0a3073706f74407075626c69632e61676772652e64657074682e76332e6170692e7062403130306d73404649524f55534454"
    "1a084649524f5553445430e8e79af7a234ca1316120d0a06302e3534393912033131302201392a023131"
)


def ack(channel):
    return json.dumps({"code": 0, "id": 0, "msg": channel})


def change(first, last, at=1000):
    push = PublicPush.FromString(UPDATE)
    push.sendTime = EPOCH + at
    push.publicAggreDepths.fromVersion = str(first)
    push.publicAggreDepths.toVersion = str(last)
    return push.SerializeToString()


class PublicFeedTests(unittest.TestCase):
    def setUp(self):
        self.data = deepcopy(venues.FIXTURES["MEXC"])
        self.data["time"] = {"serverTime": EPOCH}
        self.row = self.data["exchangeInfo"]["symbols"][0]
        self.row.update(baseAsset="FIRO", quoteAsset="USDT", permissions=["SPOT"], tradeSideType=1)
        self.row["quotePrecision"] = 5
        self.events = []
        self.market = feed.MarketFeed(self.events.append)
        self.now = 0
        self.enterContext(patch.object(feed, "_ms", side_effect=lambda: self.now))
        self.read = self.enterContext(
            patch.object(feed, "public_get", side_effect=self.data.__getitem__)
        )
        self.sock = self.enterContext(patch.object(feed.offline, "mexc_socket"))
        self.tls = self.enterContext(patch.object(feed.offline, "client_tls"))
        self.connect = self.enterContext(patch.object(feed, "connect"))
        self.ws = self.connect.return_value
        self.ws.close_code = None
        self.market.cancelled.wait = Mock(side_effect=lambda delay: self.market.stop())

    def drive(self, frames, queued=()):
        steps = iter(frames)
        buffered = iter(queued)

        def recv(timeout):
            if timeout == 0:
                try:
                    return next(buffered)
                except StopIteration:
                    raise TimeoutError from None
            self.assertGreater(timeout, 0)
            self.assertLessEqual(timeout, 1)
            try:
                self.now, message = next(steps)
            except StopIteration:
                self.market.stop()
                raise TimeoutError
            if callable(message):
                message = message()
            if message is None:
                raise TimeoutError
            return message

        self.ws.recv.side_effect = recv
        self.market.run()

    def changed_depth(self):
        data = deepcopy(self.data["depth"])
        data["lastUpdateId"] = 11
        data["bids"][0][1] = "110"
        return data

    def test_captured_market_accepts_timestamped_snapshot_only_after_a_stream_bridge(self):
        self.data.update(
            json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        )
        stamp = self.data["depth"]["timestamp"]
        self.data["time"]["serverTime"] = stamp - 200
        seq = self.data["depth"]["lastUpdateId"] + 1
        delta = change(seq, seq, stamp + 50 - EPOCH)
        self.drive([(10, ack(DEPTH)), (200, ack(DEALS)), (250, delta)])
        rules, book = self.events
        self.assertEqual(rules, Rules(D(".0001"), D(".01"), D(".001"), D(1)))
        self.assertEqual((book.seq, book.at, book.expires_at), (seq, 250, 2250))
        self.assertEqual(book.bids[0], (D(".5790"), D("110.22")))

    def test_rejects_malformed_timestamp_or_unrecognized_depth_fields(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        for bad in (False, None, 0, -1, 1798506620, "1798506620416", 32503680000000):
            with self.subTest(timestamp=bad), self.assertRaises(ValueError):
                stream.snapshot(dict(self.data["depth"], timestamp=bad), 200)
            self.assertIsNone(stream.depth.book)
        with self.assertRaises(ValueError):
            stream.snapshot(dict(self.data["depth"], timestamp=EPOCH, unknown=1), 200)

    def test_replaying_timestamped_depth_cannot_renew_a_stale_book(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        stream.snapshot(self.data["depth"], 200)
        stream.receive(change(11, 11, 300), 300)
        current = dict(self.changed_depth(), timestamp=EPOCH + 300)
        book = stream.snapshot(current, 1300, requested_at=1270)
        self.assertEqual(book.valid_until, 2300)
        for stamp in (EPOCH + 300, EPOCH + 5000):
            with self.assertRaisesRegex(ValueError, "Delayed"):
                stream.snapshot(dict(current, timestamp=stamp), 2300, requested_at=2270)

    def test_pinned_transport_bridge_and_deduplicated_trades(self):
        self.drive(
            [
                (10, ack(DEPTH)),
                (40, ack(DEALS)),
                (100, change(9, 11, 100)),
                (200, None),
                (1010, PRINT),
                (1020, PRINT),
                (1030, change(12, 12)),
            ]
        )
        self.sock.assert_called_once_with("wbs-api.mexc.com", timeout=5)
        self.connect.assert_called_once_with(
            "wss://wbs-api.mexc.com/ws",
            sock=self.sock.return_value,
            ssl=self.tls.return_value,
            server_hostname="wbs-api.mexc.com",
            proxy=None,
            compression=None,
            user_agent_header=None,
            open_timeout=5,
            close_timeout=1,
            ping_interval=None,
            max_size=MAX_FRAME,
            max_queue=16,
        )
        self.assertEqual(
            [json.loads(c.args[0]) for c in self.ws.send.call_args_list],
            [{"method": "SUBSCRIPTION", "params": [c]} for c in (DEPTH, DEALS)],
        )
        self.assertEqual(
            [c.args[0] for c in self.read.call_args_list],
            ["defaultSymbols", "exchangeInfo", "time", "depth"],
        )
        rules, book, trade, next_book = self.events
        self.assertEqual(rules, Rules(D(".00001"), D(".01"), D(".1"), D(1)))
        self.assertEqual((book.seq, book.at, book.bids[0][1]), (11, 200, D(110)))
        self.assertEqual(book.expires_at, 2100)
        self.assertEqual(trade, LiveTrade("MEXC", "buy", D(".553"), D(1), 1010, 1000))
        self.assertEqual((next_book.seq, next_book.at), (12, 1030))
        self.assertEqual(next_book.expires_at, 3000)
        self.ws.close.assert_called_once()
        self.assertIsNone(venues.live_rules("MEXC"))

    def test_clock_uncertainty_is_charged_to_trade_age(self):
        def read(name):
            if name == "time":
                self.now = 90
                return {"serverTime": EPOCH + 50}
            return self.data[name]

        self.read.side_effect = read
        self.drive([(100, ack(DEPTH)), (300, ack(DEALS)), (1010, PRINT)], [change(11, 11, 300)])
        self.assertEqual(self.events[1].expires_at, 2250)
        trade = self.events[-1]
        self.assertEqual((trade.at, trade.executed_at), (1010, 950))
        self.assertEqual(trade.uncertainty_ms, 60)

    def test_slow_clock_read_never_opens_socket(self):
        def read(name):
            if name == "time":
                self.now = 1001
            return self.data[name]

        self.read.side_effect = read
        self.market.run()
        self.sock.assert_not_called()
        self.assertEqual(list(map(type, self.events)), [str])

    def test_clock_jump_interrupts_a_confirmed_book(self):
        with (
            patch.object(feed, "_CLOCK_INTERVAL", 1001),
            patch.object(feed.Refresh, "start", feed.Refresh.run),
        ):
            self.drive(
                [(10, ack(DEPTH)), (200, ack(DEALS)), (1001, None), (1010, PRINT)],
                [change(11, 11, 200)],
            )
        self.assertEqual(list(map(type, self.events)), [Rules, Book, str])
        self.assertEqual(self.read.call_args.args, ("time",))

    def test_quiet_socket_rechecks_rest_but_never_opens_without_a_bridge(self):
        with patch.object(feed.Refresh, "start", feed.Refresh.run):
            self.drive(
                [(10, ack(DEPTH)), (50, ack(DEALS))] + [(i, None) for i in range(100, 20500, 100)]
            )
        self.assertEqual(self.read.call_count, 3 + 20)
        self.assertEqual(json.loads(self.ws.send.call_args.args[0]), {"method": "PING"})
        self.assertEqual(list(map(type, self.events)), [Rules, str])

    def test_blocked_depth_cannot_mask_delta_or_freshen_its_replacement(self):
        self._blocked_refresh("depth")

    def test_blocked_clock_resample_does_not_prevent_updates(self):
        self._blocked_refresh("time")

    def test_late_rest_access_denial_blocks_the_next_connection_after_recv_fails(self):
        started, release = Event(), Event()
        self.addCleanup(release.set)

        def read(name):
            if name != "depth" or len(self.events) < 2:
                return self.data[name]
            started.set()
            release.wait(2)
            raise MexcError("denied", status=403)

        def disconnect():
            self.assertTrue(started.wait(2))
            raise ConnectionClosedError(None, None)

        self.read.side_effect = read
        # The refusal arrives after the stream is gone, during reconnect backoff.
        self.market.cancelled.wait.side_effect = lambda _: release.set()
        self.drive(
            [(10, ack(DEPTH)), (200, ack(DEALS)), (1200, None), (1250, disconnect)],
            [change(11, 11, 200)],
        )
        self.assertEqual(self.read.call_count, 5)
        self.connect.assert_called_once()
        self.assertIn("access refused", self.events[-1])

    def _blocked_refresh(self, route):
        started, release = Event(), Event()
        self.addCleanup(release.set)
        jobs = []
        refresh = feed.Refresh

        def track(*args):
            job = refresh(*args)
            jobs.append(job)
            return job

        def read(name):
            if not jobs:
                return self.data[name]
            started.set()
            release.wait(5)
            if name == "time":
                return {"serverTime": EPOCH + 1300}
            return dict(self.changed_depth(), lastUpdateId=12)

        def deliver_delta():
            self.assertTrue(started.wait(2))
            self.assertTrue(jobs[-1].is_alive())
            return change(12, 12, 1900)

        def complete():
            self.assertEqual(self.events[-1].seq, 12)
            release.set()
            jobs[-1].join(2)
            self.assertFalse(jobs[-1].is_alive())

        # The initial book expires at 2200. Its successor arrives at 2000,
        # before REST returns. REST has no authority to move that deadline.
        self.read.side_effect = read
        with (
            patch.object(feed, "Refresh", side_effect=track),
            patch.object(feed, "_CLOCK_INTERVAL", 1200 if route == "time" else 60000),
        ):
            self.drive(
                [
                    (10, ack(DEPTH)),
                    (200, ack(DEALS)),
                    (1200, None),
                    (2000, deliver_delta),
                    (2200 if route == "time" else 2250, complete),
                    (2300, change(13, 13, 2300)),
                ],
                [change(11, 11, 200)],
            )
        self.assertEqual([job.route for job in jobs], [route])
        self.assertEqual([b.seq for b in self.events if isinstance(b, Book)], [11, 12, 13])
        self.assertEqual(self.events[2].expires_at, 3900)
        self.assertFalse(any(isinstance(e, str) for e in self.events))

    def test_quiet_book_survives_missed_depth_checks_until_its_own_deadline(self):
        # The book from 200 expires at 2200. A failed read and a cached older
        # answer prove nothing, so ask again instead of reconnecting.
        replies = [MexcError("failed"), self.data["depth"], self.changed_depth()]

        def read(name):
            if name != "depth" or len(self.events) < 2:
                return self.data[name]
            reply = replies.pop(0) if replies else self.changed_depth()
            if isinstance(reply, Exception):
                raise reply
            return reply

        self.read.side_effect = read
        with patch.object(feed.Refresh, "start", feed.Refresh.run):
            self.drive(
                [(10, ack(DEPTH)), (200, ack(DEALS))] + [(at, None) for at in range(1200, 2700, 50)],
                [change(11, 11, 200)],
            )
        calls = [c.args[0] for c in self.read.call_args_list]
        self.assertEqual(calls[3:], ["depth"] * 4)
        books = [e for e in self.events if isinstance(e, Book)]
        self.assertEqual([(b.at, b.valid_until) for b in books], [(200, 2200), (1700, 3700)])
        self.assertFalse(any(isinstance(e, str) for e in self.events))

    def test_depth_checks_that_never_match_still_expire_the_book(self):
        def read(name):
            if name == "depth" and len(self.events) >= 2:
                raise MexcError("failed", status=502)
            return self.data[name]

        self.read.side_effect = read
        with patch.object(feed.Refresh, "start", feed.Refresh.run):
            self.drive(
                [(10, ack(DEPTH)), (200, ack(DEALS))] + [(at, None) for at in range(1200, 2400, 50)],
                [change(11, 11, 200)],
            )
        # The opening baseline, then one check every 250 ms from 1200 to 2200.
        self.assertEqual([c.args[0] for c in self.read.call_args_list][3:], ["depth"] * 6)
        self.assertEqual([type(e) for e in self.events], [Rules, Book, str])
        self.assertIn("Reconnecting", self.events[-1])

    def test_refused_limited_or_failed_clock_reads_still_end_the_stream(self):
        for route, failure in (
            ("depth", MexcError("denied", status=403)),
            ("depth", MexcError("limit", status=429, retry_after=60)),
            ("depth", MexcError("cooldown", status=503, retry_after=60)),
            ("depth", MexcError("unknown", status=404)),
            ("time", MexcError("failed")),
        ):
            job = feed.Refresh(Mock(side_effect=failure), route, 0, None, lambda: 0)
            job.run()
            with self.assertRaises(MexcError):
                job.applicable(self.ws, None)

    def test_failed_refresh_start_and_close_do_not_stop_retries(self):
        self.ws.close.side_effect = RuntimeError("private detail")
        with patch.object(feed.Refresh, "start", side_effect=RuntimeError("private detail")):
            self.drive([(10, ack(DEPTH)), (200, ack(DEALS)), (1200, None)], [change(11, 11, 200)])
        self.market.cancelled.wait.assert_called_once_with(1)
        self.sock.return_value.close.assert_called_once()
        self.assertIn("Reconnecting", self.events[-1])
        self.assertNotIn("private detail", str(self.events))

    def test_print_before_delayed_first_gap_cannot_fill(self):
        self.drive([(10, ack(DEPTH)), (200, ack(DEALS)), (1010, PRINT), (1100, change(12, 13))])
        self.assertEqual(list(map(type, self.events)), [Rules, str])

    def test_print_redelivered_after_late_bridge_cannot_fill(self):
        self.drive(
            [
                (10, ack(DEPTH)),
                (200, ack(DEALS)),
                (1010, PRINT),
                (1020, change(11, 11, 1020)),
                (1030, PRINT),
            ]
        )
        self.assertEqual(list(map(type, self.events)), [Rules, Book])
        self.assertEqual(self.events[1].at, 1020)

    def test_delayed_depth_cannot_restart_its_source_clock(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        self.assertIsNone(stream.snapshot(self.data["depth"], 200))
        stream.receive(change(11, 11, 250), 1190)
        (book,) = stream.receive(change(12, 12, 300), 2180)
        self.assertEqual((book.at, book.expires_at), (2180, 2300))
        stream.check(2300)
        with self.assertRaises(TimeoutError):
            stream.check(2301)

    def test_expired_buffered_delta_cannot_open_a_snapshot(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        stream.receive(change(9, 11, 100), 600)
        with self.assertRaises(TimeoutError):
            stream.snapshot(self.data["depth"], 2101)

    def test_quiet_bridged_stream_allows_only_matching_rest_confirmation(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        self.assertIsNone(stream.snapshot(self.data["depth"], 200))
        self.assertIsNone(stream.snapshot(self.data["depth"], 1200))
        (book,) = stream.receive(change(11, 11, 1300), 1300)
        self.assertEqual(book.expires_at, 3300)
        confirmation = stream.snapshot(self.changed_depth(), 2300)
        self.assertEqual((confirmation.seq, confirmation.at), (11, 2300))
        stream.check(4300)
        with self.assertRaises(ValueError):
            stream.receive(change(11, 12, 4300), 4300)

    def test_rest_confirmation_spends_its_request_time_from_the_freshness_budget(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        self.assertIsNone(stream.snapshot(self.data["depth"], 200))
        stream.receive(change(11, 11, 300), 300)
        book = stream.snapshot(self.changed_depth(), 2100, requested_at=1300)
        self.assertEqual((book.at, book.valid_until), (2100, 3300))
        with self.assertRaises(TimeoutError):
            stream.check(3301)

    def test_queued_snapshot_boundary_then_gap_invalidates(self):
        self.drive(
            [
                (10, ack(DEPTH)),
                (200, ack(DEALS)),
                (999, change(8, 10)),
                (1000, UPDATE),
                (1010, change(13, 14)),
                (1020, PRINT),
            ]
        )
        self.assertEqual([b.seq for b in self.events if isinstance(b, Book)], [11])
        self.assertIsInstance(self.events[-1], str)
        self.assertFalse(any(isinstance(e, Trade) for e in self.events))

    def test_first_queued_gap_blocks_opening_book(self):
        self.drive([(10, ack(DEPTH)), (200, ack(DEALS))], [change(13, 14, 200)])
        self.assertEqual(list(map(type, self.events)), [Rules, str])

    def test_gap_after_queued_bridge_blocks_publication(self):
        self.drive(
            [(10, ack(DEPTH)), (100, change(8, 10, 100)), (200, ack(DEALS))],
            [change(9, 11, 200), change(13, 14, 200)],
        )
        self.assertEqual(list(map(type, self.events)), [Rules, str])

    def test_first_queued_overlap_is_applied_before_publication(self):
        self.drive([(10, ack(DEPTH)), (200, ack(DEALS))], [change(9, 12, 200)])
        self.assertEqual([b.seq for b in self.events if isinstance(b, Book)], [12])

    def test_missing_second_ack_cannot_start_a_book(self):
        self.drive([(10, ack(DEPTH)), (1000, UPDATE), (1001, PRINT), (5001, None)])
        self.assertEqual(list(map(type, self.events)), [Rules, str])
        self.assertEqual(self.read.call_count, 3)

    def test_older_snapshot_waits_for_newer_baseline_and_checks_continuity(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        stream.receive(change(11, 13), 1000)
        self.assertIsNone(stream.snapshot(self.data["depth"], 1100))
        book = stream.snapshot(dict(self.data["depth"], lastUpdateId=11), 2100)
        self.assertEqual((book.seq, book.expires_at), (13, 3000))
        for seq in (10, 14):
            self.assertIsNone(stream.snapshot(dict(self.data["depth"], lastUpdateId=seq), 2900))
            self.assertEqual(stream.depth.book.seq, 13)
            self.assertEqual(stream.expires_at, 3000)
        with self.assertRaises(TimeoutError):
            stream.check(3001)

    def test_ignore_presnapshot_prints_and_require_id_current_time_and_aggressor(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        self.assertFalse(stream.receive(PRINT, 1001))
        stream.snapshot(self.data["depth"], 1002)
        self.assertFalse(stream.receive(PRINT, 1003))
        stream.receive(change(11, 11, 1004), 1004)
        push = PublicPush.FromString(PRINT)
        push.sendTime = EPOCH + 1050
        row = push.publicAggreDeals.deals[0]
        row.time = EPOCH + 1030
        row.tradeType = 2
        self.assertEqual(
            list(stream.receive(push.SerializeToString(), 1051)),
            [LiveTrade("MEXC", "sell", D(".553"), D(1), 1051, 1030)],
        )
        for key, value in [("tradeId", ""), ("tradeType", 0), ("time", EPOCH + 3000)]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                bad = deepcopy(push)
                setattr(bad.publicAggreDeals.deals[0], key, value)
                stream.receive(bad.SerializeToString(), 1055)
        stream.snapshot(self.changed_depth(), 2200)
        push.sendTime = EPOCH + 3500
        row.tradeId = "older"
        self.assertFalse(stream.receive(push.SerializeToString(), 3500))
        with self.assertRaises(ValueError):
            stream.receive(PRINT, 3500)
        with self.assertRaises(TimeoutError):
            stream.receive(PRINT, 4201)

    def test_trade_executed_after_frame_sent_is_invalid(self):
        push = PublicPush.FromString(PRINT)
        push.sendTime = EPOCH + 990
        self.drive(
            [(10, ack(DEPTH)), (200, ack(DEALS)), (1010, push.SerializeToString())],
            [change(11, 11, 200)],
        )
        self.assertEqual(list(map(type, self.events)), [Rules, Book, str])

    def test_batch_is_published_in_execution_order(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        stream.snapshot(self.data["depth"], 200)
        stream.receive(change(11, 11, 300), 300)
        push = PublicPush.FromString(PRINT)
        rows = push.publicAggreDeals.deals
        rows.add().CopyFrom(rows[0])
        rows[1].tradeId = "earlier"
        rows[1].time = EPOCH + 950
        trades = stream.receive(push.SerializeToString(), 1010)
        self.assertEqual([trade.executed_at for trade in trades], [950, 1000])

    def test_identical_prints_deduplicate_but_conflicts_fail_the_whole_batch(self):
        stream = feed._Stream(venues.RULES["MEXC"], EPOCH, {})
        stream.snapshot(self.data["depth"], 200)
        stream.receive(change(11, 11, 300), 300)
        push = PublicPush.FromString(PRINT)
        rows = push.publicAggreDeals.deals
        rows.add().CopyFrom(rows[0])
        rows[1].quantity = "4"
        with self.assertRaises(ValueError):
            stream.receive(push.SerializeToString(), 1010)
        self.assertFalse(stream.seen)
        rows[1].quantity = "1.00"
        self.assertEqual(len(stream.receive(push.SerializeToString(), 1020)), 1)
        self.assertFalse(stream.receive(PRINT, 1030))
        rows[0].tradeType = 2
        with self.assertRaises(ValueError):
            stream.receive(push.SerializeToString(), 1040)

    def test_bad_frame_or_channel_never_reaches_trading(self):
        push = PublicPush.FromString(UPDATE)
        push.publicAggreDeals.deals.add(tradeType=1)
        for raw in (
            b"",
            b"\xff",
            bytes(MAX_FRAME + 1),
            UPDATE.replace(SYMBOL.encode(), b"FAKEUSDT"),
            PRINT.replace(DEALS.encode(), DEPTH.encode()),
            push.SerializeToString(),
        ):
            with self.assertRaises(ValueError):
                decode(raw)
        self.drive([(10, ack(DEPTH)), (200, ack(DEALS)), (250, b"bad protobuf")], [change(11, 11, 200)])
        self.assertEqual(list(map(type, self.events)), [Rules, Book, str])

    def test_unsupported_symbols_and_invalid_rules_fail_closed(self):
        for change in (
            {"code": False},
            {"code": "0"},
            {"code": 0.0},
            {"code": 403},
            {"code": 0, "msg": "denied"},
            {"code": 0, "timestamp": None},
            {"code": 0, "data": "FIROUSDT"},
            {"code": 0, "data": ["OTHER"]},
        ):
            with self.subTest(change=change), self.assertRaises(ValueError):
                feed._rules(dict(self.data["defaultSymbols"], **change), self.data["exchangeInfo"])
        for key, value in [
            ("symbol", "NOTFIRO"),
            ("isSpotTradingAllowed", False),
            ("status", "2"),
            ("tradeSideType", "3"),
            ("orderTypes", ["LIMIT"]),
            ("baseAsset", "ETH"),
            ("permissions", []),
            ("baseSizePrecision", "NaN"),
            ("quoteAmountPrecision", "0"),
            ("baseAssetPrecision", True),
            ("quotePrecision", -1),
        ]:
            with self.subTest(key=key), self.assertRaises(ValueError):
                feed._rules(self.data["defaultSymbols"], {"symbols": [dict(self.row, **{key: value})]})
        self.data["defaultSymbols"]["data"] = []
        self.market.run()
        self.sock.assert_not_called()
        self.assertEqual(list(map(type, self.events)), [str])

    def test_redirect_refused_without_followup(self):
        self.connect.side_effect = InvalidStatus(
            Response(302, "Found", Headers({"Location": "blocked"}))
        )
        self.market.run()
        self.assertEqual(self.connect.call_count, 1)
        self.assertIn("refused", self.events[-1])
        self.assertNotIn("blocked", self.events[-1])

    def test_websocket_throttle_applies_to_fresh_connections(self):
        self.enterContext(patch.object(mexc_http, "_retry_at", 0))
        self.enterContext(patch.object(mexc_http, "time"))
        mexc_http.time.monotonic.return_value = 30
        self.connect.side_effect = InvalidStatus(Response(429, "Wait", Headers({"Retry-After": "80"})))
        self.market.run()
        self.assertEqual(mexc_http._retry_at, 110)
        with (
            patch.object(feed, "public_get", mexc_http.public_get),
            patch.object(mexc_http, "_Connection") as connection,
        ):
            replacement = feed.MarketFeed(self.events.append)
            replacement.cancelled.wait = Mock(side_effect=lambda _: replacement.stop())
            replacement.run()
        connection.assert_not_called()
        self.assertEqual(self.connect.call_count, 1)
        self.assertIn("rate limit", self.events[-1])

    def test_long_backoff_does_not_overflow_platform_wait(self):
        self.connect.side_effect = InvalidStatus(
            Response(429, "Wait", Headers({"Retry-After": "999999999"}))
        )
        with patch.object(feed, "defer_reads") as defer:
            self.market.run()
            defer.assert_called_once_with(86400)
        self.market.cancelled.wait.assert_called_once_with(3600)

    def test_long_service_retry_waits_for_the_full_delay(self):
        self.connect.side_effect = InvalidStatus(
            Response(503, "Wait", Headers({"Retry-After": "7201"}))
        )
        waits = []

        def wait(seconds):
            waits.append(seconds)
            if len(waits) == 3:
                self.market.stop()

        self.market.cancelled.wait.side_effect = wait
        with patch.object(feed, "defer_reads") as defer:
            self.market.run()
            defer.assert_called_once_with(7201)
        self.assertEqual(waits, [3600, 3600, 1])
        self.connect.assert_called_once()

    def test_subscription_throttle_is_shared_with_other_readers(self):
        self.enterContext(patch.object(mexc_http, "_retry_at", 0))
        self.enterContext(patch.object(mexc_http, "time"))
        mexc_http.time.monotonic.return_value = 30
        self.drive([(10, '{"code":429,"msg":"wait"}')])
        self.assertEqual(mexc_http._retry_at, 90)
        self.market.cancelled.wait.assert_called_once_with(60)
        with self.assertRaises(MexcError):
            mexc_http._budget(1)

    def test_throttling_backoff_and_explicit_stop(self):
        self.read.side_effect = [
            MexcError("private detail", status=429, retry_after=65),
            OSError("private detail"),
            MexcError("private detail", status=403),
        ]
        self.market.cancelled.wait.side_effect = None
        self.market.run()
        self.assertEqual([c.args[0] for c in self.market.cancelled.wait.call_args_list][:2], [65, 2])
        self.assertNotIn("private detail", str(self.events))
        self.assertTrue(self.market.cancelled.is_set())
        self.market.run()
        self.assertEqual(self.read.call_count, 3)
        self.sock.assert_not_called()
