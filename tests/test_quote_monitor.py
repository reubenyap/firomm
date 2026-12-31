"""Quote ages and planned checks display verified session data without polling."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QScrollArea, QVBoxLayout, QWidget

from firomm.execution import Report, Ticket, outstanding
from firomm.theme import stylesheet
from firomm.trade_dashboard import TradeDashboard
from firomm.trading import CLIENTS, Session, SessionUpdate, preview_details
from firomm.vault import Entry
from tests import delete_widgets
from tests.test_trading import BOOK, RANGE, fills, price_book, report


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

    def test_500_firo_quotes_show_limits_against_mid_even_outside_external_depth(self):
        self.plan = replace(RANGE, total=D(0), clip=D(500), fixed_size=True)
        book = price_book(".57784", ".58075", venue=self.plan.venue, at=30000)
        pair = tuple(
            replace(t, venue=self.plan.venue, qty=D(500), price=D(price))
            for t, price in ((self.buy, ".57350"), (self.sell, ".58509"))
        )
        update = replace(
            self.update,
            book=book,
            active=pair,
            active_reports=(Report("bid", D(0), False, "New"), Report("ask", D(0), False, "Active")),
            bought=D(0),
        )
        buy, sell = self.display(update)
        chart = self.dash.quote_map
        text = chart.accessibleName()
        self.assertIn("Mid 0.579295 USDT", text)
        self.assertIn("Your buy  ·  1.00% below mid at 0.5735 USDT", text)
        self.assertIn("Your sell  ·  1.00% above mid at 0.58509 USDT", text)
        for tile in (buy, sell):
            self.assertIn("Open", tile.title.text())
            self.assertIn("Filled 0 of 500 FIRO", tile.note.text())
            self.assertIn("500 FIRO remaining", tile.note.text())
            self.assertIn("Session filled 0 FIRO", tile.note.text())
        self.dash.tick(42)
        self.assertEqual(chart.accessibleName(), text)
        self.assertIn("Book 12s ago", self.dash.age.text())
        self.assertNotIn("behind best", buy.note.text())
        self.display(replace(update, active=(), active_reports=()))
        self.assertFalse(chart.orders)
        self.assertNotIn("Your buy", chart.accessibleName())

    def test_target_distance_is_distinct_from_tick_rounded_quote_offsets(self):
        market = replace(BOOK, bid=D(1), ask=D("1.02"), rules=replace(BOOK.rules, tick=D(".01")))
        plan = replace(self.plan, lower=D(".95"), upper=D("1.10"))
        tickets = plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)
        self.dash.review(plan, market, tickets, self.risk)
        self.assertIn("Target distance from midpoint 1% per side", self.dash.summary.text())
        chart = self.dash.quote_map.accessibleName()
        self.assertIn("1.98% below mid at 0.99 USDT", chart)
        self.assertIn("1.98% above mid at 1.03 USDT", chart)

    def test_price_map_separates_preview_unverified_and_missing_market_data(self):
        chart = self.dash.quote_map
        self.dash.review(self.plan, BOOK, (self.buy,), self.risk)
        self.assertIn("Proposed buy", chart.accessibleName())
        self.assertNotIn("Your buy", chart.accessibleName())
        buy, _ = self.display(
            replace(self.update, active_reports=(None, self.update.active_reports[1]))
        )
        self.assertIn("Session total awaiting verification", buy.note.text())
        self.assertNotIn("Session filled", buy.note.text())
        self.assertNotIn("buy", chart.accessibleName())
        self.assertIn("Your sell", chart.accessibleName())
        for book in (
            None,
            replace(self.update.book, venue="NonKYC"),
            replace(self.update.book, healthy=False),
        ):
            self.display(replace(self.update, book=book))
            self.assertTrue(chart.isHidden())
            self.assertEqual(chart.accessibleName(), "")
            self.assertNotIn("Book ", self.dash.age.text())
        self.display()
        self.dash.reset("Stopped")
        self.assertTrue(chart.isHidden())
        self.assertFalse(chart.orders)

    def test_one_sided_limit_can_cross_the_midpoint_and_small_offsets_are_not_zero(self):
        chart = self.dash.quote_map
        for price, expected in (
            (".555", "at mid"),
            (".555001", "<0.01% above mid"),
            (".56", "0.90% above mid"),
        ):
            buy = replace(self.buy, price=D(price))
            self.display(
                replace(self.update, active=(buy,), active_reports=self.update.active_reports[:1])
            )
            self.assertIn(expected, chart.accessibleName())
            self.assertNotIn("Your sell", chart.accessibleName())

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
            self.assertIn("Cancelling", tile.title.text())
            self.assertNotIn("Closure verified", tile.title.text())
            self.assertIn("Submission may be live", tile.note.text())
            self.assertNotIn("FIRO remaining", tile.note.text())
            self.assertNotIn("Status checked", tile.note.text())
        buy, _ = self.display(replace(update, phase="Submitting"))
        self.assertIn("Awaiting exchange", buy.title.text())
        self.assertNotIn("Open", buy.title.text())

    def test_real_session_keeps_each_closure_and_only_reconciles_the_filled_side(self):
        stop = Event()
        updates = []

        def publish(update):
            updates.append(update)
            if len(update.active) == 2 and all(update.active_reports):
                stop.set()

        client = Mock()
        client.preflight.return_value = BOOK
        client.submit.side_effect = report
        client.cancel.side_effect = lambda t: report(t, 1 if t.side == "buy" else 0, terminal=True)
        client.fills.side_effect = fills
        profile = Path(self.enterContext(TemporaryDirectory()))
        with patch.dict(CLIENTS, {"NonKYC": lambda *args: client}):
            Session(
                profile, Entry("key", "secret"), RANGE, stop, lambda _: None, on_update=publish
            ).run()

        phases = []
        for update in updates:
            self.dash.running(RANGE, update)
            self.dash.tick(100)
            if not update.closed:
                continue
            phases.append(update.phase)
            buy, sell = self.dash.sides["buy"], self.dash.sides["sell"]
            self.assertIn("3 FIRO unfilled, order closed", buy.note.text())
            self.assertNotIn("Attempt started", buy.note.text())
            self.assertEqual((update.bought, update.sold), (1, 0))
            if update.phase == "Cancelling":
                self.assertEqual([t.side for t in update.active], ["sell"])
                self.assertIn("Closure verified", buy.title.text())
                self.assertIn("Cancelling", sell.title.text())
            else:
                self.assertFalse(update.active)
                self.assertIn("Closure verified", sell.title.text())
                self.assertIn("4 FIRO unfilled, order closed", sell.note.text())
                expected = "Reconciling fills" if update.phase == "Reconciling" else "Closure verified"
                self.assertIn(expected, buy.title.text())

        self.assertIn("Cancelling", phases)
        self.assertIn("Reconciling", phases)
        self.assertEqual(phases[-1], "Reconciled")
        self.assertFalse(outstanding(profile))

    def test_cancellation_keeps_last_verified_status_and_marks_only_known_unsent_side(self):
        buy, sell = self.display(replace(self.update, phase="Cancelling", cancel_unsent=("buy",)))
        self.assertIn("Cancel not sent", buy.title.text())
        self.assertIn("Last verified: Partially filled", buy.note.text())
        self.assertIn("Cancelling", sell.title.text())
        self.assertIn("Last verified: Open", sell.note.text())
        for status in ("Unknown", "Check status", "Disputed fill"):
            reports = (
                replace(self.update.active_reports[0], status=status),
                self.update.active_reports[1],
            )
            buy, _ = self.display(
                replace(self.update, phase="Cancelling", active_reports=reports, cancel_unsent=("buy",))
            )
            self.assertIn("Cancel not sent", buy.title.text())
            self.assertNotIn("Last verified", buy.note.text())

    def test_disputed_full_fill_does_not_clear_other_sides_unsent_warning(self):
        disputed = replace(self.update.active_reports[0], status="Check status", filled=self.buy.qty)
        buy, sell = self.display(
            replace(
                self.update,
                phase="Check status",
                active_reports=(disputed, self.update.active_reports[1]),
                bought=self.buy.qty,
                cancel_unsent=("sell",),
            )
        )
        self.assertIn("Check status", buy.title.text())
        self.assertIn("Reported fill 4 of 4 FIRO", buy.note.text())
        self.assertIn("Remainder unverified", buy.note.text())
        self.assertNotIn("Your buy", self.dash.quote_map.accessibleName())
        self.assertNotIn("0 FIRO remaining", buy.note.text())
        self.assertIn("Cancel not sent", sell.title.text())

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
        render = self.enterContext(patch.object(self.dash, "_orders", wraps=self.dash._orders))
        self.display()
        before = self.dash.stats.snapshot(start=self.dash.start, bid=self.dash.bid)
        self.dash.tick(33)
        self.dash.tick(34)
        render.assert_called_once()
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
