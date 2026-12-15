import json
import os
import unittest
from copy import deepcopy
from dataclasses import replace
from decimal import Decimal as D
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.model import EPOCH, VENUES, Book, Trade
from firomm.venues import (
    FIXTURES,
    RULES,
    Biconomy,
    Mexc,
    NonKYC,
    account_fee,
    biconomy_rules,
    demo,
    local_path,
    mexc_rules,
    record,
    replay,
    restoration,
    write_event,
)


def depth(first, last, at=EPOCH):
    frame = deepcopy(FIXTURES["MEXC"]["decoded"])
    frame["sendTime"] = str(at)
    frame["publicAggreDepths"].update(fromVersion=str(first), toVersion=str(last))
    return frame


class Adapters(unittest.TestCase):
    def test_pair_rules_and_fee_units(self):
        self.assertEqual(RULES["MEXC"].min_qty, D(".1"))
        self.assertEqual(RULES["MEXC"].step, D(".01"))
        with self.assertRaises(ValueError):
            mexc_rules({"code": 200, "data": []}, FIXTURES["MEXC"]["exchangeInfo"])
        info = deepcopy(FIXTURES["MEXC"]["exchangeInfo"])
        info["symbols"][0]["status"] = "2"
        with self.assertRaises(ValueError):
            mexc_rules(FIXTURES["MEXC"]["defaultSymbols"], info)
        symbols = deepcopy(FIXTURES["Biconomy"]["symbols"])
        symbols["data"][0].update(minQuantityBase="3", minQuantityQuote="7")
        rule = biconomy_rules(symbols)
        self.assertEqual((rule.min_qty, rule.min_value), (D(3), D(7)))
        self.assertEqual(account_fee(FIXTURES["NonKYC"]["market"]["feePercent"]), D(".002"))
        for percent in ("NaN", "100", "-1", "1e-3", 0.2):
            with self.assertRaises(ValueError):
                account_fee(percent)

    def test_network_fee_and_unknown_or_disabled_network(self):
        route = "NonKYC", "Biconomy", D(".55"), D(0)
        self.assertEqual(restoration(*route), D(".011"))
        self.assertIsNone(restoration(*route, "Spark"))
        self.assertIsNone(restoration(*route, "unknown"))
        with patch.dict(FIXTURES["Biconomy"]["networks"]["FIRO"], deposit=False):
            self.assertIsNone(restoration(*route))
        with patch.dict(FIXTURES["NonKYC"]["networks"]["FIRO"], feeFIRO=None):
            self.assertIsNone(restoration(*route))

    def test_mexc_snapshot_bridge_failure_and_rebuild(self):
        feed = Mexc()
        snapshot = FIXTURES["MEXC"]["depth"]
        for frame in (depth(6, 8), depth(9, 11), depth(12, 13)):
            self.assertIsNone(feed.ingest(frame, EPOCH))
        self.assertIsNone(feed.ingest(dict(snapshot, lastUpdateId=5), EPOCH))
        book = feed.ingest(snapshot, EPOCH + 500)
        self.assertEqual((book.seq, book.at, book.bids[0][1]), (13, EPOCH + 500, D(110)))
        with self.assertRaisesRegex(ValueError, "sequence gap"):
            feed.ingest(depth(15, 15, EPOCH + 800), EPOCH + 800)
        self.assertFalse(feed.fresh())
        self.assertIsNone(feed.ingest(depth(15, 15), EPOCH + 900))
        rebuilt = feed.ingest(dict(snapshot, lastUpdateId=15), EPOCH + 1000)
        self.assertEqual(rebuilt.seq, 15)
        self.assertEqual(rebuilt.bids[0][1], D(100))
        frame = depth(16, 17, EPOCH + 1200)
        frame["publicAggreDepths"]["bids"][0]["quantity"] = "0"
        self.assertEqual(feed.ingest(frame, EPOCH + 1200).bids[0][0], D(".5496"))

    def test_mexc_quiet_confirmation_never_rewinds_or_skips_the_socket(self):
        clock = [0]
        feed = Mexc(lambda: clock[0], allow_snapshot=True)
        snapshot = FIXTURES["MEXC"]["depth"]
        initial = feed.ingest(snapshot, EPOCH)
        for sequence in (9, 11):
            clock[0] += 1.5
            # Unrelated versions are ignored before interpreting their levels.
            self.assertIsNone(feed.ingest(dict(snapshot, lastUpdateId=sequence, bids=[]), EPOCH + 1500))
            self.assertIs(feed.book, initial)
        self.assertFalse(feed.fresh())
        self.assertEqual(feed.ingest(depth(11, 11), EPOCH + 3100).seq, 11)
        with self.assertRaisesRegex(ValueError, "sequence gap"):
            feed.ingest(depth(13, 13), EPOCH + 3200)
        self.assertIsNone(feed.book)

    def test_mexc_gap_or_overlap_beyond_initial_bridge(self):
        for first in (11, 13):
            feed = Mexc()
            feed.ingest(depth(9, 11), EPOCH)
            feed.ingest(depth(first, 14), EPOCH)
            with self.assertRaisesRegex(ValueError, "resnapshot"):
                feed.ingest(FIXTURES["MEXC"]["depth"], EPOCH)
            self.assertIsNone(feed.book)

    def test_mexc_delayed_exchange_timestamp_after_snapshot(self):
        feed = Mexc()
        feed.ingest(depth(9, 11, 1000), 1100)
        snapshot = feed.ingest(FIXTURES["MEXC"]["depth"], 1500)
        update = feed.ingest(depth(12, 12, 1200), 1600)
        self.assertEqual((snapshot.at, update.at, update.seq), (1500, 1600, 12))
        with self.assertRaisesRegex(ValueError, "regressing UTC time"):
            feed.ingest(depth(13, 13, 1400), 1550)

    def test_nonkyc_absolute_changes_and_gap(self):
        feed = NonKYC()
        snapshot = FIXTURES["NonKYC"]["snapshot"]
        feed.ingest(snapshot, EPOCH)
        change = {
            "method": "updateOrderbook",
            "params": {
                "symbol": "FIRO/USDT",
                "sequence": "334",
                "timestamp": EPOCH + 1,
                "bid": [{"price": "0.5499", "size": "1.01"}],
                "ask": [{"price": "0.5501", "size": "0"}],
            },
        }
        book = feed.ingest(change, EPOCH + 1)
        self.assertEqual(book.bids[0][1], D("1.01"))
        self.assertEqual(book.asks[0][0], D(".5504"))
        change["params"]["sequence"] = "336"
        with self.assertRaisesRegex(ValueError, "gap"):
            feed.ingest(change, EPOCH + 2)
        change["params"]["sequence"] = "335"
        with self.assertRaisesRegex(ValueError, "resnapshot"):
            feed.ingest(change, EPOCH + 3)
        self.assertIsNotNone(feed.ingest(snapshot, EPOCH + 4))

    def test_heartbeat_never_freshens_depth_and_backoff_is_local(self):
        clock = [0]
        feed, other = NonKYC(lambda: clock[0]), Biconomy(lambda: clock[0])
        snapshot = FIXTURES["NonKYC"]["snapshot"]
        feed.ingest(snapshot, EPOCH)
        clock[0] = 2
        self.assertTrue(feed.fresh())
        clock[0] = 20
        self.assertFalse(feed.connected())
        feed.heartbeat()
        self.assertTrue(feed.connected())
        self.assertFalse(feed.fresh())
        feed.throttle()
        clock[0] = 21
        feed.throttle()
        self.assertEqual(feed.retry_at, 23)
        with self.assertRaisesRegex(ValueError, "throttled"):
            feed.ingest(snapshot, EPOCH)
        other.ingest(FIXTURES["Biconomy"]["depth"], EPOCH)
        self.assertTrue(other.fresh())
        with self.assertRaisesRegex(ValueError, "throttled"):
            other.ingest({"code": 429}, EPOCH)
        with self.assertRaisesRegex(ValueError, "throttled"):
            other.ingest(FIXTURES["Biconomy"]["depth"], EPOCH)
        self.assertFalse(other.fresh())
        clock[0] = 23
        feed.ingest(snapshot, EPOCH)
        self.assertEqual(feed.delay, 1)

    def test_wrong_symbols_non_depth_messages_and_pool_data_rejected(self):
        snapshot = FIXTURES["NonKYC"]["snapshot"]
        for feed, frame in (
            (Mexc(), dict(depth(9, 11), symbol="OTHER")),
            (Mexc(), dict(depth(9, 11), channel="private")),
            (Biconomy(), dict(FIXTURES["Biconomy"]["depth"], code=429)),
            (Biconomy(), {"method": "depth.update", "params": []}),
            (NonKYC(), dict(snapshot, method="snapshotPool")),
            (NonKYC(), dict(snapshot, params=dict(snapshot["params"], pool=[]))),
        ):
            with self.assertRaises(ValueError):
                feed.ingest(frame, EPOCH)
            self.assertIsNone(feed.book)


