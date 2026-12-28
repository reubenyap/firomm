"""Strategy settings have no control over the venue, daily policy or authorization."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox

from firomm import trade_presets as presets
from firomm.trade_presets import PresetDialog, export_preset, import_preset, read_presets
from tests import delete_widgets


class Presets(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.addCleanup(delete_widgets)
        self.fields = {"limit": "1.1", "total": "12", "minutes": "5", "fee_pct": "0.2"}
        self.item = {"venue": "MEXC", "mode": "Limit buy", "fields": self.fields}
        self.path = self.profile / "export.json"

    def editor(self, venue="MEXC"):
        d = PresetDialog(
            None,
            self.profile,
            venue,
            "Limit buy",
            {**self.fields, "daily_usdt": "100", "passphrase": "never-save"},
            budget_pending=lambda: False,
        )
        d.show()
        self.addCleanup(d.close)
        self.app.processEvents()
        return d

    def test_create_rename_duplicate_delete_and_reopen(self):
        d = self.editor()
        with patch.object(
            QInputDialog,
            "getText",
            side_effect=[("Small", True), ("Small", True), ("Small 2", True), ("Large", True)],
        ):
            d.save_button.click()
            self.assertEqual(read_presets(self.profile), {"Small": self.item})
            d.save_current()
            self.assertEqual(d.list.count(), 1)
            d.name_item(d.selected())
            self.assertEqual(d.list.count(), 2)
            d.name_item(d.selected(), rename=True)
        self.assertIn("Large", read_presets(self.profile))
        with patch.object(QMessageBox, "question", return_value=QMessageBox.Yes):
            d.remove()
        self.assertEqual(read_presets(self.profile), {"Small": self.item})
        self.assertFalse(self.editor("NonKYC").load_button.isEnabled())
        again = self.editor()
        self.assertIn("1.1", again.detail.toPlainText())
        again.load_button.click()
        self.assertEqual(again.choice, self.item)

    def test_export_contains_only_strategy_and_never_overwrites_files(self):
        export_preset(self.path, self.item)
        self.assertEqual(import_preset(self.path, "MEXC"), self.item)
        with self.assertRaises(ValueError):
            import_preset(self.path, "Biconomy")
        before = self.path.read_bytes()
        with self.assertRaises(OSError):
            export_preset(self.path, self.item)
        self.assertEqual(self.path.read_bytes(), before)
        if os.name != "nt":
            self.assertEqual(self.path.stat().st_mode & 0o777, 0o600)

    def test_import_rejects_unexpected_or_unusable_settings(self):
        for change in (
            {"total": "1e99"},
            {"limit": "0"},
            {"key": "not-allowed"},
            {"private_updates": True},
            {"daily_usdt": "9999"},
            {"one_sided": True},
        ):
            item = dict(self.item, fields={**self.fields, **change})
            self.path.write_text(json.dumps({"version": 1, "strategy": item}))
            with self.subTest(change=change), self.assertRaises(ValueError):
                import_preset(self.path, "MEXC")
        self.path.write_bytes(b"{" * 80000)
        with self.assertRaises(ValueError):
            import_preset(self.path, "MEXC")

    def test_bad_profile_file_is_not_overwritten(self):
        path = self.profile / presets.PRESETS
        path.write_text("{")
        d = self.editor()
        self.assertFalse(d.save_button.isEnabled() or d.import_button.isEnabled())
        self.assertEqual(path.read_text(), "{")

    def test_preferences_ignore_unknown_values(self):
        path = self.profile / presets.PREFERENCES
        path.write_text(
            json.dumps(
                {
                    "version": 1,
                    "venue": "other",
                    "advanced": "yes",
                    "chart": True,
                    "notify_end": "yes",
                    "window": [0, 0, None, 1],
                    "unlocked": True,
                }
            )
        )
        self.assertEqual(presets.preferences(self.profile), {"advanced": False})
