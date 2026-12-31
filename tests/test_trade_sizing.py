"""Simple sizing choices keep one canonical cap and the existing order policy."""

import os
import unittest
from decimal import Decimal as D
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QPoint, Qt
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication

from firomm.theme import stylesheet
from firomm.trade_form import FieldError, plan_values
from firomm.trade_setup import TradeSetup
from firomm.trading import MODES, Plan
from tests import delete_widgets, test_trade_dialog
from tests.test_trading import BOOK


class SimpleSizingTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.addCleanup(delete_widgets)
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.addCleanup(self.errors.assert_not_called)
        panel = self.panel = TradeSetup(MODES)
        self.addCleanup(panel.close)
        panel.setStyleSheet(stylesheet())
        panel.resize(420, 650)
        panel.mode.select("Two-sided range")
        panel.show_step(False, venue="NonKYC")
        for name, value in {
            "total": "20",
            "clip": "2",
            "lower": "0.45",
            "upper": "0.60",
            "minutes": "15",
            "fee_pct": "0.2",
            "min_firo": "0",
            "max_firo": "200",
            "daily_usdt": "20",
            "loss_usdt": "1",
        }.items():
            panel.fields[name].setText(value)
        panel.show()
        self.app.processEvents()

    def plan(self):
        self.panel.check_budget()
        return Plan(
            **plan_values(
                "NonKYC",
                self.panel.mode.currentData(),
                self.panel.values(),
                fixed_size=self.panel.fixed_size.isChecked(),
            ),
        )

    def test_summary_separates_quote_size_from_per_side_allowance(self):
        panel = self.panel
        self.assertEqual(panel.sizing_heading.text(), "Quote size")
        self.assertEqual(panel.session_heading.text(), "Session allowance")
        self.assertTrue(panel.fields["participation"].isVisible())
        self.assertIn("Up to 2 FIRO per order", panel.sizing_summary())
        self.assertIn("up to 20 FIRO per side", panel.sizing_summary())
        self.assertIn("at most 5% of the best level", panel.sizing_summary())
        panel.fixed_size.click()
        self.assertTrue(self.plan().fixed_size)
        self.assertIn("depth share ignored", panel.sizing_summary())
        self.assertFalse(panel.fields["participation"].isVisible())
        self.assertEqual(panel.fields["total"].text(), "20")
        panel.fixed_size.click()
        self.assertTrue(panel.fields["participation"].isVisible())
        self.assertFalse(self.plan().fixed_size)

    def test_unlimited_changes_only_the_canonical_cap_and_requires_finite_reentry(self):
        panel = self.panel
        before = panel.values()
        panel.unlimited.click()
        self.assertEqual(panel.fields["total"].text(), "0")
        self.assertTrue(self.plan().unlimited)
        self.assertFalse(self.plan().fixed_size)
        self.assertTrue(panel.fields["total"].isHidden())
        self.assertIn("inventory and daily limits still apply", panel.sizing_summary())
        self.assertEqual(
            {k: v for k, v in panel.values().items() if k != "total"},
            {k: v for k, v in before.items() if k != "total"},
        )
        panel.unlimited.click()
        self.assertFalse(panel.fields["total"].text())
        self.assertTrue(panel.fields["total"].isVisible())
        panel.fields["total"].undo()
        self.assertFalse(panel.fields["total"].text())
        with self.assertRaises(FieldError):
            self.plan()

    def test_decimal_cap_keeps_focus_through_a_leading_zero(self):
        panel = self.panel
        total = panel.fields["total"]
        panel.fields["clip"].setText("0.1")
        panel.fields["limit"].setText("0.55")
        for mode in ("Two-sided range", "Buyback", "Liquidation"):
            with self.subTest(mode=mode):
                panel.mode.select(mode)
                panel.show_step(False)
                total.setFocus()
                total.selectAll()
                for digit in "0.5":
                    self.assertIs(self.app.focusWidget(), total)
                    QTest.keyClicks(self.app.focusWidget(), digit)
                    self.app.processEvents()
                    self.assertFalse(panel.unlimited.isChecked())
                total.clearFocus()
                self.assertEqual(self.plan().total, D("0.5"))

    def test_paste_undo_and_finishing_a_zero_cap(self):
        panel = self.panel
        total = panel.fields["total"]
        total.setFocus()
        total.selectAll()
        if self.app.platformName() == "offscreen":
            self.app.clipboard().setText("0.00")
            total.paste()
        else:
            total.insert("0.00")  # Leave the desktop clipboard untouched.
        self.assertEqual(total.text(), "0.00")
        self.assertTrue(total.hasFocus())
        self.assertFalse(panel.unlimited.isChecked())
        total.undo()
        self.assertEqual(self.plan().total, 20)
        total.selectAll()
        QTest.keyClick(total, Qt.Key_0)
        QTest.keyClick(total, Qt.Key_Return)
        self.assertTrue(panel.unlimited.isChecked() and total.isHidden())
        self.assertTrue(self.plan().unlimited)
        panel.unlimited.click()
        total.setFocus()
        QTest.keyClick(total, Qt.Key_0)
        total.clearFocus()
        self.assertTrue(panel.unlimited.isChecked() and total.isHidden())

    def test_clicking_sizing_options_while_entering_zero(self):
        panel = self.panel
        total = panel.fields["total"]
        for option in (panel.unlimited, panel.by_budget):
            with self.subTest(option=option.text()):
                total.setFocus()
                total.selectAll()
                QTest.keyClick(total, Qt.Key_0)
                QTest.mouseClick(option, Qt.LeftButton, pos=QPoint(10, option.height() // 2))
                self.assertTrue(option.isChecked())
                option.click()
                self.app.processEvents()

    def test_cancelled_checkbox_click_finishes_zero_edit(self):
        panel = self.panel
        total = panel.fields["total"]
        for option in (panel.unlimited, panel.by_budget):
            for drag_out in (False, True):
                with self.subTest(option=option.text(), drag_out=drag_out):
                    total.setText("10")
                    total.setFocus()
                    total.selectAll()
                    QTest.keyClick(total, Qt.Key_0)
                    y = option.height() // 2
                    if drag_out:
                        QTest.mousePress(option, Qt.LeftButton, pos=QPoint(10, y))
                        QTest.mouseRelease(option, Qt.LeftButton, pos=QPoint(-10, y))
                    else:
                        QTest.mouseClick(option, Qt.LeftButton, pos=QPoint(option.width() - 5, y))
                    self.app.processEvents()
                    panel.fields["clip"].setFocus()
                    self.assertTrue(panel.unlimited.isChecked())
                    self.assertTrue(self.plan().unlimited)
                    self.assertTrue(total.isHidden())
                    self.assertFalse(panel.by_budget.isChecked())
                    panel.unlimited.click()

    def test_budget_is_an_explicit_finite_alternative_to_unlimited(self):
        panel = self.panel
        panel.unlimited.click()
        panel.by_budget.click()
        self.assertFalse(panel.unlimited.isChecked() or panel.fields["total"].text())
        self.assertTrue(panel.budget_pending())
        self.assertIn("finite FIRO cap", panel.sizing_summary())
        panel.set_balances(BOOK)
        panel.budget.cash.setText("1.2024")
        panel.budget.inventory.setText("2.004")
        panel.budget.apply.click()
        self.assertEqual(self.plan().total, D(2))
        self.assertIn("cap calculated from budgets", panel.sizing_summary())
        panel.by_budget.click()
        self.assertFalse(panel.unlimited.isChecked())
        self.assertEqual(self.plan().total, D(2))

    def test_explicit_unlimited_retires_the_budget_without_reusing_old_amounts(self):
        panel = self.panel
        panel.by_budget.click()
        panel.set_balances(BOOK)
        panel.budget.cash.setText("6.012")
        panel.budget.inventory.setText("10.02")
        panel.budget.apply.click()
        self.assertEqual(self.plan().total, D(10))
        panel.unlimited.click()
        self.assertFalse(panel.by_budget.isChecked() or panel.budget.applied)
        self.assertFalse(panel.budget.cash.text() or panel.budget.inventory.text())
        self.assertTrue(self.plan().unlimited)
        panel.unlimited.click()
        self.assertFalse(panel.fields["total"].text())
        panel.by_budget.click()
        self.assertTrue(panel.budget_pending())
        with self.assertRaises(FieldError):
            self.plan()

    def test_restored_zero_round_trips_views_without_choosing_fixed_size(self):
        panel = self.panel
        panel.fields["total"].setText("00.000")
        before = panel.values()
        self.assertTrue(panel.unlimited.isChecked())
        panel.advanced.click()
        self.assertTrue(panel.unlimited.isHidden())
        self.assertTrue(panel.fields["total"].isVisible())
        panel.simple.click()
        self.assertTrue(panel.unlimited.isChecked())
        self.assertFalse(panel.fixed_size.isChecked())
        self.assertEqual(panel.values(), before)
        panel.show_step(True)
        self.assertTrue(panel.unlimited.isHidden() and panel.size_summary.isHidden())
        panel.back.click()
        self.assertTrue(panel.unlimited.isVisible() and panel.unlimited.isChecked())

    def test_invalid_budget_cannot_turn_into_unlimited_or_restore_an_applied_size(self):
        panel = self.panel
        panel.by_budget.click()
        panel.set_balances(BOOK)
        panel.budget.cash.setText("6.012")
        panel.budget.inventory.setText("10.02")
        panel.budget.apply.click()
        panel.budget.cash.setText("0")
        self.assertFalse(panel.fields["total"].text() or panel.unlimited.isChecked())
        self.assertTrue(panel.budget_pending())
        self.assertIn("Apply the budget", panel.size_summary.text())
        panel.by_budget.click()
        panel.forget_balances()
        panel.set_rules(None)
        self.assertFalse(panel.fields["total"].text() or panel.unlimited.isChecked())
        with self.assertRaises(FieldError):
            self.plan()

    def test_manual_orders_never_offer_or_accept_an_unlimited_choice(self):
        panel = self.panel
        panel.fields["total"].setText("0")
        panel.mode.select("Limit buy")
        panel.show_step(False)
        panel.fields["limit"].setText("0.55")
        self.assertTrue(panel.unlimited.isHidden())
        self.assertFalse(panel.unlimited.isChecked())
        self.assertTrue(panel.fields["total"].isVisible())
        with self.assertRaises(FieldError):
            self.plan()
        panel.fields["total"].setText("3")
        self.assertEqual(panel.sizing_summary(), "Buy up to 3 FIRO in one order.")

    def test_paced_summary_and_narrow_layout_preserve_the_same_policy(self):
        panel = self.panel
        panel.mode.select("Buyback")
        panel.show_step(False)
        panel.fields["limit"].setText("0.55")
        self.assertIn("20 FIRO for the session", panel.sizing_summary())
        self.assertNotIn("per side", panel.sizing_summary())
        for width in (420, 540):
            panel.resize(width, 650)
            for light in (False, True):
                panel.setStyleSheet(stylesheet(light))
                self.app.processEvents()
                self.assertEqual(panel.scroll.horizontalScrollBar().maximum(), 0)
                self.assertTrue(panel.unlimited.isVisible())
                self.assertGreaterEqual(panel.unlimited.width(), panel.unlimited.sizeHint().width())


class RememberedCapTests(unittest.TestCase):
    def test_replacing_the_leading_digit_saves_a_finite_cap(self):
        harness = test_trade_dialog.TradeDialogTests()
        self.addCleanup(harness.doCleanups)
        harness.setUp()
        dialog = harness.dialog("NonKYC")
        harness.configure(dialog, "Two-sided range")
        dialog.setup.simple.click()
        total = dialog.fields["total"]
        total.setText("20")
        total.setFocus()
        total.setCursorPosition(1)
        for key in (Qt.Key_Backspace, Qt.Key_1):
            harness.app.processEvents()
            self.assertIs(harness.app.focusWidget(), total)
            QTest.keyClick(harness.app.focusWidget(), key)
        self.assertEqual(dialog.read_plan().total, 10)
        dialog.close()
        reopened = harness.dialog("NonKYC")
        self.assertFalse(reopened.setup.unlimited.isChecked())
        self.assertEqual(reopened.read_plan().total, 10)
