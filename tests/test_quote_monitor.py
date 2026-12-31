"""Quote ages and planned checks display verified session data without polling."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QVBoxLayout, QWidget

from firomm.execution import Report, Ticket
from firomm.theme import stylesheet
from firomm.trade_dashboard import TradeDashboard
from firomm.trading import SessionUpdate, preview_details
from tests import delete_widgets
from tests.test_trading import BOOK, RANGE, price_book


class QuoteMonitorTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.dash = TradeDashboard()
        self.plan = replace(RANGE, venue="MEXC")
        profile = Path(self.enterContext(TemporaryDirectory()))
        _, _, self.risk = preview_details(self.plan, BOOK, profile, dashboard=True)
        self.buy = Ticket("MEXC", "buy", D(".54"), D(4), "FD" + "1" * 24)
        self.sell = Ticket("MEXC", "sell", D(".57"), D(4), "FD" + "2" * 24)
        self.update = SessionUpdate(
            10,
            12,
            BOOK,
            self.risk,
            D("1.25"),
            D(0),
            (self.buy, self.sell),
            (
                Report("buy-id", D("1.25"), False, "Partially filled"),
                Report("sell-id", D(0), False, "Open"),
            ),
            D(4),
            130,
            price_book(".55", ".56", at=30000),
            phase="Quoting",
            next_check=35,
            active_since=(20, 22),
            active_checked_at=(29, 30),
            quote_deadline=60,
        )

    def display(self, update=None, now=31):
        self.dash.running(self.plan, update or self.update)
        self.dash.tick(now)
        return self.dash.sides["buy"], self.dash.sides["sell"]

    def test_partial_quotes_show_remaining_age_and_fresh_external_distance(self):
        buy, sell = self.display()
        self.assertIn("Partially filled", buy.title.text())
        self.assertIn("2.75 FIRO remaining", buy.note.text())
        self.assertIn("Attempt started 11s ago", buy.note.text())
        self.assertIn("Status checked 2s ago", buy.note.text())
        self.assertIn("0.01 USDT behind best external bid", buy.note.text())
        self.assertIn("4 FIRO remaining", sell.note.text())
        self.assertIn("Attempt started 9s ago", sell.note.text())
        self.assertIn("0.01 USDT behind best external ask", sell.note.text())
        self.assertIn("Next planned check in 4s", self.dash.quote_timing.text())
        self.assertIn("Quote lifetime ends in 29s", self.dash.quote_timing.text())
        self.assertIn("Account checked 19s ago", self.dash.age.text())
        self.assertIn("Book 1s ago", self.dash.age.text())

    def test_distance_expires_without_another_snapshot_and_never_refreshes_account(self):
        buy, _ = self.display()
        self.dash.tick(32.001)
        self.assertIn("No fresh external price", buy.note.text())
        self.assertNotIn("behind best", buy.note.text())
        self.assertIn("Account checked 20s ago", self.dash.age.text())
        self.assertIn("Status checked 3s ago", buy.note.text())

    def test_distance_handles_quotes_at_or_ahead_of_external_prices_without_rounding(self):
        book = price_book(".54", ".57", at=30000)
        buy, sell = self.display(replace(self.update, book=book))
        self.assertIn("At best external bid", buy.note.text())
        self.assertIn("At best external ask", sell.note.text())
        book = price_book(".539999999999", ".570000000001", at=30000)
        buy, sell = self.display(replace(self.update, book=book))
        self.assertIn("0.000000000001 USDT ahead of best external bid", buy.note.text())
        self.assertIn("0.000000000001 USDT ahead of best external ask", sell.note.text())

    def test_wrong_venue_unhealthy_future_and_early_expiry_have_no_live_distance(self):
        book = self.update.book
        for changed in (
            replace(book, venue="NonKYC"),
            replace(book, healthy=False),
            replace(book, at=32000),
            replace(book, expires_at=30500),
        ):
            with self.subTest(book=changed):
                buy, sell = self.display(replace(self.update, book=changed))
                self.assertIn("No fresh external price", buy.note.text())
                self.assertIn("No fresh external price", sell.note.text())

    def test_cancel_request_does_not_turn_unknown_submission_into_a_closed_order(self):
        update = replace(self.update, active_reports=(None, None), phase="Cancelling")
        for tile in self.display(update):
            self.assertIn("Cancellation requested", tile.title.text())
            self.assertNotIn("Closure verified", tile.title.text())
            self.assertIn("Submission may be live", tile.note.text())
            self.assertNotIn("FIRO remaining", tile.note.text())
            self.assertNotIn("Status checked", tile.note.text())
        buy, _ = self.display(replace(update, phase="Submitting"))
        self.assertIn("Awaiting exchange", buy.title.text())
        self.assertNotIn("Open", buy.title.text())

    def test_terminal_report_distinguishes_unfilled_closed_remainder(self):
        update = replace(
            self.update,
            phase="Reconciling",
            active_reports=(replace(self.update.active_reports[0], terminal=True), None),
        )
        buy, _ = self.display(update)
        self.assertIn("Closure verified", buy.title.text())
        self.assertIn("2.75 FIRO unfilled, order closed", buy.note.text())
        self.assertNotIn("Partially filled", buy.title.text())

    def test_cancellation_keeps_last_verified_status_and_reconciliation_does_not_look_idle(self):
        buy, _ = self.display(replace(self.update, phase="Cancelling"))
        self.assertIn("Cancellation requested", buy.title.text())
        self.assertIn("Last verified: Partially filled", buy.note.text())
        update = replace(self.update, active=(), active_reports=(), phase="Reconciling")
        buy, sell = self.display(update)
        for tile in (buy, sell):
            self.assertIn("Reconciling fills", tile.title.text())
            self.assertIn("Checking recorded fills and fees", tile.note.text())

    def test_missing_and_future_times_do_not_invent_recent_status_or_negative_countdowns(self):
        update = replace(
            self.update,
            active_since=(),
            active_checked_at=(),
            next_check=None,
            quote_deadline=None,
        )
        buy, _ = self.display(update)
        self.assertNotIn("Attempt started", buy.note.text())
        self.assertIn("Status check time unavailable", buy.note.text())
        self.assertTrue(self.dash.quote_timing.isHidden())
        update = replace(
            update,
            active_since=(40, 40),
            active_checked_at=(40, 40),
            next_check=30,
            quote_deadline=30,
        )
        buy, _ = self.display(update)
        self.assertNotIn("Attempt started", buy.note.text())
        self.assertIn("Status check time unavailable", buy.note.text())
        self.assertEqual(
            self.dash.quote_timing.text(),
            "Planned check due   ·   Quote lifetime reached; closure unverified",
        )
        self.assertIn("Partially filled", buy.title.text())

    def test_tick_does_not_replay_settled_fills_and_reset_retires_quote_monitor(self):
        self.display()
        before = self.dash.stats.snapshot(start=self.dash.start, bid=self.dash.bid)
        self.dash.tick(33)
        self.dash.tick(34)
        self.assertEqual(self.dash.stats.snapshot(start=self.dash.start, bid=self.dash.bid), before)
        self.dash.reset("Stopped")
        self.dash.tick(70)
        self.assertTrue(self.dash.quote_timing.isHidden())
        self.assertTrue(all(tile.isHidden() for tile in self.dash.sides.values()))

    def test_quote_details_wrap_in_a_compact_dashboard(self):
        self.dash.setStyleSheet(stylesheet())
        self.display()
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        pane = QWidget()
        layout = QVBoxLayout(pane)
        layout.addWidget(self.dash, alignment=Qt.AlignTop)
        layout.addStretch()
        scroll.setWidget(pane)
        scroll.resize(520, 400)
        scroll.show()
        self.app.processEvents()
        self.assertLessEqual(self.dash.width(), 500)
        for tile in self.dash.sides.values():
            self.assertTrue(tile.rect().contains(tile.note.geometry()))
            self.assertGreaterEqual(tile.note.height(), tile.note.heightForWidth(tile.note.width()))
        self.assertGreaterEqual(
            self.dash.quote_timing.height(),
            self.dash.quote_timing.heightForWidth(self.dash.quote_timing.width()),
        )
