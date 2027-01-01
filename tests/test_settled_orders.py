"""A closed order whose trades never verify: settled by hand in the journal and on the Recovery page."""

import csv
import json
import os
import sqlite3
import time
import unittest
from collections import deque
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox

from firomm import execution, nonkyc_http, nonkyc_trade, trade_dialog, trading
from firomm.execution import (
    OPERATOR_SETTLED,
    Fill,
    OrderFilter,
    Report,
    Ticket,
    TradingError,
    dashboard_records,
    history,
    new_id,
    order_cursor,
    order_records,
    pending,
    rebind,
    reconcile,
    record_identity,
    recovery_rows,
    reserve,
    verify_closed,
    verify_settled,
)
from firomm.live_limits import (
    DAY_MS,
    BalanceMismatch,
    Limits,
    assess,
    check_saved_stop,
    confirm_balances,
    saved,
)
from firomm.model import EPOCH, TRADING_VENUES
from firomm.reads import ReadError
from firomm.risk import accounting_precision
from firomm.trade_dashboard import TradeDashboard
from firomm.trade_dialog import TradeDialog
from firomm.trade_history import TradeHistory, export_rows, save_session
from firomm.trade_performance import performance
from firomm.trading import preview
from firomm.ui import STYLE
from tests import borrow, delete_widgets
from tests import test_trade_dialog as fixtures
from tests.test_trading import BOOK, LIMITS, MANUAL, RANGE

DAY = EPOCH // DAY_MS
RATE = D(".002")
OPEN = {"MEXC": "PARTIALLY_FILLED", "NonKYC": "Partly Filled", "Biconomy": "PARTIALLY_FILLED"}
FINAL = {"MEXC": "PARTIALLY_CANCELED", "NonKYC": "Cancelled", "Biconomy": "CANCELLED"}
FILLED = {"MEXC": "FILLED", "NonKYC": "Filled", "Biconomy": "FILLED"}
# What the page shows when Check status found the order closed and could not verify its trades.
UNVERIFIED = "Unresolved {venue} fills. Check trades and retry Check status."


def traded(side):
    """A price better than the limit of the orders below."""
    return D(".54") if side == "buy" else D(".61")


def partial_trade(ticket, qty=2):
    """A verified trade for part of an order, as a session records it while the order rests."""
    price = traded(ticket.side)
    return Fill(
        "t" + ticket.client_id[-10:], EPOCH + 5, price, D(qty), price * qty, D(".002"), "USDT", True
    )


def closed(profile, key, venue="MEXC", side="buy", *, qty=5, filled=3, trade=False):
    """An order the exchange reports closed with a fill. Its trade list has not verified."""
    ticket = Ticket(venue, side, D(".56") if side == "buy" else D(".60"), D(qty), new_id())
    reserve(profile, ticket, key)
    order_id = "ex" + ticket.client_id[-10:]
    # NonKYC reports no gross with an order. Biconomy adds a cumulative fee without a currency.
    gross = None if venue == "NonKYC" else traded(side) * filled
    fee = D(".005") if venue == "Biconomy" else None
    if trade:
        fill = partial_trade(ticket)
        resting = Report(
            order_id,
            fill.qty,
            False,
            OPEN[venue],
            None if venue == "NonKYC" else fill.quote,
            fill.fee if venue == "Biconomy" else None,
        )
        reconcile(profile, ticket, resting, fills=(fill,))
    reconcile(profile, ticket, Report(order_id, D(filled), True, FINAL[venue], gross, fee))
    return ticket


def settle(profile, key, ticket, *, phrase=None, server_ms=EPOCH, sampled_at=None):
    verify_settled(
        profile,
        key,
        ticket,
        "SETTLED " + ticket.client_id if phrase is None else phrase,
        server_ms=server_ms,
        sampled_at=time.monotonic() if sampled_at is None else sampled_at,
    )


def close_by_hand(profile, key, venue="MEXC", side="sell"):
    """An order that was never acknowledged, closed with the CLOSED phrase."""
    ticket = Ticket(venue, side, D(".60"), D(4), new_id())
    reserve(profile, ticket, key)
    verify_closed(
        profile,
        key,
        ticket,
        "CLOSED " + ticket.client_id,
        server_ms=EPOCH,
        sampled_at=time.monotonic(),
    )
    return ticket


def order_row(profile, ticket):
    with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db:
        db.row_factory = sqlite3.Row
        found = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        return dict(found)


def day_stops(profile, venue="MEXC"):
    """Each (day, stopped) the exchange has, or nothing when it has no day table yet."""
    table = venue.lower() + "_days"
    with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db:
        if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
            return None
        return db.execute(f"SELECT day, stopped FROM {table} ORDER BY day").fetchall()


def log_line(profile, ticket):
    """The entry of one order in the recent order log, with its detail line if it has one."""
    entries = []
    for line in history(profile).splitlines():
        if line.startswith("    "):
            entries[-1] += "\n" + line
        else:
            entries.append(line)
    return next(entry for entry in entries if ticket.client_id in entry)


