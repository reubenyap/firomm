"""Exercise the real Qt widgets, worker, journal and files with socket use blocked."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QCheckBox, QLabel, QLineEdit, QPushButton

from firomm.key_dialog import KeyDialog
from firomm.mexc_dialog import AccountDialog
from firomm.model import EPOCH, TEMPLATES, Book, Table, Trade, View, preset
from firomm.ui import Window
from firomm.venues import RULES, demo, record
from firomm.worker import Worker


class DesktopTests(unittest.TestCase):
    def setUp(self):
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.socket = self.enterContext(patch("socket.socket", side_effect=PermissionError("Offline")))
        self.dns = self.enterContext(
            patch("socket.getaddrinfo", side_effect=PermissionError("Offline"))
        )
        self.app = QApplication.instance() or QApplication([])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        # Run after shutdown and deferred dialog deletion, before unpatching.
        self.addCleanup(self.check_guards)
        self.addCleanup(self.close_window)
        self.open_window()

    def check_guards(self):
        self.socket.assert_not_called()
        self.dns.assert_not_called()
        self.errors.assert_not_called()

    def open_window(self):
        self.worker = Worker(self.profile)
        self.window = Window(self.worker)
        self.worker.start()
        self.window.show()
        self.wait(lambda: self.window.view is not None)

    def close_window(self):
        self.window.close()
        self.worker.close()
        self.assertFalse(self.worker.is_alive())
        # processEvents() alone leaves closed dialogs queued for the next modal loop.
        self.window.deleteLater()
        self.app.sendPostedEvents(None, QEvent.DeferredDelete)

    def wait(self, condition):
        deadline = monotonic() + 6
        while monotonic() < deadline:
            self.app.processEvents()
            sleep(0.01)
            if condition():
                return
        self.fail(f"Timed out. {self.window.status.text()} {self.window.notice.text()}")

    def start(self, template):
        w = self.window
        if not w.setup.isVisible():
            w.configure.click()
        w.setup.templates[template].click()
        w.setup.next.click()
        w.setup.next.click()
        self.wait(lambda: w.setup.next.isEnabled())
        self.assertIn("30%", w.setup.preview.toPlainText())
        self.assertEqual(w.setup.next.text(), "Start")
        w.setup.next.click()
        self.wait(lambda: w.status.text() == "Running")
        self.assertEqual(w.view.config.template, template)
        self.assertFalse(w.setup.isVisible())

    def test_limits_and_preview(self):
        setup = self.window.setup
        self.assertTrue(setup.templates["Observe"].isChecked())
        for template in TEMPLATES:
            setup.templates[template].click()
            self.assertEqual(setup.read(), preset(template))
        setup.source.setCurrentIndex(1)
        setup.next.click()
        self.assertTrue(setup.error.isVisible())
        setup.file.setText(str(self.profile / "prices.jsonl"))
        self.assertIsNone(setup.read().max_qty)
        self.assertIsNone(setup.read().lower)
        self.assertIsNone(setup.read().upper)
        setup.fields["lower"].setText("0.42")
        setup.fields["upper"].setText("0.65")
        self.assertEqual((setup.read().lower, setup.read().upper), (Decimal(".42"), Decimal(".65")))
        setup.fields["max_qty"].setText("272.7272")
        self.assertEqual(setup.read().max_qty, Decimal("272.7272"))
        setup.fields["max_qty"].clear()
        setup.source.setCurrentIndex(0)
        setup.next.click()
        setup.fields["fee"].setText("NaN")
        setup.next.click()
        self.assertTrue(setup.error.isVisible())
        setup.fields["fee"].setText("0.20")
        setup.fields["basis"].clear()
        self.assertIsNone(setup.read().basis)
        setup.fields["lower"].setText("0.61")
        setup.next.click()
        self.wait(lambda: self.window.view.preview_config is not None)
        self.assertFalse(setup.next.isEnabled())
        self.assertFalse(self.window.view.valid)

    def test_repeated_preview_requires_new_reply(self):
        w = self.window
        setup = w.setup
        setup.next.click()
        setup.next.click()
        self.wait(setup.next.isEnabled)
        previous = w.view
        setup.back.click()
        setup.next.click()
        self.assertEqual(previous.preview_config, setup.draft)
        with patch.object(w, "worker") as delayed:
            delayed.poll.return_value = previous
            w.poll()
        self.assertFalse(setup.next.isEnabled())
        self.wait(setup.next.isEnabled)
        self.assertGreater(w.view.request_id, previous.request_id)

    def test_pending_start_ignores_a_queued_preview_until_its_own_reply(self):
        w = self.window
        setup = w.setup
        setup.next.click()
        setup.next.click()
        self.wait(setup.next.isEnabled)
        preview = w.view
        with patch.object(setup, "send") as send:
            setup.next.click()
            with patch.object(self.worker, "poll", return_value=preview):
                w.poll()
            self.assertFalse(setup.next.isEnabled())
            setup.next.click()
            send.assert_called_once()
            first = send.call_args.args[0]
        self.assertGreater(first.attempt_id, 0)
        # A rejected attempt permits retry with the original valid preview.
        self.worker.send(replace(first, request_id=first.request_id + 1))
        self.wait(setup.next.isEnabled)
        self.assertEqual(w.view.start_reply, first.attempt_id)
        setup.next.click()
        self.wait(lambda: w.view.status == "Running")
        self.assertGreater(w.view.start_reply, first.attempt_id)
        self.assertNotIn("Preview the current settings", w.notice.text())

    def test_saved_automatic_headroom_round_trips_without_rounding(self):
        setup = self.window.setup
        setup.fields["budget"].setText("1000.0000000000000001")
        original = setup.read()
        self.assertEqual(original.buy_budget, Decimal("50.000000000000000005"))
        setup.reset(original, saved=True)
        self.assertFalse(setup.advanced.isChecked())
        self.assertEqual(setup.read(), original)
        setup.fields["buy_budget"].setText("49")
        self.assertEqual(setup.read().buy_budget, 49)

    def test_scheduled_limits_and_protection(self):
        w = self.window
        setup = w.setup
        fields = setup.fields
        setup.templates["Liquidation"].click()
        setup.next.click()
        setup.advanced.click()
        self.assertTrue(fields["schedule_amount"].isVisible())
        self.assertEqual(fields["price_limit"].placeholderText(), "Lower price")
        self.assertFalse(fields["buy_budget"].isVisible())
        self.assertFalse(setup.ordinary.isVisible())
        for key in "target", "widths", "skew_bp", "deadband", "edge_bp", "adverse_bp", "latency_bp":
            self.assertFalse(fields[key].isVisible(), key)
        for key in "order_value", "fee", "gain_bp", "buffer", "max_qty", "low", "high":
            self.assertTrue(fields[key].isVisible(), key)
        fields["basis"].clear()
        setup.next.click()
        self.wait(lambda: w.view.preview_config == setup.draft)
        self.assertIn("basis", setup.preview.toPlainText())
        self.assertFalse(setup.next.isEnabled())
        setup.back.click()
        setup.back.click()
        setup.templates["Buyback"].click()
        setup.next.click()
        setup.advanced.click()
        self.assertTrue(fields["buy_budget"].isVisible())
        self.assertIn("USDT", fields["schedule_amount"].accessibleName())
        self.assertEqual(fields["price_limit"].placeholderText(), "Upper price")
        fields["schedule_amount"].setText("42.5")
        fields["duration_min"].setText("75")
        fields["price_limit"].setText(".53")
        fields["participation"].setText("3.5")
        draft = setup.read()
        self.assertEqual(draft.buy_budget, draft.schedule_amount)
        self.assertEqual(draft.schedule_amount, Decimal("42.5"))
        self.assertEqual(draft.duration_min, 75)
        self.assertEqual(draft.price_limit, Decimal(".53"))
        self.assertEqual(draft.participation, Decimal(".035"))
        self.assertFalse(draft.ordinary)
        setup.back.click()
        setup.templates["Protected range"].click()
        setup.next.click()
        setup.advanced.click()
        self.assertFalse(fields["schedule_amount"].isVisible())
        self.assertTrue(setup.ordinary.isVisible() and fields["widths"].isVisible())

    def test_scheduled_paper_sessions_do_not_allow_loss_exits(self):
        w = self.window
        for template, side in (("Liquidation", "sell"), ("Buyback", "buy")):
            with self.subTest(template=template):
                self.start(template)
                orders = w.sheets["Orders"].table.rows
                self.assertEqual([row[2:4] for row in orders], [("schedule", side)])
                w.pause.click()
                self.wait(lambda: w.view.status == "Paused")
                self.assertFalse(w.loss.isEnabled())
                self.assertFalse(w.hedge_panel.isVisible())
                w.stop.click()
                self.wait(lambda: w.view.status == "Stopped")

    def connect_market(self, venue="MEXC"):
        w = self.window
        market = self.enterContext(patch(f"firomm.{venue.lower()}_feed.MarketFeed"))
        w.feed_source.setCurrentText(venue)
        with patch.object(w, "confirm", return_value=True) as confirm:
            w.feed.click()
        prompt = confirm.call_args.args[0]
        self.assertIn(venue, prompt)
        self.assertEqual("Malaysia" in prompt, venue == "MEXC")
        self.wait(lambda: bool(w.view.live_status))
        self.assertEqual(w.view.live_venue, venue)
        self.assertFalse(w.feed_source.isEnabled())
        self.assertFalse(w.account.isEnabled())
        self.assertFalse(w.setup.next.isEnabled())
        self.assertFalse(w.sheets["Ladder"].rowCount())
        self.assertFalse(w.sheets["Scanner"].rowCount())
        self.assertEqual(w.cards[0][1].text(), "Unavailable")
        publish = market.call_args.args[0]
        publish(RULES[venue])
        book = Book(
            venue,
            ((Decimal(".799"), Decimal(5000)),),
            ((Decimal(".801"), Decimal(5000)),),
            int(monotonic() * 1000),
            seq=1,
        )
        publish(book)
        self.wait(lambda: w.view.live_ready)
        return publish, book

    def test_nonkyc_paper_session_uses_only_its_own_connection(self):
        w = self.window
        with patch("firomm.mexc_feed.MarketFeed") as mexc:
            self.connect_market("NonKYC")
            self.assertEqual(w.setup.source.currentText(), "Live NonKYC / paper")
            self.assertEqual(w.setup.venue.currentText(), "NonKYC")
            self.assertEqual(w.sheets["Venues"].item(0, 0).text(), "NonKYC")
            self.assertEqual(w.depth.venue, "NonKYC")
            self.assertIn("NonKYC", w.feed_status.text())
            self.assertTrue(w.account.isEnabled())
            with patch("firomm.ui.AccountDialog") as account:
                w.account.click()
                account.assert_called_once_with(w, self.profile, "NonKYC", feed_current=w.account_ready)
            w.setup.templates["Buyback"].click()
            w.setup.next.click()
            w.setup.next.click()
            self.wait(w.setup.next.isEnabled)
            self.assertIn("NonKYC", w.setup.preview.toPlainText())
            w.setup.next.click()
            self.wait(lambda: w.view.status == "Running")
            self.assertEqual(w.view.config.venue, "NonKYC")
            self.assertTrue(w.view.config.live and w.view.config.single)
            self.assertFalse(w.record.isEnabled())
            self.close_window()
            self.open_window()
            w = self.window
            self.assertEqual(w.view.status, "Paused")
            self.assertEqual(w.feed_source.currentText(), "NonKYC")
            self.assertFalse(w.feed_source.isEnabled() or w.resume.isEnabled())
            self.assertTrue(w.feed.isEnabled())
            self.assertFalse(w.view.live_status)
            mexc.assert_not_called()

    def test_compare_is_read_only_and_requires_both_venues(self):
        w = self.window
        mexc = self.enterContext(patch("firomm.mexc_feed.MarketFeed"))
        nonkyc = self.enterContext(patch("firomm.nonkyc_feed.MarketFeed"))
        w.feed_source.setCurrentText("Compare")
        with patch.object(w, "confirm", return_value=False) as confirm:
            w.feed.click()
            for text in ("NonKYC", "MEXC", "Malaysia", "compare these feeds"):
                self.assertIn(text, confirm.call_args.args[0])
        mexc.assert_not_called()
        nonkyc.assert_not_called()
        with patch.object(w, "confirm", return_value=True):
            w.feed.click()
        self.wait(lambda: w.view.live_venue == "Compare")
        scanner = w.sheets["Scanner"]
        self.assertIs(w.tabs.currentWidget(), scanner)
        self.assertFalse(w.setup.isVisible() or w.actions.isVisible())
        self.assertFalse(w.configure.isEnabled() or w.feed_source.isEnabled())
        self.assertFalse(scanner.rowCount())
        books = {b.venue: b for b in islice(demo(), 3)}
        books["NonKYC"] = replace(
            books["NonKYC"],
            bids=((Decimal(".5799"), Decimal(100)),),
            asks=((Decimal(".5801"), Decimal(100)),),
        )
        now = int(monotonic() * 1000)
        for source, venue in ((mexc, "MEXC"), (nonkyc, "NonKYC")):
            publish = source.call_args.args[0]
            publish(RULES[venue])
            publish(replace(books[venue], at=now))
        self.wait(lambda: w.view.live_ready)
        self.assertEqual(w.sheets["Venues"].rowCount(), 2)
        self.assertTrue(scanner.rowCount())
        self.assertEqual({row[0] for row in scanner.table.rows}, {"MEXC", "NonKYC"})
        self.assertEqual(scanner.table.headers[3:6], ("Signal", "Net USDT", "Net bp"))
        self.assertEqual({row[3] for row in scanner.table.rows}, {"Above", "Skip"})
        for i, row in enumerate(scanner.table.rows):
            self.assertEqual(scanner.item(i, 3).toolTip(), row[-1])
        self.assertFalse(w.sheets["Orders"].rowCount() or w.sheets["Fills"].rowCount())
        self.assertFalse(w.account.isEnabled() or w.keys.isEnabled())
        self.assertFalse(w.record.isEnabled() or w.export.isEnabled())
        live = w.view
        with patch.object(self.worker, "poll", return_value=live):
            with patch.object(w, "clock", return_value=live.live_deadline + 0.01):
                w.poll()
                self.assertFalse(w.view.live_ready or scanner.rowCount())
                self.assertFalse(w.sheets["Ladder"].rowCount())
                self.assertEqual(w.cards[0][1].text(), "Unavailable")
            w.poll()
            self.assertTrue(w.view.live_ready and scanner.rowCount())
        nonkyc.call_args.args[0]("No depth")
        self.wait(lambda: not w.view.live_ready)
        self.assertFalse(scanner.rowCount())
        w.feed.click()
        self.wait(lambda: not w.view.live_status)
        self.assertTrue(w.setup.isVisible() and w.feed_source.isEnabled())
        self.assertTrue(w.tabs.isTabVisible(w.tabs.indexOf(w.sheets["Orders"])))
        self.assertFalse(w.setup.read().live)

    def test_switching_live_venues_discards_the_previous_paper_setup(self):
        w = self.window
        self.connect_market()
        self.start("Protected range")
        w.stop.click()
        self.wait(lambda: w.view.status == "Stopped")
        w.feed.click()
        self.wait(lambda: not w.view.live_status)
        self.connect_market("NonKYC")
        self.assertFalse(w.sheets["Balances"].rowCount() or w.sheets["Orders"].rowCount())
        self.assertFalse(w.export.isEnabled())
        w.configure.click()
        self.assertEqual(w.setup.read().venue, "NonKYC")
        self.assertEqual(w.setup.read().template, "Observe")

    def test_live_paper_flow_with_moving_book_and_disconnect(self):
        w, setup = self.window, self.window.setup
        self.assertFalse(setup.source.model().item(2).isEnabled())
        with patch.object(w, "confirm", return_value=False), patch.object(self.worker, "send") as send:
            w.feed.click()
            send.assert_not_called()
        setup.venue.setCurrentText("NonKYC")
        setup.templates["Cross-venue lab"].click()
        setup.source.setCurrentIndex(1)
        setup.file.setText("prior.jsonl")
        publish, book = self.connect_market()
        self.assertTrue(w.account.isEnabled())
        self.assertEqual(w.sheets["Venues"].rowCount(), 1)
        self.assertEqual(w.sheets["Ladder"].rowCount(), 2)
        self.assertIn("0.799", w.feed_status.text())
        self.assertEqual(setup.source.currentText(), "Live MEXC / paper")
        self.assertFalse(setup.venue.isEnabled())
        self.assertFalse(setup.templates["Cross-venue lab"].isEnabled())
        self.assertTrue(setup.templates["Observe"].isChecked())
        setup.templates["Protected range"].click()
        draft = setup.read()
        self.assertTrue(draft.live and draft.single)
        self.assertFalse(draft.replay or draft.cross)
        self.assertEqual(draft.venue, "MEXC")
        self.assertEqual(draft.inventory, Decimal(125))
        self.assertEqual(draft.basis, book.mid)
        self.assertIsNone(draft.lower)
        self.assertIsNone(draft.upper)
        self.assertIsNone(draft.max_qty)
        setup.next.click()
        setup.next.click()
        self.wait(setup.next.isEnabled)
        preview = setup.preview.toPlainText()
        self.assertIn("30 seconds", preview)
        self.assertIn("No real orders", preview)
        moved = replace(
            book, bids=((Decimal(".7992"), Decimal(5000)),), at=int(monotonic() * 1000), seq=2
        )
        publish(moved)
        self.wait(lambda: w.view.live_book and w.view.live_book.seq == 2)
        self.assertEqual(setup.preview.toPlainText(), preview)
        setup.next.click()
        self.wait(lambda: w.view.status == "Running")
        self.assertEqual(w.view.mode, "PAPER")
        self.assertTrue(w.view.config.live)
        self.assertFalse(w.view.at_end or w.record.isEnabled())
        self.assertEqual(w.view.config.lower, Decimal(".72"))
        self.assertEqual(w.view.config.max_qty, Decimal("187.5"))
        self.assertFalse(w.sheets["Scanner"].rowCount())
        w.feed.click()
        self.wait(lambda: w.view.status == "Paused" and not w.view.live_status)
        self.assertFalse(w.record.isEnabled() or w.resume.isEnabled() or w.loss.isEnabled())
        self.assertFalse(w.sheets["Ladder"].rowCount())
        self.assertFalse(any(row[-1] == "Proposed" for row in w.sheets["Candidates"].table.rows))
        self.assertFalse(w.account.isEnabled())
        self.assertEqual(w.cards[0][1].text(), "Unpriced")
        w.stop.click()
        self.wait(lambda: w.view.status == "Stopped")
        self.assertFalse(w.review.isEnabled())
        self.start("Observe")
        self.assertFalse(w.view.config.live or w.feed.isEnabled())

    def test_stopped_live_loss_can_only_be_acknowledged_once(self):
        w = self.window
        publish, book = self.connect_market("NonKYC")
        self.start("Protected range")
        peak = dict(w.view.metrics)["Peak / loss limit"]
        publish(
            replace(
                book,
                bids=((Decimal(".699"), Decimal(5000)),),
                asks=((Decimal(".701"), Decimal(5000)),),
                at=int(monotonic() * 1000),
                seq=book.seq + 1,
            )
        )
        self.wait(lambda: w.view.status == "Hard stop")
        w.stop.click()
        self.wait(lambda: w.view.status == "Stopped")
        self.assertTrue(w.review.isEnabled())
        with patch.object(w, "confirm", return_value=True) as confirm:
            w.review.click()
            self.assertIn("unpriced", confirm.call_args.args[0])
        self.wait(lambda: not w.review.isEnabled())
        self.assertEqual(w.view.status, "Stopped")
        self.assertEqual(dict(w.view.metrics)["Peak / loss limit"], peak)
        self.assertNotIn("Review required", w.notice.text())
        self.assertTrue(w.configure.isEnabled())

    def test_review_requires_the_same_visible_portfolio(self):
        w = self.window
        books = list(islice(demo(), 3))
        crash = [
            replace(
                book,
                seq=book.seq + 1,
                at=book.at + 1000,
                bids=((Decimal(".449"), Decimal(5000)),),
                asks=((Decimal(".451"), Decimal(5000)),),
            )
            for book in books
        ]
        path = self.profile / "loss.jsonl"
        record(path, books + crash, permitted=True)
        w.setup.source.setCurrentIndex(1)
        w.setup.file.setText(str(path))
        w.setup.permission.setChecked(True)
        self.start("Observe")
        self.wait(lambda: w.view.status == "Stopped")
        previous = w.view
        self.assertTrue(w.review.isEnabled())

        def change_session(prompt):
            w.view = replace(previous, session=previous.session + 1)
            return True

        with patch.object(w, "confirm", change_session), patch.object(self.worker, "send") as send:
            w.review.click()
            send.assert_not_called()
        w.view = previous
        self.connect_market("NonKYC")
        self.assertFalse(w.sheets["Balances"].rowCount())
        self.assertFalse(w.view.review_prompt or w.review.isEnabled())
        w.feed.click()
        self.wait(lambda: not w.view.live_status)
        self.assertEqual(w.view.review_prompt, previous.review_prompt)
        self.assertTrue(w.review.isEnabled() and w.sheets["Balances"].rowCount())

    def test_live_schedule_defaults_and_stale_book(self):
        w = self.window
        setup = w.setup
        publish, book = self.connect_market()
        higher = replace(
            book,
            seq=2,
            bids=((Decimal("1.999"), Decimal(5000)),),
            asks=((Decimal("2.001"), Decimal(5000)),),
            at=int(monotonic() * 1000),
        )
        publish(higher)
        self.wait(lambda: w.view.live_book and w.view.live_book.seq == 2)
        setup.templates["Liquidation"].click()
        sale = setup.read()
        self.assertEqual(sale.inventory, 50)
        self.assertEqual(sale.schedule_amount, sale.inventory)
        self.assertEqual(sale.basis, higher.mid)
        setup.templates["Buyback"].click()
        setup.next.click()
        setup.fields["schedule_amount"].setText("30")
        draft = setup.read()
        self.assertEqual(draft.inventory, 0)
        self.assertTrue(draft.live and draft.single)
        publish("Stale market")
        self.wait(lambda: not w.view.live_ready)
        self.assertFalse(setup.next.isEnabled())
        with self.assertRaisesRegex(ValueError, "fresh"):
            setup.read()
        publish(RULES["MEXC"])
        publish(replace(book, seq=3, at=int(monotonic() * 1000)))
        self.wait(lambda: w.view.live_ready)
        self.assertEqual(setup.read(), draft)

    def test_live_preview_expires_and_account_closes_on_emergency(self):
        w = self.window
        publish, book = self.connect_market()
        w.setup.next.click()
        w.setup.next.click()
        self.wait(w.setup.next.isEnabled)
        publish("Stale market")
        self.wait(lambda: not w.view.live_ready)
        self.assertFalse(w.setup.next.isEnabled() or w.account.isEnabled())
        self.assertIn("expired", w.setup.preview.toPlainText())
        self.assertFalse(w.sheets["Ladder"].rowCount())
        publish(RULES["MEXC"])
        publish(replace(book, at=int(monotonic() * 1000)))
        self.wait(lambda: w.view.live_ready)
        self.assertFalse(w.setup.next.isEnabled())

        def emergency():
            dialog = self.app.activeModalWidget()
            try:
                self.assertIsInstance(dialog, AccountDialog)
                QTest.keyClick(dialog.phrase, Qt.Key_F12)
                self.assertTrue(dialog.cancelled.is_set())
            finally:
                dialog.reject()

        QTimer.singleShot(0, emergency)
        w.account.click()
        self.wait(lambda: w.view.status == "Stopped" and not w.view.live_status)
        self.assertFalse(w.account.isEnabled())
        with patch.object(w, "confirm", return_value=False) as confirm:
            w.feed.click()
        confirm.assert_called_once()

    def test_account_closes_on_stale_or_disconnected_feed(self):
        w = self.window
        offline = w.view
        self.connect_market()

        def lose_connection(update):
            dialog = self.app.activeModalWidget()
            try:
                with patch.object(w, "worker") as updates:
                    updates.poll.return_value = update
                    w.poll()
                    self.assertTrue(dialog.cancelled.is_set())
            finally:
                dialog.reject()

        live = w.view
        stale = replace(live, live_ready=False, live_book=None)
        reconnected = replace(live, live_generation=live.live_generation + 1)
        for update in (stale, offline, reconnected):
            self.assertTrue(w.account.isEnabled())
            QTimer.singleShot(0, lambda current=update: lose_connection(current))
            w.account.click()
            self.assertEqual(w.account.isEnabled(), update.live_ready)
            with patch.object(w, "worker") as updates:
                updates.poll.return_value = live
                w.poll()

    def test_prices_expire_on_the_ui_while_the_worker_is_blocked(self):
        w = self.window
        self.connect_market()
        self.start("Protected range")
        started, release = Event(), Event()

        def slow_export(*args):
            started.set()
            release.wait(10)

        with (
            patch("firomm.worker.export", side_effect=slow_export),
            patch.object(w, "save_path", return_value=str(self.profile / "fills.csv")),
        ):
            try:
                w.export.click()
                self.wait(started.is_set)
                self.assertTrue(w.account_ready())
                dialog = w.account_dialog = AccountDialog(
                    w, self.profile, "MEXC", feed_current=w.account_ready
                )
                dialog.show()
                with patch.object(w, "clock", return_value=w.view.live_deadline + 0.01):
                    with patch("firomm.ui.AccountDialog") as account:
                        w.read_account()
                        account.assert_not_called()
                    self.wait(lambda: not w.view.live_ready)
                    self.assertTrue(dialog.cancelled.is_set())
                    self.assertFalse(
                        w.account.isEnabled() or w.loss.isEnabled() or w.resume.isEnabled()
                    )
                    self.assertFalse(w.sheets["Ladder"].rowCount() or w.depth.isVisible())
                    self.assertFalse(w.sheets["Venues"].rowCount())
                    self.assertIn("expired", w.feed_status.text())
                    self.assertNotEqual(w.status.text(), "Running")
                    self.assertTrue(w.stop.isEnabled() and w.emergency.isEnabled())
            finally:
                w.account_dialog = None
                release.set()

    def test_access_note_updates_with_unchanged_venue(self):
        sheet = self.window.sheets["Venues"]
        table = sheet.table
        first, *others = table.rows
        rows = (first[:-1] + ("Updated access note",), *others)
        sheet.display(Table("Venues", table.headers, rows))
        self.assertEqual(sheet.item(0, 0).toolTip(), "Updated access note")

    def test_engine_failure_clears_stale_market_data(self):
        w = self.window
        self.assertEqual(w.sheets["Venues"].rowCount(), 3)
        with patch.object(w, "worker") as failed:
            failed.poll.return_value = View("REPLAY", "Error", False, w.view.config, (), (), "Halted")
            w.poll()
            self.assertEqual(w.mode.text(), "REPLAY")
            self.assertEqual(w.cards[0][1].text(), "Unavailable")
            self.assertEqual(w.sheets["Venues"].rowCount(), 0)
            self.assertFalse(w.depth.isVisible())
            self.assertFalse(w.emergency.isEnabled())
            self.assertFalse(w.keys.isEnabled())
            w.emergency_stop()
            failed.send.assert_not_called()

    def test_local_key_storage_is_separate_from_paper_session(self):
        w = self.window
        self.start("Observe")
        recording = self.profile / "book.jsonl"
        export = self.profile / "export.csv"
        with (
            patch.object(w, "save_path", return_value=str(recording)),
            patch.object(w, "confirm", return_value=True),
        ):
            w.record.click()
        self.wait(lambda: w.view.recording)
        phrase, key, secret = (os.urandom(24).hex() for _ in range(3))

        def create_entry():
            dialog = self.app.activeModalWidget()
            try:
                self.assertIsInstance(dialog, KeyDialog)
                self.assertTrue(dialog.creating)
                dialog.phrase.setText(phrase)
                dialog.confirm.setText(phrase)
                dialog.unlock.click()
                self.assertTrue(dialog.vault.unlocked)
                self.assertFalse(dialog.phrase.text() or dialog.confirm.text())
                dialog.key.setText(key)
                dialog.secret.setText(secret)
                dialog.save.click()
                self.assertFalse(dialog.vault.unlocked)
                self.assertFalse(dialog.key.text() or dialog.secret.text())
                self.assertFalse(dialog.creating)
            finally:
                dialog.reject()

        def reopen_entry():
            dialog = self.app.activeModalWidget()
            try:
                dialog.phrase.setText(phrase)
                dialog.unlock.click()
                self.assertTrue(dialog.key.text() == key and dialog.secret.text() == secret)
                QTest.keyClick(dialog.key, Qt.Key_F12)
                self.assertFalse(dialog.vault.unlocked)
                self.assertFalse(dialog.key.text() or dialog.secret.text())
            finally:
                dialog.reject()

        for action in (create_entry, reopen_entry):
            QTimer.singleShot(0, action)
            w.keys.click()
            self.errors.assert_not_called()
        self.wait(lambda: w.status.text() == "Stopped")
        with patch.object(w, "save_path", return_value=str(export)):
            w.export.click()
        self.wait(lambda: export.exists() and export.stat().st_size)
        self.assertTrue((self.profile / "keys.firovault").exists())
        self.assertTrue(recording.stat().st_size)
        for path in self.profile.iterdir():
            data = path.read_bytes()
            for text in (key, secret, phrase):
                self.assertFalse(text.encode() in data, path.name)
                self.assertFalse(text in repr(w.view))

    def test_new_vault_confirmation_accepts_canonically_equivalent_text(self):
        w = self.window
        dialog = KeyDialog(w, self.profile, w.view.config.venue, w.view.mode)
        self.addCleanup(dialog.close)
        dialog.show()
        prefix = os.urandom(24).hex()
        dialog.phrase.setText(prefix + "e\u0301")
        dialog.confirm.setText(prefix + "\u00e9")
        dialog.unlock.click()
        self.assertTrue(dialog.vault.unlocked)
        self.assertFalse(dialog.phrase.text() or dialog.confirm.text())

    def test_minimized_vault_returns_to_unlock_and_displays_save_warnings(self):
        w = self.window
        d = KeyDialog(w, self.profile, w.view.config.venue, w.view.mode)
        self.addCleanup(d.close)
        d.show()
        phrase = os.urandom(24).hex()
        save = d.vault.save

        def saved_with_warning(*args):
            save(*args)
            return "Temporary file remains."

        for creating in (True, False):
            with self.subTest(creating=creating):
                d.phrase.setText(phrase)
                if creating:
                    d.confirm.setText(phrase)
                d.unlock.click()
                self.assertTrue(d.vault.unlocked)
                d.key.setText(os.urandom(24).hex())
                d.showMinimized()
                self.wait(lambda: not d.vault.unlocked)
                d.showNormal()
                self.wait(d.phrase.isVisible)
                self.assertFalse(d.save.isEnabled())
                self.assertFalse(d.save.isVisible() or d.key.text() or d.timeout.isActive())
                self.assertEqual(d.creating, creating)
                if creating:
                    d.phrase.setText(phrase)
                    d.confirm.setText(phrase)
                    d.unlock.click()
                    d.key.setText(os.urandom(24).hex())
                    with patch.object(d.vault, "save", side_effect=saved_with_warning):
                        d.save.click()
                    self.assertIn("saved encrypted", d.status.text())
                    self.assertIn("Temporary file remains.", d.status.text())
                    self.assertFalse(d.vault.unlocked)

    def test_locked_dialog_masks_and_requires_confirmation(self):
        w = self.window
        dialog = KeyDialog(w, self.profile, w.view.config.venue, w.view.mode)
        self.addCleanup(dialog.close)
        dialog.show()
        phrase = os.urandom(24).hex()
        dialog.phrase.setText(phrase)
        dialog.unlock.click()
        self.assertFalse(dialog.vault.unlocked)
        dialog.phrase.setText(phrase)
        dialog.confirm.setText(phrase)
        dialog.unlock.click()
        dialog.key.setText(os.urandom(24).hex())
        dialog.save.click()
        saved = dialog.vault.path.read_bytes()
        dialog.phrase.setText(phrase)
        dialog.unlock.click()
        for field in (dialog.phrase, dialog.confirm, dialog.key, dialog.secret):
            self.assertEqual(field.echoMode(), QLineEdit.Password)
        QTest.mousePress(dialog.show_values, Qt.LeftButton)
        self.assertEqual(dialog.key.echoMode(), QLineEdit.Normal)
        self.assertFalse(dialog.key.isEnabled())
        QTest.mouseRelease(dialog.show_values, Qt.LeftButton)
        self.assertEqual(dialog.key.echoMode(), QLineEdit.Password)
        dialog.mask(False)
        QApplication.sendEvent(dialog, QEvent(QEvent.WindowDeactivate))
        self.assertEqual(dialog.secret.echoMode(), QLineEdit.Password)
        dialog.remove.click()
        dialog.key.setText(os.urandom(24).hex())
        dialog.save.click()
        self.assertEqual(dialog.vault.path.read_bytes(), saved)
        self.assertTrue(dialog.timeout.isActive())
        self.assertEqual(dialog.timeout.interval(), 60_000)
        dialog.timeout.start(10)
        self.wait(lambda: not dialog.vault.unlocked)
        self.assertFalse(dialog.key.text())
        dialog.phrase.setText(phrase)
        dialog.unlock.click()
        dialog.authorize.setChecked(True)
        dialog.remove.click()
        self.assertFalse(dialog.vault.path.exists())
        self.assertFalse(dialog.vault.unlocked)

    def test_restored_sessions_show_actions_and_accept_shortcuts_without_setup(self):
        def reopen(status):
            self.close_window()
            self.open_window()
            w = self.window
            self.assertEqual(w.view.status, status)
            self.assertFalse(w.setup.isVisible())
            self.assertTrue(w.actions.isVisible())
            for action in (w.configure, w.pause, w.resume, w.stop, w.review, w.loss):
                self.assertTrue(action.isVisible(), action.text())
                center = action.mapTo(w, action.rect().center())
                self.assertIs(w.childAt(center), action)
            return w

        self.start("Protected range")
        self.window.pause.click()
        self.wait(lambda: self.window.view.status == "Paused")
        w = reopen("Paused")
        self.wait(lambda: "Reconciling" not in w.notice.text())
        QTest.keyClick(w, Qt.Key_R, Qt.ControlModifier)
        self.wait(lambda: w.view.status in ("Suspended", "Running"))
        QTest.keyClick(w, Qt.Key_P, Qt.ControlModifier)
        self.wait(lambda: w.view.status == "Paused")
        QTest.keyClick(w, Qt.Key_K, Qt.ControlModifier)
        self.wait(lambda: w.view.status == "Stopped")
        w = reopen("Stopped")
        QTest.keyClick(w, Qt.Key_N, Qt.ControlModifier)
        self.wait(w.setup.isVisible)
        self.assertFalse(w.actions.isVisible())

    def test_offline_lifecycle(self):
        w = self.window
        self.assertEqual(w.mode.text(), "PAPER")
        self.assertTrue(w.setup.isVisible())
        self.assertFalse(w.record.isEnabled())
        self.assertEqual(w.sheets["Venues"].rowCount(), 3)
        self.start("Protected range")
        self.wait(lambda: w.sheets["Fills"].rowCount() > 0)
        w.pause.click()
        self.wait(lambda: w.status.text() == "Paused" and "Reconciling" not in w.notice.text())
        self.assertTrue(w.resume.isEnabled())
        w.resume.click()
        self.wait(lambda: w.status.text() == "Running")
        w.stop.click()
        self.wait(lambda: w.status.text() == "Stopped")
        self.close_window()
        self.open_window()
        w = self.window
        self.assertEqual(w.status.text(), "Stopped")
        self.assertFalse(w.setup.isVisible())
        self.assertTrue(w.configure.isVisible())
        w.configure.click()
        w.setup.fields["budget"].setText("2000")
        limits = w.setup.read()
        self.assertEqual(limits.max_qty, w.view.config.max_qty)
        self.assertEqual(limits.buy_budget, w.view.config.buy_budget)
        w.setup.back.click()
        path = self.profile / "fills.csv"
        with patch("firomm.ui.choose_file", return_value=str(path)) as choose:
            w.export.click()
        choose.assert_called_once_with(w, "Export redacted paper fills", "csv", save=True)
        self.wait(lambda: "Saved fills" in w.notice.text())
        contents = path.read_text(encoding="utf8").splitlines()
        self.assertEqual(contents[0], "at,venue,side,price,qty,fee,currency,partial")
        self.assertGreater(len(contents), 1)
        self.start("Two-sided range")
        QTest.keyClick(w, Qt.Key_F12)
        self.wait(lambda: w.status.text() == "Stopped")
        self.assertNotIn("Reconciling", w.notice.text())

    def test_local_record_replay(self):
        w = self.window
        path = self.profile / "book.jsonl"
        self.start("Observe")
        self.assertIn("Estimated orders", w.candidates_heading.text())
        with (
            patch.object(w, "save_path", return_value=str(path)),
            patch.object(w, "confirm", return_value=True),
        ):
            w.record.click()
            self.wait(lambda: w.view.recording)
        recording_start = w.view.now
        self.wait(lambda: w.view.now > recording_start + 1200)
        w.record.click()
        self.wait(lambda: not w.view.recording)
        self.assertFalse(w.sheets["Fills"].rowCount())
        w.stop.click()
        self.wait(lambda: w.status.text() == "Stopped")
        w.configure.click()
        w.setup.source.setCurrentIndex(1)
        w.setup.file.setText(str(path))
        w.setup.permission.setChecked(True)
        self.start("Observe")
        self.assertEqual(w.mode.text(), "REPLAY")
        self.wait(lambda: w.view.at_end)
        self.assertFalse(w.resume.isEnabled())
        self.assertFalse(w.loss.isEnabled())
        self.assertFalse(w.record.isEnabled())
        w.emergency.click()
        self.wait(lambda: w.status.text() == "Stopped")

    def start_replay(self, template, books, updates):
        path = self.profile / "decisions.jsonl"
        later = [replace(b, seq=b.seq + 1 + i, at=b.at + i * 1000) for i in range(1, 7) for b in books]
        record(path, books + updates + later, permitted=True)
        setup = self.window.setup
        setup.source.setCurrentIndex(1)
        setup.file.setText(str(path))
        setup.permission.setChecked(True)
        self.start(template)

    def test_running_buy_hold_after_three_executions(self):
        w = self.window
        sells = [
            Trade("MEXC", "sell", Decimal(".54"), Decimal(1), EPOCH + dt) for dt in (300, 500, 700)
        ]
        self.start_replay("Two-sided range", list(islice(demo(), 3)), sells)
        self.wait(lambda: w.view.buy_hold)
        self.assertEqual(w.sheets["Fills"].rowCount(), 3)
        self.assertEqual(w.view.status, "Running")
        self.assertIn("buys held", w.status.text())
        w.pause.click()
        self.wait(lambda: w.view.status == "Paused" and "Reconciling" not in w.notice.text())
        with patch.object(w, "confirm", return_value=True):
            w.review.click()
        self.wait(lambda: not w.view.buy_hold)
        self.assertEqual(w.view.status, "Paused")

    def start_mismatch(self):
        # The demo's first profitable route loses its sell bid between arrivals.
        books = [b for b in islice(demo(), 100) if isinstance(b, Book) and b.at == EPOCH + 20000]
        sell = next(b for b in books if b.venue == "Biconomy")
        bids = tuple((p - Decimal(".002"), q) for p, q in sell.bids)
        moved = replace(sell, bids=bids, at=sell.at + 200, seq=sell.seq + 1)
        self.start_replay("Cross-venue lab", books, [moved])
        self.wait(lambda: self.window.view.hedge_waiting)

    def test_hedge_shows_rejection_and_accepts_a_corrected_sale(self):
        w = self.window
        self.start_mismatch()
        self.assertTrue(w.hedge_panel.isVisible())
        self.assertFalse(w.resume.isEnabled() or w.loss.isEnabled())
        self.assertTrue(w.stop.isVisible() and w.stop.isEnabled() and w.hedge.isEnabled())
        self.assertIn(f"{w.view.hedge_remaining_ms / 1000:.3f}", w.hedge_time.text())
        now = w.view.now
        QTest.qWait(350)
        self.assertEqual(w.view.now, now)

        def enter(price):
            dialog = self.app.activeModalWidget()
            try:
                qty, limit, loss = dialog.findChildren(QLineEdit)
                submit = next(b for b in dialog.findChildren(QPushButton) if b.objectName() == "danger")
                qty.setText("50")
                limit.setText(price)
                loss.setText("0")
                self.assertFalse(submit.isEnabled())
                dialog.findChild(QCheckBox).click()
                submit.click()
                self.assertTrue(dialog.isVisible())
                self.assertTrue(any("positive" in x.text() for x in dialog.findChildren(QLabel)))
                self.assertEqual(qty.text(), "50")
                loss.setText("2")
                submit.click()
                self.assertFalse(dialog.isVisible())
            finally:
                dialog.reject()

        QTimer.singleShot(0, lambda: enter(".40"))
        w.hedge.click()
        self.wait(lambda: "Loss exit rejected" in w.notice.text())
        self.assertIn("outside", w.notice.text())
        self.assertEqual(w.view.now, now)
        self.assertTrue(w.view.hedge_waiting)
        QTimer.singleShot(0, lambda: enter(".54"))
        w.hedge.click()
        self.wait(lambda: w.sheets["Fills"].rowCount() == 2)
        self.assertFalse(w.hedge_panel.isVisible())
        self.assertEqual(w.view.status, "Paused")

    def test_holding_resumes_only_the_market_clock(self):
        w = self.window
        self.start_mismatch()
        now = w.view.now
        w.hold.click()
        self.wait(lambda: not w.view.hedge_waiting and w.view.now > now)
        self.assertFalse(w.hedge_panel.isVisible())
        self.assertFalse(w.resume.isEnabled() or w.loss.isEnabled())
        self.assertEqual(w.view.status, "Paused")
        self.assertEqual(w.sheets["Fills"].rowCount(), 1)
