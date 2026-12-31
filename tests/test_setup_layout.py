"""Exercise the real strategy editor without a profile or exchange."""

import os
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from firomm.theme import stylesheet
from firomm.trade_setup import TradeSetup
from firomm.trading import MODES
from tests import delete_widgets


class SetupLayoutTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        panel = self.panel = TradeSetup(MODES)
        self.addCleanup(panel.close)
        panel.setStyleSheet(stylesheet())
        panel.resize(380, 510)
        panel.mode.select("Two-sided range")
        panel.show_step(False, venue="MEXC")
        panel.show()
        self.app.processEvents()

    def test_paired_inputs_share_a_row_and_keep_labels_when_switching_views(self):
        panel = self.panel
        # Quote size and the session allowance have their own sections.
        self.assertLess(panel.fields["clip"].y(), panel.fields["total"].y())
        self.assertTrue(panel.sizing_heading.isVisible() and panel.session_heading.isVisible())
        for first, second in (("lower", "upper"), ("spread", "fee_pct")):
            left, right = (panel.labels[key].buddy() for key in (first, second))
            self.assertEqual(left.y(), right.y())
            self.assertLess(left.geometry().right(), right.x())
        panel.by_budget.click()
        self.assertFalse(panel.labels["total"].isVisible())
        self.assertTrue(panel.budget.cash.isVisible() and panel.labels["clip"].isVisible())
        panel.show_step(True)
        self.assertFalse(panel.labels["spread"].isVisible() or panel.presets.isVisible())
        self.assertTrue(panel.labels["min_firo"].isVisible())
        panel.advanced.click()
        self.assertTrue(panel.refresh_heading.isVisible() and panel.labels["width"].isVisible())
        self.assertFalse(panel.labels["spread"].isVisible())
        panel.mode.select("Limit sell")
        panel.show_step(False)
        self.assertTrue(panel.labels["limit"].isVisible())
        self.assertFalse(panel.refresh_heading.isVisible() or panel.inventory_heading.isVisible())

    def test_narrow_advanced_fields_and_errors_survive_a_theme_change(self):
        panel = self.panel
        panel.advanced.click()
        panel.fields["max_age"].setText("3")
        panel.validate_edit("max_age")
        invalid = panel.fields["max_age"]
        self.assertTrue(invalid.property("invalid"))
        for light in (True, False):
            panel.setStyleSheet(stylesheet(light))
            self.app.processEvents()
            self.assertEqual(panel.scroll.horizontalScrollBar().maximum(), 0)
            self.assertTrue(panel.feedback.isVisible() and invalid.property("invalid"))
            for name, field in panel.fields.items():
                if field.isVisible():
                    self.assertIs(panel.labels[name].buddy(), field)
                    self.assertTrue(field.alignment() & Qt.AlignRight)
                    self.assertGreaterEqual(field.height(), field.minimumSizeHint().height())
        invalid.setText("180")
        self.assertFalse(invalid.property("invalid") or panel.feedback.isVisible())
