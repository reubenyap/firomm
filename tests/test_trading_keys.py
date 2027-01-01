"""Real trading keys stay separate from the read-only account entries."""

import os
import unittest
from decimal import Decimal
from pathlib import Path
from queue import Queue
from tempfile import TemporaryDirectory
from threading import Event, current_thread
from time import monotonic, sleep
from unittest.mock import ANY, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QLineEdit

from firomm.execution import Report, Ticket, TradingError, new_id, reconcile, reserve
from firomm.key_dialog import KeyDialog
from firomm.mexc_dialog import AccountDialog
from firomm.model import TRADING_VENUES
from firomm.reads import ReadError
from firomm.vault import Entry, Vault, VaultError, trading_slot
from tests import delete_widgets
from tests.test_vault import sample


class TradingKeyTests(unittest.TestCase):
    def setUp(self):
        self.addCleanup(delete_widgets)
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.phrase = sample()
        self.vault = Vault(self.profile)
        self.vault.unlock(self.phrase, create=True)

    def editor(self, slot, mode="PAPER"):
        self.app = QApplication.instance() or QApplication([])
        self.check = self.enterContext(patch("firomm.key_dialog.check_key", return_value=None))
        self.vault.lock()
        dialog = KeyDialog(None, self.profile, slot, mode)
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.phrase.setText(self.phrase)
        if dialog.creating:
            dialog.confirm.setText(self.phrase)
        dialog.unlock.click()
        self.assertTrue(dialog.vault.unlocked)
        self.assertEqual(dialog.venue.currentData(), slot)
        self.check.assert_not_called()
        return dialog

    def wait(self, condition):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            sleep(0.01)
        self.fail("Timed out waiting for the offline key check")

    def test_existing_entries_are_never_promoted_or_reused(self):
        read = Entry(sample(), sample())
        self.vault.save("MEXC", read)
        self.vault.unlock(self.phrase)
        self.assertIsNone(self.vault.get(trading_slot("MEXC")))
        original = self.vault.path.read_bytes()
        for key in (Entry(read.key, sample()), Entry(sample())):
            with self.assertRaises(VaultError):
                self.vault.save(trading_slot("MEXC"), key)
            self.assertEqual(self.vault.path.read_bytes(), original)
        with self.assertRaises(VaultError):
            trading_slot("Unsupported")
        with self.assertRaises(VaultError):
            self.vault.save("Unsupported trading", read)

        trading = {venue: Entry(sample(), sample()) for venue in TRADING_VENUES}
        for venue, entry in trading.items():
            self.vault.save(trading_slot(venue), entry)
            with self.assertRaises(VaultError):
                self.vault.save(venue, Entry(entry.key))
        self.vault.unlock(self.phrase)
        self.assertEqual(self.vault.get("MEXC"), read)
        self.assertIsNone(self.vault.get("NonKYC"))
        self.assertIsNone(self.vault.get("Biconomy"))
        for venue, entry in trading.items():
            self.assertEqual(self.vault.get(trading_slot(venue)), entry)
            for value in (entry.key, entry.secret, trading_slot(venue)):
                self.assertFalse(value.encode() in self.vault.path.read_bytes())

    def test_restoring_minimized_editor_requires_a_fresh_unlock(self):
        self.vault.save("MEXC trading", Entry(sample(), sample()))
        dialog = self.editor("MEXC trading", "REAL")
        self.assertTrue(dialog.key.text() and dialog.secret.text())
        dialog.authorize.setChecked(True)
        dialog.showMinimized()
        self.app.processEvents()
        dialog.showNormal()
        self.app.processEvents()
        self.assertFalse(dialog.vault.unlocked or dialog.key.text() or dialog.secret.text())
        self.assertFalse(dialog.authorize.isChecked() or dialog.save.isVisible())
        self.assertTrue(dialog.unlock.isVisible() and dialog.unlock.isEnabled())
        self.assertEqual(dialog.status.text(), "Locked")
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        self.assertTrue(dialog.save.isVisible() and dialog.key.text() and dialog.secret.text())

    def test_overdue_editor_input_cannot_reveal_change_or_reuse_a_key(self):
        self.vault.save("MEXC trading", Entry(sample(), sample()))
        original = self.vault.path.read_bytes()
        with patch("firomm.key_dialog.time") as clock:
            clock.monotonic.return_value = clock.time.return_value = 0
            d = self.editor("MEXC trading", "REAL")
            for action in (
                d.show_values.click,
                lambda: QTest.keyClick(d.secret, Qt.Key_A),
                d.save.click,
                d.remove.click,
                lambda: d.venue.setCurrentText("NonKYC trading"),
            ):
                d.authorize.setChecked(True)
                # Input arrives before Qt can deliver the timeout.
                clock.monotonic.return_value += 60
                clock.time.return_value += 60
                action()
                self.assertFalse(d.vault.unlocked or d.secret.text() or d.key.text())
                self.assertEqual(d.secret.echoMode(), QLineEdit.Password)
                self.assertFalse(d.authorize.isChecked() or d.timeout.isActive())
                d.phrase.setText(self.phrase)
                d.unlock.click()
                self.assertTrue(d.vault.unlocked)
        self.check.assert_not_called()
        self.assertEqual(self.vault.path.read_bytes(), original)

    def test_sleep_discards_a_queued_success_before_saving(self):
        with patch("firomm.key_dialog.time") as clock, patch("firomm.key_dialog.Thread"):
            clock.monotonic.return_value = clock.time.return_value = 0
            d = self.editor("MEXC trading", "REAL")
            entry = Entry(sample(), sample())
            d.key.setText(entry.key)
            d.secret.setText(entry.secret)
            d.save.click()
            cancelled, results = d._check
            results.put(("MEXC trading", entry, ""))
            clock.time.return_value += 120
            d.receive()
            self.assertTrue(cancelled.is_set())
            self.assertFalse(d.vault.unlocked or d.secret.text() or d.key.text())
            self.assertFalse(self.vault.path.exists())

    def test_expiry_during_journal_check_prevents_deletion(self):
        self.vault.save("MEXC trading", Entry(sample(), sample()))
        original = self.vault.path.read_bytes()
        with patch("firomm.key_dialog.time") as clock:
            clock.monotonic.return_value = clock.time.return_value = 0
            d = self.editor("MEXC trading", "REAL")
            d.authorize.setChecked(True)

            def delayed_check(profile):
                clock.monotonic.return_value = clock.time.return_value = 61

            with patch("firomm.key_dialog.pending", side_effect=delayed_check):
                d.remove.click()
            self.assertFalse(d.vault.unlocked or d.authorize.isChecked())
            self.assertEqual(self.vault.path.read_bytes(), original)

    def test_slot_selection_and_unresolved_order_protection(self):
        read = Entry(sample(), sample())
        self.vault.save("NonKYC", read)
        dialog = self.editor("NonKYC")
        self.assertTrue(dialog.key.text() == read.key)
        self.assertTrue(dialog.permission.isVisible())
        self.assertEqual(dialog.venue.findData("Biconomy"), -1)
        dialog.venue.setCurrentText("Biconomy trading")
        self.assertTrue(dialog.scope.isVisible())
        self.assertTrue(dialog.permission.isVisible())
        dialog.permission.click()
        for hint in ("approved Biconomy V3", "asset.read", "spot.read", "spot.write"):
            self.assertIn(hint, dialog.scope.text())
        self.assertIn("required", dialog.secret.accessibleName())
        self.assertFalse(dialog.key.text() or dialog.secret.text())
        dialog.venue.setCurrentText("NonKYC trading")
        self.assertFalse(dialog.permission.isChecked())
        self.assertTrue(dialog.scope.isVisible())
        self.assertFalse(dialog.key.text() or dialog.secret.text())
        self.assertIn("required", dialog.secret.accessibleName())
        dialog.key.setText(read.key)
        dialog.save.click()
        self.assertIn("secret", dialog.status.text())
        secret = sample()
        dialog.secret.setText(secret)
        dialog.save.click()
        self.assertIn("separate", dialog.status.text())
        key = sample()
        dialog.key.setText(key)
        dialog.save.click()
        self.assertIn("permission", dialog.status.text())
        self.check.assert_not_called()
        dialog.permission.click()
        dialog.save.click()
        self.wait(lambda: not dialog.vault.unlocked)
        self.check.assert_called_once_with("NonKYC", Entry(key, secret), ANY, trading=True)
        self.assertFalse(dialog.key.text() or dialog.secret.text())
        original = self.vault.path.read_bytes()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        self.assertEqual(dialog.secret.echoMode(), QLineEdit.Password)
        dialog.authorize.setChecked(True)
        order = Ticket("NonKYC", "buy", Decimal("0.5"), Decimal(3), new_id())
        reserve(self.profile, order, key)
        dialog.remove.click()
        self.assertIn("Resolve the order", dialog.status.text())
        self.assertEqual(self.vault.path.read_bytes(), original)
        dialog.key.setText(sample())
        dialog.save.click()
        # Another key is no longer refused because of the order. It still needs the
        # permission tick and a key check before anything is saved.
        self.assertIn("permission", dialog.status.text())
        self.assertEqual(self.vault.path.read_bytes(), original)
        reconcile(self.profile, order, Report("1", Decimal(0), True, "Canceled"))
        with patch("firomm.key_dialog.pending", side_effect=TradingError("Order history unavailable.")):
            dialog.remove.click()
            self.assertIn("unavailable", dialog.status.text())
            self.assertEqual(self.vault.path.read_bytes(), original)
        dialog.remove.click()
        self.check.assert_called_once()
        self.vault.unlock(self.phrase)
        self.assertIsNone(self.vault.get(trading_slot("NonKYC")))
        self.assertIsNotNone(self.vault.get("NonKYC"))

    def test_restoring_a_missing_entry_accepts_another_key_with_a_notice(self):
        order = Ticket("MEXC", "sell", Decimal(1), Decimal(3), new_id())
        key = sample()
        reserve(self.profile, order, key)
        dialog = self.editor("MEXC trading")
        other = sample()
        dialog.key.setText(other)
        dialog.secret.setText(sample())
        dialog.save.click()
        self.wait(lambda: not dialog.vault.unlocked)
        # A key that did not place the unresolved order is saved, and the editor says so.
        self.check.assert_called_once()
        self.assertIn("An order is unresolved under another key.", dialog.status.text())
        self.vault.unlock(self.phrase)
        self.assertTrue(self.vault.get("MEXC trading").key == other)
        self.vault.lock()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        dialog.key.setText(key)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        self.wait(lambda: not dialog.vault.unlocked)
        self.assertNotIn("another key", dialog.status.text())
        self.vault.unlock(self.phrase)
        self.assertTrue(self.vault.get("MEXC trading").key == key)
        self.vault.lock()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        secret = sample()
        dialog.secret.setText(secret)
        dialog.save.click()
        self.assertIn("Confirm replacement", dialog.status.text())
        self.assertEqual(self.check.call_count, 2)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        self.wait(lambda: not dialog.vault.unlocked)
        self.vault.unlock(self.phrase)
        self.assertEqual(self.vault.get("MEXC trading"), Entry(key, secret))

    def test_read_only_recheck_and_failed_replacement(self):
        saved = Entry(sample(), sample())
        self.vault.save("MEXC", saved)
        original = self.vault.path.read_bytes()
        dialog = self.editor("MEXC")
        dialog.save.click()
        self.wait(lambda: not dialog.vault.unlocked)
        self.check.assert_called_once_with("MEXC", saved, ANY, trading=False)
        self.assertEqual(self.vault.path.read_bytes(), original)

        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        replacement = Entry(sample(), sample())
        for error, message in (
            (ReadError(replacement.key), "Could not verify"),
            (ReadError(replacement.key, status=429), "rate limit"),
            (RuntimeError(replacement.secret), "Key check failed"),
        ):
            dialog.key.setText(replacement.key)
            dialog.secret.setText(replacement.secret)
            dialog.authorize.setChecked(True)
            self.check.reset_mock()
            self.check.side_effect = error
            dialog.save.click()
            self.wait(dialog.pages.isEnabled)
            self.check.assert_called_once_with("MEXC", replacement, ANY, trading=False)
            self.assertEqual(self.vault.path.read_bytes(), original)
            self.assertEqual(dialog.vault.get("MEXC"), saved)
            self.assertIn(message, dialog.status.text())
            for value in (replacement.key, replacement.secret, self.phrase):
                self.assertFalse(value in dialog.status.text())

    def test_lock_discards_late_success(self):
        dialog = self.editor("MEXC")
        started, release = Queue(), Event()

        def delayed(venue, entry, cancelled, *, trading):
            started.put((current_thread(), cancelled))
            release.wait(5)

        self.check.side_effect = delayed
        self.addCleanup(release.set)
        dialog.key.setText(sample())
        dialog.secret.setText(sample())
        dialog.save.click()
        worker, cancelled = started.get(timeout=3)
        self.assertFalse(dialog.pages.isEnabled())
        dialog.lock_now.click()
        self.assertTrue(cancelled.is_set())
        self.assertFalse(dialog.vault.unlocked or dialog.key.text() or dialog.secret.text())
        release.set()
        worker.join(timeout=3)
        self.assertFalse(worker.is_alive())
        dialog.receive()
        self.assertFalse(self.vault.path.exists())
        self.assertTrue(dialog.unlock.isEnabled())

    def test_legacy_biconomy_entry_can_be_removed_without_a_check(self):
        legacy = Entry(sample())
        self.vault.save("Biconomy", legacy)
        trading = Entry(sample(), sample())
        self.vault.save("Biconomy trading", trading)
        dialog = self.editor("Biconomy trading")
        dialog.save.click()
        self.assertIn("permission", dialog.status.text())
        dialog.venue.setCurrentIndex(dialog.venue.findData("Biconomy"))
        self.assertTrue(dialog.key.text() == legacy.key)
        self.assertTrue(dialog.key.isReadOnly() and dialog.secret.isReadOnly())
        self.assertFalse(dialog.save.isVisible())
        dialog.authorize.click()
        dialog.remove.click()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        self.assertEqual(dialog.venue.findData("Biconomy"), -1)
        self.assertIsNone(dialog.vault.get("Biconomy"))
        self.assertEqual(dialog.vault.get("Biconomy trading"), trading)
        self.check.assert_not_called()

    def test_read_account_cannot_fall_back_to_trading_credentials(self):
        self.app = QApplication.instance() or QApplication([])
        for venue in ("MEXC", "NonKYC"):
            self.vault.save(trading_slot(venue), Entry(sample(), sample()))
            dialog = AccountDialog(None, self.profile, venue)
            self.addCleanup(dialog.close)
            dialog.show()
            dialog.phrase.setText(self.phrase)
            if dialog.permission is not None:
                dialog.permission.click()
            with patch("firomm.mexc_dialog.Thread") as reader:
                dialog.read.click()
                reader.assert_not_called()
            self.assertIn(venue, dialog.status.text())
            self.assertFalse(dialog.phrase.text())
