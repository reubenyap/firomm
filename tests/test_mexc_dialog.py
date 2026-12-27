"""Use a disposable vault and local HTTP fixtures for the private account panel."""

import json
import os
import unittest
from collections import deque
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from firomm import mexc_http, nonkyc_http
from firomm.mexc_dialog import AccountDialog
from firomm.model import EPOCH
from firomm.reads import AccountSnapshot
from firomm.vault import Vault
from tests import delete_widgets
from tests.test_mexc_http import fixtures, sample


class AccountDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = sample()
        self.phrase = os.urandom(24).hex()
        vault = Vault(self.profile)
        vault.unlock(self.phrase, create=True)
        vault.save("MEXC", self.entry)
        vault.lock()
        self.dialog = AccountDialog(None, self.profile, "MEXC")
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("No DNS")))
        self.enterContext(patch.object(mexc_http, "_recent", deque()))
        self.enterContext(patch.object(mexc_http, "_retry_at", 0))
        self.enterContext(patch.object(mexc_http, "client_tls"))
        self.http = self.enterContext(patch.object(mexc_http, "_Connection")).return_value
        self.response = self.http.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0

    def wait(self, check):
        end = monotonic() + 4
        while monotonic() < end:
            self.app.processEvents()
            if check():
                return
            sleep(0.01)
        self.fail("No response from synthetic account reader")

    def test_read_requires_unlock_and_is_ephemeral(self):
        d = self.dialog
        self.response.read.side_effect = [json.dumps(data).encode() for data in fixtures(self.entry)]
        d.phrase.setText(os.urandom(24).hex())
        d.read.click()
        self.http.request.assert_not_called()
        d.phrase.setText(self.phrase)
        d.read.click()
        self.assertFalse(d.phrase.text())
        self.wait(d.read.isEnabled)
        self.assertEqual(d.balances.item(0, 1).text(), "44.25")
        self.assertEqual(d.orders.item(0, 1).text(), "BUY")
        self.assertEqual(d.fills.item(0, 1).text(), "SELL")
        self.assertIn("0.05000%", d.status.text())
        self.assertEqual(self.http.request.call_count, 6)
        self.assertEqual([f.name for f in self.profile.iterdir()], ["keys.firovault"])
        d.timeout.start(5)
        self.wait(lambda: not d.isVisible())
        for table in (d.balances, d.orders, d.fills):
            self.assertEqual(table.rowCount(), 0)
        self.assertFalse(d.status.text())

    def test_unsubmitted_passphrase_expires_and_late_read_is_rejected(self):
        d = self.dialog
        d.phrase.setText(self.phrase)
        d.timeout.start(5)
        self.wait(lambda: not d.isVisible())
        self.assertFalse(d.phrase.text())
        with patch("firomm.key_dialog.time") as clock, patch("firomm.mexc_dialog.Thread") as reader:
            clock.monotonic.return_value = clock.time.return_value = 0
            d.show()
            d.phrase.setText(self.phrase)
            clock.time.return_value += 90
            d.read.click()
            reader.assert_not_called()
            self.assertFalse(d.isVisible() or d.phrase.text())

    def test_overdue_snapshot_cannot_restart_the_timeout(self):
        d = self.dialog
        d.hide()
        with patch("firomm.key_dialog.time") as clock, patch("firomm.mexc_dialog.Thread"):
            clock.monotonic.return_value = clock.time.return_value = 0
            d.show()
            d.phrase.setText(self.phrase)
            d.read.click()
            self.assertTrue(d.poller.isActive())
            d.result.put("Late response")
            clock.monotonic.return_value = clock.time.return_value = 60
            d.receive()
            self.assertTrue(d.cancelled.is_set())
            self.assertFalse(d.isVisible() or d.status.text() or d.poller.isActive())

    def test_failed_reader_start_allows_another_confirmed_attempt(self):
        vault = Vault(self.profile)
        vault.unlock(self.phrase)
        vault.save("NonKYC", sample())
        vault.lock()
        other = AccountDialog(None, self.profile, "NonKYC")
        self.addCleanup(other.close)
        other.show()
        for d in (self.dialog, other):
            with self.subTest(venue=d.venue), patch("firomm.mexc_dialog.Thread") as thread:
                d.phrase.setText(self.phrase)
                if d.permission:
                    d.permission.click()
                thread.return_value.start.side_effect = RuntimeError("thread limit")
                d.fetch()
                self.assertIn("try again", d.status.text())
                self.assertFalse(d.poller.isActive() or d.phrase.text())
                self.assertTrue(d.phrase.isEnabled())
                if d.permission:
                    self.assertFalse(d.permission.isChecked() or d.read.isEnabled())
                    d.permission.click()
                self.assertTrue(d.read.isEnabled())
                thread.return_value.start.side_effect = None
                d.phrase.setText(self.phrase)
                d.read.click()
                self.assertEqual(thread.return_value.start.call_count, 2)
                self.assertTrue(d.poller.isActive())

    def test_close_prevents_further_signed_requests(self):
        started, release, finished = Event(), Event(), Event()

        def wait_for_close(*args):
            started.set()
            release.wait(3)
            finished.set()
            return json.dumps(fixtures(self.entry)[0]).encode()

        self.response.read.side_effect = wait_for_close
        d = self.dialog
        d.phrase.setText(self.phrase)
        d.read.click()
        self.wait(started.is_set)
        d.reject()
        self.assertTrue(d.cancelled.is_set())
        release.set()
        self.wait(finished.is_set)
        self.assertEqual(self.http.request.call_count, 1)
        self.assertFalse(d.poller.isActive())

    def test_nonkyc_requires_its_own_key_and_new_confirmation_for_each_read(self):
        d = AccountDialog(None, self.profile, "NonKYC")
        self.addCleanup(d.close)
        d.show()
        self.assertIn("NonKYC", d.windowTitle())
        account = AccountSnapshot(
            EPOCH,
            (("FIRO", "11", "2", "1.25"), ("USDT", None, None, None)),
            Decimal(".001"),
            Decimal(".002"),
            (),
            (),
        )
        with (
            patch.object(nonkyc_http, "read_account", return_value=account) as read,
            patch.object(mexc_http, "read_account") as wrong_exchange,
        ):
            d.phrase.setText(self.phrase)
            self.assertFalse(d.read.isEnabled())
            d.fetch()
            read.assert_not_called()
            d.permission.click()
            d.read.click()
            self.assertIn("NonKYC key", d.status.text())
            read.assert_not_called()
            self.assertFalse(d.permission.isChecked() or d.read.isEnabled() or d.phrase.text())

            entry = sample()
            vault = Vault(self.profile)
            vault.unlock(self.phrase)
            vault.save("NonKYC", entry)
            vault.lock()
            d.phrase.setText(self.phrase)
            d.permission.click()
            d.read.click()
            self.wait(d.permission.isEnabled)
            read.assert_called_once_with(entry, d.cancelled)
            self.assertFalse(d.permission.isChecked() or d.read.isEnabled() or d.phrase.text())
            self.assertEqual(d.balances.horizontalHeaderItem(3).text(), "Pending")
            self.assertEqual(d.balances.item(0, 3).text(), "1.25")
            self.assertEqual(d.balances.item(1, 3).text(), "Unreported")
            self.assertIn("0.20000%", d.status.text())
            d.permission.click()
            d.hide()
            d.show()
            self.assertFalse(d.permission.isChecked() or d.read.isEnabled())
            self.assertEqual(d.balances.rowCount(), 0)
            wrong_exchange.assert_not_called()

    def test_no_account_lookup_in_compare_mode(self):
        with self.assertRaises(ValueError):
            AccountDialog(None, self.profile, "Compare")

    def test_hide_and_restore_starts_a_fresh_locked_session(self):
        d = self.dialog
        with patch("firomm.mexc_dialog.Thread") as thread:
            d.phrase.setText(self.phrase)
            d.read.click()
            _, old_flag, old_queue = thread.call_args.kwargs["args"]
            self.assertFalse(d.read.isEnabled())
            d.hide()
            d.show()
            self.assertTrue(old_flag.is_set())
            self.assertIsNot(old_flag, d.cancelled)
            self.assertFalse(d.cancelled.is_set())
            self.assertTrue(d.timeout.isActive())
            self.assertTrue(d.phrase.isEnabled() and d.read.isEnabled())
            self.assertFalse(d.phrase.text())
            self.assertFalse(d.poller.isActive())
            old_queue.put("Late response")
            d.receive()
            self.assertNotIn("Late response", d.status.text())
            d.read.click()
            self.assertEqual(thread.call_count, 1)
            d.phrase.setText(self.phrase)
            d.read.click()
            self.assertEqual(thread.call_count, 2)
            self.assertIs(thread.call_args.kwargs["args"][1], d.cancelled)
            self.assertTrue(old_flag.is_set())
