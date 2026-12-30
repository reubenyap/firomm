"""Budget sizing is local. Only the applied FIRO quantity can reach real-order preview."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QPushButton

from firomm.trade_form import FieldError, budget_size, plan_values
from firomm.trade_setup import TradeSetup
from firomm.trading import MODES, Plan
from firomm.ui import STYLE
from tests import delete_widgets
from tests.test_trading import BOOK

RANGE = "Two-sided range"
FIELDS = {"limit": "0.5", "lower": "0.45", "upper": "0.60", "fee_pct": "0.2"}


class BudgetMathTests(unittest.TestCase):
    def test_caps_reserve_fees_on_each_asset_and_round_down_in_whole_steps(self):
        for mode in ("Limit buy", "Buyback"):
            with self.subTest(mode=mode):
                qty, cash, stock = budget_size(mode, FIELDS, "5.01", "", BOOK.rules)
                self.assertEqual((qty, cash, stock), (D(10), D("5.01"), None))
                less, cost, _ = budget_size(mode, FIELDS, "5.009999999999", "", BOOK.rules)
                self.assertEqual(less, D("9.99"))
                self.assertLess(cost, D("5.01"))
        for mode in ("Limit sell", "Liquidation"):
            with self.subTest(mode=mode):
                self.assertEqual(
                    budget_size(mode, FIELDS, "", "10.02", BOOK.rules),
                    (D(10), None, D("10.02")),
                )

    def test_range_never_relies_on_the_other_sides_proceeds(self):
        for cash, inventory in (("6.012", "100"), ("100", "10.02")):
            with self.subTest(cash=cash), localcontext(prec=4):
                self.assertEqual(
                    budget_size(RANGE, FIELDS, cash, inventory, BOOK.rules),
                    (D(10), D("6.012"), D("10.02")),
                )

    def test_unchecked_venue_uses_input_precision_only(self):
        qty, cost, _ = budget_size("Limit buy", FIELDS, "5", "")
        self.assertEqual(qty, D("9.980039920159"))
        self.assertLessEqual(cost, 5)
        self.assertGreater(cost + D("0.501e-12"), 5)

    def test_invalid_amounts_price_increment_and_minimum_do_not_silently_raise_budget(self):
        for fields, cash, stock in (
            (FIELDS, "", "10"),
            (FIELDS, "10", "0"),
            (FIELDS, "NaN", "5"),
            (FIELDS, "1e2", "5"),
            (FIELDS, "0.01", "1"),
            (FIELDS, "0.00001", "1"),
            (dict(FIELDS, upper="0.60001"), "10", "10"),
            (dict(FIELDS, fee_pct="1.1"), "10", "10"),
        ):
            with self.subTest(cash=cash, stock=stock), self.assertRaises(FieldError):
                budget_size(RANGE, fields, cash, stock, BOOK.rules)


class BudgetSetupTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.addCleanup(self.errors.assert_not_called)
        self.addCleanup(delete_widgets)
        d = self.setup = TradeSetup(MODES)
        self.addCleanup(d.close)
        d.setStyleSheet(STYLE)
        d.resize(380, 600)
        d.mode.select(RANGE)
        d.show_step(False, venue="MEXC")
        d.show()
        self.app.processEvents()
        self.editor = d.budget
        for name, value in {
            **FIELDS,
            "minutes": "15",
            "clip": "2",
            "min_firo": "0",
            "max_firo": "200",
            "daily_usdt": "20",
            "loss_usdt": "1",
        }.items():
            d.fields[name].setText(value)
        d.by_budget.click()
        d.set_balances(BOOK)

    def test_goals_keep_one_strategy_and_one_draft_across_views(self):
        d = self.setup
        for strategy, goal in (
            (RANGE, "Provide liquidity"),
            ("Buyback", "Accumulate FIRO"),
            ("Liquidation", "Sell FIRO gradually"),
            ("Limit buy", "Buy at a specific price"),
            ("Limit sell", "Sell at a specific price"),
        ):
            with self.subTest(strategy=strategy):
                d.mode.select(strategy)
                d.show_step(False)
                self.assertEqual(d.mode.accessibleName(), "Goal")
                self.assertEqual(d.mode.currentText(), goal)
                self.assertEqual(d.mode.currentData(), strategy)
                self.app.processEvents()
                self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
                before = d.values()
                d.advanced.click()
                self.assertEqual(d.mode.currentText(), strategy)
                d.simple.click()
                self.assertEqual(d.mode.currentText(), goal)
                self.assertEqual(d.mode.currentData(), strategy)
                self.assertEqual(d.values(), before)

    def test_wide_simple_goal_does_not_force_advanced_form_to_scroll_sideways(self):
        # Simulate a wide native combo box without depending on the runner's font.
        with patch.dict("firomm.trade_setup._GOALS", {"Limit sell": "W" * 60}):
            d = TradeSetup(MODES)
            self.addCleanup(d.close)
            d.setStyleSheet(STYLE)
            d.resize(420, 600)
            d.mode.select("Buyback")
            d.show_step(False, venue="MEXC")
            d.show()
            self.app.processEvents()
            d.advanced.click()
            self.app.processEvents()
            self.assertEqual(d.mode.currentText(), "Buyback")
            for option in (d.private_updates, d.notify_end):
                self.assertTrue(option.isVisible())
                self.assertGreaterEqual(option.width(), option.sizeHint().width())
            self.assertEqual(
                d.scroll.horizontalScrollBar().maximum(),
                0,
                f"viewport {d.scroll.viewport().width()}, form {d.form.minimumWidth()}, "
                f"strategy {d.mode.minimumSizeHint().width()}, limits {d.limit_box.minimumSizeHint().width()}, "
                f"stream {d.private_updates.sizeHint().width()}, alerts {d.notify_end.sizeHint().width()}",
            )

    def test_refresh_replaces_only_untouched_automatic_budgets(self):
        d, b = self.setup, self.editor
        b.seed_range(D(4))
        b.cash.setText("4")
        b.seed_range(D(3))
        self.assertEqual(b.quote()[0], D(4))  # A balance check only fills blanks.
        b.seed_range(D(3), refresh=True)
        self.assertEqual((b.cash.text(), b.inventory.text()), ("4", "3.006"))
        b.apply.click()
        b.seed_range(D(2), refresh=True)
        d.check_budget()
        self.assertEqual(d.fields["total"].text(), "3")
        b.share(10)
        b.seed_range(D(2), refresh=True)
        self.assertEqual((b.cash.text(), b.inventory.text()), ("10", "10"))

    def test_refresh_clears_unusable_estimates_without_restoring_them_on_undo(self):
        d, b = self.setup, self.editor
        b.seed_range(D(4))
        d.set_balances(replace(BOOK, firo=D(0)))
        b.seed_range(refresh=True)
        self.assertFalse(b.inventory.text() or b.inventory.isUndoAvailable())
        self.assertFalse(b.apply.isEnabled())
        self.assertTrue(d.budget_pending())

    def test_range_shows_limiting_asset_unused_amounts_and_fee_reserves(self):
        b = self.editor
        b.cash.setText("6.012")
        b.inventory.setText("100")
        self.assertIn("Limited by USDT", b.result.text())
        self.assertIn("6.012 USDT incl. 0.012 fee", b.result.text())
        self.assertIn("10.02 FIRO incl. 0.02 fee", b.result.text())
        self.assertIn("89.98 unused", b.result.text())
        b.inventory.setText("10.02")
        self.assertIn("Limited by both", b.result.text())
        b.cash.setText("7")
        self.assertIn("Limited by FIRO", b.result.text())
        self.assertIn("0.988 unused", b.result.text())

    def test_free_balance_advice_uses_actual_size_and_expires_even_with_public_rules(self):
        d, b = self.setup, self.editor
        b.cash.setText("100")
        b.inventory.setText("10.02")
        b.apply.click()
        before = d.values()
        market = replace(BOOK, usdt=D("6.012"), firo=D("10.02"))
        d.set_balances(market)
        self.assertIsNone(d.sizing_issue())
        d.set_balances(replace(market, usdt=D("6.011999999999")))
        self.assertEqual(d.sizing_issue().field, "cash")
        self.assertIn("USDT free", d.sizing_note.text())
        d.set_balances(replace(market, firo=D(10)))
        self.assertEqual(d.sizing_issue().field, "inventory")
        self.assertIn("FIRO free", d.sizing_note.text())
        d.set_rules(BOOK.rules)
        b.expiry.timeout.emit()
        self.assertFalse(d.sizing_note.isVisible())
        self.assertIsNone(d.sizing_issue())
        self.assertEqual(b.rules, BOOK.rules)
        self.assertEqual(d.values(), before)
        d.check_budget()

    def test_unlimited_advice_uses_current_bid_and_allows_inventory_reductions(self):
        d = self.setup
        d.by_budget.click()
        d.fixed_size.click()
        d.fields["total"].setText("0")
        d.fields["clip"].setText("4")
        d.set_balances(replace(BOOK, usdt=D("2.2")))
        self.assertIsNone(d.sizing_issue())  # Current buy fits, the ceiling would not.
        d.fields["target_firo"].setText("10")
        d.one_sided.setChecked(True)
        for held, cash in ((0, 7), (200, 0)):
            d.set_balances(replace(BOOK, total_firo=D(held), firo=D(held), usdt=D(cash)))
            self.assertIsNone(d.sizing_issue())
            self.assertIsNone(d.limits_issue())
        d.set_balances(replace(BOOK, total_firo=D(0), firo=D(0), usdt=D(1)))
        self.assertIn("USDT free", str(d.sizing_issue()))

    def test_unlimited_free_balance_advice_accounts_for_depth_share(self):
        d = self.setup
        d.by_budget.click()
        d.fields["total"].setText("0")
        d.fields["clip"].setText("10")
        d.fields["participation"].setText("5")
        d.set_balances(replace(BOOK, bid_qty=D(40), ask_qty=D(60), usdt=D("1.1"), firo=D("3.01")))
        self.assertIsNone(d.sizing_issue())
        d.fields["participation"].setText("10")
        self.assertIn("USDT free", str(d.sizing_issue()))
        d.fields["participation"].setText("5")
        d.fixed_size.click()
        self.assertIn("USDT free", str(d.sizing_issue()))

    def test_order_cap_advice_checks_candidate_before_applying_and_direct_entries(self):
        d, b = self.setup, self.editor
        b.cash.setText("6.012")
        b.inventory.setText("10.02")
        d.fields["clip"].setText("11")
        self.assertIn("10 FIRO", d.sizing_note.text())
        self.assertEqual(d.sizing_issue().field, "clip")
        self.assertFalse(d.fields["total"].text())
        # With a checked book, the proposed bid is 0.5445, below the 0.60 ceiling.
        d.fields["clip"].setText("1.67")
        self.assertIn("minimum of 1.84 FIRO at 0.5445", d.sizing_note.text())
        d.fields["clip"].setText("1.84")
        self.assertIsNone(d.sizing_issue())
        b.apply.click()
        d.by_budget.click()
        for name, value, hint in (
            ("total", "10.001", "0.01 FIRO"),
            ("clip", "1.673", "0.01 FIRO"),
            ("lower", "0.45001", "0.0001 USDT"),
            ("upper", "0.60001", "0.0001 USDT"),
            ("total", "100", "FIRO free"),
        ):
            with self.subTest(name=name, value=value):
                previous = d.fields[name].text()
                d.fields[name].setText(value)
                self.assertEqual(d.sizing_issue().field, name)
                self.assertIn(hint, d.sizing_note.text())
                d.fields[name].setText(previous)
                self.assertIsNone(d.sizing_issue())

    def test_liquidation_does_not_treat_the_floor_as_an_execution_price(self):
        d = self.setup
        d.mode.select("Liquidation")
        d.show_step(False)
        d.fields["total"].setText("10")
        d.fields["clip"].setText("1")
        self.assertIsNone(d.sizing_issue())
        d.mode.select("Limit sell")
        d.show_step(False)
        d.fields["total"].setText("1")
        self.assertIn("minimum of 2 FIRO", d.sizing_note.text())

    def test_apply_is_explicit_and_leaves_order_caps_and_daily_limits_alone(self):
        d = self.setup
        b = self.editor
        d.fields["total"].setText("9")
        b.cash.setText("6.012")
        b.inventory.setText("100")
        self.assertIn("10 FIRO per side", b.result.text())
        self.assertIn("6.012 USDT", b.result.text())
        self.assertEqual(d.fields["total"].text(), "9")
        d.forward.click()
        self.assertFalse(d.limits_page)
        self.assertIs(d.invalid, b.cash)
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "10")
        self.assertTrue(d.fields["total"].isReadOnly())
        self.assertFalse(d.feedback.isVisible())
        d.forward.click()
        self.assertTrue(d.limits_page)
        self.assertFalse(b.isVisible())
        d.check_budget()
        plan = Plan(**plan_values("MEXC", RANGE, d.values()))
        self.assertEqual((plan.total, plan.clip, plan.limits.daily_usdt), (10, 2, 20))
        self.assertEqual(plan.buy_cost(plan.total), D("6.012"))
        d.advanced.click()
        self.assertTrue(b.isVisible())
        d.fields["upper"].setText("0.70")
        self.assertFalse(d.fields["total"].text())
        with self.assertRaisesRegex(FieldError, "Apply size"):
            d.check_budget()
        b.apply.click()
        self.assertLess(D(d.fields["total"].text()), 10)
        d.fields["fee_pct"].setText("0.3")
        with self.assertRaises(FieldError):
            d.check_budget()
        d.clear_budget()
        self.assertFalse(d.fields["total"].isReadOnly() or b.cash.text() or b.inventory.text())

    def test_rule_changes_require_review_but_expiry_never_raises_the_applied_size(self):
        d = self.setup
        b = self.editor
        b.cash.setText("6")
        b.inventory.setText("100")
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "9.98")
        d.set_balances(None)
        d.check_budget()
        self.assertIn("9.98 FIRO", b.result.text())
        d.set_rules(replace(BOOK.rules, step=D("0.1")))
        with self.assertRaisesRegex(FieldError, "Apply size"):
            d.check_budget()
        self.assertTrue(b.apply.isEnabled())
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "9.9")
        d.check_budget()
        d.fields["total"].setText("10")
        with self.assertRaises(FieldError):
            d.check_budget()

    def test_expired_rules_cannot_restore_a_size_rejected_by_the_exchange(self):
        d, b = self.setup, self.editor
        b.cash.setText("6")
        b.inventory.setText("100")
        for change in ({"step": D("0.1")}, {"min_qty": D(10)}, {"tick": D("0.7")}):
            with self.subTest(change=change):
                d.set_balances(BOOK)
                b.apply.click()
                self.assertEqual(d.fields["total"].text(), "9.98")
                d.set_balances(replace(BOOK, rules=replace(BOOK.rules, **change)))
                self.assertTrue(d.budget_pending())
                b.expiry.timeout.emit()
                self.assertTrue(d.budget_pending())
                self.assertEqual(b.apply.text(), "Apply size")
                self.assertFalse(d.fields["total"].text())
                d.set_balances(BOOK)
                self.assertTrue(d.budget_pending())

    def test_new_tick_can_invalidate_only_the_floor_of_a_range(self):
        d, b = self.setup, self.editor
        b.cash.setText("6")
        b.inventory.setText("100")
        b.apply.click()
        d.check_budget()
        # 0.60 still fits the new tick. The 0.45 floor does not.
        d.set_rules(replace(BOOK.rules, tick=D("0.02")))
        self.assertTrue(d.budget_pending())
        self.assertIn("0.02", b.result.text())
        d.set_rules(None)
        self.assertTrue(d.budget_pending())
        self.assertFalse(d.fields["total"].text())

    def test_percentage_buttons_use_only_free_balances_and_expire_before_a_late_click(self):
        d = self.setup
        b = self.editor
        d.set_balances(replace(BOOK, usdt=D("41.5"), firo=D(60)))
        buttons = b.shortcuts.findChildren(QPushButton)
        self.assertEqual([w.text() for w in buttons], ["10%", "25%", "50%", "75%", "Max"])
        for button, fraction in zip(buttons, ("0.1", "0.25", "0.5", "0.75", "1"), strict=True):
            button.click()
            self.assertEqual(D(b.cash.text()), D("41.5") * D(fraction))
            self.assertEqual(D(b.inventory.text()), D(60) * D(fraction))
        self.app.processEvents()
        self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
        for button in buttons:
            self.assertGreaterEqual(
                button.width(), button.fontMetrics().horizontalAdvance(button.text()) + 8
            )
            self.assertTrue(b.shortcuts.rect().contains(button.geometry()))
        b.inventory.setText("12")
        with patch("firomm.trade_setup.time.time", return_value=0):
            buttons[0].click()
        self.assertFalse(b.shortcuts.isVisible())
        self.assertIsNone(b.balance)
        self.assertEqual(b.inventory.text(), "12")
        d.set_balances(BOOK)
        d.show_step(False, venue="NonKYC")
        self.assertFalse(d.by_budget.isChecked() or b.cash.text() or b.inventory.text())
        self.assertIsNone(b.balance)

    def test_only_the_current_source_can_expire_size_rules(self):
        d, b = self.setup, self.editor
        b.cash.setText("6")
        b.inventory.setText("100")
        d.set_rules(replace(BOOK.rules, step=D("0.1")))
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "9.9")
        b.expiry.timeout.emit()
        self.assertFalse(b.shortcuts.isVisible())
        self.assertNotIn("Estimate", b.result.text())
        d.check_budget()
        # A newer balance check supersedes the public rules. Disconnecting
        # the old source must not lose the new rules or revive the old size.
        d.set_balances(replace(BOOK, rules=replace(BOOK.rules, step=D(1))))
        self.assertTrue(d.budget_pending())
        d.set_rules(None)
        self.assertTrue(d.budget_pending())
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "9")
        d.check_budget()

    def test_mode_switches_clear_the_other_sides_budget(self):
        d = self.setup
        b = self.editor
        b.share(10)
        b.apply.click()
        for mode in ("Limit sell", "Buyback"):
            d.mode.select(mode)
            d.show_step(False)
            self.assertFalse(d.by_budget.isChecked() or b.cash.text() or b.inventory.text())
            d.by_budget.click()
            self.assertEqual(b.cash.isVisible(), mode == "Buyback")
            self.assertEqual(b.inventory.isVisible(), mode == "Limit sell")
            b.share(25)
            b.apply.click()
            d.check_budget()

    def test_forget_balance_clears_shortcuts_and_keeps_typed_cap_and_applied_size(self):
        d, b = self.setup, self.editor
        b.share(100)
        b.inventory.selectAll()
        QTest.keyClicks(b.inventory, "12")
        b.apply.click()
        applied = d.fields["total"].text()
        self.assertTrue(applied)
        d.forward.click()
        self.assertTrue(d.limits_page)
        # The shortcut data can expire before the operator locks the keys.
        b.expiry.timeout.emit()
        d.forget_balances()
        self.assertTrue(d.limits_page)
        self.assertFalse(d.by_budget.isChecked() or b.cash.text() or b.result.text())
        self.assertFalse(b.cash.isUndoAvailable() or b.inventory.isUndoAvailable())
        self.assertEqual(d.fields["total"].text(), applied)
        d.check_budget()
        d.back.click()
        d.by_budget.click()
        self.assertEqual(b.inventory.text(), "12")
        self.assertTrue(d.budget_pending())
        d.show_step(False, venue="NonKYC")
        self.assertFalse(b.cash.text() or b.inventory.text())

    def test_forget_balance_never_adopts_an_unapplied_or_stale_size(self):
        d, b = self.setup, self.editor
        b.share(25)
        b.cash.setText("6")
        b.apply.click()
        d.set_rules(replace(BOOK.rules, step=D("0.1")))
        self.assertTrue(d.budget_pending())
        d.forget_balances()
        self.assertTrue(d.by_budget.isChecked() and d.budget_pending())
        self.assertEqual(b.cash.text(), "6")
        self.assertFalse(b.inventory.text() or d.fields["total"].text())

    def test_strategy_switch_drops_size_invalidated_by_new_rules(self):
        d, b = self.setup, self.editor
        b.cash.setText("6")
        b.inventory.setText("100")
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "9.98")
        d.set_rules(replace(BOOK.rules, step=D("0.1")))
        self.assertTrue(d.budget_pending())
        d.mode.select("Limit sell")
        self.assertFalse(d.by_budget.isChecked() or d.fields["total"].text())

    def test_spread_and_duration_round_trip_without_changing_advanced_settings(self):
        d = self.setup
        d.clear_budget()
        d.fields["total"].setText("10")
        for index, minutes in enumerate((15, 60, 240, 720, 1440), start=1):
            d.presets.activated.emit(index)
            self.assertEqual(d.fields["minutes"].text(), str(minutes))
        d.spread.setFocus()
        QTest.keyClicks(d.spread, "2.50")
        self.assertEqual(d.fields["width"].text(), "125")
        d.advanced.click()
        self.assertFalse(d.spread.isVisible())
        d.fields["width"].setText("111.123456789012")
        d.simple.click()
        self.assertEqual(d.spread.text(), "2.22246913578024")
        d.spread.setText("0.4")
        d.forward.click()
        self.assertIs(d.invalid, d.spread)
        self.assertIn("twice", d.feedback.text())
        d.spread.clear()
        self.assertEqual(d.values()["width"], "100")
