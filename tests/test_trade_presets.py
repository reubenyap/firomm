"""Strategy settings have no control over the venue, daily policy or authorization."""

import json
import os
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QApplication, QFileDialog, QInputDialog, QMessageBox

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

    def range_editor(self):
        fields = {
            "total": "12",
            "minutes": "5",
            "fee_pct": "0.2",
            "clip": "2",
            "participation": "5",
            "lower": "0.5",
            "upper": "0.6",
            "width": "100",
            "tolerance_bp": "10",
            "max_age": "180",
            "target_firo": "107.531",
            "skew_bp": "20",
        }
        d = PresetDialog(
            None,
            self.profile,
            "NonKYC",
            "Two-sided range",
            fields,
            budget_pending=lambda: False,
        )
        d.show()
        self.addCleanup(d.close)
        return d

    def test_setup_lock_retires_unsaved_preset_and_comparison(self):
        d = self.range_editor()
        saved = {**d.current, "fields": {**d.current["fields"], "target_firo": "100"}}
        d.commit({"Saved": saved})
        self.assertIn("107.531", d.detail.toPlainText())
        d.invalidate_current()
        self.assertIsNone(d.current)
        self.assertNotIn("107.531", d.detail.toPlainText())
        self.assertIn("100", d.detail.toPlainText())
        self.assertFalse(d.save_button.isEnabled())
        with patch.object(QInputDialog, "getText") as prompt:
            d.save_current()
        prompt.assert_not_called()
        self.assertEqual(read_presets(self.profile), {"Saved": saved})

    def test_setup_lock_during_naming_prevents_saving_captured_target(self):
        d = self.range_editor()

        def lock_during_name(*_):
            d.invalidate_current()
            return "Captured", True

        with patch.object(QInputDialog, "getText", side_effect=lock_during_name):
            d.save_current()
        self.assertIsNone(d.current)
        self.assertEqual(read_presets(self.profile), {})
        self.assertIn("Unsaved setup cleared", d.notice.text())

    def test_range_export_can_omit_target_and_skew_without_mutating_saved_strategy(self):
        d = self.range_editor()
        original = json.loads(json.dumps(d.current))
        export_preset(self.path, d.current, omit_target=True)
        shared = import_preset(self.path, "NonKYC")
        self.assertEqual(shared["fields"]["target_firo"], "")
        self.assertEqual(shared["fields"]["skew_bp"], "")
        self.assertEqual(shared["fields"]["clip"], "2")
        self.assertEqual(d.current, original)
        full = self.profile / "complete.json"
        export_preset(full, d.current)
        self.assertEqual(import_preset(full, "NonKYC"), original)

    def test_target_export_requires_explicit_share_choice(self):
        d = self.range_editor()
        original = json.loads(json.dumps(d.current))
        d.commit({"Saved": original})
        for choice in ("Omit target and skew", "Keep complete strategy", "Cancel"):
            with self.subTest(choice=choice):
                path = self.profile / (choice + ".json")

                def choose(prompt, choice=choice):
                    self.assertIn("exact FIRO balance", prompt.text())
                    self.assertIs(prompt.defaultButton(), prompt.button(QMessageBox.Cancel))
                    next(b for b in prompt.buttons() if b.text() == choice).click()
                    return 0

                with (
                    patch.object(QMessageBox, "exec", choose),
                    patch.object(QFileDialog, "getSaveFileName", return_value=(str(path), "")) as save,
                ):
                    d.write_file()
                if choice == "Cancel":
                    save.assert_not_called()
                    self.assertFalse(path.exists())
                else:
                    shared = import_preset(path, "NonKYC")
                    self.assertEqual(
                        shared["fields"]["target_firo"],
                        "" if choice == "Omit target and skew" else "107.531",
                    )
                    self.assertEqual(
                        shared["fields"]["skew_bp"],
                        "" if choice == "Omit target and skew" else "20",
                    )
                self.assertEqual(read_presets(self.profile), {"Saved": original})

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

    def test_price_preferences_fail_closed_and_preserve_other_display_choices(self):
        path = self.profile / presets.PREFERENCES
        for bad in (True, "MEXC", ["NonKYC", "wrong"], ["MEXC"] * 2, [None], [[]]):
            path.write_text(json.dumps({"version": 1, "auto_prices": bad, "chart": 2}))
            self.assertNotIn("auto_prices", presets.preferences(self.profile))
        self.assertTrue(presets.save_price_preference(self.profile, {"MEXC", "NonKYC"}))
        self.assertEqual(
            presets.preferences(self.profile),
            {"advanced": False, "chart": 2, "auto_prices": ["MEXC", "NonKYC"]},
        )
        self.assertTrue(presets.save_price_preference(self.profile, set()))
        self.assertEqual(presets.preferences(self.profile), {"advanced": False, "chart": 2})
