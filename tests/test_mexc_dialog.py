"""Use a disposable vault and local HTTP fixtures for the private account panel."""

import json
import os
import unittest
from collections import deque
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication

from firomm import mexc_http
from firomm.mexc_dialog import AccountDialog
from firomm.vault import Vault
from tests.test_mexc_http import fixtures, sample


class AccountDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = sample()
        self.phrase = os.urandom(24).hex()
        vault = Vault(self.profile)
        vault.unlock(self.phrase, create=True)
        vault.save("MEXC", self.entry)
        vault.lock()
        self.dialog = AccountDialog(None, self.profile)
        self.addCleanup(self.dialog.close)
        self.dialog.show()
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError("No DNS")))
        self.enterContext(patch.object(mexc_http, "_recent", deque()))
        self.enterContext(patch.object(mexc_http, "_retry_at", 0))
        self.enterContext(patch.object(mexc_http, "mexc_tls"))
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
