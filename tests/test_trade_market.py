"""Public prices require venue consent and never need credentials or a trading callback."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QFontMetrics
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox

from firomm import trade_market
from firomm.execution import Fill, Report, Ticket, new_id
from firomm.live_limits import Exposure
from firomm.model import Book
from firomm.reads import ReadError
from firomm.trade_dashboard import TradeDashboard
from firomm.trade_presets import preferences, save_preferences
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
        self.edits = []
        panel.prices_edited.connect(self.edits.append)
        self.feed_rules = BOOK.rules
        self.clock = self.enterContext(patch.object(trade_market, "time"))
        # At this start, (now + 5.1) * 1000 falls just below 105132 ms.
        # Timestamp each snapshot from the same clock the panel reads.
        self.now = 100.032
        self.advance(0)
        self.book = Book(
            "MEXC", ((D("0.5"), D(3)), (D("0.48"), D(9))), ((D("0.52"), D(6)),), self.book_time()
        )
        self.reader = self.enterContext(patch.object(trade_market, "read_depth", side_effect=self.read))
        self.confirm = self.enterContext(
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes)
        )

    def advance(self, delta):
        self.clock.monotonic.return_value = self.now + delta
        self.clock.time.return_value = 1234567 + self.now + delta

    def book_time(self):
        return int(self.clock.monotonic() * 1000)

    def read(self, venue, cancelled, on_rules):
        on_rules(self.feed_rules)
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
        self.assertIn("Bid 0.58", dash.quote_map.accessibleName())
        self.assertEqual(list(checked.plot.samples), [(b.at / 1000, b.mid) for b in books])
        self.assertEqual(checked.plot.levels, (books[-1].bids, books[-1].asks))
        self.reader.assert_not_called()

    def test_limit_markers_survive_depth_cutoff_and_trend_switch_until_closure(self):
        checked = trade_market.CheckedMarket()
        self.addCleanup(checked.close)
        book = replace(self.book, bids=tuple((D("0.50") - i * D(".01"), D(3)) for i in range(6)))
        buy = Ticket("MEXC", "buy", D(".45"), D(500), new_id())
        sell = Ticket("MEXC", "sell", D(".52"), D(500), new_id())
        checked.show_orders(MANUAL, book, (buy, sell))
        self.app.processEvents()
        plot = checked.plot
        self.assertEqual(plot.levels, (book.bids[:5], book.asks))
        self.assertIn("external levels", checked.legend.text())
        self.assertIn("Your buy 0.45 USDT", plot.accessibleName())
        self.assertIn("Your sell 0.52 USDT", plot.accessibleName())
        for index in (0, 1, 2, 3):
            checked.view.setCurrentIndex(index)
            with patch.object(plot, "_draw", wraps=plot._draw) as draw:
                plot.grab()
            labels = [call.args[4] for call in draw.call_args_list]
            self.assertTrue(any(text.startswith("Your buy") for text in labels))
            self.assertTrue(any(text.startswith("Your sell") for text in labels))
            self.assertIn("6", labels)  # External size only, even at the same price.
        checked.show_orders(MANUAL, book, ())
        self.assertFalse(plot.markers)
        self.assertNotIn("Your buy", plot.accessibleName())
        self.assertEqual(list(plot.samples), [(book.at / 1000, book.mid)])
        self.reader.assert_not_called()

    def test_trend_uses_one_price_scale_for_both_limits_inside_the_history(self):
        checked = trade_market.CheckedMarket()
        self.addCleanup(checked.close)
        buy = Ticket("MEXC", "buy", D(".50"), D(5), new_id())
        sell = Ticket("MEXC", "sell", D(".52"), D(5), new_id())
        checked.show_orders(MANUAL, price_book(".48", ".50"), ())
        checked.show_orders(MANUAL, price_book(".52", ".54", at=22000), (buy, sell))
        checked.view.setCurrentIndex(1)
        self.app.processEvents()
        plot = checked.plot
        with patch.object(plot, "_draw", wraps=plot._draw) as draw:
            plot.grab()
        labels = {call.args[4]: call.args[2] for call in draw.call_args_list}
        # Both limits are a quarter of the range from their respective ends.
        self.assertAlmostEqual(
            labels["Your buy  0.5"] - 3 + labels["Your sell  0.52"] + 20, plot._chart_height + 1
        )

    def test_performance_uses_first_reservation_and_excludes_open_partial_fills(self):
        dash = TradeDashboard()
        self.addCleanup(dash.close)
        plan = replace(MANUAL, mode="Buyback", clip=D(3), participation=D(5))
        book = price_book("0.55", "0.56")
        account = replace(BOOK, bid=D("0.55"), ask=D("0.56"))
        risk = Exposure(0, plan.limits, D(155), D(100), D(100), D(0), (), account.fee)
        waiting = SessionUpdate(0, 1, account, risk, D(0), D(0), (), book=book)
        dash.running(plan, waiting)
        # A transfer before the first slice changes the opening balance to 130.
        ticket = Ticket("MEXC", "buy", D(".55"), D(3), new_id())
        reserved = replace(
            waiting,
            market=replace(account, usdt=D(75), total_usdt=D(75)),
            exposure=replace(risk, opening=D(130), usdt=D(75), orders=(ticket,)),
            active=(ticket,),
            active_reports=(None,),
        )
        dash.running(plan, reserved)
        self.assertEqual([t.value.text() for t in dash.results], ["0", "—", "—"])
        reserved = replace(reserved, active_reports=(Report("buy", D(0), False, "Open"),))
        dash.running(plan, reserved)
        self.assertIn("to loss stop 10 USDT", dash.metrics[2].note.text())
        dash.running(plan, replace(reserved, bought=D(1)))
        self.assertIn("order closure", dash.breakdown.text())
        self.assertFalse(dash.results[0].isHidden())
        self.assertEqual([t.value.text() for t in dash.results], ["0", "—", "—"])
        self.assertIn("Settlement pending", dash.performance_heading.text())
        fill = Fill("a", 1, D(".55"), D(1), D(".55"), D(".001"), "USDT", True)
        settled = replace(reserved, active=(), active_reports=(), bought=D(1))
        dash.running(plan, replace(settled, settled=(("buy", fill),)))
        dash.running(plan, settled)
        volume, holding, change = dash.results
        self.assertEqual((volume.value.text(), holding.value.text()), ("0.55", "-0.001"))
        self.assertEqual(change.value.text(), "-0.001")
        dash.running(plan, replace(settled, bought=D(2)))
        self.assertEqual(change.value.text(), "—")
        self.assertEqual(holding.value.text(), "—")
        self.assertEqual(volume.value.text(), "0.55")
        self.assertIn("Estimates paused", dash.breakdown.text())
        self.reader.assert_not_called()

    def test_explicit_connection_ages_and_disconnect_erases_prices(self):
        p = self.panel
        self.reader.assert_not_called()
        self.assertEqual(p.toggle.text(), "Connect prices")
        self.assertIn("No API key", p.state.text())
        p.set_draft("Two-sided range", {})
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
        self.assertIn("refresh in 3s", p.state.text())
        self.assertNotIn("retry", p.state.text())
        self.assertIn("Chart paused", p.hint.text())
        self.assertIn("manually", p.hint.text())
        self.assertFalse(p.presets[2].isEnabled())
        self.assertEqual(self.rules[-1], BOOK.rules)
        self.reader.assert_called_once()
        self.advance(5.1)
        self.book = replace(self.book, at=self.book_time())
        p.tick()
        p.thread.join(2)
        p.tick()
        self.assertEqual(len(p.plot.samples), 2)
        self.assertIn("Live", p.state.text())
        self.assertNotIn("paused", p.hint.text())
        self.assertTrue(p.presets[2].isEnabled())
        self.assertFalse(p.grab().isNull())
        p.toggle.click()
        self.assertFalse(p.timer.isActive() or p.ticker.text() or p.plot.samples)
        self.assertIsNone(p.book)
        self.assertIsNone(self.rules[-1])

    def test_long_prices_keep_their_full_text_and_click_targets_across_resizes(self):
        p = self.panel
        bid, ask = D("123456789012.123456789012"), D("123456789013.123456789012")
        qty = D("987654321012.123456789012")
        self.feed_rules = replace(BOOK.rules, tick=D("0.000000000001"))
        self.book = replace(self.book, bids=((bid, qty),), asks=((ask, qty),))
        p.set_draft("Two-sided range", {})
        self.connect()
        plot = p.plot
        for width in (360, 1024, 510):
            p.resize(width, 560)
            self.app.processEvents()
            with patch.object(plot, "_draw", wraps=plot._draw) as draw:
                p.grab()
            # Text and click positions share a layout. A full-precision price
            # must be entirely visible even when quantity needs a second line.
            metrics = QFontMetrics(plot._font)
            labels = [call.args[4] for call in draw.call_args_list]
            self.assertIn("Bid", labels)
            self.assertIn("Ask", labels)
            self.assertTrue(any(str(qty) in text for text in labels))
            for call in draw.call_args_list:
                _, left, top, space, text, *_ = call.args
                self.assertGreaterEqual(space, metrics.horizontalAdvance(text), text)
                self.assertGreaterEqual(left, 0)
                self.assertLessEqual(left + space, plot.width())
                self.assertLess(top, plot.height())
            for side, price in enumerate((bid, ask)):
                self.assertIn(str(price), labels)
                pos = plot._price_rect(side, 0).center().toPoint()
                QTest.mouseClick(plot, Qt.LeftButton, pos=pos)
                self.assertEqual(self.edits.pop(), {("lower", "upper")[side]: str(price)})
                amount_pos = QPoint(plot.width() - 4, pos.y() + (20 if plot._wrap_qty else 0))
                QTest.mouseClick(plot, Qt.LeftButton, pos=amount_pos)
                self.assertFalse(self.edits)

    def test_only_public_price_cells_request_draft_edits(self):
        p = self.panel
        self.connect()
        self.app.processEvents()
        bid = p.plot._price_rect(0, 1).center().toPoint()
        ask = p.plot._price_rect(1, 0).center().toPoint()
        for mode in ("Limit buy", "Limit sell", "Buyback", "Liquidation"):
            p.set_draft(mode, {"limit": "0.49"})
            self.assertIn("Draft Limit 0.49", p.plot.accessibleName())
            self.assertTrue(p.recenter.isHidden())
            QTest.mouseClick(p.plot, Qt.LeftButton, pos=bid)
            QTest.mouseClick(p.plot, Qt.LeftButton, pos=ask)
            QTest.mouseClick(p.plot, Qt.RightButton, pos=bid)
            QTest.mouseClick(p.plot, Qt.LeftButton, pos=QPoint(p.plot.width() - 5, bid.y()))
            self.assertEqual(self.edits, [{"limit": "0.48"}, {"limit": "0.52"}])
            self.edits.clear()
        p.set_draft("Two-sided range", {"lower": "bad", "upper": ""})
        self.assertFalse(p.plot.draft)
        QTest.mouseClick(p.plot, Qt.LeftButton, pos=bid)
        QTest.mouseClick(p.plot, Qt.LeftButton, pos=ask)
        self.assertEqual(self.edits, [{"lower": "0.48"}, {"upper": "0.52"}])
        p.set_draft("Two-sided range", {"upper": "0.47"})
        QTest.mouseClick(p.plot, Qt.LeftButton, pos=bid)
        self.assertEqual(len(self.edits), 2)  # Cannot cross the ceiling.
        self.reader.assert_called_once()

    def test_quick_ranges_round_outward_and_recenter_preserves_width(self):
        p = self.panel
        p.resize(440, 325)
        p.set_draft("Two-sided range", {})
        self.feed_rules = replace(BOOK.rules, tick=D(".005"))
        self.connect()
        self.app.processEvents()
        self.assertLessEqual(p.minimumSizeHint().width(), 440)
        self.assertTrue(p.recenter.isVisible())
        self.assertFalse(p.recenter.isEnabled())
        for pct, low, high in ((2, "0.495", "0.525"), (5, "0.48", "0.54"), (10, "0.455", "0.565")):
            p.presets[pct].click()
            self.assertEqual(self.edits.pop(), {"lower": low, "upper": high})
        p.set_draft("Two-sided range", {"lower": "0.44", "upper": "0.51"})
        p.recenter.click()
        self.assertEqual(self.edits, [{"lower": "0.475", "upper": "0.545"}])
        self.assertIn("Draft Floor 0.44", p.plot.accessibleName())
        self.reader.assert_called_once()

    def test_range_drag_previews_locally_and_commits_once_on_release(self):
        p = self.panel
        p.set_draft("Two-sided range", {"lower": "0.48", "upper": "0.54"})
        self.connect()
        plot = p.plot
        self.assertFalse(p.grab().isNull())
        for key, x, dy in (("lower", 5, -10), ("upper", int(plot.width() * 0.48) - 20, 10)):
            pos = QPoint(x, round(plot.handles[key]))
            end = pos + QPoint(0, dy)
            QTest.mousePress(plot, Qt.LeftButton, pos=pos)
            QTest.mouseMove(plot, end)
            self.assertFalse(self.edits)
            trial = plot.trial[key]
            self.assertTrue(D(".48") < trial < D(".54"))
            self.assertEqual(trial % BOOK.rules.tick, 0)
            QTest.mouseRelease(plot, Qt.LeftButton, pos=end)
            self.assertEqual(self.edits.pop(), {key: trade_market.number(trial)})
            self.assertFalse(plot.trial)
            plot.grab()

    def test_stale_switch_or_disconnected_feed_cannot_complete_a_gesture(self):
        p = self.panel
        p.set_draft("Two-sided range", {"lower": "0.48", "upper": "0.54"})
        self.connect()
        p.grab()
        bid = p.plot._price_rect(0, 0).center().toPoint()
        QTest.mousePress(p.plot, Qt.LeftButton, pos=bid)
        p.set_draft("Limit buy", {})
        QTest.mouseRelease(p.plot, Qt.LeftButton, pos=bid)
        p.set_draft("Two-sided range", {"lower": "0.48", "upper": "0.54"})
        p.grab()
        pos = QPoint(5, round(p.plot.handles["lower"]))
        QTest.mousePress(p.plot, Qt.LeftButton, pos=pos)
        self.advance(2.1)  # The price expired between UI ticks.
        QTest.mouseRelease(p.plot, Qt.LeftButton, pos=pos - QPoint(0, 10))
        p.presets[5].click()
        p.recenter.click()
        QTest.mouseClick(p.plot, Qt.LeftButton, pos=bid)
        p.tick()
        self.assertFalse(p.presets[5].isEnabled())
        self.advance(5.1)
        self.book = replace(self.book, at=self.book_time())
        p.tick()
        p.thread.join(2)
        p.tick()
        self.assertTrue(p.presets[5].isEnabled())
        self.clock.time.return_value += 60
        p.presets[5].click()
        self.advance(5.1)
        p.venue = "NonKYC"
        p.recenter.click()
        p.venue = "MEXC"
        QTest.mousePress(p.plot, Qt.LeftButton, pos=bid)
        p.disconnect_feed()
        QTest.mouseRelease(p.plot, Qt.LeftButton, pos=bid)
        self.assertFalse(self.edits or p.tools.isVisible() or p.plot.accessibleName())

    def test_prices_without_a_verified_tick_are_read_only(self):
        self.feed_rules = None
        p = self.panel
        p.set_draft("Two-sided range", {})
        self.connect()
        self.assertTrue(p.plot.isVisible())
        self.assertFalse(p.presets[5].isEnabled())
        self.assertIn("Tick size unavailable", p.hint.text())
        QTest.mouseClick(p.plot, Qt.LeftButton, pos=p.plot._price_rect(1, 0).center().toPoint())
        self.assertFalse(self.edits)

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

    def test_auto_prices_require_separate_consent_and_remember_only_that_venue(self):
        profile = Path(self.enterContext(TemporaryDirectory()))

        def open_panel(venue):
            panel = trade_market.MarketPanel(profile)
            self.addCleanup(panel.close)
            panel.venue = venue
            panel.show()
            self.app.processEvents()
            return panel

        p = open_panel("NonKYC")
        self.reader.assert_not_called()
        self.confirm.return_value = QMessageBox.No
        p.auto_connect.click()
        _, _, question, _, default = self.confirm.call_args.args
        self.assertEqual(default, QMessageBox.No)
        self.assertIn("NonKYC", question)
        self.assertIn("startup", question)
        self.assertNotIn("only to this connection", question)
        self.assertFalse(p.auto_connect.isChecked() or p.stop)
        self.assertNotIn("auto_prices", preferences(profile))
        self.reader.assert_not_called()
        self.confirm.return_value = QMessageBox.Yes
        p.auto_connect.click()
        p.thread.join(2)
        self.assertEqual(preferences(profile)["auto_prices"], ["NonKYC"])
        p.hide()
        self.assertFalse(p.timer.isActive())
        self.assertFalse(open_panel("MEXC").auto_connect.isChecked())
        self.reader.assert_called_once()
        restored = open_panel("NonKYC")
        restored.thread.join(2)
        self.assertTrue(restored.auto_connect.isChecked() and restored.timer.isActive())
        self.assertEqual([call.args[0] for call in self.reader.call_args_list], ["NonKYC"] * 2)
        self.assertEqual(self.confirm.call_count, 2)
        restored.toggle.click()
        self.assertFalse(restored.auto_connect.isChecked() or restored.stop)
        self.assertNotIn("auto_prices", preferences(profile))
        self.assertFalse(open_panel("NonKYC").timer.isActive())

    def test_auto_feed_resumes_after_setup_check_but_never_after_explicit_stop(self):
        p = self.panel
        p.auto_connect.click()
        p.thread.join(2)
        p.hide()
        p.resume_feed()
        self.assertFalse(p.timer.isActive())
        p.show()
        p.thread.join(2)
        self.assertTrue(p.timer.isActive())
        self.assertEqual(self.reader.call_count, 2)
        p.pause_feed()
        p.hide()
        p.show()
        p.resume_feed()
        self.assertFalse(p.timer.isActive())
        self.assertEqual(self.reader.call_count, 2)
        self.connect()
        self.assertEqual(self.reader.call_count, 3)
        self.confirm.assert_called_once()
        p.auto_connect.click()
        p.hide()
        p.show()
        self.assertFalse(p.auto_connect.isChecked() or p.stop)

    def test_auto_feed_waits_out_cooldown_and_disables_on_refusal(self):
        p = self.panel
        self.reader.side_effect = ReadError("wait", status=429, retry_after=59)
        p.auto_connect.click()
        p.thread.join(2)
        p.tick()
        p.hide()
        self.advance(30)
        p.show()
        self.reader.assert_called_once()
        self.assertIn("retry in 29s", p.state.text())
        self.reader.side_effect = ReadError("sensitive detail", status=403)
        self.advance(60)
        p.tick()
        p.thread.join(2)
        p.tick()
        self.assertFalse(p.stop or p.auto_connect.isChecked())
        p.hide()
        p.show()
        self.assertEqual(self.reader.call_count, 2)
        self.assertNotIn("sensitive", p.state.text())

    def test_auto_feed_declines_changed_venue_and_pauses_on_clock_shift(self):
        p = self.panel
        self.confirm.side_effect = lambda *_: setattr(p, "venue", "Biconomy") or QMessageBox.Yes
        p.auto_connect.click()
        self.assertFalse(p.auto_connect.isChecked() or p.auto_venues or p.stop)
        self.reader.assert_not_called()
        self.confirm.side_effect = None
        p.auto_connect.click()
        p.thread.join(2)
        self.clock.time.return_value += 60
        p.tick()
        p.resume_feed()
        self.assertFalse(p.timer.isActive())
        self.reader.assert_called_once()

    def test_automatic_price_request_never_follows_a_changed_venue(self):
        p = self.panel
        p.auto_connect.click()
        p.thread.join(2)
        p.venue = "NonKYC"
        self.advance(5.1)
        p.tick()
        self.assertFalse(p.timer.isActive() or p.book)
        self.reader.assert_called_once()

    def test_unread_prices_are_discarded_but_a_late_refusal_prevents_auto_reconnect(self):
        p = self.panel
        p.auto_connect.click()
        p.thread.join(2)
        # A setup check interrupts the price view between the worker and GUI ticks.
        p.hide()
        self.reader.side_effect = ReadError("refused", status=451)
        p.show()
        p.thread.join(2)
        self.assertIsNone(p.book)
        self.assertFalse(p.plot.samples or any(self.rules))
        p.hide()
        p.show()
        self.assertFalse(p.auto_connect.isChecked() or p.stop)
        self.assertEqual(self.reader.call_count, 2)

    def test_opt_out_stops_even_if_the_setting_cannot_be_saved(self):
        p = self.panel
        p.profile = Path(self.enterContext(TemporaryDirectory()))
        p.auto_connect.click()
        p.thread.join(2)
        with patch.object(trade_market, "save_price_preference", return_value=False):
            p.toggle.click()
        self.assertTrue(p.save_warning.isVisible())
        p.hide()
        p.show()
        self.assertFalse(p.stop or p.auto_connect.isChecked())
        self.reader.assert_called_once()

    def test_refusal_survives_panel_destruction_and_an_older_display_save(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        self.book = replace(self.book, venue="NonKYC")
        self.reader.side_effect = ReadError("refused", status=451)
        p = trade_market.MarketPanel(profile)
        p.venue = "NonKYC"
        p.show()
        self.app.processEvents()
        p.auto_connect.click()
        p.thread.join(2)
        self.assertEqual(p.output.qsize(), 1)
        # A desk switch can save a GUI snapshot before the queued refusal is seen.
        old_prefs = {"auto_prices": ["NonKYC"], "chart": 2}
        self.assertTrue(save_preferences(profile, old_prefs))
        p.close()
        p.deleteLater()
        self.assertNotIn("auto_prices", preferences(profile))
        again = trade_market.MarketPanel(profile, prefs=old_prefs)
        self.addCleanup(again.close)
        again.venue = "NonKYC"
        again.show()
        self.app.processEvents()
        self.assertFalse(again.auto_connect.isChecked() or again.stop)
        self.reader.assert_called_once()
        # The operator can explicitly confirm a later authorized connection.
        self.reader.side_effect = self.read
        again.auto_connect.click()
        again.thread.join(2)
        again.tick()
        self.assertTrue(again.auto_connect.isChecked() and again.book)
        self.assertEqual(preferences(profile)["auto_prices"], ["NonKYC"])
        self.assertEqual(self.confirm.call_count, 2)

    def test_inflight_refusal_retires_auto_connect_after_its_panel_is_deleted(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        ready, release = Event(), Event()

        def refused(venue, cancelled, on_rules):
            ready.set()
            release.wait(2)
            raise ReadError("refused", status=403)

        self.reader.side_effect = refused
        p = trade_market.MarketPanel(profile)
        p.venue = "NonKYC"
        p.show()
        self.app.processEvents()
        p.auto_connect.click()
        worker = p.thread
        try:
            self.assertTrue(ready.wait(1))
            p.close()
            p.deleteLater()
            self.app.processEvents()
        finally:
            release.set()
            worker.join(2)
        self.assertNotIn("auto_prices", preferences(profile))
        again = trade_market.MarketPanel(profile)
        self.addCleanup(again.close)
        again.venue = "NonKYC"
        again.show()
        self.app.processEvents()
        self.assertFalse(again.auto_connect.isChecked() or again.stop)
        self.reader.assert_called_once()

    def test_supplied_preferences_are_used_without_a_second_disk_read(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        with patch.object(trade_market, "preferences", side_effect=AssertionError):
            panel = trade_market.MarketPanel(profile, prefs={"auto_prices": ["NonKYC"]})
        self.addCleanup(panel.close)
        self.assertEqual(panel.auto_venues, {"NonKYC"})

    def test_new_confirmation_retires_the_processed_refusal_on_the_same_panel(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        p = trade_market.MarketPanel(profile)
        self.addCleanup(p.close)
        p.venue = "NonKYC"
        p.show()
        self.app.processEvents()
        self.book = replace(self.book, venue="NonKYC")
        self.reader.side_effect = ReadError("refused", status=403)
        p.auto_connect.click()
        p.thread.join(2)
        p.tick()
        self.assertFalse(p.auto_connect.isChecked() or p.stop)
        self.reader.side_effect = self.read
        p.auto_connect.click()
        p.thread.join(2)
        p.tick()
        self.assertTrue(p.auto_connect.isChecked() and p.book)
        self.assertEqual(self.reader.call_count, 2)
        self.assertEqual(self.confirm.call_count, 2)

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
        self.assertIn("retry in 29s", p.state.text())
        self.assertNotIn("refresh in", p.state.text())
        self.clock.time.return_value += 60
        p.tick()
        self.assertFalse(p.timer.isActive())
