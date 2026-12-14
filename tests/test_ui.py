"""Exercise the real Qt widgets, worker, journal and files with socket use blocked."""

import os
import unittest
from decimal import Decimal
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QEvent, Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QFileDialog, QLineEdit

from firomm.key_dialog import KeyDialog
from firomm.model import TEMPLATES, Table, View, preset
from firomm.ui import Window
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
        self.addCleanup(self.close_window)
        self.open_window()

    def tearDown(self):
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
        w.configure.click()
        w.setup.fields["budget"].setText("2000")
        limits = w.setup.read()
        self.assertEqual(limits.max_qty, w.view.config.max_qty)
        self.assertEqual(limits.buy_budget, w.view.config.buy_budget)
        w.setup.back.click()
        path = self.profile / "fills.csv"

        def save_file():
            picker = self.app.activeModalWidget()
            if isinstance(picker, QFileDialog):
                picker.selectFile(str(path))
                picker.accept()

        QTimer.singleShot(50, save_file)
        fallback = QTimer()
        fallback.timeout.connect(lambda: self.app.activeModalWidget().reject())
        fallback.start(2000)
        w.export.click()
        fallback.stop()
        self.wait(lambda: path.exists() and path.stat().st_size)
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
