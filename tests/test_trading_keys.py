"""Real trading keys stay separate from the read-only account entries."""

import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QLineEdit

from firomm.execution import Report, Ticket, TradingError, new_id, reconcile, reserve
from firomm.key_dialog import KeyDialog
from firomm.mexc_dialog import AccountDialog
from firomm.model import TRADING_VENUES
from firomm.vault import Entry, Vault, VaultError, trading_slot
from tests.test_vault import sample


class TradingKeyTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.phrase = sample()
        self.vault = Vault(self.profile)
        self.vault.unlock(self.phrase, create=True)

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
        self.app = QApplication.instance() or QApplication([])
        self.vault.save("MEXC trading", Entry(sample(), sample()))
        self.vault.lock()
        dialog = KeyDialog(None, self.profile, "MEXC trading", "REAL")
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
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

    def test_slot_selection_and_unresolved_order_protection(self):
        self.app = QApplication.instance() or QApplication([])
        self.vault.save("NonKYC", Entry(sample(), sample()))
        self.vault.lock()
        dialog = KeyDialog(None, self.profile, "NonKYC", "PAPER")
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        self.assertTrue(dialog.key.text())
        dialog.venue.setCurrentText("Biconomy trading")
        self.assertTrue(dialog.scope.isVisible())
        for hint in ("approved Biconomy V3", "asset.read", "spot.read", "spot.write"):
            self.assertIn(hint, dialog.scope.text())
        self.assertIn("required", dialog.secret.accessibleName())
        self.assertFalse(dialog.key.text() or dialog.secret.text())
        dialog.venue.setCurrentText("NonKYC trading")
        self.assertFalse(dialog.scope.isVisible())
        self.assertFalse(dialog.key.text() or dialog.secret.text())
        self.assertIn("required", dialog.secret.accessibleName())
        key = sample()
        dialog.key.setText(key)
        dialog.save.click()
        self.assertIn("secret", dialog.status.text())
        dialog.secret.setText(sample())
        dialog.save.click()
        self.assertFalse(dialog.vault.unlocked or dialog.key.text() or dialog.secret.text())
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
        self.assertIn("original trading key", dialog.status.text())
        self.assertEqual(self.vault.path.read_bytes(), original)
        reconcile(self.profile, order, Report("1", Decimal(0), True, "Canceled"))
        with patch("firomm.key_dialog.pending", side_effect=TradingError("Order history unavailable.")):
            dialog.remove.click()
            self.assertIn("unavailable", dialog.status.text())
            self.assertEqual(self.vault.path.read_bytes(), original)
        dialog.remove.click()
        self.vault.unlock(self.phrase)
        self.assertIsNone(self.vault.get(trading_slot("NonKYC")))
        self.assertIsNotNone(self.vault.get("NonKYC"))

    def test_restoring_a_missing_entry_only_allows_original_pending_key(self):
        self.app = QApplication.instance() or QApplication([])
        order = Ticket("MEXC", "sell", Decimal(1), Decimal(3), new_id())
        key = sample()
        reserve(self.profile, order, key)
        dialog = KeyDialog(None, self.profile, "MEXC trading", "PAPER")
        self.addCleanup(dialog.close)
        dialog.show()
        dialog.phrase.setText(self.phrase)
        dialog.confirm.setText(self.phrase)
        dialog.unlock.click()
        dialog.key.setText(sample())
        dialog.secret.setText(sample())
        dialog.save.click()
        self.assertFalse(self.vault.path.exists())
        dialog.key.setText(key)
        dialog.save.click()
        self.vault.unlock(self.phrase)
        self.assertTrue(self.vault.get("MEXC trading").key == key)
        self.vault.lock()
        dialog.phrase.setText(self.phrase)
        dialog.unlock.click()
        secret = sample()
        dialog.secret.setText(secret)
        dialog.save.click()
        self.assertIn("Confirm replacement", dialog.status.text())
        dialog.authorize.setChecked(True)
        dialog.save.click()
        self.vault.unlock(self.phrase)
        self.assertEqual(self.vault.get("MEXC trading"), Entry(key, secret))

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