class Journal(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / "real-orders.sqlite"
        self.key = os.urandom(24).hex()
        for name in ("socket", "getaddrinfo"):
            self.enterContext(patch("socket." + name, side_effect=AssertionError("no network")))

    def closed(self, venue="MEXC", side="buy", **options):
        return closed(self.profile, self.key, venue, side, **options)

    def settle(self, ticket, **options):
        settle(self.profile, options.pop("key", self.key), ticket, **options)

    def assert_untouched(self, ticket, *, status="Awaiting fills", stops=None):
        """Nothing was recorded: the order is unresolved as before and no day was stopped."""
        self.assertEqual(pending(self.profile), ticket)
        row = order_row(self.profile, ticket)
        self.assertEqual((row["status"], row["terminal"], row["closed_day"]), (status, 0, None))
        self.assertEqual(day_stops(self.profile, ticket.venue), stops)


class SettlementTests(Journal):
    def test_wrong_phrase_wrong_key_or_missing_clock_record_nothing(self):
        ticket = self.closed()
        phrase = "SETTLED " + ticket.client_id
        for wrong in (
            "",
            "SETTLED",
            "SETTLED " + new_id(),
            "CLOSED " + ticket.client_id,
            phrase.lower(),
            phrase + " ",
            " " + phrase,
            "SETTLED  " + ticket.client_id,
        ):
            with (
                self.subTest(phrase=wrong),
                self.assertRaisesRegex(TradingError, "enter SETTLED followed by the client ID"),
            ):
                self.settle(ticket, phrase=wrong)
            self.assert_untouched(ticket)
        with self.assertRaisesRegex(TradingError, "Use the key this order is tied to"):
            self.settle(ticket, key=os.urandom(24).hex())
        self.assert_untouched(ticket)
        with self.assertRaisesRegex(TradingError, "server time"):
            verify_settled(self.profile, self.key, ticket, phrase)
        self.assert_untouched(ticket)
        # The closure phrase stays refused for an order with a known fill.
        with self.assertRaisesRegex(TradingError, "Known MEXC fills"):
            verify_closed(
                self.profile,
                self.key,
                ticket,
                "CLOSED " + ticket.client_id,
                server_ms=EPOCH,
                sampled_at=time.monotonic(),
            )
        self.assert_untouched(ticket)
        # The right phrase, key and clock settle it. A second settlement finds nothing to settle.
        self.settle(ticket)
        self.assertIsNone(pending(self.profile))
        with self.assertRaisesRegex(TradingError, "enter SETTLED followed by the client ID"):
            self.settle(ticket)
        self.assertEqual(day_stops(self.profile), [(DAY, 2)])

    def test_only_an_order_the_exchange_reports_closed_with_a_fill_can_be_settled(self):
        def unacknowledged(ticket):
            pass

        def resting(ticket):
            reconcile(self.profile, ticket, Report("ex1", D(0), False, "NEW"))

        def partly_filled(ticket):
            reconcile(self.profile, ticket, Report("ex1", D(2), False, OPEN[ticket.venue], D("1.08")))

        def needs_a_lookup(ticket):
            reconcile(self.profile, ticket, Report("ex1", D(2), False, "Check status"))

        def disputed(ticket):
            record_identity(self.profile, ticket, "ex1", disputed_quote=D("1.08"))

        def fee_without_currency(ticket):
            fill = replace(partial_trade(ticket), fee_asset="UNKNOWN")
            final = Report("ex1", fill.qty, True, "CANCELLED", fill.quote, fill.fee)
            reconcile(self.profile, ticket, final, fills=(fill,))

        for venue, prepare, status in (
            ("MEXC", unacknowledged, "Unknown"),
            ("NonKYC", unacknowledged, "Unknown"),
            ("Biconomy", unacknowledged, "Unknown"),
            ("MEXC", resting, "NEW"),
            ("MEXC", partly_filled, "PARTIALLY_FILLED"),
            ("Biconomy", partly_filled, "PARTIALLY_FILLED"),
            ("MEXC", needs_a_lookup, "Check status"),
            ("NonKYC", disputed, "Disputed fill"),
            ("Biconomy", fee_without_currency, "Awaiting fee"),
        ):
            with self.subTest(venue=venue, state=prepare.__name__), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                ticket = Ticket(venue, "buy", D(".56"), D(5), new_id())
                reserve(self.profile, ticket, self.key)
                prepare(ticket)
                with self.assertRaisesRegex(TradingError, f"Only a closed {venue} order that awaits"):
                    self.settle(ticket)
                self.assert_untouched(ticket, status=status)

    def test_damaged_or_finished_rows_cannot_be_settled(self):
        for damage, message in (
            ("order_id=''", "awaits its fills"),
            ("order_id='not an id!'", "awaits its fills"),
            ("filled='0'", "awaits its fills"),
            ("filled='5.0001'", "awaits its fills"),
            ("filled='-1'", "awaits its fills"),
            ("filled='NaN'", "Cannot verify the real order journal"),
            ("qty='4'", "enter SETTLED followed by the client ID"),
            ("terminal=1", "enter SETTLED followed by the client ID"),
        ):
            with self.subTest(damage=damage), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                ticket = self.closed()
                with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
                    db.execute(f"UPDATE orders SET {damage}")
                with self.assertRaisesRegex(TradingError, message):
                    self.settle(ticket)
                row = order_row(self.profile, ticket)
                self.assertEqual((row["status"], row["closed_day"]), ("Awaiting fills", None))
                self.assertIsNone(day_stops(self.profile))

    def test_exchange_order_id_of_another_ticket_cannot_be_settled(self):
        other = Ticket("MEXC", "sell", D(".60"), D(4), new_id())
        reserve(self.profile, other, self.key)
        reconcile(self.profile, other, Report("shared", D(0), True, "CANCELED"))
        ticket = self.closed()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE orders SET order_id='shared' WHERE terminal=0")
        with self.assertRaisesRegex(TradingError, "different ticket"):
            self.settle(ticket)
        self.assert_untouched(ticket)

    def test_order_stays_with_the_key_it_is_bound_to(self):
        # MEXC and NonKYC name the way to bind another key. Biconomy has none.
        found = (
            "Use the key this order is tied to, "
            "or let a key of the same account find it with Check status first."
        )
        original = "Use the original trading key to reconcile pending orders."
        for venue, refusal in (("MEXC", found), ("NonKYC", found), ("Biconomy", original)):
            with self.subTest(venue=venue):
                ticket = self.closed(venue)
                with self.assertRaises(TradingError) as refused:
                    self.settle(ticket, key=os.urandom(24).hex())
                self.assertEqual(str(refused.exception), refusal)
                self.assert_untouched(ticket)
                self.settle(ticket)
                self.assertIsNone(pending(self.profile))

    def test_replacement_key_settles_once_the_order_is_bound_to_it(self):
        ticket = self.closed("NonKYC")
        new = os.urandom(24).hex()
        # Check status binds the order to a key that has found it. Model that step here.
        rebind(self.profile, ticket, new, order_row(self.profile, ticket)["order_id"])
        with self.assertRaisesRegex(TradingError, "Use the key this order is tied to"):
            self.settle(ticket)
        self.assert_untouched(ticket)
        self.settle(ticket, key=new)
        self.assertIsNone(pending(self.profile))
        self.assertEqual(order_row(self.profile, ticket)["status"], OPERATOR_SETTLED)

    def test_exchange_time_must_stay_fresh_until_the_journal_is_written(self):
        ticket = self.closed()
        phrase = "SETTLED " + ticket.client_id
        # The sample is 250 ms before midnight UTC. A delay before the writes, a delay after
        # them, a clock that ran backwards and a stale sample each leave the day in doubt.
        for samples in ((1.4,), (1.1, 1.4), (0.9,), (2.1,)):
            with (
                self.subTest(samples=samples),
                patch("firomm.execution.time.monotonic", side_effect=samples),
                self.assertRaisesRegex(TradingError, "expired"),
            ):
                verify_settled(
                    self.profile, self.key, ticket, phrase, server_ms=EPOCH - 250, sampled_at=1
                )
            # The day table created for the stop is rolled back with the order.
            self.assert_untouched(ticket)
        with patch("firomm.execution.time.monotonic", side_effect=(1.1, 1.2)):
            verify_settled(self.profile, self.key, ticket, phrase, server_ms=EPOCH - 250, sampled_at=1)
        self.assertEqual(day_stops(self.profile), [(DAY - 1, 2)])
        self.assertEqual(order_row(self.profile, ticket)["closed_day"], DAY - 1)

    def test_settlement_waits_for_readers_before_reading_the_clock(self):
        ticket = self.closed()
        with closing(sqlite3.connect(self.path)) as reader:
            reader.execute("BEGIN")
            reader.execute("SELECT * FROM orders").fetchall()
            with (
                patch(
                    "firomm.execution._connect",
                    side_effect=lambda *a, **kw: sqlite3.connect(self.path, timeout=0),
                ),
                patch("firomm.execution.time.monotonic", return_value=1.1) as clock,
                self.assertRaisesRegex(TradingError, "journal"),
            ):
                verify_settled(
                    self.profile,
                    self.key,
                    ticket,
                    "SETTLED " + ticket.client_id,
                    server_ms=EPOCH - 250,
                    sampled_at=1,
                )
            clock.assert_not_called()
        self.assert_untouched(ticket)

    def test_clock_behind_a_recorded_day_cannot_settle(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                tomorrow = replace(BOOK, server_ms=EPOCH + DAY_MS)
                assess(self.profile, LIMITS, tomorrow, (), RATE, venue=venue, commit=True)
                ticket = self.closed(venue)
                with self.assertRaisesRegex(TradingError, "clock went backwards"):
                    self.settle(ticket, server_ms=EPOCH)
                self.assert_untouched(ticket, stops=[(DAY + 1, 0)])
                self.settle(ticket, server_ms=EPOCH + DAY_MS + 1)
                self.assertEqual(day_stops(self.profile, venue), [(DAY + 1, 2)])

    def test_settlement_keeps_the_reported_quantity_and_stops_the_day(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                ticket = self.closed(venue)
                before = order_row(self.profile, ticket)
                self.settle(ticket, server_ms=EPOCH + 90_000)
                after = order_row(self.profile, ticket)
                changed = {name for name in before if before[name] != after[name]}
                self.assertEqual(changed, {"status", "terminal", "closed_day"})
                self.assertEqual(
                    (after["status"], after["terminal"], after["closed_day"], after["filled"]),
                    (OPERATOR_SETTLED, 1, DAY, "3"),
                )
                self.assertIsNone(pending(self.profile))
                self.assertEqual(day_stops(self.profile, venue), [(DAY, 2)])
                entry = log_line(self.profile, ticket)
                self.assertIn(f"{OPERATOR_SETTLED}  /  filled 3 FIRO  /  {ticket.client_id}", entry)
                # No trade backs the quantity, so there is no detail line at all.
                self.assertNotIn("\n", entry)
                (record,) = dashboard_records(self.profile, venue)
                self.assertEqual(
                    (record.order.filled, record.order.gross, record.order.fees, record.fills),
                    (D(3), None, (), ()),
                )
                # The stop alone sets no limits for the exchange.
                self.assertIsNone(saved(self.profile, venue))

    def test_settlement_keeps_the_trades_already_recorded_for_part_of_the_quantity(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                ticket = self.closed(venue, "sell", qty=6, filled=5, trade=True)
                fill = partial_trade(ticket)
                self.assertIn(
                    "Partial records cover 2 of 5 FIRO. Verify", log_line(self.profile, ticket)
                )
                self.settle(ticket)
                self.assertIsNone(pending(self.profile))
                entry = log_line(self.profile, ticket)
                self.assertIn(f"{OPERATOR_SETTLED}  /  filled 5 FIRO", entry)
                self.assertTrue(entry.endswith("\n    Trade records cover 2 of 5 FIRO."), entry)
                for unknown in ("gross", "average", "fees", "Verify the remaining"):
                    self.assertNotIn(unknown, entry)
                (record,) = dashboard_records(self.profile, venue)
                self.assertEqual(
                    (record.order.filled, record.order.gross, record.order.fees, record.fills),
                    (D(5), None, (), (fill,)),
                )
                with closing(sqlite3.connect(self.path)) as db:
                    kept = db.execute(
                        f"SELECT trade_id, qty FROM {venue.lower()}_fills WHERE client_id=?",
                        (ticket.client_id,),
                    ).fetchall()
                self.assertEqual(kept, [(fill.trade_id, "2")])

    def test_recorded_trades_the_readers_would_reject_keep_the_order_unresolved(self):
        for venue, damage, message in (
            # More quantity in the recorded trades than the exchange reported for the order.
            ("MEXC", "UPDATE orders SET filled='1', quote='0.61', quote_filled='1'", "Incomplete"),
            # A recorded gross above the order's own total.
            ("MEXC", "UPDATE orders SET quote='1.00'", "contradict"),
            ("Biconomy", "UPDATE orders SET fee='0.001', fee_filled='5'", "contradict"),
            # A recorded trade that no longer passes the checks made when it was imported.
            ("MEXC", "UPDATE mexc_fills SET quote='1.23'", "Invalid MEXC execution"),
            ("NonKYC", "UPDATE nonkyc_fills SET quote='1.22000002'", "Invalid NonKYC execution"),
            ("NonKYC", "UPDATE nonkyc_fills SET time_ms=5", "Invalid NonKYC execution"),
            ("Biconomy", "UPDATE biconomy_fills SET fee_asset='UNKNOWN'", "contradict"),
        ):
            with self.subTest(venue=venue, damage=damage), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue, commit=True)
                ticket = self.closed(venue, "sell", qty=6, filled=5, trade=True)
                with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
                    db.execute(damage)
                with self.assertRaisesRegex(TradingError, message):
                    self.settle(ticket)
                # The stop written before the row was read back is rolled back with it.
                self.assert_untouched(ticket, stops=[(DAY, 0)])

    def test_same_day_is_stopped_and_other_exchanges_stay_usable(self):
        for venue in TRADING_VENUES:
            assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue, commit=True)
        ticket = self.closed("NonKYC")
        self.settle(ticket, server_ms=EPOCH + 60_000)
        later = replace(BOOK, server_ms=EPOCH + DAY_MS - 1)
        for market in (BOOK, later):
            with self.assertRaisesRegex(
                TradingError, "Manual closure or settlement. Verify NonKYC activity"
            ):
                assess(self.profile, LIMITS, market, (), RATE, venue="NonKYC", commit=True)
            with self.assertRaisesRegex(TradingError, "Manual closure"):
                preview(RANGE, market, self.profile)
            with self.assertRaisesRegex(TradingError, "Manual closure"):
                check_saved_stop(self.profile, market, venue="NonKYC")
        self.assertEqual(saved(self.profile, "NonKYC"), LIMITS)
        for venue in ("MEXC", "Biconomy"):
            with self.subTest(venue=venue):
                self.assertEqual(day_stops(self.profile, venue), [(DAY, 0)])
                assess(self.profile, LIMITS, later, (), RATE, venue=venue, commit=True)
                self.assertIn("Limit buy", preview(replace(MANUAL, venue=venue), later, self.profile))
                check_saved_stop(self.profile, later, venue=venue)
        # Nothing unresolved is left, so another exchange accepts a new order.
        reserve(self.profile, Ticket("MEXC", "buy", D(".55"), D(2), new_id()), self.key)

    def test_later_day_names_the_ticket_and_records_the_confirmed_fills(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        ticket = self.closed()  # Bought 3 FIRO at 0.54 on the exchange. The journal has no trade.
        self.settle(ticket, server_ms=EPOCH + 60_000)
        bought = replace(
            BOOK,
            server_ms=EPOCH + DAY_MS,
            total_firo=D("102.997"),
            total_usdt=D("98.38"),
            usdt=D("98.38"),
        )
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, bought, self.profile)
        ids = (ticket.client_id,)
        self.assertEqual(caught.exception.closed_ids, ids)
        text = str(caught.exception)
        self.assertIn("Expected 100 FIRO and 100 USDT.", text)
        self.assertIn("MEXC reports 102.997 FIRO and 98.38 USDT", text)
        self.assertIn(f"Check manually closed or settled tickets {ticket.client_id} at MEXC.", text)
        self.assertIn("Only confirm fills if their executions and fees explain the change.", text)
        fresh = replace(bought, server_ms=bought.server_ms + 12_000)
        with self.assertRaisesRegex(TradingError, "tickets changed"):
            confirm_balances(self.profile, bought, fresh, external_ids=(new_id(),))
        confirm_balances(self.profile, bought, fresh, external_ids=ids)
        with closing(sqlite3.connect(self.path)) as db:
            record = db.execute("SELECT day,base,cash,external_ids FROM mexc_balances").fetchall()
        self.assertEqual(record, [(DAY + 1, "102.997", "98.38", ticket.client_id)])
        exposure = assess(self.profile, LIMITS, fresh, (), RATE, commit=True)
        self.assertEqual((exposure.firo, exposure.usdt, exposure.used), (D("102.997"), D("98.38"), 0))
        self.assertIn("Limit buy", preview(MANUAL, fresh, self.profile))
        # A later, unrelated difference cannot be put down to this ticket again.
        moved = replace(fresh, server_ms=EPOCH + 2 * DAY_MS, total_firo=D(104))
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, moved, self.profile)
        self.assertEqual(caught.exception.closed_ids, ())

    def test_later_day_counts_the_recorded_trades_and_asks_only_for_the_rest(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        ticket = self.closed(trade=True, filled=5)  # 2 FIRO at 0.54 with a fee of 0.002 USDT.
        self.settle(ticket)
        # The exchange holds all 5 FIRO. The journal knows 2 of them.
        actual = replace(
            BOOK, server_ms=EPOCH + DAY_MS, total_firo=D(105), total_usdt=D("97.295"), usdt=D(97)
        )
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, actual, self.profile)
        self.assertEqual(caught.exception.closed_ids, (ticket.client_id,))
        self.assertIn("Expected 102 FIRO and 98.918 USDT.", str(caught.exception))
        fresh = replace(actual, server_ms=actual.server_ms + 12_000)
        confirm_balances(self.profile, actual, fresh, external_ids=caught.exception.closed_ids)
        self.assertEqual(assess(self.profile, LIMITS, fresh, (), RATE, commit=True).firo, 105)

    def test_settlement_after_the_session_day_stops_its_own_day_and_is_listed_next_day(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        ticket = self.closed()
        self.settle(ticket, server_ms=EPOCH + 3 * DAY_MS + 5000)
        self.assertEqual(day_stops(self.profile), [(DAY, 0), (DAY + 3, 2)])
        self.assertEqual(order_row(self.profile, ticket)["closed_day"], DAY + 3)
        self.assertEqual(saved(self.profile), LIMITS)
        bought = replace(BOOK, total_firo=D(103), total_usdt=D("98.38"), usdt=D("98.38"))
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            preview(MANUAL, replace(bought, server_ms=EPOCH + 4 * DAY_MS - 1), self.profile)
        day = replace(bought, server_ms=EPOCH + 4 * DAY_MS)
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, day, self.profile)
        self.assertEqual(caught.exception.closed_ids, (ticket.client_id,))
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        confirm_balances(self.profile, day, fresh, external_ids=(ticket.client_id,))
        self.assertIn("Limit buy", preview(MANUAL, fresh, self.profile))

    def test_settlement_before_any_day_with_limits_leaves_nothing_to_compare_later(self):
        ticket = self.closed()
        self.settle(ticket)
        self.assertIsNone(saved(self.profile))
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            preview(MANUAL, BOOK, self.profile)
        # No earlier day recorded any holdings, so the next day starts from the account as it is.
        later = replace(BOOK, server_ms=EPOCH + DAY_MS, total_firo=D(103))
        self.assertIn("Limit buy", preview(MANUAL, later, self.profile))
        self.assertEqual(order_row(self.profile, ticket)["status"], OPERATOR_SETTLED)

    def test_confirmation_waits_for_a_later_day_and_a_transfer_confirmation_names_no_ticket(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        ticket = self.closed()
        self.settle(ticket)
        ids = (ticket.client_id,)
        bought = replace(BOOK, total_firo=D(103))
        with self.assertRaisesRegex(TradingError, "current MEXC day"):
            confirm_balances(
                self.profile, bought, replace(bought, server_ms=EPOCH + 12_000), external_ids=ids
            )
        day = replace(bought, server_ms=EPOCH + DAY_MS)
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        with self.assertRaisesRegex(TradingError, "balances or day changed"):
            confirm_balances(self.profile, day, replace(fresh, total_firo=D(104)), external_ids=ids)
        # Confirm transfer records the same balances without putting them down to the ticket.
        confirm_balances(self.profile, day, fresh)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT base, external_ids FROM mexc_balances").fetchall(), [("103", None)]
            )
        self.assertIn("Limit buy", preview(MANUAL, fresh, self.profile))

    def test_day_already_stopped_for_a_loss_stays_stopped_as_a_manual_one(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            assess(self.profile, LIMITS, replace(BOOK, bid=D(".4")), (), RATE, commit=True)
        self.assertEqual(day_stops(self.profile), [(DAY, 1)])
        ticket = self.closed()
        self.settle(ticket)
        self.assertEqual(day_stops(self.profile), [(DAY, 2)])
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        self.assertEqual(saved(self.profile), LIMITS)

    def test_older_journal_without_newer_columns_records_the_settlement_day(self):
        for venue, missing in (
            ("Biconomy", ("fee", "fee_filled", "closed_day")),
            ("NonKYC", ("fee", "fee_filled", "closed_day")),
            ("MEXC", ("quote", "quote_filled", "fee", "fee_filled", "closed_day")),
        ):
            with self.subTest(venue=venue), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue, commit=True)
                ticket = self.closed(venue, trade=venue == "NonKYC")
                with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
                    for column in missing:
                        db.execute(f"ALTER TABLE orders DROP COLUMN {column}")
                self.settle(ticket, server_ms=EPOCH + 5)
                row = order_row(self.profile, ticket)
                self.assertEqual(
                    (row["status"], row["terminal"], row["closed_day"]), (OPERATOR_SETTLED, 1, DAY)
                )
                self.assertIn(f"{OPERATOR_SETTLED}  /  filled 3 FIRO", log_line(self.profile, ticket))
                (record,) = order_records(self.profile, OrderFilter(venue))
                self.assertEqual((record.order.filled, record.order.gross), (D(3), None))
                # The next day lists the ticket as on a journal created by this version.
                day = replace(BOOK, server_ms=EPOCH + DAY_MS, total_firo=D(110))
                with self.assertRaises(BalanceMismatch) as caught:
                    assess(self.profile, LIMITS, day, (), RATE, venue=venue)
                self.assertEqual(caught.exception.closed_ids, (ticket.client_id,))

    def test_closed_and_settled_tickets_are_listed_together_for_their_own_exchange(self):
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        shut = close_by_hand(self.profile, self.key)
        settled = self.closed()
        self.settle(settled)
        elsewhere = self.closed("NonKYC")
        self.settle(elsewhere)
        day = replace(BOOK, server_ms=EPOCH + DAY_MS, total_firo=D(103))
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, day, self.profile)
        ids = (shut.client_id, settled.client_id)
        self.assertEqual(caught.exception.closed_ids, ids)
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        for wrong in (ids[:1], ids[1:], (*ids, elsewhere.client_id)):
            with self.assertRaisesRegex(TradingError, "closed or settled tickets changed"):
                confirm_balances(self.profile, day, fresh, external_ids=wrong)
        confirm_balances(self.profile, day, fresh, external_ids=ids)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(
                db.execute("SELECT external_ids FROM mexc_balances").fetchone(), (",".join(ids),)
            )


