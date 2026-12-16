"""Exercise the real trading UI and journal against in-process exchange doubles."""

import os
import unittest
from contextlib import closing
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QMessageBox, QScrollArea

from firomm import trade_dialog
from firomm.execution import Market, Report, Ticket, TradingError, new_id, pending, reserve
from firomm.model import Command, Config, Rules, View
from firomm.store import Store
from firomm.trade_dialog import TradeDialog
from firomm.ui import STYLE, Window
from firomm.vault import Entry, Vault, trading_slot
from firomm.worker import Worker
from tests.test_vault import sample


class HeartbeatTests(unittest.TestCase):
    def test_refresh_checks_the_previous_beat_before_replacing_it(self):
        with patch.object(trade_dialog, "time") as clock:
            clock.monotonic.side_effect = [10, 12, 14, 17]
            clock.time.side_effect = [100, 102, 104, 107]
            control = trade_dialog._Control(Event())
            self.assertFalse(control.is_set(heartbeat=True))
            self.assertFalse(control.is_set(heartbeat=True))
            self.assertTrue(control.is_set(heartbeat=True))
            self.assertTrue(control.abort.is_set())


class TradeDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.phrase = sample()
        self.entries = {venue: Entry(sample(), sample()) for venue in ("MEXC", "NonKYC")}
        vault = Vault(self.profile)
        vault.unlock(self.phrase, create=True)
        for venue, entry in self.entries.items():
            vault.save(venue, Entry(sample(), sample()))
            vault.save(trading_slot(venue), entry)
        vault.lock()
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.socket = self.enterContext(patch("socket.socket", side_effect=PermissionError))
        self.dns = self.enterContext(patch("socket.getaddrinfo", side_effect=PermissionError))
        self.addCleanup(self.check_guards)
        self.clients = {venue: Mock() for venue in self.entries}
        for factory in self.clients.values():
            client = factory.return_value
            client.preflight.return_value = Market(
                Rules(D("0.01"), D("0.1"), D(1), D(1)),
                D(1),
                D("1.02"),
                D(500),
                D(500),
                D(50),
                D(100),
                D("0.001"),
            )
            client.submit.return_value = client.query.return_value = Report("123", D(0), False, "Open")
            client.cancel.return_value = Report("123", D(0), True, "Canceled")
        self.enterContext(patch.dict(trade_dialog.CLIENTS, self.clients))
        self.enterContext(patch.object(trade_dialog, "INTERVAL", 0))

    def check_guards(self):
        self.socket.assert_not_called()
        self.dns.assert_not_called()
        self.errors.assert_not_called()

    def wait(self, condition):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            sleep(0.01)
        self.fail("Timed out waiting for real trading UI with fake exchange")

    def dialog(self, venue="MEXC"):
        d = TradeDialog(None, self.profile, venue, Event())
        d.setStyleSheet(STYLE)
        self.addCleanup(self.close_dialog, d)
        d.show()
        self.app.processEvents()
        return d

    def close_dialog(self, d):
        if d.control:
            d.halt()
            self.wait(lambda: d.control is None)
        d.close()

    def configure(self, d, mode="Limit buy"):
        d.mode.setCurrentText(mode)
        self.assertEqual(d.mode.currentText(), mode)
        for name, value in {
            "total": "10",
            "limit": "1.01",
            "fee_pct": "0.2",
            "minutes": "1",
            "clip": "5",
            "participation": "5",
            "lower": "0.8",
            "upper": "1.2",
            "width": "100",
        }.items():
            if d.fields[name].isVisible():
                d.fields[name].setText(value)

    def unlock(self, d, action):
        self.assertTrue(action.isVisible() and action.isEnabled())
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        action.click()
        self.assertFalse(d.phrase.text())

    def preview(self, d, mode="Limit buy"):
        self.configure(d, mode)
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertIn(mode, d.status.text())
        self.assertFalse(d.form.isEnabled() or d.phrase.isEnabled() or d.permission.isEnabled())
        self.assertTrue(d.confirm.isVisible() and d.stop.isVisible())
        self.clients[d.venue].return_value.submit.assert_not_called()
        self.assertEqual(self.clients[d.venue].call_args.args[0], self.entries[d.venue])

    def test_no_consent_or_missing_trading_key_cannot_use_read_only_key(self):
        d = self.dialog()
        self.configure(d)
        d.phrase.setText(self.phrase)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertFalse(d.phrase.text() or d.start.isVisible())
        vault = Vault(self.profile)
        vault.unlock(self.phrase)
        vault.remove(trading_slot("MEXC"))
        vault.lock()
        self.unlock(d, d.preview)
        self.assertIn("MEXC trading", d.status.text())
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_arm_requires_exact_venue_and_executes_only_the_previewed_plan(self):
        for venue, other, side in (("MEXC", "NonKYC", "buy"), ("NonKYC", "MEXC", "sell")):
            with self.subTest(venue=venue):
                d = self.dialog(venue)
                self.preview(d, "Limit " + side)
                client = self.clients[venue].return_value
                d.confirm.setText("TRADE " + other)
                d.start.click()
                self.assertFalse(d.control.confirm.is_set())
                d.fields["total"].setText("30")
                d.confirm.setText("TRADE " + venue)
                d.start.click()
                self.wait(lambda client=client: client.submit.called)
                self.assertFalse(d.start.isVisible() or d.confirm.text())
                order = client.submit.call_args.args[0]
                self.assertEqual((order.venue, order.side, order.qty), (venue, side, D(10)))
                self.assertEqual(pending(self.profile), order)
                d.stop.click()
                self.wait(lambda d=d: d.control is None)
                client.submit.assert_called_once()
                client.cancel.assert_called_once_with(order)
                self.assertIsNone(pending(self.profile))
                self.assertFalse(d.permission.isChecked())
                d.close()

    def test_strategy_controls_and_stale_preview_cannot_send(self):
        d = self.dialog("NonKYC")
        for mode in ("Buyback", "Two-sided range", "Liquidation"):
            self.configure(d, mode)
            total = d.fields["total"]
            title = "Total FIRO per side" if mode == "Two-sided range" else "Total FIRO"
            self.assertEqual(total.accessibleName(), title)
            self.assertEqual(d.form.layout().labelForField(total).text(), title)
            self.assertTrue(d.fields["clip"].isVisible())
            self.assertEqual(d.fields["limit"].isVisible(), mode != "Two-sided range")
            self.assertEqual(d.fields["lower"].isVisible(), mode == "Two-sided range")
            self.assertEqual(d.read_plan().mode, mode)
        self.preview(d, "Two-sided range")
        d.control.beat -= 4
        d.confirm.setText("TRADE NonKYC")
        d.start.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.confirm.text() or d.start.isVisible())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_passphrase_timeout_and_close_disarm_preview(self):
        d = self.dialog()
        QTest.keyClicks(d.phrase, self.phrase)
        self.assertTrue(d.timeout.isActive())
        self.assertEqual(d.timeout.interval(), 60_000)
        d.timeout.start(5)
        self.wait(lambda: not d.phrase.text())
        self.preview(d, "Liquidation")
        d.confirm.setText("TRADE MEXC")
        self.assertFalse(d.close_button.isEnabled())
        d.close()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.confirm.text() or d.phrase.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()
        d.close()
        self.assertFalse(d.isVisible() or d.log.toPlainText() or d.status.text())

    def test_unconfirmed_preview_expires_even_with_a_healthy_ui(self):
        d = self.dialog()
        self.preview(d)
        with (
            patch.object(d.control, "is_set", return_value=False),
            patch.object(trade_dialog, "time", monotonic=lambda: monotonic() + 61),
        ):
            self.wait(lambda: d.control is None)
        self.assertIn("expired", d.status.text())
        self.assertFalse(d.start.isVisible() or d.permission.isChecked())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_recovery_requires_new_unlock_for_each_check_and_cancel(self):
        order = Ticket("NonKYC", "sell", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["NonKYC"].key)
        d = self.dialog("NonKYC")
        self.assertFalse(d.preview.isVisible() or d.start.isVisible())
        self.assertIn(order.client_id, d.log.toPlainText())
        self.assertTrue(d.query.isVisible() and d.cancel.isVisible())
        self.clients["NonKYC"].assert_not_called()
        self.unlock(d, d.query)
        self.wait(lambda: d.control is None)
        client = self.clients["NonKYC"].return_value
        client.query.assert_called_once_with(order)
        self.assertEqual(pending(self.profile), order)
        d.cancel.click()
        client.cancel.assert_not_called()
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        client.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        self.assertFalse(d.preview.isVisible() or d.start.isVisible())
        client.submit.assert_not_called()
        self.clients["MEXC"].assert_not_called()

    def test_external_verification_needs_exact_id_and_confirmation(self):
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        d = self.dialog()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No) as warning:
            d.confirm.setText("CLOSED " + new_id())
            d.external.click()
            warning.assert_not_called()
            d.confirm.setText("CLOSED " + order.client_id)
            d.external.click()
            self.assertEqual(pending(self.profile), order)
            warning.return_value = QMessageBox.Yes
            self.unlock(d, d.external)
        self.assertIsNone(pending(self.profile))
        self.clients["MEXC"].assert_not_called()

    def test_cannot_rearm_after_profile_lock_loss(self):
        d = self.dialog()
        self.preview(d)
        d.invalidate()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.isVisible())
        d.begin("preview")
        self.assertIsNone(d.control)
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_failed_journal_can_retry_and_recovers_the_actual_venue(self):
        worker = Mock(profile=self.profile)
        worker.poll.return_value = View("PAPER", "Stopped", False, Config(), (), ())
        w = Window(worker)
        self.addCleanup(w.close)
        with (
            patch("firomm.ui.pending", side_effect=TradingError),
            patch.object(QMessageBox, "warning") as warning,
        ):
            w.poll()
        warning.assert_not_called()
        self.assertIn("Verify both exchanges", w.notice.text())
        self.assertTrue(w.real.isEnabled())
        self.assertEqual(w.real.text(), "Check real orders")
        ticket = Ticket("NonKYC", "buy", D(1), D(3), new_id())
        reserve(self.profile, ticket, self.entries["NonKYC"].key)
        w.real.click()
        self.assertEqual(w.real_dialog.venue, "NonKYC")
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertFalse(w.notice.text())

    def test_failed_profile_start_warns_before_any_order_recovery(self):
        worker = Mock(profile=self.profile)
        worker.poll.return_value = View("PAPER", "Error", False, Config(), (), (), "Profile busy.")
        w = Window(worker)
        self.addCleanup(w.close)
        w.poll()
        self.assertFalse(w.real.isEnabled())
        self.assertIn("Check the exchange", w.notice.text())
        self.assertIn("Profile busy", w.notice.text())

    def open_desk(self):
        worker = Worker(self.profile)
        w = Window(worker)
        self.addCleanup(worker.close)
        self.addCleanup(w.close)
        worker.start()
        w.resize(1024, 768)
        w.show()
        self.wait(lambda: w.view is not None)
        self.assertIn("Firo Market Maker", w.windowTitle())
        self.assertTrue(w.real_dialog.isVisible())
        self.assertFalse(w.paper_page.isVisible())
        return w

    def test_worker_failure_disarms_before_qt_polls_and_retains_profile_until_close(self):
        w = self.open_desk()
        d = w.real_dialog
        self.preview(d)
        d.confirm.setText("TRADE MEXC")
        with patch.object(w.worker, "handle", side_effect=RuntimeError("disk error")):
            w.worker.send(Command("pause"))
            self.assertTrue(w.worker.failed.wait(3))
        # Do not pump Qt until after trying to arm and acquire the same profile.
        d.start.click()
        self.assertFalse(d.control.confirm.is_set())
        with self.assertRaisesRegex(RuntimeError, "Profile busy"):
            Store(self.profile)
        self.wait(lambda: w.view.status == "Error" and w.real_dialog is None)
        self.clients["MEXC"].return_value.submit.assert_not_called()
        w.close()
        w.worker.close()
        with closing(Store(self.profile)):
            self.assertIsNone(pending(self.profile))

    def test_real_is_default_and_venue_change_clears_the_draft_and_consent(self):
        w = self.open_desk()
        d = w.real_dialog
        self.assertEqual(d.venue, "MEXC")
        self.assertTrue(d.preview.isVisible() and d.keys.isEnabled())
        self.assertFalse(d.start.isVisible() or d.control)
        self.assertFalse(d.permission.isChecked() or d.phrase.text())
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        QTest.keyClick(d.phrase, Qt.Key_F12)
        self.assertFalse(d.phrase.text() or d.permission.isChecked())
        self.configure(d, "Buyback")
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual(d.venue, "NonKYC")
        self.assertIn("NonKYC trading", d.details.text())
        self.assertIn("NonKYC limits", d.hint.text())
        self.assertFalse(d.permission.isChecked() or d.phrase.text())
        self.assertFalse(any(f.text() for f in d.fields.values()))

        def check_key_slot():
            dialog = self.app.activeModalWidget()
            try:
                self.assertEqual(dialog.venue.currentText(), "NonKYC trading")
            finally:
                dialog.reject()

        QTimer.singleShot(0, check_key_slot)
        d.keys.click()
        for client in self.clients.values():
            client.assert_not_called()
        self.preview(d, "Buyback")
        self.assertFalse(d.exchange.isEnabled() or d.keys.isEnabled())
        d.halt()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.exchange.isEnabled() and d.keys.isEnabled())
        d.close_button.click()
        self.assertIsNone(w.real_dialog)
        self.assertEqual(w.windowTitle(), "Firo Market Maker   /   Paper trading")
        self.assertTrue(w.setup.next.isVisible())
        self.assertTrue(w.real.isVisible())
        w.real.click()
        self.assertEqual(w.real_dialog.venue, "NonKYC")
        self.assertFalse(w.real_dialog.permission.isChecked())

    def test_startup_pins_unresolved_venue_without_contacting_it(self):
        order = Ticket("NonKYC", "buy", D(1), D(3), new_id())
        reserve(self.profile, order, self.entries["NonKYC"].key)
        w = self.open_desk()
        d = w.real_dialog
        self.assertEqual(d.venue, "NonKYC")
        self.assertEqual(d.exchange.currentText(), "NonKYC")
        self.assertTrue(d.query.isVisible() and d.keys.isEnabled())
        self.assertFalse(d.exchange.isEnabled() or d.preview.isVisible())
        self.assertEqual(pending(self.profile), order)
        d.phrase.setText(self.phrase)
        w.showMinimized()
        self.wait(w.isMinimized)
        w.showNormal()
        self.wait(d.isVisible)
        self.assertFalse(d.phrase.text())
        self.assertIn(order.client_id, d.log.toPlainText())
        self.assertIn("Unresolved", d.status.text())
        for client in self.clients.values():
            client.assert_not_called()

    def test_switch_back_from_paper_and_f12_cancels_the_order(self):
        w = self.open_desk()
        w.real_dialog.close_button.click()
        w.feed_source.setCurrentText("Compare")
        self.assertFalse(w.real.isEnabled())
        w.feed_source.setCurrentText("MEXC")
        w.real.click()
        d = w.real_dialog
        self.assertTrue(d.isVisible())
        client = self.clients["MEXC"].return_value
        self.preview(d, "Buyback")
        self.assertLessEqual(d.width(), 1024)
        self.assertLessEqual(d.height(), 768)
        self.assertEqual(d.findChild(QScrollArea).horizontalScrollBar().maximum(), 0)
        self.assertTrue(d.rect().contains(d.stop.geometry()))
        d.confirm.setText("TRADE MEXC")
        d.start.click()
        self.wait(lambda: client.submit.called)
        w.showMinimized()
        self.wait(w.isMinimized)
        self.assertFalse(d.control.abort.is_set())
        w.showNormal()
        self.wait(d.stop.isVisible)
        client.cancel.assert_not_called()
        QTest.keyClick(d.stop, Qt.Key_F12)
        self.wait(lambda: d.control is None)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertIsNone(pending(self.profile))
