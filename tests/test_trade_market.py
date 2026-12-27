"""The public view has no credentials, trading callbacks or background subscription on startup."""

import os
import time
import unittest
from dataclasses import replace
from decimal import Decimal as D
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QMessageBox

from firomm import trade_market
from firomm.model import Book
from firomm.reads import ReadError
from firomm.trade_dashboard import TradeDashboard
from firomm.trading import SessionUpdate
from tests import delete_widgets
from tests.test_trading import BOOK, MANUAL, price_book


class MarketPanelTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        panel = self.panel = trade_market.MarketPanel()
        panel.venue = "MEXC"
        panel.resize(510, 325)
        panel.show()
        self.addCleanup(panel.close)
        self.app.processEvents()
        self.rules = []
        panel.rules_changed.connect(self.rules.append)
        self.now = time.monotonic()
        self.book = Book(
            "MEXC", ((D("0.5"), D(3)), (D("0.48"), D(9))), ((D("0.52"), D(6)),), int(self.now * 1000)
        )
        self.reader = self.enterContext(patch.object(trade_market, "read_depth", side_effect=self.read))
        self.confirm = self.enterContext(
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes)
        )
        self.clock = self.enterContext(patch.object(trade_market, "time"))
        self.advance(0)

    def advance(self, delta):
        self.clock.monotonic.return_value = self.now + delta
        self.clock.time.return_value = 1234567 + self.now + delta

    def read(self, venue, cancelled, on_rules):
        on_rules(BOOK.rules)
        return self.book

    def connect(self):
        self.panel.toggle.click()
        self.panel.thread.join(2)
        self.assertFalse(self.panel.thread.is_alive())
        self.panel.tick()

    def test_session_chart_deduplicates_notifications_and_dates_balances_separately(self):
        checked = trade_market.CheckedMarket()
        dash = TradeDashboard()
        self.addCleanup(checked.close)
        self.addCleanup(dash.close)
        books = [price_book()] + [
            price_book(D(".55") + i * D(".01"), D(".56") + i * D(".01"), at=22000 + i * 12000)
            for i in range(4)
        ]
        for book in books:
            update = SessionUpdate(10, 10, BOOK, None, D(0), D(0), (), book=book)
            for _ in range(2):
                dash.running(MANUAL, update)
                checked.show_orders(MANUAL, update.book, update.active)
        dash.tick(60)
        self.assertIn("Account checked 50s ago", dash.age.text())
        self.assertIn("Book 2s ago", dash.age.text())
        self.assertIn("Bid 0.58", dash.summary.text())
        self.assertEqual(list(checked.plot.samples), [(b.at / 1000, b.mid) for b in books])
        self.assertEqual(checked.plot.levels, (books[-1].bids, books[-1].asks))
        self.reader.assert_not_called()

    def test_explicit_connection_ages_and_disconnect_erases_prices(self):
        p = self.panel
        self.reader.assert_not_called()
        self.connect()
        self.assertIn("Mid 0.51", p.ticker.text())
        self.assertIn("Spread 3.9216%", p.ticker.text())
        self.assertIn("Live", p.state.text())
        self.assertEqual(self.rules[-1], BOOK.rules)
        self.assertTrue(p.plot.isVisible())
        self.assertIn("0.48", p.plot.accessibleName())
        p.window_size.setCurrentIndex(2)
        self.assertEqual(p.plot.span, 900)
        self.advance(2.1)
        p.tick()
        self.assertIn("Stale", p.state.text())
        self.assertEqual(self.rules[-1], BOOK.rules)
        self.reader.assert_called_once()
        self.advance(5.1)
        self.book = replace(self.book, at=self.book.at + 5100)
        p.tick()
        p.thread.join(2)
        p.tick()
        self.assertEqual(len(p.plot.samples), 2)
        self.assertFalse(p.grab().isNull())
        p.toggle.click()
        self.assertFalse(p.timer.isActive() or p.ticker.text() or p.plot.samples)
        self.assertIsNone(p.book)
        self.assertIsNone(self.rules[-1])

    def test_public_consent_is_venue_specific_and_repeated_on_reconnect(self):
        panel = self.panel
        self.confirm.return_value = QMessageBox.No
        for venue in ("MEXC", "NonKYC", "Biconomy"):
            panel.venue = venue
            panel.toggle.click()
            _, _, text, _, default = self.confirm.call_args.args
            self.assertEqual(default, QMessageBox.No)
            self.assertIn(venue, text)
            self.assertIn("only to this connection", text)
            self.assertEqual("Malaysia" in text, venue == "MEXC")
            self.assertEqual("V3 API approval" in text, venue == "Biconomy")
            self.assertFalse(panel.timer.isActive() or panel.stop)
        self.reader.assert_not_called()
        panel.venue = "MEXC"
        self.confirm.return_value = QMessageBox.Yes
        self.connect()
        panel.toggle.click()
        self.confirm.return_value = QMessageBox.No
        panel.toggle.click()
        self.reader.assert_called_once()
        self.assertEqual(self.confirm.call_count, 5)
        self.assertIsNone(panel.stop)

    def test_confirmation_cannot_follow_a_venue_change(self):
        def switch(*args):
            self.panel.venue = "NonKYC"
            return QMessageBox.Yes

        self.confirm.side_effect = switch
        self.panel.toggle.click()
        self.reader.assert_not_called()
        self.assertFalse(self.panel.timer.isActive())

    def test_instrument_rules_expire_on_a_missed_update(self):
        self.connect()
        self.advance(10.1)
        self.panel.tick()
        self.panel.thread.join(2)
        self.assertIn("Stale", self.panel.state.text())
        self.assertIsNone(self.rules[-1])

    def test_wrong_exchange_or_old_reply_cannot_set_sizing_rules(self):
        for bad in (replace(self.book, venue="NonKYC"), replace(self.book, at=self.book.at - 2100)):
            self.reader.side_effect = lambda venue, cancelled, on_rules, b=bad: b
            self.connect()
            self.assertIsNone(self.panel.book)
            self.assertFalse(self.panel.plot.isVisible() or any(self.rules))
            self.panel.disconnect_feed()

    def test_cancelled_read_cannot_repopulate_a_new_venue(self):
        p = self.panel
        pause, ready = Event(), Event()

        def late(venue, cancelled, on_rules):
            ready.set()
            pause.wait(2)
            return self.book

        self.reader.side_effect = late
        p.toggle.click()
        try:
            self.assertTrue(ready.wait(1))
            old = p.stop
            p.disconnect_feed()
            p.venue = "Biconomy"
            p.toggle.click()
            self.assertTrue(old.is_set())
            self.reader.assert_called_once()
        finally:
            pause.set()
        p.thread.join(2)
        self.assertTrue(p.output.empty())
        self.assertFalse(p.ticker.text() or p.plot.samples)
        p.hide()
        self.assertIsNone(p.stop)

    def test_refusal_stops_and_throttling_respects_retry_after(self):
        p = self.panel
        self.reader.side_effect = ReadError("sensitive detail", status=403)
        self.connect()
        self.assertNotIn("sensitive", p.state.text())
        self.assertFalse(p.timer.isActive())
        self.reader.side_effect = ReadError("wait", status=429, retry_after=59)
        self.connect()
        self.advance(30)
        p.tick()
        self.assertEqual(self.reader.call_count, 2)
        self.assertIn("retry", p.state.text())
        self.clock.time.return_value += 60
        p.tick()
        self.assertFalse(p.timer.isActive())