class Replay(unittest.TestCase):
    def setUp(self):
        directory = TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.path = Path(directory.name) / "paper.jsonl"

    def test_empty_or_invalid_first_event_leaves_path_available(self):
        book = next(demo())
        for events in ([], [replace(book, venue="other")]):
            with self.assertRaises(ValueError):
                record(self.path, iter(events), permitted=True)
            self.assertFalse(self.path.exists())
        record(self.path, iter([book]), permitted=True)
        self.assertEqual(list(replay(self.path)), [book])

    def test_demo_and_permitted_recording_roundtrip(self):
        events = list(islice(demo(), 500))
        self.assertEqual(events, list(islice(demo(), 500)))
        self.assertEqual([b.venue for b in events[:3]], list(VENUES))
        self.assertTrue(all(b.mid == D(".55") and b.at == EPOCH for b in events[:3]))
        self.assertTrue(any(isinstance(e, Book) and not e.healthy for e in events))
        self.assertTrue(any(isinstance(e, Trade) and e.qty == 4 for e in events))
        with self.assertRaises(PermissionError):
            record(self.path, events)
        self.assertFalse(self.path.exists())
        record(self.path, events, permitted=True)
        with self.assertRaises(FileExistsError):
            record(self.path, events, permitted=True)
        self.assertEqual(events, list(replay(self.path)))

    def test_unsupported_destinations_rejected_before_open(self):
        for path in ("https://example.invalid", "file:///foo", "//server/share/file", r"\\host\share"):
            with self.assertRaises(ValueError):
                local_path(path)

    def test_colons_in_local_names_are_platform_specific(self):
        path = self.path.with_name("replay-14:30.jsonl")
        if os.name == "nt":
            with self.assertRaises(ValueError):
                local_path(path)
        else:
            record(path, [next(demo())], permitted=True)
            self.assertEqual(list(replay(path)), [next(demo())])
        with self.assertRaises(ValueError):
            local_path(Path("file:///tmp/replay.jsonl"))

    def test_failed_append_does_not_discard_another_writers_data(self):
        with self.path.open("xb", buffering=0) as stream:
            write = stream.write

            def interrupted(line):
                write(line[:10])
                with self.path.open("ab") as other:
                    other.write(b"other writer")
                raise OSError("disk full")

            with (
                patch.object(stream, "write", side_effect=interrupted),
                self.assertRaisesRegex(OSError, "Check the final recording line"),
            ):
                write_event(stream, next(demo()))
        self.assertTrue(self.path.read_bytes().endswith(b"other writer"))

    def test_recording_line_boundary_includes_windows_terminator(self):
        # 4,356 fixed-width levels make this normalized line exactly 64 KiB with CRLF.
        asks = tuple((D(i).scaleb(-4), D(1)) for i in range(5501, 9857))
        book = replace(next(demo()), asks=asks)
        with self.path.open("x", encoding="utf-8", newline="\r\n") as stream:
            write_event(stream, book)
            with self.assertRaisesRegex(ValueError, "64 KiB"):
                write_event(stream, replace(book, seq=100))  # One byte over.
        self.assertEqual(self.path.stat().st_size, 65536)
        self.assertEqual(list(replay(self.path)), [book])

    def test_writer_rejects_malformed_and_unsupported_events_before_writing(self):
        book = next(demo())
        with self.path.open("x", encoding="utf-8") as stream:
            for event in (
                {"kind": "trade"},
                replace(book, venue="other"),
                replace(book, reason="invalid status"),
                replace(book, bids=((D("NaN"), D(1)),)),
                Trade("MEXC", "buy", D(".00001"), D(1), EPOCH),
            ):
                with self.assertRaises(ValueError):
                    write_event(stream, event)
        self.assertEqual(self.path.stat().st_size, 0)

    def test_malformed_replay_fails_closed(self):
        event = next(demo())
        record(self.path, [event], permitted=True)
        valid = json.loads(self.path.read_text())
        for change in (
            {"v": 2},
            {"at": 253402300799999},
            {"venue": "other"},
            {"kind": "order"},
            {"account": 1},
            {"bids": [["NaN", "1"]]},
            {"asks": [["0.5", "1"]]},
            {"bids": [["0.54991", "1"]]},
            {"bids": [["0.5499", 1]]},
        ):
            self.path.write_text(json.dumps({**valid, **change}))
            with self.assertRaisesRegex(ValueError, "line 1"):
                list(replay(self.path))
        for raw in (b"", b"[" * 10000, b"x" * 65537, b'{"v":1,"v":1}', b"\xff"):
            self.path.write_bytes(raw)
            with self.assertRaises(ValueError):
                list(replay(self.path))

    def test_recording_requires_monotone_time_and_versions(self):
        book = next(demo())
        for second in (
            replace(book, at=EPOCH + 1),
            replace(book, seq=book.seq + 1, at=EPOCH - 1),
            replace(book, seq=book.seq + 1, bids=((D(".45"), D(1000)),)),
        ):
            self.path.unlink(missing_ok=True)
            with self.assertRaises(ValueError):
                record(self.path, [book, second], permitted=True)
            self.assertEqual(list(replay(self.path)), [book])
            with self.path.open("a", encoding="utf-8") as stream:
                write_event(stream, second)
            with self.assertRaisesRegex(ValueError, "line 2"):
                list(replay(self.path))