class GuardTests(Journal):
    """Guards of the hand settlement that a weakened copy of the code must not pass."""

    def test_row_that_changes_between_the_first_look_and_the_lock_is_refused(self):
        ticket = self.closed()
        first_look = execution.outstanding

        def changed_meanwhile(profile, key=None):
            found = first_look(profile, key)
            # Another connection rewrites the order right after the phrase was accepted.
            with closing(sqlite3.connect(self.path)) as db, db:
                db.execute("UPDATE orders SET qty='4'")
            return found

        with (
            patch.object(execution, "outstanding", changed_meanwhile),
            self.assertRaisesRegex(TradingError, "Order changed"),
        ):
            self.settle(ticket)
        row = order_row(self.profile, ticket)
        self.assertEqual(
            (row["status"], row["terminal"], row["closed_day"]), ("Awaiting fills", 0, None)
        )

    def test_stored_status_text_is_part_of_the_journal_format(self):
        # Journals keep this text. Another wording would take the exemption from orders
        # that were settled earlier, and the daily limits would then reject the journal.
        self.assertEqual(OPERATOR_SETTLED, "Operator verified fills")
        assess(self.profile, LIMITS, BOOK, (), RATE, commit=True)
        self.closed()
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute(
                "UPDATE orders SET status='Operator verified fills', terminal=1, closed_day=?",
                (DAY,),
            )
        self.assertIsNone(pending(self.profile))
        (record,) = order_records(self.profile, OrderFilter("MEXC"))
        self.assertEqual((record.order.filled, record.order.gross), (D(3), None))
        self.assertNotIn("Inconsistent", history(self.profile))

    def test_settlement_keeps_exact_arithmetic_for_the_largest_amounts(self):
        # Twenty-four digits each, as a ticket allows. Their product has forty-eight.
        price, qty = D("123456789012.123456789012"), D("987654321098.987654321098")
        ticket = Ticket("NonKYC", "buy", price, qty, new_id())
        reserve(self.profile, ticket, self.key)
        part = D("487654321098.487654321098")

        @accounting_precision
        def prepare():
            trade = Fill("big1", EPOCH + 5, price, part, price * part, D(0), "USDT", True)
            reconcile(self.profile, ticket, Report("ex1", part, False, "Partly Filled"), fills=(trade,))
            reconcile(self.profile, ticket, Report("ex1", qty, True, "Filled"))
            return trade

        trade = prepare()
        self.assertEqual(order_row(self.profile, ticket)["status"], "Awaiting fills")
        self.settle(ticket)
        self.assertIsNone(pending(self.profile))
        (record,) = dashboard_records(self.profile, "NonKYC")
        self.assertEqual((record.order.status, record.fills), (OPERATOR_SETTLED, (trade,)))


