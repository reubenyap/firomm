"""Venue-local ledgers, shared recovery holds and exact-order cancellation."""

import sqlite3
import time
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from firomm import trading
from firomm.biconomy_trade import BiconomyError
from firomm.execution import (
    Fill,
    Report,
    Ticket,
    TradingError,
    can_verify,
    confirm_fee,
    history,
    last_report,
    mark_rejected,
    new_id,
    outstanding,
    pending_fee,
    reconcile,
    record_identity,
    reserve,
    verify_closed,
)
from firomm.live_limits import DAY_MS, assess, confirm_balances, saved
from firomm.model import EPOCH, TRADING_VENUES
from firomm.reads import order_json
from firomm.vault import Entry
from tests.test_trading import BOOK, LIMITS, RANGE


class VenueRecoveryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("example-key", "example-secret")
        self.fill = Fill("91", EPOCH, D(".5"), D(2), D(1), D(".01"), "USDT", True)
        self.closed = Report("77", D(2), True, "Filled", D(1))
        self.enterContext(patch("socket.socket", side_effect=AssertionError))

    def ticket(self, venue):
        ticket = Ticket(venue, "buy", D(".55"), D(2), new_id())
        reserve(self.profile, ticket, self.entry.key)
        return ticket

    def assess(self, venue, market=BOOK, limits=LIMITS):
        return assess(self.profile, limits, market, (), BOOK.fee, venue=venue, commit=True)

    def test_identical_exchange_ids_and_different_caps_survive_venue_switches(self):
        for index, venue in enumerate(TRADING_VENUES):
            with self.subTest(venue=venue):
                self.assertIsNone(saved(self.profile, venue))
                self.assess(venue, limits=replace(LIMITS, daily_usdt=D(10 + index)))
                ticket = self.ticket(venue)
                reconcile(self.profile, ticket, self.closed)
                self.assertEqual(outstanding(self.profile), (ticket,))
                self.assertFalse(can_verify(self.profile, ticket))
                reconcile(self.profile, ticket, self.closed, fills=(self.fill,))
                self.assertFalse(outstanding(self.profile))
        for index, venue in enumerate(TRADING_VENUES):
            with self.subTest(venue=venue):
                limits = saved(self.profile, venue)
                self.assertEqual(limits.daily_usdt, 10 + index)
                settled = replace(BOOK, total_firo=D(102), total_usdt=D("98.99"), usdt=D("98.99"))
                self.assertEqual(self.assess(venue, settled, limits).used, D("1.10"))
                with self.assertRaisesRegex(TradingError, "tightened"):
                    self.assess(venue, settled)
                with self.assertRaisesRegex(TradingError, "balances differ"):
                    self.assess(venue, BOOK, limits)

    def test_recovery_prioritizes_open_orders_and_does_not_resubmit(self):
        for venue in ("NonKYC", "Biconomy"):
            with self.subTest(venue=venue):
                first = self.ticket(venue)
                reconcile(self.profile, first, Report("77", D(0), False, "Open"))
                second = Ticket(venue, "sell", D(".6"), D(2), new_id())
                reserve(self.profile, second, self.entry.key, first)
                reconcile(self.profile, first, self.closed)
                client = Mock()
                client.cancel.return_value = Report("78", D(0), True, "Cancelled")
                client.fills.side_effect = [TimeoutError(), (self.fill,)]
                with patch.dict(trading.CLIENTS, {venue: Mock(return_value=client)}):
                    with self.assertRaisesRegex(TradingError, "Unresolved"):
                        trading.resolve(self.profile, self.entry, venue, cancel=True)
                    self.assertEqual(outstanding(self.profile), (first,))
                    trading.resolve(self.profile, self.entry, venue, cancel=False)
                client.cancel.assert_called_once_with(second)
                client.query.assert_not_called()
                client.submit.assert_not_called()
                self.assertFalse(outstanding(self.profile))

    def test_losses_and_manual_closures_only_stop_the_affected_venue(self):
        for venue in TRADING_VENUES:
            self.assess(venue)
        for venue in ("NonKYC", "Biconomy"):
            with self.subTest(venue=venue):
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    self.assess(venue, replace(BOOK, bid=D(".4")))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    self.assess(venue)
                ticket = self.ticket(venue)
                phrase = "CLOSED " + ticket.client_id
                with self.assertRaisesRegex(TradingError, "server time"):
                    verify_closed(self.profile, self.entry.key, ticket, phrase)
                next_day = replace(BOOK, server_ms=EPOCH + DAY_MS)
                verify_closed(
                    self.profile,
                    self.entry.key,
                    ticket,
                    phrase,
                    server_ms=next_day.server_ms,
                    sampled_at=time.monotonic(),
                )
                with self.assertRaisesRegex(TradingError, "Manual closure"):
                    self.assess(venue, next_day)
                self.assess(venue, replace(next_day, server_ms=EPOCH + 2 * DAY_MS))
                self.assess("MEXC")

    def test_legacy_profile_records_manual_closure_day_and_unknown_fill(self):
        ticket = self.ticket("Biconomy")
        db = sqlite3.connect(self.profile / "real-orders.sqlite")
        self.addCleanup(db.close)
        with db:
            for column in ("fee", "fee_filled", "closed_day"):
                db.execute(f"ALTER TABLE orders DROP COLUMN {column}")
        verify_closed(
            self.profile,
            self.entry.key,
            ticket,
            "CLOSED " + ticket.client_id,
            server_ms=BOOK.server_ms,
            sampled_at=time.monotonic(),
        )
        self.assertEqual(
            db.execute("SELECT closed_day FROM orders").fetchone(), (BOOK.server_ms // DAY_MS,)
        )
        self.assertIn("fill unknown", history(self.profile))
        self.assertNotIn("filled 0 FIRO", history(self.profile))
        next_ticket = self.ticket("Biconomy")
        partial = Report("78", D(1), False, "Partly Filled", D(".5"), D(".001"))
        reconcile(self.profile, next_ticket, partial)
        self.assertEqual(last_report(self.profile, next_ticket), partial)

    def test_refusal_cannot_close_acknowledged_or_ambiguous_orders(self):
        ticket = self.ticket("Biconomy")
        for code in (500, 429, "400100", 400103):
            with self.assertRaises(TradingError):
                mark_rejected(self.profile, ticket, code)
        record_identity(self.profile, ticket, "78")
        with self.assertRaises(TradingError):
            mark_rejected(self.profile, ticket, 400100)
        self.assertEqual(outstanding(self.profile), (ticket,))

    def test_a_backdated_manual_closure_cannot_clear_a_pending_order(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                self.assess(venue)
                ticket = self.ticket(venue)
                args = self.profile, self.entry.key, ticket, "CLOSED " + ticket.client_id
                with self.assertRaisesRegex(TradingError, "clock went backwards"):
                    verify_closed(*args, server_ms=BOOK.server_ms - DAY_MS, sampled_at=time.monotonic())
                self.assertEqual(outstanding(self.profile), (ticket,))
                verify_closed(*args, server_ms=BOOK.server_ms, sampled_at=time.monotonic())
                with self.assertRaisesRegex(TradingError, "Manual closure"):
                    self.assess(venue)

    def test_verified_transfer_advances_the_clock_before_the_first_order(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                self.assess(venue)
                day = replace(BOOK, server_ms=BOOK.server_ms + DAY_MS, total_usdt=D(101))
                newer = replace(day, server_ms=day.server_ms + 50)
                confirm_balances(self.profile, day, newer, venue=venue)
                with self.assertRaisesRegex(TradingError, "clock went backwards"):
                    trading.preview(replace(RANGE, venue=venue), BOOK, self.profile)
                self.assess(venue, newer)

    def test_a_lagging_balance_cannot_hide_a_loss_on_settled_holdings(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                self.assess(venue)
                lower = replace(BOOK, bid=D(".4"), ask=D(".4001"), total_usdt=D("100.01"))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    trading.preview(replace(RANGE, venue=venue), lower, self.profile)
                # The preview saved nothing. A session's check at the same balances locks the day.
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    self.assess(venue, lower)
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    self.assess(venue)

    def test_canceling_other_side_reports_remaining_fee_verification(self):
        first = self.ticket("Biconomy")
        reconcile(self.profile, first, Report("77", D(0), False, "Open"))
        second = Ticket("Biconomy", "sell", D(".6"), D(2), new_id())
        reserve(self.profile, second, self.entry.key, first)
        fee = replace(self.fill, fee_asset="UNKNOWN")
        reconcile(self.profile, first, self.closed, fills=(fee,))
        client = Mock()
        client.cancel.return_value = Report("78", D(0), True, "Cancelled")
        with (
            patch.dict(trading.CLIENTS, {"Biconomy": Mock(return_value=client)}),
            self.assertRaisesRegex(TradingError, "fee currency"),
        ):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        client.cancel.assert_called_once_with(second)
        client.fills.assert_not_called()
        self.assertEqual(outstanding(self.profile), (first,))

    def test_warn_before_starting_a_daily_budget_on_a_legacy_nonkyc_profile(self):
        ticket = self.ticket("NonKYC")
        db = sqlite3.connect(self.profile / "real-orders.sqlite")
        self.addCleanup(db.close)
        with db:
            db.execute(
                "UPDATE orders SET status='Filled', filled='2', terminal=1 WHERE client_id=?",
                (ticket.client_id,),
            )
        self.assertIn("Older NonKYC fills", trading.preview(RANGE, BOOK, self.profile))
        self.assertNotIn(
            "Older NonKYC fills", trading.preview(replace(RANGE, venue="MEXC"), BOOK, self.profile)
        )
        self.assess("NonKYC")
        self.assertNotIn("Older NonKYC fills", trading.preview(RANGE, BOOK, self.profile))

    def test_partial_history_cannot_authorize_fee_confirmation(self):
        ticket = self.ticket("Biconomy")
        record_identity(self.profile, ticket, "77")
        self.assertFalse(can_verify(self.profile, ticket))
        fee = replace(self.fill, fee_asset="UNKNOWN")
        reconcile(
            self.profile,
            ticket,
            replace(self.closed, terminal=False, status="Check status"),
            fills=(fee,),
        )
        reconcile(self.profile, ticket, self.closed)
        self.assertIsNone(pending_fee(self.profile, ticket))
        with self.assertRaises(TradingError):
            confirm_fee(self.profile, self.entry.key, ticket, "USDT")
        reconcile(self.profile, ticket, self.closed, fills=(fee,))
        self.assertEqual(pending_fee(self.profile, ticket), fee.fee)
        with self.assertRaises(TradingError):
            confirm_fee(self.profile, "wrong-key", ticket, "USDT")
        confirm_fee(self.profile, self.entry.key, ticket, "USDT")
        other = self.ticket("Biconomy")
        with self.assertRaisesRegex(TradingError, "different ticket"):
            record_identity(self.profile, other, "77")
        self.assertIsNone(last_report(self.profile, other))

    def test_limits_and_preview_day_mandatory_before_placement(self):
        for venue in ("NonKYC", "Biconomy"):
            client = Mock()
            client.preflight.return_value = BOOK
            with (
                self.subTest(venue=venue),
                patch.dict(trading.CLIENTS, {venue: Mock(return_value=client)}),
            ):
                for limits in (None, LIMITS):
                    plan = replace(RANGE, venue=venue, limits=limits)
                    session = trading.Session(
                        self.profile, self.entry, plan, Event(), Mock(), preview_ms=EPOCH - DAY_MS
                    )
                    with self.assertRaisesRegex(TradingError, "limits|UTC day changed"):
                        session.run()
                client.submit.assert_not_called()

    def test_no_biconomy_bulk_cancellation_is_representable(self):
        connection = Mock(side_effect=AssertionError)
        for body in (
            b"{}",
            b'{"symbol":"FIRO_USDT"}',
            b'{"symbol":"FIRO_USDT","orderId":0}',
            b'{"symbol":"FIRO_USDT","orderId":true}',
            b'{"symbol":"FIRO_USDT","orderId":12,"orderId":13}',
            b'{"symbol":"FIRO_USDT","orderId":9223372036854775808}',
            b'{"symbol":"OTHER","orderId":1}',
        ):
            with self.subTest(body=body), self.assertRaises(BiconomyError):
                order_json(
                    connection,
                    "/api/v3/trade/cancelOrder",
                    {},
                    method="POST",
                    error=BiconomyError,
                    defer_reads=None,
                    account_time=None,
                    body=body,
                )
        connection.assert_not_called()
