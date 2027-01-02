"""Exercise real-order transport logic exclusively against a local fake connection."""

import hmac
import json
import os
import unittest
from collections import deque
from contextlib import nullcontext
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from shutil import copy2
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from firomm import nonkyc_http as api
from firomm import nonkyc_trade as trade
from firomm import trading
from firomm.execution import (
    DAY_MS,
    BookRejected,
    Fill,
    Report,
    Ticket,
    TradingError,
    dashboard_records,
    history,
    last_report,
    outstanding,
    reconcile,
    reserve,
)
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
    "id": "exchange-id",
    "userProvidedId": BUY.client_id,
    "side": "BUY",
    "symbol": "FIRO/USDT",
    "price": "0.55000",
    "quantity": "3.0000",
    "executedQuantity": "1",
    "status": "Partly Filled",
    "isActive": True,
}
RESTING = dict(OPEN, executedQuantity="0", status="Active")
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
TRADE = {
    "id": "trade-01",
    "side": "buy",
    "triggeredBy": "sell",
    "price": "0.54",
    "quantity": "1",
    "fee": "0.00108",
    "totalWithFee": "0.54108",
    "alternateFeeAsset": None,
    "alternateFee": None,
    "createdAt": EPOCH,
}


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
        # Cleanup waits between cancellation attempts. A scripted exchange never sleeps.
        self.enterContext(patch.object(trading, "_pause"))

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

    def timed_replies(self, *rows, delays):
        """Advance both clocks on each response, with selected round trips in ms."""
        self.replies()
        self.enterContext(patch("time.monotonic", lambda: self.clock.return_value / 1000))
        replies = iter(rows)

        def read(_):
            row = next(replies)
            self.clock.return_value += delays.get(self.conn.request.call_count, 50)
            now = EPOCH + self.clock.return_value - 20_000
            if row is TIME:
                row = {"serverTime": now}
            elif isinstance(row, dict) and "marketid" in row:
                row = dict(row, timestamp=now + row["timestamp"] - EPOCH)
            return json.dumps(row).encode()

        self.response.read.side_effect = read

    def test_rapid_setup_waits_for_a_complete_preflight_before_reading(self):
        from firomm.trade_dialog import _Control, _run

        profile = Path(self.enterContext(TemporaryDirectory()))
        clock = self.enterContext(patch.object(api, "time"))
        clock.monotonic.return_value = 0
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        self.replies(*((TIME, snapshot["market"], [], [], BALANCES, FEES, book) * 3))

        def advance(seconds):
            self.assertEqual(self.conn.request.call_count, 14)
            clock.monotonic.return_value += seconds
            return False

        for action in ("balances_read", "suggest", "preview"):
            control = _Control(Event())
            control.wait = advance
            control.confirm.wait = lambda _, c=control: c.set()  # Discard any preview.
            plan = replace(RANGE, fixed_size=True) if action == "preview" else RANGE.mode
            _run(profile, self.entry, "NonKYC", plan, action, control)
        events = list(control.events.queue)
        progress = [detail[1] for stage, detail in events if stage == "progress"]
        self.assertEqual(len(progress), 10)
        self.assertIn("10s", progress[0])
        self.assertIn("1s", progress[-1])
        self.assertIn("preview", [stage for stage, _ in events])
        self.assertEqual(clock.monotonic.return_value, 10)
        self.assertEqual(self.conn.request.call_count, 21)
        self.assertFalse(self.writes())

    def test_setup_wait_is_interruptible_and_does_not_consume_cancel_reserve(self):
        for _ in range(17):
            api._budget()
        control = Mock()
        control.wait.return_value = True
        with self.assertRaisesRegex(TradingError, "stopped"):
            trading.setup_preflight("NonKYC", self.client, control)
        control.wait.assert_called_once_with(1)
        self.assertEqual(len(api._recent), 17)
        for _ in range(8):
            api._budget(cancellation=True)
        api.defer_reads(30)
        with self.assertRaisesRegex(api.NonKycError, "paused"):
            trading.setup_preflight("NonKYC", self.client, control)
        control.wait.assert_called_once()
        self.conn.request.assert_not_called()

    def test_setup_snapshot_dates_account_check_after_capacity_wait_before_preflight(self):
        control = Mock()
        now = [100.0]
        expected = object()

        def wait(seconds):
            now[0] += seconds
            return False

        def preflight():
            self.assertEqual(now[0], 102)
            self.assertEqual(control.checked_at, 102)
            now[0] += 8
            return expected

        control.wait.side_effect = wait
        client = Mock(preflight=Mock(side_effect=preflight))
        with (
            patch.object(trading, "read_delay", side_effect=[2, 1, 0]),
            patch.object(trading.time, "monotonic", side_effect=lambda: now[0]),
        ):
            self.assertIs(trading.setup_preflight("NonKYC", client, control), expected)
        self.assertEqual(now[0], 110)
        self.assertEqual(control.checked_at, 102)
        self.assertIs(control.checked_market, expected)

    def test_captured_depth_continuity_ignores_timestamp_but_binds_market_and_version(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        info = snapshot["market"]
        self.ready(info=info, book=book)
        self.client.preflight()
        initial = self.client.last_depth
        # A quiet market can refresh the timestamp without changing its levels.
        self.ready(info=info, book=dict(book, timestamp=EPOCH + 1))
        self.client.preflight()
        self.assertEqual(self.client.last_depth[1].bids, initial[1].bids)
        changed = dict(book, bids=[dict(book["bids"][0], quantity="3"), *book["bids"][1:]])
        regressed = dict(book, sequence=str(int(book["sequence"]) - 1))
        other_info = dict(info, id="different-firo-market")
        # Only an older book of the same market is a failure that a session may wait out.
        for current_info, current_book, transient in (
            (info, changed, False),
            (info, regressed, True),
            (other_info, dict(book, marketid=other_info["id"]), False),
            (other_info, dict(regressed, marketid=other_info["id"]), False),
        ):
            with self.subTest(book=current_book):
                self.ready(info=current_info, book=current_book)
                with self.assertRaisesRegex(api.NonKycError, "depth changed inconsistently") as caught:
                    self.client.preflight()
                self.assertIs(caught.exception.transient, transient)
                with self.assertRaisesRegex(api.NonKycError, "fresh NonKYC preflight"):
                    self.client.submit(BUY)
                self.assertFalse(self.writes())
        self.ready(info=info, book=dict(changed, sequence=str(int(book["sequence"]) + 1)))
        self.client.preflight()
        self.assertEqual(self.client.last_depth[1].bids[0][1], 3)

    def test_armed_nonkyc_session_must_not_regress_from_captured_preview(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        info = snapshot["market"]
        self.ready(info=info, book=book)
        market = self.client.preflight()
        plan = trading.suggest(
            "NonKYC", RANGE.mode, market, entered={"fixed_size": True, "total": D(3)}
        )
        older = str(int(book["sequence"]) - 1)
        for seq in (older, book["sequence"]):
            with self.subTest(seq=seq), TemporaryDirectory() as directory:
                changed = dict(
                    book,
                    sequence=seq,
                    bids=[dict(book["bids"][0], quantity="3"), *book["bids"][1:]],
                )
                self.ready(info=info, book=changed)
                lines = []
                session = trading.Session(
                    Path(directory),
                    self.entry,
                    plan,
                    self.stop,
                    lines.append,
                    preview_ms=market.server_ms,
                    preview_depth=self.client.last_depth,
                )
                if seq == older:
                    # An older book pauses the session. Nothing is priced from it. The wait
                    # ends here as a stop request would end it.
                    with patch.object(self.stop, "wait", return_value=True):
                        self.assertIn("Session ended.", session.run())
                    self.assertTrue(lines[-1].startswith("Paused. NonKYC gave no usable answer."))
                else:
                    with self.assertRaisesRegex(api.NonKycError, "depth changed inconsistently"):
                        session.run()
                self.assertFalse(self.writes() or outstanding(session.profile))

    def test_captured_second_preflight_regression_cancels_bid_without_sending_ask(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        info = snapshot["market"]
        profile = Path(self.enterContext(TemporaryDirectory()))
        bid = dict(NEW, market=info["id"], price="0.56613")
        bid_open = dict(RESTING, price=bid["price"])
        active = dict(bid, market={"id": info["id"], "symbol": "FIRO/USDT"})
        closed = dict(active, status="Cancelled", isActive=False, remainQuantity="0")
        self.replies(
            TIME,
            info,
            [],
            [],
            BALANCES,
            FEES,
            book,
            bid,
            TIME,
            info,
            [bid_open],
            [],
            BALANCES,
            FEES,
            dict(book, sequence=str(int(book["sequence"]) - 1)),
            TIME,
            active,
            ACK,
            closed,
        )
        lines = []
        session = trading.Session(
            profile, self.entry, replace(RANGE, clip=D(3), fixed_size=True), self.stop, lines.append
        )
        # An older book before the ask pauses the session once the bid is verified closed.
        # The wait ends here as a stop request would end it.
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id]),
            patch.object(self.stop, "wait", return_value=True),
        ):
            self.assertIn("Session ended.", session.run())
        self.assertTrue(lines[-1].startswith("Paused. NonKYC gave no usable answer."))
        self.assertEqual(
            [c.args[1] for c in self.writes()], ["/api/v2/createorder", "/api/v2/cancelorder"]
        )
        self.assertFalse(outstanding(profile))

    def captured_pair(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        info = snapshot["market"]
        bid = dict(NEW, market=info["id"], price="0.56613")
        ask = dict(bid, id="ask-id", userProvidedId=SELL.client_id, side="sell", price="0.57758")
        market_id = {"id": info["id"], "symbol": "FIRO/USDT"}
        bid_status, ask_status = (dict(o, market=market_id) for o in (bid, ask))
        bid_open = dict(RESTING, price=bid["price"])
        ask_open = dict(
            bid_open, id=ask["id"], userProvidedId=SELL.client_id, side="SELL", price=ask["price"]
        )
        submission = (
            TIME,
            info,
            [],
            [],
            BALANCES,
            FEES,
            book,
            bid,
            TIME,
            info,
            [bid_open],
            [],
            BALANCES,
            FEES,
            book,
            ask,
        )
        refresh = (TIME, info, [bid_open, ask_open], [], BALANCES, FEES, book)
        return submission, refresh, bid_status, ask_status

    def stop_captured_pair(self, *cleanup, history_replies=(), closed=False):
        submission, _, _, ask = self.captured_pair()
        self.stop.clear()
        updates = []

        def stop_after_pair(update):
            updates.append(update)
            if not self.stop.is_set() and len(update.active) == 2 and all(update.active_reports):
                api._recent.clear()  # Start a fresh request window for cleanup.
                self.stop.set()

        profile = Path(self.enterContext(TemporaryDirectory()))
        session = trading.Session(
            profile,
            self.entry,
            replace(RANGE, clip=D(3), fixed_size=True),
            self.stop,
            lambda _: None,
            on_update=stop_after_pair,
        )
        self.replies(
            *submission,
            *cleanup,
            TIME,
            ask,
            dict(ACK, id=ask["id"]),
            dict(ask, status="Cancelled", isActive=False, remainQuantity="0"),
            *history_replies,
        )
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 4),
            self.assertRaisesRegex(
                TradingError, "Unresolved NonKYC fills" if closed else "may still be live"
            ) as error,
        ):
            session.run()
        self.assertEqual([t.side for t in outstanding(profile)], ["buy"])
        self.assertEqual([t.side for t in updates[-1].active], [] if closed else ["buy"])
        return updates, str(error.exception)

    def test_captured_pair_cleanup_distinguishes_unsent_from_unconfirmed_cancel(self):
        _, _, bid, ask = self.captured_pair()
        for attempted in (False, True):
            with self.subTest(attempted=attempted):
                cleanup = (
                    (TIME, bid, TimeoutError(), TimeoutError()) if attempted else (TIME, TimeoutError())
                )
                updates, error = self.stop_captured_pair(*cleanup)
                ids = [
                    json.loads(c.kwargs["body"])["id"]
                    for c in self.writes()
                    if c.args[1].endswith("/cancelorder")
                ]
                self.assertEqual(ids, [bid["id"], ask["id"]] if attempted else [ask["id"]])
                self.assertEqual(updates[-1].cancel_unsent, () if attempted else ("buy",))
                self.assertFalse(updates[-1].verified_orders)
                self.assertEqual(updates[-1].active_reports[0].status, "Check status")
                self.assertFalse(any("Cancellation requested" in u.reason for u in updates))
                warning = "No cancellation request was sent for the buy"
                self.assertEqual(warning in error, not attempted)
                self.assertEqual(warning in updates[-1].reason, not attempted)

    def test_captured_partial_survives_cancel_timeout_or_contradictory_history(self):
        _, _, bid, _ = self.captured_pair()
        partial = dict(bid, status="Partly Filled", executedQuantity="1", remainQuantity="2")
        closed = dict(partial, status="Cancelled", isActive=False)
        for reopened in (False, True):
            with self.subTest(reopened=reopened):
                updates, _ = self.stop_captured_pair(
                    TIME,
                    partial,
                    ACK,
                    closed if reopened else TimeoutError(),
                    history_replies=(TIME, dict(partial, trades=[TRADE])) if reopened else (),
                )
                last = updates[-1]
                self.assertEqual(last.bought, 1)
                self.assertEqual(last.active_reports[0].filled, 1)
                self.assertFalse(last.active_reports[0].terminal)
                self.assertEqual(last.active_checked_at, (None,))
                self.assertFalse(last.verified_orders)
                self.assertEqual(last.turnover, D(bid["price"]) * 3)
                self.assertEqual([t.side for t, _ in last.closed], ["sell"])
                self.assertEqual(len(self.writes()), 4)
                if reopened:
                    self.assertIn("may still be live", last.reason)
                    self.assertTrue(any(u.phase == "Reconciling" for u in updates))
                else:
                    self.assertTrue(any(u.bought == 1 and len(u.active) == 2 for u in updates))

    def test_history_revises_closed_fill_without_restoring_a_live_reservation(self):
        _, _, bid, _ = self.captured_pair()
        partial = dict(bid, status="Partly Filled", executedQuantity="1", remainQuantity="2")
        closed = dict(partial, status="Cancelled", isActive=False)
        revised = dict(closed, executedQuantity="2", remainQuantity="1", trades=[TRADE])
        updates, _ = self.stop_captured_pair(
            TIME, partial, ACK, closed, history_replies=(TIME, revised), closed=True
        )
        last = updates[-1]
        self.assertEqual(last.bought, 2)
        self.assertEqual(last.turnover, D(bid["price"]) * 2)
        self.assertEqual({t.side: r.filled for t, r in last.closed}, {"buy": 2, "sell": 0})
        self.assertFalse(any(u.settled for u in updates))
        self.assertEqual(len(self.writes()), 4)

    def test_captured_fixed_pair_retains_and_cancels_with_finite_or_unlimited_volume(self):
        submission, refresh, bid_status, ask_status = self.captured_pair()
        for total in (D(6), D(0)):
            with self.subTest(total=total), TemporaryDirectory() as directory:
                self.stop.clear()
                self.replies(
                    *submission,
                    TIME,
                    bid_status,
                    TIME,
                    ask_status,
                    *refresh,
                    TIME,
                    bid_status,
                    ACK,
                    dict(bid_status, status="Cancelled", isActive=False, remainQuantity="0"),
                    TIME,
                    ask_status,
                    ACK,
                    dict(ask_status, status="Cancelled", isActive=False, remainQuantity="0"),
                )
                messages = []
                session = trading.Session(
                    Path(directory),
                    self.entry,
                    replace(RANGE, total=total, clip=D(3), fixed_size=True),
                    self.stop,
                    messages.append,
                )
                retain = session._retain_pair

                def stop_after_retention(current=retain):
                    kept = current()
                    self.stop.set()
                    return kept

                with (
                    patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 4),
                    patch.object(self.stop, "wait", side_effect=lambda _: api._recent.clear()),
                    patch.object(session, "_retain_pair", side_effect=stop_after_retention),
                ):
                    self.assertIn("Session ended", session.run())
                self.assertTrue(any("Keeping both NonKYC quotes" in m for m in messages))
                self.assertEqual(
                    [c.args[1] for c in self.writes()],
                    ["/api/v2/createorder"] * 2 + ["/api/v2/cancelorder"] * 2,
                )
                self.assertFalse(outstanding(session.profile))

    def test_slow_clock_between_legs_and_on_retention_retries_only_public_time(self):
        submission, refresh, bid, ask = self.captured_pair()
        self.timed_replies(
            *submission[:8],
            TIME,
            *submission[8:],
            TIME,
            bid,
            TIME,
            ask,
            TIME,
            *refresh,
            TIME,
            bid,
            ACK,
            dict(bid, status="Cancelled", isActive=False, remainQuantity="0"),
            TIME,
            ask,
            ACK,
            dict(ask, status="Cancelled", isActive=False, remainQuantity="0"),
            delays={9: 1635, 22: 1410},
        )
        messages = []

        def notify(message):
            messages.append(message)
            if message.startswith("Keeping both NonKYC quotes"):
                self.stop.set()

        def wait(seconds):
            self.assertEqual(len(api._recent), 17)
            self.clock.return_value += round(seconds * 1000)
            return False

        session = trading.Session(
            Path(self.enterContext(TemporaryDirectory())),
            self.entry,
            replace(RANGE, clip=D(3), fixed_size=True),
            self.stop,
            notify,
        )
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 4),
            patch.object(self.stop, "wait", side_effect=wait),
        ):
            self.assertIn("Session ended", session.run())
        calls = self.conn.request.call_args_list
        self.assertEqual(len(calls), 37)
        for start, elapsed in ((8, 1635), (21, 1410)):
            self.assertEqual([c.args for c in calls[start : start + 2]], [("GET", "/api/v2/time")] * 2)
            self.assertTrue(any(f"{elapsed} ms" in m and "Retrying" in m for m in messages))
        self.check_signatures()
        self.assertEqual(
            [c.args[1] for c in self.writes()],
            ["/api/v2/createorder"] * 2 + ["/api/v2/cancelorder"] * 2,
        )
        self.assertFalse(outstanding(session.profile))

    def test_second_slow_clock_pauses_and_cancels_the_bid_without_an_ask(self):
        submission, _, bid, _ = self.captured_pair()
        self.timed_replies(
            *submission[:8],
            TIME,
            TIME,
            TIME,
            bid,
            ACK,
            dict(bid, status="Cancelled", isActive=False, remainQuantity="0"),
            delays={9: 1635, 10: 1410},
        )
        lines = []
        session = trading.Session(
            Path(self.enterContext(TemporaryDirectory())),
            self.entry,
            replace(RANGE, clip=D(3), fixed_size=True),
            self.stop,
            lines.append,
        )
        # The second slow sample ends the check. The bid is cancelled and the session pauses.
        # The wait ends here as a stop request would end it.
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id]),
            patch.object(self.stop, "wait", return_value=True),
        ):
            self.assertIn("Session ended.", session.run())
        self.assertTrue(any("1635 ms" in line and "Retrying" in line for line in lines))
        self.assertTrue(lines[-1].startswith("Paused. NonKYC gave no usable answer."))
        self.assertEqual(
            [c.args[1] for c in self.writes()], ["/api/v2/createorder", "/api/v2/cancelorder"]
        )
        self.assertFalse(outstanding(session.profile))

    def check_settled_clock(self, before, check, *, active_pair):
        # After history there is room for the normal check but not its clock retry.
        self.timed_replies(*before, TIME, *check, delays={len(before) + 1: 1410})
        profile = Path(self.enterContext(TemporaryDirectory()))
        session = trading.Session(
            profile, self.entry, replace(RANGE, clip=D(3), fixed_size=True), self.stop, lambda _: None
        )
        waits = []

        def wait(seconds):
            count = self.conn.request.call_count
            if count > len(before):
                self.stop.set()
                return True
            if count == len(before):
                self.assertFalse(session.active or outstanding(profile))
                self.assertEqual(api.read_delay(len(check)), 0)
                self.assertEqual(api.read_delay(len(check) + 1), seconds)
            waits.append(count)
            self.clock.return_value += round(seconds * 1000)
            return False

        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 2),
            patch.object(self.stop, "wait", side_effect=wait),
        ):
            session.run()
        self.assertEqual(waits, [16, len(before)] if active_pair else [len(before)])
        self.assertEqual(self.conn.request.call_count, len(before) + len(check) + 1)
        self.assertFalse(outstanding(profile))

    def test_immediate_bid_fill_leaves_room_for_a_slow_recheck(self):
        submission, _, bid, _ = self.captured_pair()
        full = dict(bid, status="Filled", isActive=False, executedQuantity="3", remainQuantity="0")
        fill = dict(
            TRADE,
            price=bid["price"],
            quantity="3",
            fee="0.00339678",
            totalWithFee="1.70178678",
            createdAt=EPOCH + 400,
        )
        balances = [dict(BALANCES[0], available="33"), dict(BALANCES[1], available="48.29821322")]
        self.check_settled_clock(
            (*submission[:7], dict(full, market=submission[1]["id"]), TIME, dict(full, trades=[fill])),
            (TIME, submission[1], [], [], balances, FEES, submission[6]),
            active_pair=False,
        )
        self.assertEqual(len(self.writes()), 1)

    def sell_cleanup(self, bid, ask):
        partial = dict(ask, status="Partly Filled", executedQuantity="1", remainQuantity="2")
        closed = dict(partial, status="Cancelled", isActive=False)
        fill = dict(
            TRADE,
            side="sell",
            price=ask["price"],
            fee="0.00115516",
            totalWithFee="0.57642484",
            createdAt=EPOCH + 12_850,
        )
        return partial, (
            *(TIME, bid, ACK, dict(bid, status="Cancelled", isActive=False)),
            *(TIME, partial, dict(ACK, id=ask["id"]), closed),
            *(TIME, dict(closed, trades=[fill])),
        )

    def test_pair_cleanup_and_sell_fill_leave_room_for_a_slow_price_check(self):
        submission, _, bid, ask = self.captured_pair()
        partial, cleanup = self.sell_cleanup(bid, ask)
        self.check_settled_clock(
            (*submission, TIME, bid, TIME, partial, *cleanup),
            (TIME, submission[1], submission[6]),
            active_pair=True,
        )
        self.assertEqual(len(self.writes()), 4)

    def run_partial_pair(self, *, stop_after_pair=False, disputed=False):
        updates = []

        def observe(update):
            updates.append((self.conn.request.call_count, update))
            if update.settled or (
                stop_after_pair and len(update.active) == 2 and all(update.active_reports)
            ):
                self.stop.set()

        def wait(seconds):
            self.clock.return_value += round(seconds * 1000)
            return False

        session = trading.Session(
            Path(self.enterContext(TemporaryDirectory())),
            self.entry,
            replace(RANGE, clip=D(3), fixed_size=True),
            self.stop,
            lambda _: None,
            on_update=observe,
        )
        with (
            patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 2),
            patch.object(self.stop, "wait", side_effect=wait),
        ):
            if disputed:
                with self.assertRaisesRegex(api.NonKycError, "Resolve all other"):
                    session.run()
            else:
                session.run()
        self.assertFalse(outstanding(session.profile))
        self.assertEqual(len(self.writes()), 4)
        self.assertEqual([f.qty for _, u in updates for _, f in u.settled], [1])
        return updates

    def check_sweep_partial(self, quantity):
        submission, refresh, bid, ask = self.captured_pair()
        _, cleanup = self.sell_cleanup(bid, ask)
        buy, sell = refresh[2]
        # Status checks see zero. Only the subsequent open-orders sweep sees the sale.
        orders = [buy, dict(sell, status="Partly Filled", executedQuantity=str(quantity))]
        before = (*submission, TIME, bid, TIME, ask, *refresh[:2], orders)
        self.timed_replies(*before, *cleanup, delays={len(before) + 2: 4000})
        updates = self.run_partial_pair(disputed=not quantity)
        requests, first = next((n, u) for n, u in updates if u.phase == "Cancelling")
        self.assertEqual(requests, len(before))
        self.assertEqual((first.bought, first.sold), (0, quantity))
        self.assertEqual(first.active_reports[1].filled, quantity)
        self.assertIsNone(first.active_checked_at[1])
        self.assertEqual(first.verified_orders, (first.active[0],))
        self.assertFalse(first.settled)
        self.assertEqual(updates[-1][1].sold, 1)
        return first.active_reports[1]

    def test_open_order_partial_updates_the_monitor_before_slow_cancellation(self):
        self.assertEqual(self.check_sweep_partial(1).status, "Check status")

    def test_disputed_open_order_partial_removes_the_price_marker_before_cancellation(self):
        self.assertEqual(self.check_sweep_partial(0).status, "Disputed fill")

    def test_cancel_lookup_partial_updates_the_monitor_before_the_cancel_post(self):
        submission, _, bid, ask = self.captured_pair()
        partial = dict(bid, status="Partly Filled", executedQuantity="1", remainQuantity="2")
        closed = dict(partial, status="Cancelled", isActive=False)
        self.timed_replies(
            *submission,
            *(TIME, partial, ACK, closed),
            *(TIME, ask, dict(ACK, id=ask["id"]), dict(ask, status="Cancelled", isActive=False)),
            *(TIME, dict(closed, trades=[TRADE])),
            delays={19: 4800, 20: 4800, 21: 300, 22: 300},
        )
        updates = self.run_partial_pair(stop_after_pair=True)
        requests, first = next((n, u) for n, u in updates if u.bought)
        self.assertEqual(requests, len(submission) + 2)
        self.assertEqual(first.phase, "Cancelling")
        self.assertEqual(first.active_reports[0].filled, 1)
        self.assertIsNone(first.active_checked_at[0])
        self.assertEqual(first.verified_orders, (first.active[1],))
        self.assertFalse(first.settled)
        self.assertEqual(updates[-1][1].bought, 1)

    def test_preflight_and_signed_strict_limit_are_single_use(self):
        self.replies(TIME, INFO, [], [], BALANCES, FEES, BOOK, NEW)
        market = self.client.preflight()
        self.assertEqual(market.rules, RULES)
        self.assertEqual((market.firo, market.usdt, market.fee), (D(30), D(50), D("0.002")))
        self.assertEqual((market.total_firo, market.total_usdt, market.server_ms), (32, 51, EPOCH))
        self.assertEqual((market.bid_qty, market.ask_qty), (D(100), D(10)))
        self.assertEqual(market.depth.bids[1], (D(".54"), D(1)))
        self.assertEqual(market.depth.valid_until, 22_000)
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

    def test_key_check_only_reads_balances_and_disarms_previous_preflight(self):
        with self.assertRaises(api.NonKycError):
            trade.Client(None, self.stop).check_key()
        self.conn.request.assert_not_called()
        self.ready()
        self.client.preflight()
        self.replies(TIME, [])
        self.assertIsNone(self.client.check_key())
        with self.assertRaises(api.NonKycError):
            self.client.validate(BUY)
        self.assertEqual(
            [call.args for call in self.conn.request.call_args_list],
            [("GET", "/api/v2/time"), ("GET", "/api/v2/balances?tickerlist=FIRO%2CUSDT")],
        )
        self.check_signatures()
        self.stop.set()
        with self.assertRaises(api.NonKycError):
            self.client.check_key()
        self.assertEqual(self.conn.request.call_count, 2)

    def test_public_prices_do_not_authorize_orders(self):
        self.replies(TIME, INFO, BOOK)
        book = self.client.prices()
        self.assertEqual(book.at, 20_000)
        self.assertEqual((book.bids[0][0], book.asks[0][0]), (D("0.54999"), D("0.56")))
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertEqual(len(self.conn.request.call_args_list), 3)
        self.assertNotIn(self.entry.key, str(self.conn.request.call_args_list))
        self.replies(TIME, INFO, BOOK)
        with self.assertRaisesRegex(TradingError, "Range crossed"):
            self.client.prices((BUY,), (D(".56"), D(".60")))

    def test_public_clock_for_recovery_requires_fresh_time_and_no_key(self):
        client = trade.Client(None, self.stop)
        self.replies(TIME)
        self.assertEqual(client.server_ms(), EPOCH)
        self.assertEqual(self.conn.request.call_args.args, ("GET", "/api/v2/time"))
        self.assertNotIn("X-API-KEY", self.conn.request.call_args.kwargs["headers"])
        self.replies(TIME)
        with self.assertRaises(api.NonKycError):
            client.query(BUY)
        self.assertEqual(self.conn.request.call_count, 1)
        self.replies(TIME)
        self.conn.request.side_effect = lambda *a, **kw: setattr(self.clock, "return_value", 21_001)
        with self.assertRaisesRegex(api.NonKycError, "clock check too slow .*1001 ms"):
            client.server_ms()
        self.assertEqual(self.conn.request.call_count, 1)

    def test_slow_clock_retry_keeps_original_deadline_and_uses_only_fresh_offset(self):
        self.timed_replies(TIME, TIME, INFO, BOOK, delays={1: 1410, 2: 1000})
        book = self.client.prices()
        self.assertEqual(self.conn.request.call_count, 4)
        self.assertEqual(book.valid_until, self.clock.return_value + 1000)
        self.assertEqual(self.client._deadline, 45_000)
        self.assertFalse(self.writes())

    def test_clock_retry_respects_stop_and_request_reserves(self):
        self.timed_replies(TIME, delays={1: 1410})
        self.stop.notify = lambda _: self.stop.set()
        with self.assertRaises(trade.OperationCanceled):
            self.client.preflight()
        self.assertEqual(self.conn.request.call_count, 1)
        self.stop.clear()
        self.timed_replies(TIME, delays={1: 1410})
        for _ in range(6):
            api._budget()
        with self.assertRaisesRegex(api.NonKycError, "request capacity"):
            trade.public_depth(self.stop)
        self.assertEqual(self.conn.request.call_count, 1)
        self.assertEqual(api.read_delay(8), 0)
        for _ in range(10):
            api._budget()
        for _ in range(8):
            api._budget(cancellation=True)

    def test_bad_clock_never_retries_or_reauthorizes_a_previous_market(self):
        for stamp in (True, "invalid", 0, 32503680000000):
            with self.subTest(stamp=stamp):
                self.ready()
                self.client.preflight()
                self.timed_replies({"serverTime": stamp}, delays={1: 1410})
                with self.assertRaises(api.NonKycError):
                    self.client.preflight()
                with self.assertRaisesRegex(api.NonKycError, "fresh NonKYC preflight"):
                    self.client.submit(BUY)
                self.assertEqual(self.conn.request.call_count, 1)

    def test_clock_retry_cannot_cross_midnight_or_revive_stale_prices(self):
        self.timed_replies(TIME, {"serverTime": EPOCH + DAY_MS}, delays={1: 1635})
        with self.assertRaisesRegex(api.NonKycError, "UTC day"):
            self.client.preflight()
        self.assertEqual(self.conn.request.call_count, 2)
        stale = dict(BOOK, timestamp=EPOCH - 2001)
        self.timed_replies(TIME, TIME, INFO, [], [], BALANCES, FEES, stale, delays={1: 1635})
        with self.assertRaisesRegex(api.NonKycError, "order book expired"):
            self.client.preflight()
        self.assertEqual(self.conn.request.call_count, 8)
        self.assertFalse(self.writes())

    def test_clock_round_trip_and_tls_must_leave_time_in_the_utc_day(self):
        stamp = (EPOCH // DAY_MS + 1) * DAY_MS - 500
        self.replies({"serverTime": stamp}, INFO, [], [], BALANCES, FEES, dict(BOOK, timestamp=stamp))
        self.assertEqual(self.client.preflight().server_ms, stamp)
        self.conn.connect.side_effect = lambda: setattr(self.clock, "return_value", 20_499)
        with self.assertRaisesRegex(api.NonKycError, "UTC day"):
            self.client.submit(BUY)
        self.assertFalse(self.client.post_attempted or self.writes())
        # The day guard must not prevent cancellation around midnight.
        self.replies({"serverTime": stamp + 499}, ORDER, ACK, FILLED)
        self.assertTrue(self.client.cancel(BUY).terminal)

    def test_cooldown_started_during_order_tls_blocks_the_first_write(self):
        self.ready()
        self.client.preflight()
        self.conn.connect.side_effect = lambda: api.defer_reads(60)
        with self.assertRaises(api.NonKycError) as caught:
            self.client.submit(BUY)
        self.assertEqual(caught.exception.status, 429)
        self.assertFalse(self.client.post_attempted or self.writes())

    def test_missing_balance_cannot_authorize_even_a_funded_order(self):
        self.replies(TIME, INFO, [], [], BALANCES[1:], FEES, BOOK)
        self.assertIsNone(self.client.preflight().total_firo)
        with self.assertRaises(api.NonKycError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())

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
            [RESTING, RESTING],
            [dict(RESTING, symbol="BTC/USDT")],
            [dict(RESTING, side="SELL")],
            [dict(RESTING, userProvidedId="other")],
            [dict(RESTING, price="1")],
            [dict(RESTING, quantity="2")],
            [dict(RESTING, triggerPrice="0.56")],
            [dict(RESTING, id=None)],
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
            self.ready(orders=[RESTING])
            self.client.preflight(allow=BUY)
            with self.assertRaises(api.NonKycError):
                self.client.submit(conflicting)
            self.assertFalse(self.writes())
        self.ready(orders=[RESTING])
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
        book = dict(BOOK, bids=[{"price": "0.55", "quantity": "7"}])
        self.ready(orders=[RESTING], book=book)
        with self.assertRaisesRegex(TradingError, "lost"):
            client.preflight(allow=BUY)
        self.assertFalse(self.writes())
        client = trade.Client(self.entry, self.stop, self.reserve_bid())
        self.ready(orders=[RESTING], book=book)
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
        with self.assertRaises(trade.PartialFill):
            client.preflight(allow=BUY, bounds=(D(".50"), D(".60")))
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.assertFalse(self.writes())
        client = trade.Client(self.entry, self.stop, self.reserve_bid())
        self.replies({"serverTime": EPOCH + 300}, INFO, [RESTING], [], BALANCES, FEES, book)
        with self.assertRaisesRegex(BookRejected, "Range crossed") as caught:
            client.preflight(allow=BUY, bounds=(D(".50"), D(".60")))
        self.assertEqual(caught.exception.totals, (D(32), D(51)))

    def test_pair_maintenance_verifies_each_order_and_cannot_authorize_a_post(self):
        profile = self.reserve_bid()
        reserve(profile, SELL, self.entry.key, BUY)
        reconcile(profile, SELL, Report("ask", D(0), False, "New"))
        client = trade.Client(self.entry, self.stop, profile)
        ask = dict(RESTING, id="ask", userProvidedId=SELL.client_id, price="0.56", side="SELL")
        self.ready(orders=[ask, RESTING])
        self.assertEqual(client.preflight(resting=(BUY, SELL)).ask_qty, 7)
        with self.assertRaises(api.NonKycError):
            client.submit(BUY)
        self.ready(orders=[RESTING, dict(ask, id="wrong")])
        with self.assertRaises(TradingError):
            client.preflight(resting=(BUY, SELL))
        self.ready(
            orders=[dict(RESTING, id="wrong"), dict(ask, executedQuantity="1", status="Partly Filled")]
        )
        with self.assertRaises(TradingError):
            client.preflight(resting=(BUY, SELL))
        self.assertEqual(last_report(profile, SELL).filled, 1)
        self.assertFalse(self.writes())

    def test_post_pins_the_verified_identity_and_quantity_before_returning(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        client = trade.Client(self.entry, self.stop, profile)
        self.ready()
        client.preflight()
        self.replies(dict(ORDER, market=INFO["id"]))
        report = client.submit(BUY)
        saved = last_report(profile, BUY)
        self.assertEqual((saved.order_id, saved.filled), (report.order_id, D(1)))
        self.replies(TIME, dict(ORDER, id="wrong-id"))
        with self.assertRaises(api.NonKycError):
            client.cancel(BUY)
        self.assertFalse(self.writes())

    def test_malformed_post_preserves_identity_and_verified_quantity_for_recovery(self):
        for row, known in (
            (dict(NEW, executedQuantity="NaN"), 0),
            (dict(NEW, status="Cancelled", isActive=False), 0),
            (dict(NEW, status="unknown", executedQuantity="1"), 1),
        ):
            with self.subTest(status=row["status"]):
                profile = Path(self.enterContext(TemporaryDirectory()))
                reserve(profile, BUY, self.entry.key)
                client = trade.Client(self.entry, self.stop, profile)
                self.ready()
                client.preflight()
                self.replies(row)
                with self.assertRaises(api.NonKycError):
                    client.submit(BUY)
                saved = last_report(profile, BUY)
                self.assertEqual((saved.order_id, saved.filled), (NEW["id"], known))
                self.assertEqual(outstanding(profile), (BUY,))

    def test_status_only_fill_on_create_or_open_check_blocks_zero_closure(self):
        closed = dict(ORDER, status="Cancelled", isActive=False)
        for stage in ("create", "open"):
            for status, qty in (("Filled", None), ("Partly Filled", "0"), ("Filled", "4")):
                with self.subTest(stage=stage, status=status, qty=qty):
                    row = dict(NEW if stage == "create" else OPEN, status=status)
                    if qty is None:
                        del row["executedQuantity"]
                    else:
                        row["executedQuantity"] = qty
                    if stage == "create":
                        profile = Path(self.enterContext(TemporaryDirectory()))
                        reserve(profile, BUY, self.entry.key)
                        client = trade.Client(self.entry, self.stop, profile)
                        self.ready()
                        client.preflight()
                        self.replies(row)
                        with self.assertRaises(api.NonKycError):
                            client.submit(BUY)
                    else:
                        profile = self.reserve_bid()
                        client = trade.Client(self.entry, self.stop, profile)
                        self.ready(orders=[row])
                        with self.assertRaises(api.NonKycError):
                            client.preflight(allow=BUY)
                    self.replies(TIME, dict(closed, executedQuantity="0", remainQuantity="0"))
                    with self.assertRaises(TradingError):
                        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                    self.assertEqual(last_report(profile, BUY).status, "Disputed fill")
                    self.replies(TIME, closed, TIME, dict(closed, trades=[TRADE]))
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                    self.assertFalse(outstanding(profile))

    def test_range_does_not_rebid_after_open_order_partial_and_stale_zero_fill(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        plan = replace(RANGE, total=D(3), clip=D(3))
        book = dict(BOOK, asks=[{"price": "0.55001", "quantity": "100"}])
        bid = dict(NEW, price="0.54450")
        partial = dict(OPEN, id=bid["id"], price=bid["price"])
        stale = dict(bid, market=ORDER["market"])
        # The second preflight observes 1 of the 3 FIRO bought. Subsequent
        # lookups regress to zero, including the one before cancellation.
        self.replies(
            *(TIME, INFO, [], [], BALANCES, FEES, book, bid),
            *(TIME, INFO, [partial]),
            *(TIME, stale, ACK),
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
            ["createorder", "cancelorder"],
        )
        self.replies(TIME, dict(stale, status="Cancelled", isActive=False))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, ticket).filled, 1)

    def test_only_a_verified_full_fill_can_explain_a_missing_quote(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        info = snapshot["market"]
        book = dict(snapshot["book"], timestamp=EPOCH)
        bid = dict(NEW, market=info["id"], price="0.56613")
        ask = dict(bid, id="ask", side="sell", price="0.57758", userProvidedId=SELL.client_id)
        bid_open = dict(RESTING, price=bid["price"])
        ask_open = dict(
            bid_open, side="SELL", price=ask["price"], id="ask", userProvidedId=SELL.client_id
        )
        full = dict(FILLED, price=bid["price"])
        fill = dict(
            TRADE, price=bid["price"], quantity="3", fee="0.00339678", totalWithFee="1.70178678"
        )
        bid_status = dict(bid, market=ORDER["market"])
        ask_status = dict(ask, market=ORDER["market"])
        plan = replace(RANGE, clip=D(3), fixed_size=True)
        for race in ("before ask", "after poll", "cancelled"):
            with self.subTest(race=race), TemporaryDirectory() as directory:
                profile = Path(directory)
                replies = [TIME, info, [], [], BALANCES, FEES, book, bid]
                if race == "after poll":
                    replies.extend([TIME, info, [bid_open], [], BALANCES, FEES, book, ask])
                    replies.extend([TIME, bid_status, TIME, ask_status])
                # The bid has vanished from the open-order list since its last ack.
                replies.extend([TIME, info, [ask_open] if race == "after poll" else [], []])
                if race == "cancelled":
                    replies.extend([TIME, dict(bid_status, status="Cancelled", isActive=False)])
                else:
                    replies.extend([TIME, full])
                    if race == "after poll":
                        closed = dict(ask_status, status="Cancelled", isActive=False)
                        replies.extend([TIME, ask_status, ACK, closed])
                    replies.extend([TIME, dict(full, trades=[fill]), TIME, info, book])
                self.replies(*replies)
                stop = Event()
                session = trading.Session(profile, self.entry, plan, stop, lambda _: None)

                def first_cycle_only(current=session):
                    if not current.filled["buy"]:
                        return trading.Session._cycle(current)
                    self.assertFalse(outstanding(current.profile))
                    current.stop.set()

                with (
                    patch.object(trading, "new_id", side_effect=[BUY.client_id, SELL.client_id] * 2),
                    patch.object(stop, "wait", side_effect=lambda _: api._recent.clear()),
                    patch.object(session, "_cycle", side_effect=first_cycle_only) as cycles,
                ):
                    if race == "cancelled":
                        with self.assertRaisesRegex(TradingError, "without a verified full fill"):
                            session.run()
                        self.assertEqual(cycles.call_count, 1)
                    else:
                        session.run()
                        self.assertEqual(session.filled, {"buy": 3, "sell": 0})
                        self.assertEqual(cycles.call_count, 2)
                self.assertFalse(outstanding(profile))
                self.assertEqual(len(self.writes()), 3 if race == "after poll" else 1)

    def test_fill_between_open_orders_and_balances_requires_exact_net_settlement(self):
        snapshot = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        info, book = snapshot["market"], dict(snapshot["book"], timestamp=EPOCH)
        bid = dict(NEW, market=info["id"], price="0.56613")
        resting = dict(RESTING, price=bid["price"])
        plan = replace(RANGE, total=D(0), clip=D(3), fixed_size=True)
        for qty, transfer in ((3, 0), (1, 0), (1, 1)):
            with self.subTest(qty=qty, transfer=transfer), TemporaryDirectory() as folder:
                profile, stop = Path(folder), Event()
                gross = D(bid["price"]) * qty
                fee = gross * D(".002")
                updated = [
                    dict(BALANCES[0], available=str(30 + qty)),
                    dict(BALANCES[1], available=str(50 - gross - fee + transfer)),
                ]
                trade_row = dict(
                    TRADE,
                    quantity=str(qty),
                    price=bid["price"],
                    fee=str(fee),
                    totalWithFee=str(gross + fee),
                )
                partial = dict(ORDER, price=bid["price"])
                closed = (
                    dict(FILLED, price=bid["price"])
                    if qty == 3
                    else dict(partial, status="Cancelled", isActive=False)
                )
                retry = dict(bid, id="replacement", userProvidedId="FD" + "c" * 24)
                lookup = dict(retry, market=ORDER["market"])
                self.replies(
                    *(TIME, info, [], [], BALANCES, FEES, book, bid),
                    *(TIME, info, [resting], [], updated, FEES, book),
                    TIME,
                    *([partial, ACK] if qty == 1 else []),
                    closed,
                    TIME,
                    dict(closed, trades=[trade_row]),
                    *(TIME, info, book),
                    *(TIME, info, [], [], updated, FEES, book, retry),
                    TIME,
                    lookup,
                    dict(ACK, id=retry["id"]),
                    dict(lookup, status="Cancelled", isActive=False),
                )

                def notify(_, root=profile, cancel=stop, new_id=retry["userProvidedId"]):
                    if any(t.client_id == new_id for t in outstanding(root)):
                        cancel.set()

                session = trading.Session(profile, self.entry, plan, stop, notify)
                ids = [BUY.client_id, SELL.client_id, retry["userProvidedId"], "FD" + "d" * 24]
                with (
                    patch.object(trading, "new_id", side_effect=ids),
                    patch.object(Event, "wait", side_effect=lambda _: api._recent.clear()),
                ):
                    if transfer:
                        with self.assertRaisesRegex(TradingError, "balances changed"):
                            session.run()
                    else:
                        session.run()
                creates = [
                    json.loads(c.kwargs["body"])["side"]
                    for c in self.writes()
                    if c.args[1].endswith("/createorder")
                ]
                self.assertEqual(creates, ["buy"] if transfer else ["buy", "buy"])
                self.assertEqual(session.filled["buy"], qty)
                self.assertFalse(outstanding(profile))

    def test_unrelated_orders_and_triggers_do_not_count_as_missing_quotes(self):
        for orders, triggers in (([dict(RESTING, userProvidedId="other")], []), ([], [{}])):
            self.ready(orders=orders, triggers=triggers)
            with self.assertRaises(api.NonKycError) as caught:
                self.client.preflight(allow=BUY)
            self.assertNotIsInstance(caught.exception, trade.MissingOrders)
            self.assertFalse(self.writes())

    def test_missing_ask_ack_cannot_cancel_the_bid_by_reusing_its_exchange_id(self):
        profile = self.reserve_bid()
        reserve(profile, SELL, self.entry.key, BUY)
        self.replies(TIME, dict(ORDER, userProvidedId=SELL.client_id, side="sell", price="0.56"))
        with self.assertRaisesRegex(TradingError, "different ticket"):
            trade.Client(self.entry, self.stop, profile).cancel(SELL)
        self.assertFalse(self.writes())
        self.assertIsNone(last_report(profile, SELL))
        self.assertEqual(outstanding(profile), (BUY, SELL))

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
        closed = dict(ORDER, status="Cancelled", isActive=False)
        self.replies(TIME, closed, TIME, dict(closed, trades=[TRADE]))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile))
        self.assertIn("0.00108 USDT", history(profile))

    def test_invalid_lookup_status_does_not_discard_matched_executions(self):
        profile = self.reserve_bid()
        self.replies(TIME, dict(ORDER, status="Active"))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.replies(
            TIME,
            dict(ORDER, executedQuantity="0", remainQuantity="0", status="Cancelled", isActive=False),
        )
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.assertFalse(self.writes())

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

    def test_future_fill_needs_a_fresh_exchange_time_before_settlement(self):
        report = Report(ORDER["id"], D(1), False, "Partly Filled")
        tomorrow = EPOCH + 86_400_000
        order = dict(ORDER, trades=[dict(TRADE, createdAt=tomorrow)])
        self.replies(TIME, order)
        with self.assertRaises(api.NonKycError):
            self.client.fills(BUY, report)
        self.replies(dict(TIME, serverTime=tomorrow), order)
        self.assertEqual(self.client.fills(BUY, report)[0].time_ms, tomorrow)

    def test_clock_latency_does_not_extend_fill_time_tolerance(self):
        for latency in (50, 4000):
            with self.subTest(latency=latency):
                profile = self.reserve_bid()
                reconcile(profile, BUY, Report(ORDER["id"], D(1), True, "Cancelled"))
                # The time endpoint samples at response. History arrives 50 ms
                # later with an execution 4,950 ms beyond the exchange clock.
                now = EPOCH + self.clock.return_value - 20_000
                stamp = now + latency + 50 + 4950
                history = dict(
                    ORDER, status="Cancelled", isActive=False, trades=[dict(TRADE, createdAt=stamp)]
                )
                self.timed_replies(TIME, history, TIME, history, delays={1: latency})
                with self.assertRaisesRegex(TradingError, "Unresolved NonKYC fills"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertEqual(outstanding(profile), (BUY,))
                self.assertFalse(dashboard_records(profile, "NonKYC")[0].fills)

                self.clock.return_value += 4950
                trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertFalse(outstanding(profile) or self.writes())
                (fill,) = dashboard_records(profile, "NonKYC")[0].fills
                self.assertEqual((fill.time_ms, fill.qty), (stamp, D(1)))

    def test_slow_clock_still_allows_cancellation_and_valid_settlement(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        self.timed_replies(
            TIME, ORDER, ACK, closed, TIME, dict(closed, trades=[TRADE]), delays={1: 4000, 5: 4000}
        )
        trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        (request,) = self.writes()
        self.assertEqual(request.args, ("POST", "/api/v2/cancelorder"))
        self.assertFalse(outstanding(profile))
        (fill,) = dashboard_records(profile, "NonKYC")[0].fills
        self.assertEqual(fill.qty, D(1))

    def test_order_history_proves_gross_fee_and_maker_status(self):
        report = Report(ORDER["id"], D(3), True, "Filled")
        second = dict(
            TRADE,
            id="trade-02",
            price="0.55",
            quantity="2",
            triggeredBy="buy",
            fee="0.0022",
            totalWithFee="1.1022",
        )
        self.replies(TIME, dict(FILLED, trades=[TRADE, second]))
        self.assertEqual(
            self.client.fills(BUY, report),
            (
                Fill(TRADE["id"], EPOCH, D(".54"), D(1), D(".54"), D(".00108"), "USDT", True),
                Fill(second["id"], EPOCH, D(".55"), D(2), D("1.1"), D(".0022"), "USDT", False),
            ),
        )
        self.assertEqual(
            self.conn.request.call_args.args, ("GET", "/api/v2/getorderwithtrades/" + BUY.client_id)
        )
        self.check_signatures()
        sale = dict(
            TRADE, side="sell", price="0.56", quantity="3", fee="0.00336", totalWithFee="1.67664"
        )
        self.replies(
            TIME, dict(FILLED, side="sell", userProvidedId=SELL.client_id, price="0.56", trades=[sale])
        )
        (fill,) = self.client.fills(SELL, report)
        self.assertEqual((fill.quote, fill.fee, fill.maker), (D("1.68"), D("0.00336"), False))

    def test_reject_unrelated_incomplete_duplicate_or_unsupported_execution_history(self):
        report = Report(ORDER["id"], D(1), False, "Partly Filled")
        invalid = [
            dict(ORDER, id="unrelated", trades=[TRADE]),
            dict(ORDER, userProvidedId="other", trades=[TRADE]),
            dict(ORDER, market={"symbol": "BTC/USDT"}, trades=[TRADE]),
            dict(ORDER, trades=[]),
            dict(ORDER, trades=[TRADE, TRADE]),
            dict(ORDER, trades=[TRADE] * 1001),
            dict(ORDER, trades=[dict(TRADE, quantity=".5", totalWithFee=".27108")]),
        ]
        for change in (
            {"id": "0"},
            {"id": self.entry.key},
            {"side": "sell"},
            {"side": "buy+sell"},
            {"orderid": "unrelated"},
            {"triggeredBy": "unknown"},
            {"price": "0.56", "totalWithFee": "0.56108"},
            {"quantity": "0"},
            {"fee": "-1"},
            {"fee": "NaN"},
            {"totalWithFee": "0.54"},
            {"alternateFeeAsset": "opaque-id"},
            {"alternateFee": "0.1"},
            {"createdAt": True},
        ):
            invalid.append(dict(ORDER, trades=[dict(TRADE, **change)]))
        for index, row in enumerate(invalid):
            self.replies(TIME, row)
            with self.subTest(index=index), self.assertRaises(api.NonKycError) as caught:
                self.client.fills(BUY, report)
            self.assertNotIn(self.entry.key, str(caught.exception))
            self.assertFalse(self.writes())

    def test_further_execution_during_partial_settlement_must_not_be_lost(self):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        report = Report(ORDER["id"], D(1), False, "Partly Filled")
        reconcile(profile, BUY, report)
        self.replies(TIME, dict(FILLED, trades=[]))
        with self.assertRaisesRegex(api.NonKycError, "changed"):
            client.fills(BUY, report)
        self.assertEqual(last_report(profile, BUY).filled, D(3))
        self.assertEqual(outstanding(profile), (BUY,))

    def test_larger_final_execution_survives_stale_and_incomplete_history_retries(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        extra = dict(TRADE, id="trade-02", quantity="2", fee="0.00216", totalWithFee="1.08216")
        complete = dict(FILLED, trades=[TRADE, extra])
        self.replies(TIME, closed, TIME, complete)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        saved = last_report(profile, BUY)
        self.assertTrue(saved.terminal)
        self.assertEqual(saved.filled, 3)
        self.assertFalse(self.writes())

        # A fresh client must require all three FIRO even if a stale reply
        # agrees with the first cancellation report and its trade list.
        # Durable execution identities also retain their complete gross value.
        expected = replace(saved, quote=D("1.62"))
        for retry in (dict(closed, trades=[TRADE]), dict(FILLED, trades=[TRADE])):
            self.replies(TIME, retry)
            with self.assertRaisesRegex(TradingError, "Unresolved"):
                trading.resolve(profile, self.entry, "NonKYC", cancel=True)
            self.assertEqual(last_report(profile, BUY), expected)
            self.assertFalse(self.writes())
            with self.assertRaisesRegex(TradingError, "outstanding"):
                reserve(profile, SELL, self.entry.key)

        self.replies(TIME, complete)
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(self.writes() or outstanding(profile))
        self.assertIn("1.62 USDT gross, fees 0.00324 USDT", history(profile))

    def test_actual_fee_above_confirmed_ceiling_stops_buyback_before_next_slice(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        price = "0.54999"
        plan = trading.Plan(
            "NonKYC", "Buyback", D(6), 1, D(".2"), D(price), D(3), D(10), limits=RANGE.limits
        )
        closed = dict(FILLED, price=price)
        gross = D(price) * 3
        fee = gross * D(".006")  # The rate endpoint advertised only 0.2%.
        trade_row = dict(
            TRADE,
            price=price,
            quantity="3",
            fee=str(fee),
            totalWithFee=str(gross + fee),
            triggeredBy="buy",
        )
        self.replies(
            TIME,
            INFO,
            [],
            [],
            BALANCES,
            FEES,
            BOOK,
            dict(closed, market=INFO["id"]),
            TIME,
            dict(closed, trades=[trade_row]),
        )
        with (
            patch.object(trading, "new_id", return_value=BUY.client_id),
            patch.object(self.stop, "wait", return_value=True) as wait,
        ):
            with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
                trading.Session(profile, self.entry, plan, self.stop, lambda _: None).run()
            wait.assert_not_called()
        self.assertEqual(len(self.writes()), 1)
        self.assertFalse(outstanding(profile))
        self.assertIn(f"fees {fee:f} USDT", history(profile))

    def test_smaller_active_order_restores_cancel_without_losing_previous_fill(self):
        profile = self.reserve_bid()
        closed = dict(
            ORDER, executedQuantity="2", remainQuantity="1", status="Cancelled", isActive=False
        )
        self.replies(TIME, closed, TIME, ORDER)
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        saved = last_report(profile, BUY)
        self.assertFalse(saved.terminal)
        self.assertEqual(saved.filled, 2)
        self.replies(TIME, ORDER, ACK)
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        (request,) = self.writes()
        self.assertEqual(json.loads(request.kwargs["body"])["id"], ORDER["id"])
        self.assertEqual(last_report(profile, BUY).filled, 2)

    def test_changed_order_summary_cannot_hide_even_larger_trade_list(self):
        profile = self.reserve_bid()
        first = dict(ORDER, status="Cancelled", isActive=False)
        second = dict(first, executedQuantity="2", remainQuantity="1")
        trades = [dict(TRADE, id=f"trade-{n}", orderid=ORDER["id"]) for n in range(3)]
        self.replies(TIME, first, TIME, dict(second, trades=trades))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 3)
        self.replies(TIME, dict(second, trades=trades[:2]))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.replies(TIME, dict(FILLED, trades=trades))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_invalid_summary_cannot_hide_trades_for_the_verified_order(self):
        closed = dict(ORDER, status="Cancelled", isActive=False)
        trades = [dict(TRADE, id=f"trade-{n}", orderid=ORDER["id"]) for n in range(2)]
        for change in (
            {"isActive": True},
            {"status": "Invalid"},
            {"remainQuantity": "1"},
            {"executedQuantity": None},
        ):
            with self.subTest(change=change):
                profile = self.reserve_bid()
                self.replies(TIME, closed, TIME, dict(closed, **change, trades=trades))
                with self.assertRaises(TradingError):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                saved = last_report(profile, BUY)
                self.assertEqual((saved.filled, saved.quote, saved.terminal), (2, D("1.08"), False))
                self.replies(TIME, dict(closed, trades=trades[:1]))
                with self.assertRaises(TradingError):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertEqual(last_report(profile, BUY).filled, 2)
                final = dict(closed, executedQuantity="2", remainQuantity="1")
                self.replies(TIME, final, TIME, dict(final, trades=trades))
                trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertFalse(outstanding(profile) or self.writes())

    def test_extra_trade_keeps_higher_quantity_despite_stale_order_total(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        both = [TRADE, dict(TRADE, id="trade-02", quantity="2", fee="0.00216", totalWithFee="1.08216")]
        self.replies(TIME, closed, TIME, dict(closed, trades=both))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 3)
        self.replies(TIME, dict(closed, trades=[TRADE]))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.replies(TIME, dict(FILLED, trades=both))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile))

    def test_damaged_trade_list_cannot_hide_later_distinct_executions(self):
        closed = dict(ORDER, status="Cancelled", isActive=False)
        second = dict(TRADE, id="trade-02")
        for trades in (
            [{}, TRADE, second],
            [TRADE, TRADE, second],
            [TRADE, *([second] * 1000)],
            [dict(TRADE, id="foreign", orderid="other"), TRADE, second],
            [TRADE, dict(TRADE, id="invalid", alternateFeeAsset="unknown"), second],
        ):
            with self.subTest(sample=trades[:3]):
                profile = self.reserve_bid()
                self.replies(TIME, closed, TIME, dict(closed, trades=trades))
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                saved = last_report(profile, BUY)
                self.assertEqual((saved.filled, saved.quote), (2, D("1.08")))
                self.assertNotIn("USDT gross", history(profile))
                self.replies(TIME, dict(closed, trades=[TRADE]))
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertEqual(last_report(profile, BUY), saved)
                final = dict(closed, executedQuantity="2", remainQuantity="1")
                # Matching totals cannot make an invalid trade list settle.
                self.replies(TIME, dict(final, trades=trades))
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.replies(TIME, dict(final, trades=[TRADE, second]))
                trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertFalse(outstanding(profile))
                self.assertIn("1.08 USDT gross", history(profile))

    def test_active_execution_after_final_report_requires_order_lookup_and_allows_cancel(self):
        for qty in (1, 2):
            with self.subTest(qty=qty):
                profile = self.reserve_bid()
                closed = dict(ORDER, status="Cancelled", isActive=False)
                active = dict(ORDER, executedQuantity=str(qty), remainQuantity=str(3 - qty))
                self.replies(TIME, closed, TIME, active)
                with self.assertRaises(TradingError):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                saved = last_report(profile, BUY)
                self.assertFalse(saved.terminal)
                self.assertEqual(saved.filled, qty)
                self.assertFalse(self.writes())

                final = dict(active, status="Cancelled", isActive=False)
                trades = [dict(TRADE, id=f"trade-{n}") for n in range(qty)]
                self.replies(TIME, active, ACK, final, TIME, dict(final, trades=trades))
                trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                (request,) = self.writes()
                self.assertEqual(request.args, ("POST", "/api/v2/cancelorder"))
                self.assertEqual(json.loads(request.kwargs["body"])["id"], ORDER["id"])
                self.assertFalse(outstanding(profile))

    def test_incomplete_active_recovery_retires_closure_and_restores_cancel(self):
        for changes in (
            {"executedQuantity": "0", "remainQuantity": None},
            {"executedQuantity": None, "remainQuantity": "2"},
            {"executedQuantity": "4", "remainQuantity": "2"},
        ):
            with self.subTest(changes=changes):
                profile = self.reserve_bid()
                closed = dict(ORDER, status="Cancelled", isActive=False)
                active = dict(ORDER, status="Active", trades=[], **changes)
                active = {k: v for k, v in active.items() if v is not None}
                self.replies(TIME, closed, TIME, active)
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                saved = last_report(profile, BUY)
                self.assertFalse(saved.terminal)
                self.assertEqual(saved.filled, 1)
                self.assertEqual(saved.status, "Check status")
                self.assertFalse(self.writes())

                self.replies(TIME, ORDER, ACK, closed, TIME, dict(closed, trades=[TRADE]))
                trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                self.assertEqual([c.args[1] for c in self.writes()], ["/api/v2/cancelorder"])
                self.assertFalse(outstanding(profile))

    def test_explicit_activity_retires_closure_with_missing_or_contradictory_status(self):
        for status in (None, "Filled", "Unknown"):
            with self.subTest(status=status):
                profile = self.reserve_bid()
                closed = dict(ORDER, status="Cancelled", isActive=False)
                active = dict(ORDER, status=status, trades=[])
                if status is None:
                    del active["status"]
                self.replies(TIME, closed, TIME, active)
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                saved = last_report(profile, BUY)
                self.assertFalse(saved.terminal)
                self.assertEqual(saved.filled, 1)
                self.assertFalse(self.writes())

                # Uncertain closure requires a new lookup. A status that shows a closure
                # sends nothing. Any other cancels the matched order, which stays unresolved.
                self.replies(TIME, active, ACK)
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                sent = status != "Filled"
                self.assertEqual("No cancellation request" in str(caught.exception), not sent)
                self.assertEqual(len(self.writes()), int(sent))
                self.assertFalse(last_report(profile, BUY).terminal)
                self.assertEqual(last_report(profile, BUY).filled, 1)

                self.replies(TIME, ORDER, ACK, closed, TIME, dict(closed, trades=[TRADE]))
                trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                self.assertEqual([c.args[1] for c in self.writes()], ["/api/v2/cancelorder"])
                self.assertFalse(outstanding(profile))

    def assert_open_status_restores_lookup(self, activity):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        active = dict(ORDER, status="Active", executedQuantity="0", remainQuantity="3", trades=[])
        if activity == "missing":
            del active["isActive"]
        else:
            active["isActive"] = activity

        self.replies(TIME, closed, TIME, active)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        saved = last_report(profile, BUY)
        self.assertFalse(saved.terminal)
        self.assertEqual(saved.filled, 1)
        self.assertEqual(saved.status, "Check status")
        self.assertEqual(outstanding(profile), (BUY,))
        self.assertFalse(self.writes())

        # Contradictory activity retires closure. The matched order is cancelled by its
        # identity, and only an independently verified lookup can close it again.
        self.replies(TIME, active, ACK)
        with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertNotIn("No cancellation request", str(caught.exception))
        self.assertEqual(
            [c.args[1] for c in self.conn.request.call_args_list][1:],
            ["/api/v2/getorder/" + BUY.client_id, "/api/v2/cancelorder"],
        )
        self.assertFalse(last_report(profile, BUY).terminal)
        self.assertEqual(last_report(profile, BUY).filled, 1)

        self.replies(TIME, ORDER, ACK, closed, TIME, dict(closed, trades=[TRADE]))
        trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        (request,) = self.writes()
        self.assertEqual(request.args, ("POST", "/api/v2/cancelorder"))
        self.assertEqual(json.loads(request.kwargs["body"])["id"], ORDER["id"])
        self.assertFalse(outstanding(profile))

    def test_open_status_with_missing_activity_retires_closure_and_restores_cancel(self):
        self.assert_open_status_restores_lookup("missing")

    def test_open_status_with_null_activity_retires_closure_and_restores_cancel(self):
        self.assert_open_status_restores_lookup(None)

    def test_open_status_with_false_activity_retires_closure_and_restores_cancel(self):
        self.assert_open_status_restores_lookup(False)

    def test_damaged_history_keeps_distinct_trade_ids_across_fresh_recovery_clients(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        second = dict(TRADE, id="trade-02")
        self.replies(TIME, closed, TIME, dict(closed, trades=[TRADE, {}]))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 1)
        self.assertEqual(outstanding(profile), (BUY,))
        self.assertNotIn("USDT gross", history(profile))
        self.assertFalse(self.writes())

        # resolve creates a fresh Client and TradeBatch on every attempt.
        # A different ID with equal totals cannot replace the first execution.
        reopened = Path(self.enterContext(TemporaryDirectory()))
        copy2(profile / "real-orders.sqlite", reopened / "real-orders.sqlite")
        profile = reopened
        self.replies(TIME, dict(closed, trades=[second]))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(Path(str(profile)), self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, 2)
        self.assertEqual(outstanding(profile), (BUY,))
        self.assertNotIn("USDT gross", history(profile))
        self.assertFalse(self.writes())
        self.assertEqual(dashboard_records(profile, "NonKYC")[0].fills, ())
        with self.assertRaisesRegex(TradingError, "outstanding"):
            reserve(profile, SELL, self.entry.key)

        final = dict(closed, executedQuantity="2", remainQuantity="1")
        self.replies(TIME, dict(final, trades=[TRADE, second]))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile) or self.writes())
        self.assertIn("2 fills, average 0.54, 1.08 USDT gross, fees 0.00216 USDT", history(profile))
        self.assertEqual(
            {fill.trade_id for fill in dashboard_records(profile, "NonKYC")[0].fills},
            {TRADE["id"], second["id"]},
        )

    def test_large_distinct_history_keeps_suffix_evidence_on_stale_prefix_retry(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        rows = [
            dict(
                TRADE,
                id=f"slice-{index:04}",
                quantity="0.001",
                fee="0.00000108",
                totalWithFee="0.00054108",
            )
            for index in range(1001)
        ]
        oversized = dict(closed, trades=rows)
        self.assertEqual(len(rows), 1001)
        self.assertLess(len(json.dumps(oversized).encode()), 2 * 1024 * 1024)
        self.replies(TIME, closed, TIME, oversized)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, D("1.001"))
        self.assertEqual(outstanding(profile), (BUY,))
        self.assertNotIn("USDT gross", history(profile))
        self.assertFalse(self.writes())

        reopened = Path(self.enterContext(TemporaryDirectory()))
        copy2(profile / "real-orders.sqlite", reopened / "real-orders.sqlite")
        profile = reopened
        self.replies(TIME, dict(closed, trades=rows[:1000]))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(Path(str(profile)), self.entry, "NonKYC", cancel=False)
        self.assertEqual(last_report(profile, BUY).filled, D("1.001"))
        self.assertEqual(outstanding(profile), (BUY,))
        self.assertNotIn("USDT gross", history(profile))
        self.assertFalse(self.writes())

        self.assertEqual(dashboard_records(profile, "NonKYC")[0].fills, ())
        # The complete bounded history can settle only with its current total.
        final = dict(closed, executedQuantity="1.001", remainQuantity="1.999")
        self.replies(TIME, dict(final, trades=rows))
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile) or self.writes())
        self.assertIn(
            "1001 fills, average 0.54, 0.54054 USDT gross, fees 0.00108108 USDT", history(profile)
        )
        settled = dashboard_records(profile, "NonKYC")[0].fills
        self.assertEqual(len(settled), 1001)
        self.assertIn(rows[-1]["id"], {fill.trade_id for fill in settled})

    def test_complete_large_order_history_settles_within_the_transport_byte_bound(self):
        profile = self.reserve_bid()
        closed = dict(
            ORDER,
            status="Cancelled",
            isActive=False,
            executedQuantity="1.001",
            remainQuantity="1.999",
        )
        rows = [
            dict(
                TRADE,
                id=f"slice-{index:04}",
                quantity="0.001",
                fee="0.00000108",
                totalWithFee="0.00054108",
            )
            for index in range(1001)
        ]
        complete = dict(closed, trades=rows)
        self.assertLess(len(json.dumps(complete).encode()), 2 * 1024 * 1024)
        self.replies(TIME, closed, TIME, complete)
        trading.resolve(profile, self.entry, "NonKYC", cancel=False)
        self.assertFalse(outstanding(profile) or self.writes())
        self.assertIn(
            "1001 fills, average 0.54, 0.54054 USDT gross, fees 0.00108108 USDT", history(profile)
        )

    def test_terminal_fill_recovery_waits_only_after_all_orders_closed(self):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        report = Report(ORDER["id"], D(1), True, "Cancelled")
        closed = dict(ORDER, status="Cancelled", isActive=False, trades=[TRADE])
        reserve(profile, SELL, self.entry.key, BUY)
        reconcile(profile, BUY, report)
        with patch.object(self.stop, "wait") as wait:
            for _ in range(17):
                api._budget()
            with self.assertRaises(api.NonKycError):
                client.fills(BUY, report)
            wait.assert_not_called()
        reconcile(profile, SELL, Report("ask", D(0), True, "Cancelled"))
        self.replies(TIME, closed)
        with (
            patch.object(api, "read_delay", return_value=4),
            patch.object(self.stop, "wait", return_value=False) as wait,
        ):
            fills = client.fills(BUY, report)
            wait.assert_called_once_with(4)
            reconcile(profile, BUY, report, fills=fills)
        self.assertFalse(outstanding(profile))

    def test_retry_after_restart_never_reissues_or_recancels_a_closed_order(self):
        profile = self.reserve_bid()
        closed = dict(ORDER, status="Cancelled", isActive=False)
        self.replies(TIME, closed, TIME, dict(closed, trades=[]))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertTrue(last_report(profile, BUY).terminal)
        self.assertFalse(self.writes())
        self.replies(TIME, dict(closed, trades=[TRADE]))
        trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertFalse(self.writes() or outstanding(profile))
        self.assertEqual(self.conn.request.call_count, 2)
        self.assertIn("0.00108 USDT", history(profile))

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

    def test_disputed_active_remainder_still_gets_one_exact_cancel(self):
        for status, ack in (("Active", ACK), ("New", TimeoutError())):
            with self.subTest(status=status):
                profile = self.reserve_bid()
                self.replies(TIME, dict(ORDER, status=status), ack)
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                self.assertNotIn("No cancellation request", str(caught.exception))
                (request,) = self.writes()
                self.assertEqual(request.args, ("POST", "/api/v2/cancelorder"))
                self.assertEqual(
                    json.loads(request.kwargs["body"]), {"id": ORDER["id"], "type": "standard"}
                )
                saved = Report(ORDER["id"], D(1), False, "Check status")
                self.assertEqual(last_report(profile, BUY), saved)
                closed = dict(ORDER, status="Cancelled", isActive=False)
                self.replies(TIME, dict(closed, executedQuantity="0", remainQuantity="0"))
                with self.assertRaises(TradingError):
                    trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertEqual(last_report(profile, BUY), saved)
                self.replies(TIME, closed, TIME, dict(closed, trades=[TRADE]))
                trading.resolve(profile, self.entry, "NonKYC", cancel=False)
                self.assertFalse(outstanding(profile))
                self.assertFalse(self.writes())

    def test_disputed_cancel_requires_acknowledged_identity_and_no_known_closure(self):
        for changes, sent in (
            ({"id": "other"}, False),
            ({"userProvidedId": "other"}, False),
            ({"quantity": "4"}, False),
            # A known closed status sends nothing, although the order is still marked active.
            ({"status": "Filled"}, False),
            ({"status": "Cancelled"}, False),
            # Nor does an order whose exchange ID the journal does not hold.
            (None, False),
            # Whatever else the reply says about its state, the matched order is cancelled.
            ({"status": "Unknown"}, True),
            ({"isActive": False}, True),
            ({"isActive": 1}, True),
            ({"remainQuantity": "3"}, True),
            ({"executedQuantity": "4"}, True),
            ({"executedQuantity": "bad"}, True),
        ):
            with self.subTest(changes=changes):
                if changes is None:
                    profile = Path(self.enterContext(TemporaryDirectory()))
                    reserve(profile, BUY, self.entry.key)
                else:
                    profile = self.reserve_bid()
                self.replies(TIME, dict(dict(ORDER, status="Active"), **(changes or {})), ACK)
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                unsent = "No cancellation request was sent for the buy" in str(caught.exception)
                self.assertEqual((unsent, len(self.writes())), (not sent, int(sent)))
                self.assertEqual(outstanding(profile), (BUY,))

    def test_a_failed_cancellation_of_an_unreadable_order_keeps_the_first_reason(self):
        profile = self.reserve_bid()
        unreadable = dict(ORDER, status="Unknown")
        reason = " Reason: NonKYC returned unexpected order or market data."
        # The exchange refuses the cancellation, or it gets no answer. The warning still
        # names the reply that could not be read, and the refusal blames no key.
        for failed in (api.NonKycError("NonKYC read refused (HTTP 403).", status=403), TimeoutError()):
            with self.subTest(cancellation=failed):
                self.replies(TIME, unreadable, failed)
                with self.assertRaisesRegex(TradingError, "Unresolved") as caught:
                    trading.resolve(profile, self.entry, "NonKYC", cancel=True)
                self.assertEqual(str(caught.exception), trading.OPEN_WARNING + reason)
                self.assertEqual(len(self.writes()), 1)
        # A pause that the exchange asks for is still named in its place.
        self.replies(TIME, unreadable, api.NonKycError("Cooldown", retry_after=60))
        with self.assertRaisesRegex(TradingError, "refusing requests for about 1 more min"):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertEqual(outstanding(profile), (BUY,))

    def test_disputed_final_lookup_does_not_repeat_cancellation(self):
        profile = self.reserve_bid()
        self.replies(TIME, ORDER, ACK, dict(ORDER, status="Active"))
        with self.assertRaises(TradingError):
            trading.resolve(profile, self.entry, "NonKYC", cancel=True)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(last_report(profile, BUY), Report(ORDER["id"], D(1), False, "Check status"))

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

    def cancel_with_a_journal_that_cannot_be_written(self, damage):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        self.replies(TIME, ORDER, ACK)
        with damage(profile), self.assertRaisesRegex(TradingError, "Cannot verify the real order"):
            client.cancel(BUY)
        # The lookup matched the journaled ID, so the cancellation went out once. The error
        # still ends the attempt before any confirming lookup.
        self.assertEqual(
            [call.args[:2] for call in self.conn.request.call_args_list],
            [
                ("GET", "/api/v2/time"),
                ("GET", "/api/v2/getorder/" + BUY.client_id),
                ("POST", "/api/v2/cancelorder"),
            ],
        )
        (request,) = self.writes()
        self.assertEqual(json.loads(request.kwargs["body"]), {"id": ORDER["id"], "type": "standard"})
        self.assertIs(client.cancel_attempted, True)
        return profile

    def test_cancel_reaches_an_acknowledged_order_when_a_journal_write_fails(self):
        failure = TradingError("Cannot verify the real order journal. Check open orders.")
        self.cancel_with_a_journal_that_cannot_be_written(
            lambda profile: patch.object(trade, "reconcile", side_effect=failure)
        )

    @unittest.skipIf(
        hasattr(os, "geteuid") and os.geteuid() == 0, "The superuser can write a read-only file."
    )
    def test_cancel_reaches_an_acknowledged_order_when_the_journal_file_is_read_only(self):
        def read_only(profile):
            journal = profile / "real-orders.sqlite"
            journal.chmod(0o400)
            self.addCleanup(journal.chmod, 0o600)
            return nullcontext()

        profile = self.cancel_with_a_journal_that_cannot_be_written(read_only)
        # Nothing was saved: the journal still shows the order as it was acknowledged.
        self.assertEqual(last_report(profile, BUY), Report(ORDER["id"], D(0), False, "New"))

    def test_a_failed_cancellation_never_replaces_a_journal_that_cannot_be_written(self):
        profile = self.reserve_bid()
        client = trade.Client(self.entry, self.stop, profile)
        failure = TradingError("Cannot verify the real order journal. Check open orders.")
        for failed in (api.NonKycError("NonKYC read refused (HTTP 403).", status=403), TimeoutError()):
            with self.subTest(cancellation=failed):
                self.replies(TIME, ORDER, failed)
                with (
                    patch.object(trade, "reconcile", side_effect=failure),
                    self.assertRaisesRegex(TradingError, "Cannot verify the real order journal"),
                ):
                    client.cancel(BUY)
                self.assertEqual(len(self.writes()), 1)

    def test_cancel_without_an_acknowledged_id_sends_nothing_when_the_journal_write_fails(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(profile, BUY, self.entry.key)
        client = trade.Client(self.entry, self.stop, profile)
        self.replies(TIME, ORDER, ACK)
        failure = TradingError("Cannot verify the real order journal. Check open orders.")
        with (
            patch.object(trade, "reconcile", side_effect=failure),
            self.assertRaisesRegex(TradingError, "Cannot verify the real order journal"),
        ):
            client.cancel(BUY)
        # The journal never held this exchange ID, so it cannot vouch for a cancellation.
        self.assertFalse(self.writes())
        self.assertIs(client.cancel_attempted, False)