class HistoryGuardTests(Journal):
    def setUp(self):
        super().setUp()
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)

    def test_history_shows_the_totals_of_a_settled_order_whose_trades_are_complete(self):
        ticket = self.closed(trade=True, filled=2)
        self.settle(ticket)
        d = TradeHistory(None, self.profile, "MEXC")
        self.addCleanup(d.close)
        d.show()
        self.app.processEvents()
        d.orders.selectRow(0)
        self.assertEqual(d.orders.item(0, 7).text(), OPERATOR_SETTLED)
        self.assertIn("Average price 0.54 USDT", d.details.text())
        self.assertNotIn("Manual settlement", d.details.text())


class ReaderTests(Journal):
    """Every reader of the journal, over hand-settled orders next to the other closed kinds."""

    def setUp(self):
        super().setUp()
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.addCleanup(self.errors.assert_not_called)

    def journal(self, venue):
        """One order of each closed kind. The hand-settled ones are the latest of their side."""
        normal = Ticket(venue, "buy", D(".56"), D(2), new_id())
        reserve(self.profile, normal, self.key)
        fill = Fill("full" + venue, EPOCH + 1, D(".54"), D(2), D("1.08"), D(".002"), "USDT", True)
        final = Report(
            "ex-filled",
            D(2),
            True,
            FILLED[venue],
            None if venue == "NonKYC" else fill.quote,
            fill.fee if venue == "Biconomy" else None,
        )
        reconcile(self.profile, normal, final, fills=(fill,))
        shut = close_by_hand(self.profile, self.key, venue)
        bare = self.closed(venue)
        self.settle(bare)
        partly = self.closed(venue, "sell", qty=6, filled=5, trade=True)
        self.settle(partly)
        return normal, shut, bare, partly

    def dialog(self, venue):
        d = TradeHistory(None, self.profile, venue)
        self.addCleanup(d.close)
        d.show()
        self.app.processEvents()
        return d

    def shown(self, d, ticket):
        """Select one order in History and return the cells of its row."""
        index = next(i for i, r in enumerate(d.records) if r.order.client_id == ticket.client_id)
        d.orders.selectRow(index)
        return [d.orders.item(index, column).text() for column in range(d.orders.columnCount())]

    def export(self, name, filters, *, fills=False):
        path = self.profile / name
        writer = export_rows(self.profile, path, filters, fills=fills)
        try:
            while True:
                next(writer)
        except StopIteration as done:
            _, incomplete = done.value
        with path.open(encoding="utf8", newline="") as file:
            return list(csv.DictReader(file)), incomplete

    def test_every_reader_shows_status_and_reported_quantity_without_invented_amounts(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.check_readers(venue)

    def check_readers(self, venue):
        path = self.profile / "real-orders.sqlite"
        plan = replace(RANGE, venue=venue)
        assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue, commit=True)
        start = order_cursor(self.profile)
        normal, shut, bare, partly = self.journal(venue)
        trade = partial_trade(partly)
        written = path.read_bytes()

        # The recent order log.
        log = history(self.profile)
        self.assertNotIn("Inconsistent", log)
        self.assertIn(f"{OPERATOR_SETTLED}  /  filled 3 FIRO  /  {bare.client_id}", log)
        self.assertNotIn("\n", log_line(self.profile, bare))
        entry = log_line(self.profile, partly)
        self.assertIn(f"{OPERATOR_SETTLED}  /  filled 5 FIRO  /  {partly.client_id}", entry)
        self.assertTrue(entry.endswith("\n    Trade records cover 2 of 5 FIRO."), entry)
        self.assertTrue(
            log_line(self.profile, normal).endswith(
                "\n    1 fill, average 0.54, 1.08 USDT gross, fees 0.002 USDT"
            )
        )
        self.assertIn("Operator verified closed  /  fill unknown", log_line(self.profile, shut))

        # The Recovery page's rows. Nothing is unresolved, so the latest order of each side.
        sell, buy = recovery_rows(self.profile, venue, since=start)
        for row, ticket, filled in ((buy, bare, 3), (sell, partly, 5)):
            self.assertEqual(
                (row.client_id, row.status, row.terminal), (ticket.client_id, OPERATOR_SETTLED, True)
            )
            self.assertEqual((row.filled, row.gross, row.fees), (D(filled), None, ()))
            self.assertFalse(row.possibly_live or row.awaiting_settlement or row.conflicting)
        self.assertEqual(recovery_rows(self.profile, venue), ())

        # The dashboard's records, for the recent closures and for one session.
        records = dashboard_records(self.profile, venue, since=start)
        self.assertEqual(dashboard_records(self.profile, venue), records)
        self.assertEqual(
            [r.order.client_id for r in records], [t.client_id for t in (partly, bare, shut, normal)]
        )
        by_partly, by_bare, by_shut, by_normal = records
        self.assertEqual(
            (by_bare.order.filled, by_bare.order.gross, by_bare.order.fees, by_bare.fills),
            (D(3), None, (), ()),
        )
        self.assertEqual(
            (by_partly.order.filled, by_partly.order.gross, by_partly.order.fees, by_partly.fills),
            (D(5), None, (), (trade,)),
        )
        self.assertEqual((by_shut.order.filled, by_shut.order.gross), (None, None))
        self.assertEqual(
            (by_normal.order.filled, by_normal.order.gross, by_normal.order.fees),
            (D(2), D("1.08"), (("USDT", D(".002")),)),
        )

        # History's strict reader: everything, one exchange, one state and one side.
        for filters in (OrderFilter(), OrderFilter(venue), OrderFilter(venue, terminal=True)):
            with self.subTest(filters=filters):
                self.assertEqual(tuple(order_records(self.profile, filters)), records)
        self.assertEqual(
            [r.order.client_id for r in order_records(self.profile, OrderFilter(side="sell"))],
            [partly.client_id, shut.client_id],
        )
        self.assertFalse(list(order_records(self.profile, OrderFilter(venue, terminal=False))))

        # The performance view gives no totals for a group with a hand-settled order.
        self.assertIsNone(performance(records))
        for record in (by_bare, by_partly):
            self.assertIsNone(performance([record]))
            self.assertIsNone(performance([by_normal, record], bid=D(".55")))
        self.assertEqual(performance([by_normal]).bought, 2)

        # The dashboard receipt.
        dash = TradeDashboard()
        self.assertIsNone(dash.finished(tuple(r.order for r in records), session=True, records=records))
        self.assertEqual(
            dash.summary.text(),
            "Bought 5 FIRO   /   Sold quantity unknown   /   Final fees unavailable",
        )
        self.assertEqual(dash.sides["buy"].value.text(), "5 FIRO filled")
        self.assertEqual(
            dash.sides["buy"].note.text(),
            "2 orders   ·   1 fully filled   ·   1 partial   ·   0 unfilled   ·   1 manually settled",
        )
        self.assertEqual(dash.sides["sell"].value.text(), "Fill unknown")
        self.assertEqual(
            dash.sides["sell"].note.text(), "1 order   ·   1 manually settled   ·   1 manually closed"
        )
        self.assertEqual(dash.performance_heading.text(), "Session performance unavailable")
        self.assertTrue(all(tile.isHidden() for tile in dash.results))
        # Without the manual closure both sides have a quantity, and still no average or fee.
        settled = (by_partly, by_bare)
        self.assertIsNone(dash.finished(tuple(r.order for r in settled), session=True, records=settled))
        self.assertEqual(
            dash.summary.text(), "Bought 3 FIRO   /   Sold 5 FIRO   /   Final fees unavailable"
        )
        self.assertEqual(
            dash.sides["sell"].note.text(),
            "1 order   ·   0 fully filled   ·   1 partial   ·   0 unfilled   ·   1 manually settled",
        )
        self.assertEqual(dash.performance_heading.text(), "Session performance unavailable")
        # The tiles of an order check outside a session.
        dash.finished(tuple(r.order for r in settled), session=False)
        self.assertEqual(dash.sides["buy"].value.text(), "3 FIRO filled")
        self.assertIn("1 manually settled", dash.sides["buy"].note.text())

        # The History dialog.
        d = self.dialog(venue)
        self.assertEqual(d.orders.rowCount(), 4)
        cells = self.shown(d, bare)
        self.assertEqual(cells[2:], ["BUY", "0.56", "5", "3", "—", OPERATOR_SETTLED])
        manual = (
            "Manual settlement. The reported quantity is kept without complete trade details. "
            "Verify fills and fees directly on the exchange."
        )
        self.assertEqual(d.details.text(), manual)
        self.assertEqual(d.trades.rowCount(), 0)
        cells = self.shown(d, partly)
        self.assertEqual(cells[2:], ["SELL", "0.6", "6", "5", "—", OPERATOR_SETTLED])
        self.assertEqual(d.details.text(), manual)
        self.assertEqual(d.trades.rowCount(), 1)
        self.assertEqual(d.trades.item(0, 3).text(), "2")
        self.assertEqual(self.shown(d, shut)[5:], ["Unknown", "—", "Operator verified closed"])
        self.assertIn("Manual closure.", d.details.text())
        self.assertEqual(self.shown(d, normal)[5:], ["2", "1.08", FILLED[venue]])
        self.assertIn("Average price 0.54 USDT", d.details.text())
        d.close()

        # None of these readers wrote to the journal.
        self.assertEqual(path.read_bytes(), written)

        # The same orders as one session group: the strict reader, History and both exports.
        session = save_session(self.profile, 100, plan, records)
        grouped = OrderFilter(venue, session=session)
        self.assertEqual(tuple(order_records(self.profile, grouped)), records)
        self.assertEqual(
            [r.order.client_id for r in order_records(self.profile, replace(grouped, side="buy"))],
            [bare.client_id, normal.client_id],
        )
        d = self.dialog(venue)
        d.session.setCurrentIndex(d.session.findData(session))
        self.assertEqual(d.orders.rowCount(), 4)
        self.assertEqual(
            d.session_summary.text(), "Session totals unavailable. Check the order journal."
        )
        self.assertNotIn("Incomplete session", d.notice.text())
        self.assertTrue(d.orders_csv.isEnabled() and d.fills_csv.isEnabled())
        self.assertEqual(self.shown(d, bare)[5:], ["3", "—", OPERATOR_SETTLED])
        d.close()
        exported, _ = self.export("orders.csv", grouped)
        by_id = {row["client_id"]: row for row in exported}
        self.assertEqual(len(by_id), 4)
        for ticket, reported in ((bare, "3"), (partly, "5")):
            row = by_id[ticket.client_id]
            self.assertEqual(
                (row["status"], row["resolved"], row["reported_firo"]),
                (OPERATOR_SETTLED, "yes", reported),
            )
            self.assertEqual((row["settled_gross_usdt"], row["settled_fees"]), ("", ""))
        self.assertEqual(by_id[shut.client_id]["reported_firo"], "")
        self.assertEqual(
            (by_id[normal.client_id]["settled_gross_usdt"], by_id[normal.client_id]["settled_fees"]),
            ("1.08", "0.002 USDT"),
        )
        exported, incomplete = self.export("fills.csv", OrderFilter(venue), fills=True)
        self.assertEqual(
            [(row["client_id"], row["quantity_firo"], row["resolved"]) for row in exported],
            [(partly.client_id, "2", "yes"), (normal.client_id, "2", "yes")],
        )
        self.assertEqual(incomplete, 3)

        # Daily limits. The day of the settlement stays stopped.
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue)
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            preview(plan, BOOK, self.profile)
        # On a later day the journal expects its two recorded trades and nothing else:
        # 2 FIRO bought and 2 FIRO sold, each with its fee.
        day = replace(BOOK, server_ms=EPOCH + DAY_MS, total_usdt=D("100.136"))
        self.assertEqual(assess(self.profile, LIMITS, day, (), RATE, venue=venue).usdt, D("100.136"))
        day = replace(day, firo=D(98), total_firo=D(98))
        with self.assertRaises(BalanceMismatch) as caught:
            preview(plan, day, self.profile)
        ids = (shut.client_id, bare.client_id, partly.client_id)
        self.assertEqual(caught.exception.closed_ids, ids)
        self.assertIn("Expected 100 FIRO and 100.136 USDT.", str(caught.exception))
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        confirm_balances(self.profile, day, fresh, venue=venue, external_ids=ids)
        self.assertEqual(assess(self.profile, LIMITS, fresh, (), RATE, venue=venue).firo, 98)

        # The exemption belongs to the status. Any other final order still needs all its trades.
        with closing(sqlite3.connect(path)) as db, db:
            db.execute("UPDATE orders SET status='CANCELED' WHERE client_id=?", (partly.client_id,))
        with self.assertRaisesRegex(TradingError, "Incomplete settled order"):
            list(order_records(self.profile, OrderFilter(venue)))
        self.assertIn("Inconsistent fill history", log_line(self.profile, partly))

    def test_one_settled_order_alone_and_as_a_whole_session(self):
        for venue, trade in (("MEXC", False), ("MEXC", True), ("Biconomy", False), ("NonKYC", True)):
            with self.subTest(venue=venue, trade=trade), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                ticket = self.closed(venue, trade=trade, filled=5)
                self.settle(ticket)
                (record,) = dashboard_records(self.profile, venue, since=0)
                session = save_session(
                    self.profile, 100, replace(RANGE, venue=venue), (record,), closing_bid=D(".55")
                )
                for filters in (OrderFilter(), OrderFilter(venue, session=session)):
                    self.assertEqual(list(order_records(self.profile, filters)), [record])
                self.assertEqual((record.order.filled, record.order.gross), (D(5), None))
                self.assertIsNone(performance([record], bid=D(".55")))
                (row,) = recovery_rows(self.profile, venue, since=0)
                self.assertEqual((row.status, row.filled, row.gross), (OPERATOR_SETTLED, D(5), None))
                dash = TradeDashboard()
                self.assertIsNone(dash.finished((record.order,), session=True, records=(record,)))
                self.assertEqual(dash.summary.text(), "Bought 5 FIRO   /   Final fees unavailable")
                self.assertEqual(
                    dash.sides["buy"].note.text(),
                    "1 order   ·   1 fully filled   ·   0 partial   ·   0 unfilled"
                    "   ·   1 manually settled",
                )
                self.assertTrue(dash.sides["sell"].isHidden())
                d = self.dialog(venue)
                d.session.setCurrentIndex(d.session.findData(session))
                self.assertEqual(d.orders.rowCount(), 1)
                self.assertEqual(self.shown(d, ticket)[5:], ["5", "—", OPERATOR_SETTLED])
                self.assertIn("Session totals unavailable", d.session_summary.text())
                self.assertIn("Manual settlement.", d.details.text())
                self.assertEqual(d.trades.rowCount(), int(trade))
                d.close()
                # The settlement stopped a day for which no limits were ever set.
                with self.assertRaisesRegex(TradingError, "Manual closure"):
                    assess(self.profile, LIMITS, BOOK, (), RATE, venue=venue, commit=True)
                self.assertIsNone(saved(self.profile, venue))

    def test_trades_that_cover_the_whole_reported_quantity_keep_their_totals(self):
        # The exchange reported 2 FIRO for the closed order, and the journal holds a trade for 2.
        ticket = self.closed(trade=True, filled=2)
        self.assertEqual(order_row(self.profile, ticket)["status"], "Awaiting fills")
        self.settle(ticket)
        (record,) = dashboard_records(self.profile, "MEXC")
        self.assertEqual((record.order.status, record.order.filled), (OPERATOR_SETTLED, D(2)))
        self.assertEqual((record.order.gross, record.order.fees), (D("1.08"), (("USDT", D(".002")),)))
        self.assertIn("1 fill, average 0.54, 1.08 USDT gross, fees 0.002 USDT", history(self.profile))
        self.assertEqual(performance([record]).bought, 2)


class RecoveryPageTests(unittest.TestCase):
    """The Recovery page, on the dialog fixture with its scripted exchange clients."""

    def setUp(self):
        self.harness = borrow(self, fixtures.TradeDialogTests)
        self.profile = self.harness.profile

    def awaiting(self, venue="MEXC", side="buy", **options):
        return closed(self.profile, self.harness.entries[venue].key, venue, side, **options)

    def client(self, venue="MEXC"):
        return self.harness.clients[venue].return_value

    def check_status(self, d):
        if d.held.unlocked:
            d.query.click()
        else:
            self.harness.unlock(d, d.query)
        self.harness.wait(lambda: d.control is None)

    def fail_check(self, d):
        """Check status finds the order closed and cannot verify its trades."""
        self.client(d.venue).fills.side_effect = TimeoutError()
        self.check_status(d)
        self.assertIn(UNVERIFIED.format(venue=d.venue), d.status.text())

    def type_phrase(self, d, order, *, answer=QMessageBox.Yes):
        """Type the phrase, choose Verify manually and answer the confirmation."""
        with patch.object(QMessageBox, "warning", return_value=answer) as warning:
            d.confirm.setText("SETTLED " + order.client_id)
            d.external.click()
        return warning

    def assert_offered(self, d, order):
        phrase = f"Fills verified on the exchange: SETTLED {order.client_id}"
        # The ticket ID has 26 characters. The label under the field lets the operator copy it.
        self.assertEqual(d.consent.text(), phrase)
        self.assertTrue(d.consent.textInteractionFlags() & Qt.TextSelectableByMouse)
        self.assertTrue(d.external.isVisible() and d.external.isEnabled())
        self.assertEqual(d.external.text(), "Verify manually")
        self.assertTrue(d.confirm.isVisible() and d.confirm.isEnabled())
        self.assertEqual(d.confirm.placeholderText(), phrase)
        self.assertEqual(d.confirm.accessibleName(), "Confirm verified fills")
        self.assertTrue(d.consent.isVisible())
        self.assertEqual(d.consent.text(), phrase)
        # Check status stays the way to settle the order with its trades.
        self.assertTrue(d.query.isVisible() and not d.cancel.isVisible())
        self.assertIn("Fills need verification", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.action.text(), "Check status")

    def assert_not_offered(self, d):
        self.assertFalse(d.external.isVisible() or d.confirm.isVisible() or d.consent.isVisible())
        self.assertFalse(d.confirm.placeholderText() or d.confirm.text() or d.settle_detail)
        self.assertNotIn("SETTLED", d.status.text())

    def assert_unresolved(self, order):
        self.assertEqual(pending(self.profile), order)
        self.assertEqual(order_row(self.profile, order)["status"], "Awaiting fills")
        self.assertIsNone(day_stops(self.profile, order.venue))

    def test_phrase_is_not_offered_before_check_status_has_failed(self):
        order = self.awaiting()
        d = self.harness.dialog()
        self.assertEqual((d.order, d.stage.text()), (order, "Recovery"))
        self.assertEqual(
            d.status.text(), "Use Check status to reconcile the closed MEXC order's fills."
        )
        self.assert_not_offered(d)
        self.assertTrue(d.query.isVisible() and not d.cancel.isVisible())
        self.assertIn("Fills need verification", d.operation_status.heading.text())
        self.assertIn("3 FIRO reported filled", d.dashboard.sides["buy"].note.text())
        # The phrase does nothing yet, whichever way it is sent.
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes) as warning:
            d.confirm.setText("SETTLED " + order.client_id)
            d.external.click()
            d.manual_verify()
            warning.assert_not_called()
        self.assertIsNone(d.control)
        self.assert_unresolved(order)
        for factory in self.harness.clients.values():
            factory.assert_not_called()
        # A Check status that settles the order with its trades never offers it either.
        client = self.client()
        client.fills.return_value = (
            Fill("567", EPOCH, D(".54"), D(3), D("1.62"), D(".001"), "USDT", False),
        )
        self.check_status(d)
        self.assertIsNone(pending(self.profile))
        self.assertEqual(d.status.text(), "All tracked orders are closed.")
        self.assert_not_offered(d)
        self.assertIn("1 fill, average 0.54, 1.62 USDT gross", d.log.toPlainText())

    def test_failed_check_status_offers_the_phrase_for_that_order_on_every_exchange(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                order = self.awaiting(venue)
                d = self.harness.dialog(venue)
                self.assert_not_offered(d)
                self.fail_check(d)
                self.assertEqual(d.order, order)
                self.assert_offered(d, order)
                self.assertEqual(
                    d.status.text(),
                    f"Use Check status to reconcile the closed {venue} order's fills.\n"
                    f"{UNVERIFIED.format(venue=venue)}\n"
                    f"If Check status keeps failing, check the order's fills and fees on {venue}, "
                    "then type the phrase below and choose Verify manually.",
                )
                # The status strip shows 260 characters. The instruction must fit whole.
                self.assertLessEqual(len(d.status.text()), 260)
                client = self.client(venue)
                client.fills.assert_called_once()
                for call in (client.query, client.cancel, client.submit, client.server_ms):
                    call.assert_not_called()
                self.assert_unresolved(order)
                # The same failure again keeps the offer.
                d.query.click()
                self.harness.wait(lambda d=d: d.control is None)
                self.assert_offered(d, order)
                client.server_ms.return_value = EPOCH
                warning = self.type_phrase(d, order)
                self.harness.wait(lambda d=d: d.control is None)
                self.assertIn(
                    f"{venue} order {order_row(self.profile, order)['order_id']}, ",
                    warning.call_args.args[2],
                )
                self.assertIsNone(pending(self.profile))
                self.assertEqual(
                    d.status.text(),
                    f"Recorded the fills you verified. {venue} orders are blocked until midnight UTC.",
                )
                self.assertEqual(order_row(self.profile, order)["status"], OPERATOR_SETTLED)
                self.assertEqual(day_stops(self.profile, venue), [(DAY, 2)])
                d.close()

    def test_refused_key_is_named_first_and_the_phrase_stays_on_offer(self):
        order = self.awaiting("NonKYC")
        d = self.harness.dialog("NonKYC")
        # The exchange refuses the key itself, so the trades of the closed order stay unread.
        self.client("NonKYC").fills.side_effect = ReadError(
            "NonKYC read refused (HTTP 401).", status=401
        )
        self.check_status(d)
        advice = (
            "If NonKYC no longer accepts this key, save a new key of the same NonKYC account "
            "under Set up API keys."
        )
        self.assertEqual(
            d.status.text(),
            "Use Check status to reconcile the closed NonKYC order's fills.\n"
            f"{UNVERIFIED.format(venue='NonKYC')} {advice}\n"
            "If Check status keeps failing, check the order's fills and fees on NonKYC, "
            "then type the phrase below and choose Verify manually.",
        )
        # No working key may be left, so the typed phrase stays available as well.
        self.assert_offered(d, order)
        # The status strip is too short for both. It keeps the advice about the key.
        strip = d.operation_status.detail.text()
        self.assertTrue(strip.endswith(advice + " …"), strip)
        # A refused unsigned read says nothing about the key and adds nothing.
        failure = ReadError("NonKYC read refused (HTTP 403).", status=403)
        failure.signed = False
        self.client("NonKYC").fills.side_effect = failure
        d.query.click()
        self.harness.wait(lambda: d.control is None)
        self.assertNotIn("save a new key", d.status.text())
        self.assert_offered(d, order)

    def test_biconomy_gets_no_new_key_advice_for_a_closed_order(self):
        order = self.awaiting("Biconomy")
        d = self.harness.dialog("Biconomy")
        # No other key can read a Biconomy order, so the advice would be false there.
        self.client("Biconomy").fills.side_effect = ReadError(
            "Biconomy read refused (HTTP 401).", status=401
        )
        self.check_status(d)
        self.assertIn(UNVERIFIED.format(venue="Biconomy") + "\n", d.status.text())
        self.assertNotIn("save a new key", d.status.text())
        self.assert_offered(d, order)

    def test_check_that_never_reached_the_trades_does_not_offer_the_phrase(self):
        order = self.awaiting()
        d = self.harness.dialog()
        client = self.client()
        client.fills.side_effect = TimeoutError()
        # MEXC's own request budget refuses the check before it looks at any order.
        with patch.object(trading, "can_poll_orders", return_value=False):
            self.check_status(d)
        self.assertIn("MEXC status check paused", d.status.text())
        self.assert_not_offered(d)
        client.fills.assert_not_called()
        # The check cannot even start.
        with patch.object(trade_dialog, "Thread") as thread:
            thread.return_value.start.side_effect = RuntimeError
            d.query.click()
        self.assertIsNone(d.control)
        self.assertIn("Could not start the real trading thread.", d.status.text())
        self.assert_not_offered(d)
        # The journal cannot be read during the check.
        with patch.object(trade_dialog, "resolve", side_effect=TradingError("Cannot verify.")):
            d.query.click()
            self.harness.wait(lambda: d.control is None)
        self.assertIn("Cannot verify.", d.status.text())
        self.assert_not_offered(d)
        client.fills.assert_not_called()
        self.assert_unresolved(order)
        # The same words from anything but Check status do not count.
        d.reset(UNVERIFIED.format(venue="MEXC"))
        self.assert_not_offered(d)
        self.fail_check(d)
        self.assert_offered(d, order)
        # A later check that is refused withdraws the offer again.
        with patch.object(trading, "can_poll_orders", return_value=False):
            d.query.click()
            self.harness.wait(lambda: d.control is None)
        self.assert_not_offered(d)
        self.assertEqual(
            d.status.text(),
            "Use Check status to reconcile the closed MEXC order's fills.\n"
            "MEXC status check paused to leave capacity for cancellation. Retry later.",
        )

    def test_cancel_pending_that_leaves_fills_unverified_does_not_offer_the_phrase(self):
        key = self.harness.entries["MEXC"].key
        bid = Ticket("MEXC", "buy", D(1), D(10), new_id())
        ask = Ticket("MEXC", "sell", D(2), D(10), new_id())
        reserve(self.profile, bid, key)
        reconcile(self.profile, bid, Report("buy1", D(0), False, "NEW"))
        reserve(self.profile, ask, key, bid)
        reconcile(self.profile, ask, Report("sell1", D(0), False, "NEW"))
        reconcile(self.profile, bid, Report("buy1", D(1), True, "PARTIALLY_CANCELED", D(1)))
        d = self.harness.dialog()
        self.assertEqual(d.order, ask)
        client = self.client()
        client.cancel.return_value = Report("sell1", D(0), True, "CANCELED")
        client.fills.side_effect = TimeoutError()
        self.harness.unlock(d, d.cancel)
        self.harness.wait(lambda: d.control is None)
        # The sell is closed. The buy's trades failed to verify, but not in a Check status.
        self.assertEqual(d.order, bid)
        self.assertIn(UNVERIFIED.format(venue="MEXC"), d.status.text())
        self.assert_not_offered(d)
        d.query.click()
        self.harness.wait(lambda: d.control is None)
        self.assert_offered(d, bid)
        client.cancel.assert_called_once_with(ask)

    def test_wrong_phrase_explains_and_a_declined_confirmation_records_nothing(self):
        order = self.awaiting()
        d = self.harness.dialog()
        self.fail_check(d)
        client = self.client()
        phrase = "SETTLED " + order.client_id
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No) as warning:
            for wrong in (
                "",
                "SETTLED",
                "SETTLED " + new_id(),
                "CLOSED " + order.client_id,
                phrase.lower(),
                phrase + " ",
                "FEE USDT",
            ):
                with self.subTest(phrase=wrong):
                    d.confirm.setText(wrong)
                    d.external.click()
                    self.assertEqual(
                        d.status.text(),
                        "First check on MEXC that this order is closed, and check its fills and fees "
                        "there. Then type SETTLED and the local ticket ID shown below, separated by "
                        "a space.",
                    )
                    self.assert_offered(d, order)
            warning.assert_not_called()
            d.confirm.setText(phrase)
            d.external.click()
            warning.assert_called_once()
        parent, title, text, buttons, default = warning.call_args.args
        self.assertIs(parent, d)
        self.assertEqual(title, "External verification")
        self.assertEqual((buttons, default), (QMessageBox.Yes | QMessageBox.No, QMessageBox.No))
        order_id = order_row(self.profile, order)["order_id"]
        self.assertEqual(
            text,
            f"MEXC order {order_id}, local ticket {order.client_id}, reported fill 3 FIRO. "
            "Nothing about this order is sent to MEXC. "
            "I checked directly on MEXC that this order is closed, and I checked its fills and fees "
            "there. FiroMM will keep the reported quantity without trade details, read MEXC's public "
            "clock and block further MEXC orders until midnight UTC. "
            "On a later UTC day any balance difference has to be confirmed before trading.",
        )
        self.assertNotIn("—", text)
        self.assertIsNone(d.control)
        client.server_ms.assert_not_called()
        self.assert_unresolved(order)
        self.assert_offered(d, order)
        self.assertEqual(d.confirm.text(), phrase)
        # Locking the keys clears what was typed and keeps the offer. The phrase alone,
        # without the passphrase, then starts nothing.
        d.lock_now.click()
        self.assertFalse(d.confirm.text() or d.held.unlocked)
        self.assert_offered(d, order)
        self.type_phrase(d, order)
        self.assertIsNone(d.control)
        client.server_ms.assert_not_called()
        self.assert_unresolved(order)
        self.assert_offered(d, order)

    def test_confirmed_settlement_blocks_the_exchange_until_midnight(self):
        order = self.awaiting()
        d = self.harness.dialog()
        self.fail_check(d)
        factory = self.harness.clients["MEXC"]
        client = factory.return_value
        reading, release = Event(), Event()

        def clock():
            reading.set()
            release.wait(5)
            return EPOCH

        client.server_ms.side_effect = clock
        self.type_phrase(d, order)
        self.harness.wait(reading.is_set)
        # While the public clock is read, the strip names the action and no other is on offer.
        # Only look here: the clock reading is good for one second.
        heading = d.operation_status.heading.text()
        offered = [
            widget.text()
            for widget in (d.external, d.query, d.cancel, d.stop, d.preview)
            if widget.isVisible()
        ]
        typing = d.confirm.isVisible()
        release.set()
        self.assertEqual(heading, "MEXC · Recording verified fills")
        self.assertEqual((offered, typing), ([], False))
        self.harness.wait(lambda: d.control is None)
        self.assertIsNone(factory.call_args.args[0])  # The clock was read without a key.
        self.assertIsNone(pending(self.profile))
        client.server_ms.assert_called_once()
        self.assertEqual(
            d.status.text(),
            "Recorded the fills you verified. MEXC orders are blocked until midnight UTC.",
        )
        self.assertEqual(d.stage.text(), "Stopped")
        self.assertEqual(d.dashboard.heading.text(), "Order check complete")
        self.assertTrue(all(tile.isHidden() for tile in d.dashboard.sides.values()))
        self.assertIn(f"{OPERATOR_SETTLED}  /  filled 3 FIRO", d.log.toPlainText())
        self.assert_not_offered(d)
        self.assertFalse(d.query.isVisible() or d.cancel.isVisible() or d.preview.isVisible())
        self.assertTrue(d.return_button.isVisible())
        row = order_row(self.profile, order)
        self.assertEqual(
            (row["status"], row["terminal"], row["closed_day"]), (OPERATOR_SETTLED, 1, DAY)
        )
        self.assertEqual(day_stops(self.profile), [(DAY, 2)])
        for call in (client.cancel, client.submit, client.query, client.preflight):
            call.assert_not_called()
        # A preview on the same UTC day is refused. No order is sent.
        d.return_button.click()
        self.assertTrue(d.setup.isVisible() and d.exchange.isEnabled())
        self.assertFalse(d.settle_detail)
        self.harness.configure(d)
        self.harness.unlock(d, d.preview)
        self.harness.wait(lambda: d.control is None)
        self.assertIn(
            "Manual closure or settlement. Verify MEXC activity before the next UTC day.",
            d.status.text(),
        )
        self.assertFalse(d.start.isVisible())
        client.submit.assert_not_called()
        # Another exchange is not blocked.
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual(d.venue, "NonKYC")
        self.harness.preview(d)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)

    def test_settlement_that_records_nothing_keeps_the_offer_for_that_order(self):
        order = self.awaiting("NonKYC")
        d = self.harness.dialog("NonKYC")
        self.fail_check(d)
        client = self.client("NonKYC")
        client.server_ms.side_effect = [TradingError("No clock"), EPOCH]
        self.type_phrase(d, order)
        self.harness.wait(lambda: d.control is None)
        self.assert_unresolved(order)
        # Nothing was recorded. The order is as it was, so the phrase can be typed again.
        self.assertEqual(
            d.status.text(),
            "Use Check status to reconcile the closed NonKYC order's fills.\nNo clock\n"
            "If Check status keeps failing, check the order's fills and fees on NonKYC, "
            "then type the phrase below and choose Verify manually.",
        )
        self.assert_offered(d, order)
        client.server_ms.assert_called_once()
        self.type_phrase(d, order)
        self.harness.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        self.assertEqual(client.server_ms.call_count, 2)

    def test_settlement_counts_the_clock_request_against_midnight(self):
        order = self.awaiting()
        entry = self.harness.entries["MEXC"]
        with patch.object(trade_dialog, "time") as clock, patch("firomm.execution.time", clock):
            clock.monotonic.return_value = 100
            clock.time.return_value = 100
            control = trade_dialog._Control(Event())

            def delayed():
                clock.monotonic.return_value = 100.5
                return EPOCH - 300

            self.client().server_ms.side_effect = delayed
            trade_dialog._run(
                self.profile,
                entry,
                "MEXC",
                None,
                "settle",
                control,
                (order, "SETTLED " + order.client_id),
            )
        self.assert_unresolved(order)
        self.assertEqual(
            control.events.get_nowait(),
            ("done", "Exchange server time expired. Retry manual verification."),
        )
        self.assertTrue(control.problem)

    def test_offer_is_for_one_order_and_ends_with_any_other_reset_of_the_page(self):
        key = self.harness.entries["MEXC"].key
        bid = Ticket("MEXC", "buy", D(1), D(10), new_id())
        ask = Ticket("MEXC", "sell", D(2), D(10), new_id())
        reserve(self.profile, bid, key)
        reconcile(self.profile, bid, Report("buy1", D(0), False, "NEW"))
        reserve(self.profile, ask, key, bid)
        reconcile(self.profile, ask, Report("sell1", D(0), False, "NEW"))
        reconcile(self.profile, bid, Report("buy1", D(1), True, "PARTIALLY_CANCELED", D(1)))
        reconcile(self.profile, ask, Report("sell1", D(2), True, "PARTIALLY_CANCELED", D(4)))
        d = self.harness.dialog()
        client = self.client()
        client.server_ms.return_value = EPOCH
        self.fail_check(d)
        self.assertEqual(client.fills.call_count, 2)
        self.assert_offered(d, bid)
        self.assertIn("buy1", d.settle_detail)
        # The phrase of the other closed order is not the one on offer.
        with patch.object(QMessageBox, "warning") as warning:
            d.confirm.setText("SETTLED " + ask.client_id)
            d.external.click()
            warning.assert_not_called()
        self.assertEqual(pending(self.profile), bid)
        # Another exchange cannot be chosen while an order is unresolved.
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual((d.venue, d.exchange.currentText()), ("MEXC", "MEXC"))
        self.assert_offered(d, bid)
        # A reset of the page for any other reason withdraws the offer.
        d.reset()
        self.assert_not_offered(d)
        self.assertEqual(d.order, bid)
        self.fail_check(d)
        self.assert_offered(d, bid)
        # Settling the buy makes the sell the order in question, without an offer of its own.
        self.type_phrase(d, bid)
        self.harness.wait(lambda: d.control is None)
        self.assertEqual((pending(self.profile), d.order), (ask, ask))
        self.assertEqual(
            d.status.text(),
            "Use Check status to reconcile the closed MEXC order's fills.\n"
            "Recorded the fills you verified. MEXC orders are blocked until midnight UTC.",
        )
        self.assert_not_offered(d)
        self.type_phrase(d, ask)
        d.manual_verify()
        self.assertIsNone(d.control)
        self.assertEqual(pending(self.profile), ask)
        self.fail_check(d)
        self.assert_offered(d, ask)
        self.assertIn("sell1", d.settle_detail)
        self.type_phrase(d, ask)
        self.harness.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        self.assertEqual(client.server_ms.call_count, 2)
        self.assertEqual(d.log.toPlainText().count(OPERATOR_SETTLED), 2)
        # Leaving for another exchange leaves nothing of it behind.
        d.return_button.click()
        d.exchange.setCurrentText("Biconomy")
        self.assertEqual(d.venue, "Biconomy")
        self.assert_not_offered(d)

    def test_session_order_without_verified_fills_is_settled_into_the_session_receipt(self):
        d = self.harness.dialog()
        client = self.client()
        client.submit.return_value = Report("bid1", D(10), True, "FILLED", D("10.1"))
        client.fills.side_effect = TimeoutError()
        self.harness.preview(d)
        with patch.object(d, "alert_operator"):
            d.start.click()
            self.harness.wait(lambda: d.control is None)
        order = pending(self.profile)
        self.assertEqual((d.stage.text(), d.order), ("Recovery", order))
        # The session's own failed settlement ends with the same words. It is no Check status.
        self.assertIn(UNVERIFIED.format(venue="MEXC"), d.status.text())
        self.assert_not_offered(d)
        self.fail_check(d)
        self.assert_offered(d, order)
        client.server_ms.return_value = EPOCH
        with patch.object(d, "alert_operator"):
            self.type_phrase(d, order)
            self.harness.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        # The receipt of that session: the reported quantity, no average, no fees, no performance.
        self.assertEqual((d.stage.text(), d.dashboard.heading.text()), ("Stopped", "Session receipt"))
        self.assertEqual(d.dashboard.summary.text(), "Bought 10 FIRO   /   Final fees unavailable")
        self.assertEqual(d.dashboard.sides["buy"].value.text(), "10 FIRO filled")
        self.assertEqual(
            d.dashboard.sides["buy"].note.text(),
            "1 order   ·   1 fully filled   ·   0 partial   ·   0 unfilled   ·   1 manually settled",
        )
        self.assertEqual(d.dashboard.performance_heading.text(), "Session performance unavailable")
        self.assertTrue(all(tile.isHidden() for tile in d.dashboard.results))
        self.assertIn("Recorded the fills you verified.", d.status.text())
        self.assertNotIn("Could not group this session", d.status.text())
        self.assertTrue(d.return_button.isVisible())
        # History has the session as a group, with the order and without totals.
        history_dialog = TradeHistory(None, self.profile, "MEXC")
        self.addCleanup(history_dialog.close)
        self.assertEqual(history_dialog.session.count(), 2)
        history_dialog.session.setCurrentIndex(1)
        self.assertEqual(history_dialog.orders.rowCount(), 1)
        self.assertEqual(history_dialog.orders.item(0, 7).text(), OPERATOR_SETTLED)
        self.assertEqual(
            (history_dialog.orders.item(0, 5).text(), history_dialog.orders.item(0, 6).text()),
            ("10", "—"),
        )
        self.assertIn("Session totals unavailable", history_dialog.session_summary.text())
        client.submit.assert_called_once()
        client.cancel.assert_not_called()

    def test_later_day_offers_confirm_fills_and_fees_for_the_settled_ticket(self):
        venue = "NonKYC"
        client = self.client(venue)
        market = client.preflight.return_value
        # The limits the fixture's form holds, committed for the day before the order.
        limits = Limits(D(0), D(80), D(75), D(5))
        assess(self.profile, limits, market, (), market.fee, commit=True, venue=venue)
        order = self.awaiting(venue)
        d = self.harness.dialog(venue)
        self.fail_check(d)
        client.server_ms.return_value = EPOCH
        self.type_phrase(d, order)
        self.harness.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        d.return_button.click()
        self.harness.configure(d)
        # The next UTC day the account holds the 3 FIRO the journal has no trade for.
        bought = replace(
            market,
            firo=D(53),
            total_firo=D(53),
            usdt=D("98.38"),
            total_usdt=D("98.38"),
            server_ms=EPOCH + DAY_MS,
        )
        again = replace(bought, server_ms=bought.server_ms + 12_000)
        client.preflight.side_effect = [bought, again, again]
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.confirm_fills.isVisible)
        self.assertTrue(d.confirm_transfer.isVisible() and d.start.isHidden() and d.confirm.isHidden())
        self.assertIn(
            f"Check manually closed or settled tickets {order.client_id} at NonKYC.", d.status.text()
        )
        self.assertIn("Expected 50 FIRO and 100 USDT.", d.status.text())
        self.assertIn("manually closed or settled tickets", d.confirm_fills.toolTip())
        d.confirm_fills.click()
        self.harness.wait(lambda: d.control is None)
        self.assertEqual(
            d.status.text(), "NonKYC balances confirmed for external fills. Preview again to trade."
        )
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db:
            recorded = db.execute(
                "SELECT day, base, cash, external_ids FROM nonkyc_balances"
            ).fetchall()
        self.assertEqual(recorded, [(DAY + 1, "53", "98.38", order.client_id)])
        self.harness.preview(d)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        client.submit.assert_not_called()

    def test_recovery_only_mode_settles_and_a_failed_paper_desk_alone_does_not(self):
        order = self.awaiting("NonKYC")
        client = self.client("NonKYC")
        client.server_ms.return_value = EPOCH
        for recovery_only in (False, True):
            with self.subTest(recovery_only=recovery_only):
                failed = Event()
                failed.set()
                d = TradeDialog(None, self.profile, "NonKYC", failed, recovery_only=recovery_only)
                d.setStyleSheet(STYLE)
                self.addCleanup(self.harness.close_dialog, d)
                d.show()
                self.harness.app.processEvents()
                self.assertEqual(d.stage.text(), "Recovery")
                self.fail_check(d)
                self.assert_offered(d, order)
                self.type_phrase(d, order)
                self.harness.wait(lambda d=d: d.control is None)
                if recovery_only:
                    self.assertIsNone(pending(self.profile))
                    self.assertEqual(
                        d.status.text(),
                        "Recorded the fills you verified. NonKYC orders are blocked until midnight UTC.\n"
                        + trade_dialog._RECOVERY_ONLY,
                    )
                    self.assertFalse(d.return_button.isVisible() or d.preview.isVisible())
                else:
                    # Without proof that this process holds the profile, the failure stops it.
                    self.assertNotIn("Recorded", d.status.text())
                    self.assert_unresolved(order)
                d.close()
        for call in (client.cancel, client.submit, client.preflight):
            call.assert_not_called()

    def test_paper_failure_while_the_phrase_is_on_offer_keeps_it(self):
        order = self.awaiting()
        d = self.harness.dialog()
        self.fail_check(d)
        d.limit_to_recovery()
        self.assertTrue(d.recovery_only and d.isVisible())
        self.assert_offered(d, order)
        self.client().server_ms.return_value = EPOCH
        self.type_phrase(d, order)
        self.harness.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        self.assertIn("Recorded the fills you verified.", d.status.text())
        self.assertIn(trade_dialog._RECOVERY_ONLY, d.status.text())

    def test_biconomy_fee_without_currency_keeps_its_own_confirmation(self):
        key = self.harness.entries["Biconomy"].key
        order = Ticket("Biconomy", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, key)
        fill = Fill("trade1", EPOCH, D(1), D(1), D(1), D("0.001"), "UNKNOWN", True)
        reconcile(self.profile, order, Report("buy1", D(1), True, "CANCELED", D(1)), fills=(fill,))
        d = self.harness.dialog("Biconomy")
        self.assertTrue(d.fee_detail and d.external.isVisible())
        self.assertEqual(d.external.text(), "Confirm fee currency")
        self.assertFalse(d.query.isVisible() or d.settle_detail)
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes) as warning:
            d.confirm.setText("SETTLED " + order.client_id)
            d.external.click()
            warning.assert_not_called()
        self.assertIn("type FEE FIRO or FEE USDT", d.status.text())
        self.assertEqual(pending(self.profile), order)
        self.assertEqual(order_row(self.profile, order)["status"], "Awaiting fee")
        d.close()
        # A damaged journal: the fee status stands, but its trades no longer cover the fill, so
        # there is no fee to confirm. Check status fails with the same words. The status decides.
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
            db.execute("UPDATE orders SET filled='2', quote='2', quote_filled='2'")
        d = self.harness.dialog("Biconomy")
        self.assertFalse(d.fee_detail or d.external.isVisible())
        self.fail_check(d)
        self.assert_not_offered(d)
        with self.assertRaisesRegex(TradingError, "Only a closed Biconomy order that awaits its fills"):
            settle(self.profile, key, order)
        self.assertEqual(order_row(self.profile, order)["status"], "Awaiting fee")

    def test_nonkyc_trade_list_that_never_verifies_ends_in_a_manual_settlement(self):
        """The whole way on the real NonKYC client: its trade check, Check status and the clock."""
        for name, value in (("_recent", deque()), ("_last_nonce", 0), ("_retry_at", 0)):
            self.enterContext(patch.object(nonkyc_http, name, value))
        self.enterContext(patch.object(nonkyc_trade, "_ms", return_value=20_000))
        connection = self.enterContext(patch.object(nonkyc_http, "_open")).return_value
        response = connection.getresponse.return_value.__enter__.return_value
        response.status, response.length = 200, 0
        self.enterContext(patch.dict(trade_dialog.CLIENTS, {"NonKYC": nonkyc_trade.Client}))

        def replies(*rows):
            nonkyc_http._recent.clear()
            connection.request.reset_mock()
            response.read.side_effect = [json.dumps(row).encode() for row in rows]

        order = Ticket("NonKYC", "buy", D("0.54321"), D("1.2345"), new_id())
        reserve(self.profile, order, self.harness.entries["NonKYC"].key)
        reconcile(self.profile, order, Report("exchange-id", D("1.2345"), True, "Filled"))
        clock = {"serverTime": EPOCH}
        # 0.54321 x 1.2345 is 0.670592745. This total is 0.00000003 more than that and the fee.
        trade = {
            "id": "trade-01",
            "side": "buy",
            "triggeredBy": "sell",
            "price": "0.54321",
            "quantity": "1.2345",
            "fee": "0.00134118",
            "totalWithFee": "0.67193396",
            "alternateFeeAsset": None,
            "alternateFee": None,
            "createdAt": EPOCH,
        }
        listed = {
            "id": "exchange-id",
            "userProvidedId": order.client_id,
            "market": {"symbol": "FIRO/USDT", "id": "firo-market"},
            "side": "buy",
            "type": "limit",
            "price": "0.54321",
            "quantity": "1.2345",
            "executedQuantity": "1.2345",
            "remainQuantity": "0",
            "status": "Filled",
            "isActive": False,
            "trades": [trade],
        }
        d = self.harness.dialog("NonKYC")
        replies(clock, listed)
        self.check_status(d)
        self.assertEqual(
            [call.args for call in connection.request.call_args_list],
            [("GET", "/api/v2/time"), ("GET", "/api/v2/getorderwithtrades/" + order.client_id)],
        )
        self.assertIn(UNVERIFIED.format(venue="NonKYC"), d.status.text())
        self.assert_offered(d, order)
        self.assertIn("reported fill 1.2345 FIRO", d.settle_detail)
        replies(clock)
        self.type_phrase(d, order)
        self.harness.wait(lambda: d.control is None)
        # The settlement read the public clock, without a key, and sent nothing else.
        (request,) = connection.request.call_args_list
        self.assertEqual(request.args, ("GET", "/api/v2/time"))
        self.assertNotIn("X-API-KEY", request.kwargs["headers"])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(
            d.status.text(),
            "Recorded the fills you verified. NonKYC orders are blocked until midnight UTC.",
        )
        row = order_row(self.profile, order)
        self.assertEqual(
            (row["status"], row["filled"], row["closed_day"]), (OPERATOR_SETTLED, "1.2345", DAY)
        )
        self.assertIn(f"{OPERATOR_SETTLED}  /  filled 1.2345 FIRO", d.log.toPlainText())
        self.assertNotIn("gross", d.log.toPlainText())
