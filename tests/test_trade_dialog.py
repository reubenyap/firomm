"""Exercise the real trading UI and journal against in-process exchange doubles."""

import json
import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from threading import enumerate as threads
from time import monotonic, sleep
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import Qt, QTimer
from PySide6.QtTest import QTest
from PySide6.QtWidgets import QApplication, QInputDialog, QMessageBox, QScrollArea

from firomm import mexc_feed, nonkyc_feed, trade_dialog, trade_drafts, trade_presets, trading
from firomm.execution import (
    BookRejected,
    Fill,
    Market,
    Report,
    Ticket,
    TradingError,
    new_id,
    pending,
    reconcile,
    reserve,
    verify_closed,
)
from firomm.live_limits import DAY_MS, Limits, assess, saved
from firomm.model import EPOCH, TRADING_VENUES, Command, Config, Rules, View
from firomm.reads import ReadError
from firomm.store import Store
from firomm.trade_dialog import TradeDialog
from firomm.ui import STYLE, Window
from firomm.vault import Entry, Vault, trading_slot
from firomm.worker import Worker
from tests import delete_widgets, refused
from tests.test_vault import sample


class HeartbeatTests(unittest.TestCase):
    def test_refresh_checks_the_previous_beat_before_replacing_it(self):
        with patch.object(trade_dialog, "time") as clock:
            clock.monotonic.side_effect = [10, 12, 14, 17]
            clock.time.side_effect = [100, 102, 104, 107]
            control = trade_dialog._Control(Event())
            self.assertFalse(control.is_set(heartbeat=True))
            self.assertFalse(control.is_set(heartbeat=True))
            self.assertTrue(control.is_set(heartbeat=True))
            self.assertTrue(control.abort.is_set())

    def test_slow_clock_drift_does_not_add_up_but_a_jump_still_stops(self):
        with patch.object(trade_dialog, "time") as clock:
            clock.monotonic.return_value = clock.time.return_value = 0
            control = trade_dialog._Control(Event())
            for beat in range(1, 6):
                # The clocks part by one second per heartbeat: five in all, never three at once.
                clock.monotonic.return_value, clock.time.return_value = beat, beat * 2
                self.assertFalse(control.is_set(heartbeat=True))
            clock.time.return_value += 4
            self.assertTrue(control.is_set())
            self.assertTrue(control.interrupted)

    def test_only_the_ui_heartbeat_keeps_a_session_alive(self):
        with patch.object(trade_dialog, "time") as clock:
            clock.monotonic.return_value = clock.time.return_value = 0
            control = trade_dialog._Control(Event())
            clock.monotonic.return_value = clock.time.return_value = 2
            self.assertFalse(control.is_set())
            # The worker's own polls do not count as a heartbeat.
            clock.monotonic.return_value = clock.time.return_value = 3
            self.assertTrue(control.is_set())
            self.assertTrue(control.interrupted)


class TradeDialogTests(unittest.TestCase):
    def setUp(self):
        self.app = QApplication.instance() or QApplication([])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.phrase = sample()
        self.entries = {venue: Entry(sample(), sample()) for venue in TRADING_VENUES}
        vault = Vault(self.profile)
        vault.unlock(self.phrase, create=True)
        for venue, entry in self.entries.items():
            vault.save(venue, Entry(sample(), sample()))
            vault.save(trading_slot(venue), entry)
        vault.lock()
        self.errors = self.enterContext(patch("sys.excepthook"))
        self.socket = self.enterContext(patch("socket.socket", side_effect=PermissionError))
        self.dns = self.enterContext(patch("socket.getaddrinfo", side_effect=PermissionError))
        self.addCleanup(self.check_guards)
        self.addCleanup(delete_widgets)
        # Cleanup waits between cancellation attempts. A scripted exchange never sleeps, and
        # a session thread must end before its fake clients are removed.
        self.enterContext(patch.object(trading, "_pause"))
        self.clients = {venue: Mock() for venue in self.entries}
        for factory in self.clients.values():
            client = factory.return_value
            client.preflight.return_value = Market(
                Rules(D("0.01"), D("0.1"), D(1), D(1)),
                D(1),
                D("1.02"),
                D(500),
                D(500),
                D(50),
                D(100),
                D("0.001"),
                total_firo=D(50),
                total_usdt=D(100),
                server_ms=EPOCH,
            )
            client.submit.return_value = client.query.return_value = Report("123", D(0), False, "Open")
            client.cancel.return_value = Report("123", D(0), True, "Canceled")
        self.enterContext(patch.dict(trade_dialog.CLIENTS, self.clients))
        self.enterContext(patch.object(trade_dialog, "INTERVAL", 0))
        # tests/test_confirm_delay.py covers the wait before a confirm button accepts a click.
        self.enterContext(patch.object(trade_dialog, "CONFIRM_DELAY_MS", 0))
        # Registered last of the fixture's own cleanups, so it runs once every dialog has
        # closed and before any of the fakes above is taken away.
        self.addCleanup(self.join_sessions, set(threads()))

    def join_sessions(self, before):
        """A session thread that outlives its test would meet the real exchange clients."""
        for thread in set(threads()) - before:
            if thread.name == "real-spot":
                thread.join(10)
                self.assertFalse(thread.is_alive(), "A real trading thread outlived its test.")

    def check_guards(self):
        attempts = refused.copy()
        refused.clear()
        self.assertEqual(attempts, [], "A real lookup or connection was attempted.")
        self.socket.assert_not_called()
        self.dns.assert_not_called()
        self.errors.assert_not_called()

    def wait(self, condition):
        deadline = monotonic() + 5
        while monotonic() < deadline:
            self.app.processEvents()
            if condition():
                return
            sleep(0.01)
        self.fail("Timed out waiting for real trading UI with fake exchange")

    def dialog(self, venue="MEXC"):
        d = TradeDialog(None, self.profile, venue, Event())
        d.setStyleSheet(STYLE)
        self.addCleanup(self.close_dialog, d)
        d.show()
        self.app.processEvents()
        return d

    def close_dialog(self, d):
        if d.control:
            d.halt()
            self.wait(lambda: d.control is None)
        d.close()

    def configure(self, d, mode="Limit buy"):
        # These tests fill the entire manual form in one pass.
        d.setup.advanced.click()
        d.mode.select(mode)
        self.assertEqual(d.mode.currentData(), mode)
        for name, value in {
            "total": "10",
            "limit": "1.01",
            "fee_pct": "0.2",
            "minutes": "1",
            "clip": "5",
            "participation": "5",
            "lower": "0.8",
            "upper": "1.2",
            "width": "100",
            "min_firo": "0",
            "max_firo": "80",
            "daily_usdt": "75",
            "loss_usdt": "5",
        }.items():
            if d.fields[name].isVisible():
                d.fields[name].setText(value)

    def unlock(self, d, action):
        if action in (d.test_mexc, d.test_order) and not d.diagnostics.isChecked():
            self.assertTrue(d.diagnostics.isVisible() and d.diagnostics.isEnabled())
            d.diagnostics.click()
        self.assertTrue(action.isVisible() and action.isEnabled())
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        action.click()
        self.assertFalse(d.phrase.text())

    def preview(self, d, mode="Limit buy"):
        self.configure(d, mode)
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertIn(mode, d.status.text())
        self.assertFalse(d.form.isEnabled() or d.phrase.isEnabled() or d.permission.isEnabled())
        self.assertFalse(
            d.confirm.isVisible() or d.confirm_transfer.isVisible() or d.confirm_fills.isVisible()
        )
        self.assertTrue(d.stop.isVisible() and d.start.isEnabled())
        self.assertEqual(d.start.text(), "Start real trading")
        self.assertIn(d.venue, d.consent.text())
        self.assertFalse(d.control.confirm.is_set())
        self.clients[d.venue].return_value.submit.assert_not_called()
        self.assertEqual(self.clients[d.venue].call_args.args[0], self.entries[d.venue])

    def test_reconciliation_publishes_new_funds_to_dashboard_and_shortcuts(self):
        d, client, transfer = self.balance_transfer("NonKYC")
        old = client.preflight.return_value
        transfer = replace(transfer, usdt=D(80), total_usdt=D(80))
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [old, transfer, fresh]
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.setup.budget.free_balances(), (D(100), D(50)))
        d.preview.click()
        self.wait(d.confirm_transfer.isVisible)
        self.assertIsNone(d.setup.budget.balance)
        d.confirm_transfer.click()
        self.wait(lambda: d.control is None)
        checked_at = d.dashboard.balance_checked_at
        self.assertEqual(d.setup.budget.balance[2], checked_at)
        self.assertEqual([v.text() for v in d.dashboard.available], ["52 FIRO", "80 USDT"])
        self.assertEqual(d.setup.budget.free_balances(), (D(80), D(52)))
        d.setup.simple.click()
        d.setup.by_budget.click()
        d.setup.budget.share(10)
        self.assertEqual(d.setup.budget.cash.text(), "8")
        d.lock_now.click()
        self.assertTrue(d.dashboard.balances.isHidden())
        client.submit.assert_not_called()

    def test_locked_reconciliation_cannot_restore_private_balances(self):
        d, client, transfer = self.balance_transfer("NonKYC")
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, fresh]
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        d.timer.stop()
        d.confirm_transfer.click()
        d.lock_now.click()
        self.assertNotIn("52", d.status.text())
        d.timer.start()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.held.unlocked)
        self.assertIsNone(d.setup.budget.balance)
        self.assertTrue(d.dashboard.balances.isHidden())
        self.assertNotIn("52", d.status.text())
        self.assertIn("Transfer recorded", d.status.text())
        exposure = assess(self.profile, d.read_plan().limits, fresh, (), fresh.fee, venue=d.venue)
        self.assertEqual(exposure.firo, D(52))
        client.submit.assert_not_called()

    def test_lock_during_transfer_clears_generated_inventory_and_size(self):
        d, client, transfer = self.balance_transfer("NonKYC")
        d.mode.select("Two-sided range")
        generated = [d.fields[k] for k in ("total", "clip", "target_firo")]
        for field in generated:
            field.clear()
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, transfer, fresh]
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["target_firo"].text(), "52")
        self.assertTrue(all(field.text() for field in generated))
        d.preview.click()
        self.wait(d.confirm_transfer.isVisible)
        d.timer.stop()
        d.confirm_transfer.click()
        d.lock_now.click()
        d.timer.start()
        self.wait(lambda: d.control is None)
        self.assertIn("Transfer recorded", d.status.text())
        for field in generated:
            self.assertFalse(field.text() or field.isUndoAvailable())
        client.submit.assert_not_called()

    def test_locked_transfer_distinguishes_discard_from_failed_recheck(self):
        d, client, transfer = self.balance_transfer("NonKYC")
        client.preflight.return_value = transfer
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        d.lock_now.click()
        self.wait(lambda: d.control is None)
        self.assertIn("Pending check discarded", d.status.text())
        self.assertNotIn("52", d.status.text())
        client.preflight.assert_called_once()

        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        client.preflight.side_effect = TradingError("Private error about 52 FIRO")
        d.timer.stop()
        d.confirm_transfer.click()
        d.lock_now.click()
        d.timer.start()
        self.wait(lambda: d.control is None)
        self.assertIn("Balance change not confirmed", d.status.text())
        self.assertNotIn("52", d.status.text())
        self.assertTrue(d.dashboard.balances.isHidden())
        self.assertIsNone(d.setup.budget.balance)
        client.preflight.side_effect = None
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        client.submit.assert_not_called()

    def test_setup_keeps_account_request_timestamp_and_original_shortcut_expiry(self):
        d = self.dialog("NonKYC")
        original = trade_dialog.setup_preflight
        measured = []

        def delayed_snapshot(venue, client, control):
            market = original(venue, client, control)
            # The balance read happened eight seconds before later requests finished.
            control.checked_at -= 8
            measured.append(control.checked_at)
            return market

        with patch.object(trade_dialog, "setup_preflight", side_effect=delayed_snapshot):
            self.unlock(d, d.balances)
            self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.balance_checked_at, measured[0])
        self.assertEqual(d.setup.budget.balance[2], measured[0])
        self.assertLessEqual(d.setup.budget.expiry.interval(), 52_000)
        self.assertIn("Checked 8s ago", d.dashboard.balance_age.text())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_fixed_inventory_warning_retires_private_holdings_on_lock_revoke_or_edit(self):
        for action in ("F12", "revoke", "edit"):
            with self.subTest(action=action):
                w = self.open_desk()
                d = w.real_dialog
                d.exchange.setCurrentText("NonKYC")
                d.mode.select("Two-sided range")
                d.setup.advanced.click()
                d.setup.fixed_size.click()
                client = self.clients["NonKYC"].return_value
                client.preflight.return_value = replace(
                    client.preflight.return_value,
                    bid=D("0.57045"),
                    ask=D("0.58198"),
                    firo=D("107.531"),
                    total_firo=D("107.531"),
                    rules=Rules(D("0.00001"), D("0.0001"), D(0), D(1)),
                )
                for name, text in {
                    "total": "3",
                    "clip": "2",
                    "lower": "0.50",
                    "upper": "0.65",
                    "width": "100",
                    "min_firo": "99",
                    "max_firo": "108",
                    "target_firo": "100",
                    "minutes": "5",
                    "fee_pct": "0.2",
                    "daily_usdt": "15",
                    "loss_usdt": "5",
                    "participation": "5",
                }.items():
                    d.fields[name].setText(text)
                self.unlock(d, d.preview)
                self.wait(lambda d=d: d.control is None)
                self.assertIn("107.531 held", d.status.text())
                self.assertFalse(d.review_fixed.isVisible())
                if action == "F12":
                    QTest.keyClick(d, Qt.Key_F12)
                    self.assertFalse(d.held.unlocked)
                elif action == "revoke":
                    d.permission.click()
                else:
                    d.fields["max_firo"].setText("120")
                self.assertNotIn("107.531", d.status.text())
                client.submit.assert_not_called()
                w.close()
                w.worker.close()

    def test_idle_lock_invalidates_open_preset_even_inside_naming(self):
        d, client = self.nonkyc_range(firo="107.531")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["target_firo"].text(), "107.531")

        def name(*args):
            d.held._seen -= trade_dialog.KEY_IDLE
            d.key_tick()
            return "Old holdings", True

        def save(dialog):
            with patch.object(QInputDialog, "getText", side_effect=name):
                dialog.save_current()
            self.assertFalse(d.held.unlocked)
            self.assertIsNone(dialog.current)
            self.assertFalse(dialog.save_button.isEnabled())
            self.assertEqual(dialog.items, {})
            self.assertNotIn("107.531", dialog.detail.toPlainText())
            return 0

        with patch.object(trade_presets.PresetDialog, "exec", save):
            d.open_presets()
        self.assertEqual(trade_presets.read_presets(self.profile), {})
        client.submit.assert_not_called()

    def test_simple_wizard_preserves_one_plan_and_reveals_invalid_advanced_fields(self):
        d = self.dialog()
        setup = d.setup
        self.assertTrue(setup.simple.isChecked())
        d.mode.select("Two-sided range")
        self.assertTrue(d.fields["clip"].isVisible())
        self.assertFalse(d.limit_box.isVisible())
        self.assertTrue(d.fields["participation"].isVisible())
        setup.forward.click()
        self.assertIs(setup.invalid, d.fields["total"])
        self.assertTrue(setup.feedback.isVisible())
        for key, value in {
            "total": "10",
            "minutes": "5",
            "fee_pct": "0.2",
            "clip": "2",
            "lower": "0.9",
            "upper": "1.1",
        }.items():
            d.fields[key].setText(value)
        self.assertNotEqual(d.preview.objectName(), "primary")
        for key, invalid in (("clip", "11"), ("upper", "0.8")):
            valid = d.fields[key].text()
            d.fields[key].setText(invalid)
            setup.forward.click()
            self.assertIs(setup.invalid, d.fields[key])
            self.assertFalse(setup.limits_page)
            d.fields[key].setText(valid)
        setup.forward.click()
        self.assertEqual(d.preview.objectName(), "primary")
        self.assertTrue(d.limit_box.isVisible() and setup.back.isVisible())
        self.assertFalse(d.fields["total"].isVisible())
        for key, value in zip(trade_dialog._LIMITS, ("0", "100", "80", "2"), strict=True):
            d.fields[key].setText(value)
        plan = d.read_plan()
        self.assertEqual(
            (plan.width, plan.participation, plan.tolerance_bp, plan.max_age), (100, 5, 10, 180)
        )
        self.assertEqual(d.dashboard.metrics[1].value.text(), "11.022")
        setup.advanced.click()
        self.assertEqual(plan, d.read_plan())
        d.fields["width"].setText("125")
        d.fields["max_age"].setText("60")
        d.private_updates.setChecked(True)
        setup.simple.click()
        self.assertEqual(d.read_plan(), replace(plan, width=D(125), max_age=60, private_updates=True))
        self.assertIn("1.25%", d.dashboard.summary.text())
        self.assertIn("Private MEXC", d.dashboard.summary.text())
        setup.advanced.click()
        d.fields["max_age"].setText("22")
        setup.simple.click()
        self.unlock(d, d.preview)
        self.assertTrue(setup.advanced.isChecked())
        self.assertIs(setup.invalid, d.fields["max_age"])
        self.wait(lambda: not setup.invalid.visibleRegion().isEmpty())
        self.assertFalse(d.phrase.text())
        self.clients["MEXC"].assert_not_called()

    def test_simple_limits_feedback_and_advanced_disclosure(self):
        d = self.dialog()
        d.mode.select("Buyback")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertFalse(d.fields["daily_usdt"].isVisible())
        self.assertTrue(d.fields["daily_usdt"].text())
        d.fields["daily_usdt"].clear()
        self.unlock(d, d.preview)
        self.assertTrue(d.setup.limits_page)
        self.assertIs(d.setup.invalid, d.fields["daily_usdt"])
        self.assertIn("Daily order value", d.setup.feedback.text())
        d.fields["daily_usdt"].setText("100")
        self.assertFalse(d.setup.feedback.isVisible())
        d.setup.back.click()
        self.assertEqual(d.mode.currentData(), "Buyback")
        self.assertFalse(d.setup.limits_page)
        self.clients["MEXC"].return_value.preflight.assert_called_once()
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_monitor_recovery_receipt_and_return_to_setup(self):
        w = self.open_desk()
        d = w.real_dialog
        client = self.clients["MEXC"].return_value
        client.submit.side_effect = [
            Report("bid1", D(0), False, "NEW"),
            Report("ask1", D(0), False, "NEW"),
        ]
        client.fills.return_value = (
            Fill("trade1", EPOCH, D("0.99"), D(1), D("0.99"), D("0.00099"), "USDT", True),
        )
        # The ask's cancellation fails in cleanup and in each of its eight retries.
        client.cancel.side_effect = [
            Report("bid1", D(1), True, "PARTIALLY_CANCELED", D("0.99")),
            *[TimeoutError()] * 9,
            Report("ask1", D(0), True, "Canceled"),
        ]
        d.mode.select("Two-sided range")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        d.setup.forward.click()
        self.assertTrue(d.limit_box.isVisible())
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertFalse(d.setup.isVisible() or d.access.isVisible())
        self.assertTrue(d.lock_now.isVisible())
        self.assertTrue(d.whole_session.isVisible())
        self.assertIn("Confirm in", d.whole_session.countdown.text())
        self.assertIn("MEXC", d.whole_session.venue.text())
        self.assertEqual(d.whole_session.cap.text(), "2.4 FIRO")
        self.assertFalse(d.close_button.isEnabled())
        self.assertIn("Range 0.95 to 1.07 USDT", d.dashboard.summary.text())
        self.assertIn("real orders on MEXC", d.consent.text())
        self.assertIn("whole session", d.consent.text())
        self.assertTrue(d.start.isEnabled())
        self.assertTrue(d.confirm.isHidden())
        self.assertEqual(d.stop.text(), "Discard preview")
        self.assertTrue(d.checked_market.view.isHidden())
        client.submit.assert_not_called()
        buy, sell = d.dashboard.sides.values()
        self.assertIn("Proposed", buy.title.text())
        self.assertIn("Proposed", sell.title.text())
        # The two mocked preflights can finish in the same clock tick on Windows.
        # Supply distinct book times so the chart can deduplicate repeated updates.
        market = client.preflight.return_value
        now = monotonic()
        books = [market.display_book("MEXC", at) for at in (now - 1, now)]
        client.preflight.side_effect = [replace(market, depth=book) for book in books]
        d.start.click()
        self.assertEqual(d.stop.text(), "Stop and cancel")
        self.assertFalse(d.whole_session.isVisible())
        self.assertIn("session running", d.lock_state.text())
        self.wait(lambda: "Open" in sell.title.text())
        self.assertIn("Open", buy.title.text())
        self.assertIn("left", d.clock.text())
        self.assertIn("Account checked", d.dashboard.age.text())
        plot = d.checked_market.plot
        self.assertEqual(list(plot.samples), [(book.at / 1000, book.mid) for book in books])
        self.assertEqual(len(plot.markers), 2)
        d.checked_market.view.setCurrentIndex(3)
        self.assertTrue(plot.trend)
        self.assertEqual(plot.span, 900)
        self.assertFalse(plot.grab().isNull())
        self.assertIn("unavailable", d.dashboard.metrics[0].note.text())
        self.assertEqual(d.dashboard.metrics[2].value.text(), "4.848 / 5.136")
        self.assertIn("to loss stop", d.dashboard.metrics[2].note.text())
        self.assertRegex(d.activity.toPlainText(), r"\d\d:\d\d:\d\d UTC   buy ")
        self.assertFalse(d.log.isVisible())
        self.assertTrue(d.stop.isVisible())
        scroll = d.scroll.verticalScrollBar()
        scroll.setValue(scroll.maximum())
        d.operation_status.action.click()
        self.assertEqual(scroll.value(), 0)
        self.assertFalse(d.control.abort.is_set())
        with patch.object(d, "alert_operator") as alert:
            QTest.keyClick(d.stop, Qt.Key_F12)
            self.wait(lambda: d.control is None)
            alert.assert_called_once()
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertFalse(plot.samples or plot.markers or plot.trend)
        self.assertIn("Partially filled, remainder canceled", buy.title.text())
        self.assertIn("1 fill, average 0.99,", d.log.toPlainText())
        self.assertIn("May still be live", sell.title.text())
        self.assertIn("Up to 2.4 FIRO remaining", sell.note.text())
        self.assertTrue(sell.copy_id.isVisible())
        with patch.object(QApplication, "clipboard") as clipboard:
            sell.copy_id.click()
            clipboard.return_value.setText.assert_called_once_with("ask1")
        self.assertFalse(d.activity.toPlainText())
        self.assertFalse(d.return_button.isVisible() or d.preview.isVisible())
        # Stopping a running session keeps the keys, so recovery needs no retyping.
        self.assertTrue(d.held.unlocked and d.permission.isChecked())
        d.cancel.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.heading.text(), "Session receipt")
        self.assertIn("Bought 1 FIRO at 0.99 USDT on average", d.dashboard.summary.text())
        self.assertIn("Fees paid 0.00099 USDT", d.dashboard.summary.text())
        self.assertEqual([t.value.text() for t in d.dashboard.results], ["0.99", "—", "—"])
        self.assertIn("Cash change -0.99099 USDT", d.dashboard.breakdown.text())
        self.assertFalse(sell.copy_id.isVisible())
        self.assertTrue(d.return_button.isVisible())
        self.assertTrue(d.lock_now.isVisible())
        d.return_button.click()
        self.assertTrue(d.setup.isVisible() and d.preview.isVisible())
        self.assertFalse(d.phrase.text() or d.confirm.text())
        # The session's settings come back, including the values that were suggested.
        self.assertEqual(d.mode.currentData(), "Two-sided range")
        self.assertEqual(d.fields["total"].text(), "2.4")
        self.assertTrue(d.fields["daily_usdt"].text())
        # Not the suggested target or its skew: the one-sided switch beside them is never stored.
        self.assertFalse(d.fields["target_firo"].text() or d.fields["skew_bp"].text())
        self.assertFalse(d.setup.one_sided.isChecked())
        self.assertEqual(client.submit.call_count, 2)

    def test_session_receipt_and_settings_reuse_do_not_authorize_more_orders(self):
        d = self.dialog()
        d.resize(960, 600)
        d.setup.notify_end.setChecked(True)
        client = self.clients["MEXC"].return_value
        client.submit.return_value = Report("bid1", D(10), True, "FILLED", D("10.1"))
        client.fills.return_value = (
            Fill("trade1", EPOCH, D("1.01"), D(10), D("10.1"), D("0.01"), "USDT", False),
        )
        self.preview(d)
        with patch.object(d, "alert_operator") as alert:
            d.start.click()
            self.wait(lambda: d.control is None)
            alert.assert_called_once_with(completed=True)
        self.app.processEvents()
        self.assertEqual(d.scroll.verticalScrollBar().value(), 0)
        volume, holding, equity = d.dashboard.results
        self.assertEqual((volume.value.text(), holding.value.text()), ("10.1", "-0.11"))
        self.assertIn("1 taker", d.dashboard.performance_heading.text())
        self.assertIn("1 settled fill", d.dashboard.performance_heading.text())
        self.assertIn("1 fully filled", d.dashboard.sides["buy"].note.text())
        self.assertEqual(equity.value.text(), "-0.11")
        self.assertIn("Hold value 150 USDT", holding.note.text())
        self.assertIn("149.89 USDT", equity.note.text())
        d.return_button.click()
        d.lock_now.click()
        d.fields["total"].setText("5")
        d.fields["daily_usdt"].setText("60")

        def reuse(dialog):
            dialog.session.setCurrentIndex(1)
            self.assertIn("P&L vs holding -0.11 USDT at last bid 1 USDT", dialog.session_summary.text())
            self.assertTrue(dialog.use_settings.isEnabled())
            dialog.use_settings.click()
            return dialog.result()

        with patch.object(trade_dialog.TradeHistory, "exec", reuse):
            d.show_history()
        self.assertEqual(d.fields["total"].text(), "10")
        self.assertEqual(d.fields["daily_usdt"].text(), "60")
        self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.control)
        self.assertTrue(volume.isHidden())
        client.submit.assert_called_once()

    def check_throttle_alert(self, notify_end):
        d = self.dialog()
        self.configure(d)
        d.private_updates.setChecked(True)
        d.setup.notify_end.setChecked(notify_end)
        client = self.clients["MEXC"].return_value
        client.submit.return_value = Report("bid1", D(10), True, "FILLED", D("10.1"))
        client.fills.return_value = (
            Fill("trade1", EPOCH, D("1.01"), D(10), D("10.1"), D("0.01"), "USDT", False),
        )
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        with (
            patch.object(trading, "PrivateStream") as stream,
            patch.object(d, "alert_operator") as alert,
        ):
            stream.return_value.throttled = False

            def throttle_on_close():
                stream.return_value.throttled = True
                stream.call_args.args[1].set()

            stream.return_value.close.side_effect = throttle_on_close
            d.start.click()
            self.wait(lambda: d.control is None)
            alert.assert_called_once_with()
        self.assertIn(
            "MEXC paused requests during this session. Every tracked order was verified closed. "
            "Session ended. Bought 10 FIRO, sold 0 FIRO.",
            d.status.text(),
        )
        self.assertIsNone(pending(self.profile))
        # Every order is verified closed, so the error leaves the receipt its valuation.
        self.assertEqual([t.value.text() for t in d.dashboard.results], ["10.1", "-0.11", "-0.11"])
        history = trade_dialog.TradeHistory(None, self.profile, d.venue)
        history.session.setCurrentIndex(1)
        self.assertIn("P&L vs holding -0.11 USDT at last bid 1 USDT", history.session_summary.text())
        history.close()

    def test_private_throttle_alerts_even_with_end_alerts_disabled(self):
        self.check_throttle_alert(False)

    def test_private_throttle_takes_priority_over_end_alerts(self):
        self.check_throttle_alert(True)

    def test_receipt_after_a_loss_stop_or_a_range_exit_is_valued_at_the_bid_that_ended_it(self):
        # Each session buys 5 FIRO at 0.99 while the bid is 1: a gain of 0.04505 USDT at that
        # bid. The check before the ask then meets a lower bid, which ends the session.
        refused = BookRejected("Range crossed or uncertain. Stopping both quotes.", D("0.95"))
        for venue, bid, ending, holding, account in (
            # The loss stop values the account at the bid of a book the monitor also gets.
            ("MEXC", "0.9", "Daily loss stop", "-0.45495", "-5.45495"),
            # The range guard refuses its book, which never reaches the monitor.
            ("NonKYC", "0.95", "Range crossed", "-0.20495", "-2.70495"),
        ):
            with self.subTest(ending=ending):
                d = self.dialog(venue)
                client = self.clients[venue].return_value
                market = client.preflight.return_value
                fallen = replace(market, bid=D(bid), ask=D(bid) + D("0.02"))
                client.submit.return_value = Report("bid1", D(5), True, "FILLED", D("4.95"))
                client.fills.return_value = (
                    Fill("trade1", EPOCH, D("0.99"), D(5), D("4.95"), D("0.00495"), "USDT", True),
                )
                self.preview(d, "Two-sided range")
                client.preflight.side_effect = [market, fallen if venue == "MEXC" else refused]
                control = d.control
                # The window answers only after the session thread has ended, and late at that.
                d.timer.stop()
                d.start.click()
                events = control.events.queue
                self.wait(lambda events=events: len(events) and events[-1][0] == "done")
                control.beat -= 4
                d.timer.start()
                self.wait(lambda d=d: d.control is None)
                self.assertIn(ending, d.status.text())
                self.assertNotIn("Desktop interrupted", d.status.text())
                # The end is timed after an error too, so the receipt can give the bid's age.
                self.assertIsNotNone(control.ended_at)
                self.assertIsNone(pending(self.profile))
                client.submit.assert_called_once()
                results = [tile.value.text() for tile in d.dashboard.results]
                self.assertEqual(results, ["4.95", holding, account])
                self.assertTrue(d.dashboard.performance_heading.text().endswith(f"Last bid {bid} USDT"))
                history = trade_dialog.TradeHistory(None, self.profile, venue)
                history.session.setCurrentIndex(1)
                summary = history.session_summary.text()
                self.assertIn(f"P&L vs holding {holding} USDT at last bid {bid} USDT", summary)
                history.close()
                d.close()

    def test_receipt_gives_the_age_of_a_bid_checked_long_before_the_session_ended(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        client.submit.return_value = Report("bid1", D(10), True, "FILLED", D("10.1"))
        client.fills.return_value = (
            Fill("trade1", EPOCH, D("1.01"), D(10), D("10.1"), D("0.01"), "USDT", False),
        )
        self.preview(d)
        control = d.control
        # Hold the monitor back until the session thread has ended and recorded when.
        d.timer.stop()
        d.start.click()
        events = control.events.queue
        self.wait(lambda: len(events) and events[-1][0] == "done")
        valued = [update.mark_at for stage, update in events if stage == "snapshot"][-1]
        self.assertTrue(0 <= control.ended_at - valued < 5)
        # As if verifying closure had then taken three more minutes.
        control.ended_at = valued + 185.5
        # The window then stalled as well. A session that ended normally keeps its valuation.
        control.beat -= 4
        d.timer.start()
        self.wait(lambda: d.control is None)
        heading = d.dashboard.performance_heading.text()
        self.assertTrue(heading.endswith("Last bid 1 USDT, checked 3 min before the session ended"))

    def test_sleep_after_a_stop_request_withholds_the_valuation(self):
        d = self.dialog()
        self.preview(d)
        control = d.control
        d.start.click()
        self.wait(lambda: d.dashboard.start is not None)
        # The member stops the session. While its order is cancelled the computer sleeps: the
        # wall clock moves on, and the monotonic clock that times the last bid does not.
        d.timer.stop()
        d.stop.click()
        events = control.events.queue
        self.wait(lambda: len(events) and events[-1][0] == "done")
        control.offset -= 7200
        d.timer.start()
        self.wait(lambda: d.control is None)
        self.assertIn("Session ended", d.status.text())
        self.assertFalse(control.interrupted)
        self.assertEqual([t.value.text() for t in d.dashboard.results], ["0", "—", "—"])

    def test_grouping_failure_does_not_obscure_the_journal_or_receipt(self):
        d = self.dialog()
        self.preview(d)
        client = self.clients["MEXC"].return_value
        client.submit.return_value = Report("bid1", D(0), True, "Canceled")
        with patch.object(trade_dialog, "save_session", side_effect=TradingError("group")):
            d.start.click()
            self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.heading.text(), "Session receipt")
        self.assertIn("Could not group", d.status.text())
        self.assertIn("bid1", d.log.toPlainText())
        self.assertIsNone(pending(self.profile))
        self.assertTrue(d.return_button.isVisible())

    def test_generic_background_notification_does_not_include_financial_details(self):
        d = self.dialog()
        with (
            patch.object(trade_dialog, "QSystemTrayIcon") as tray,
            patch.object(d, "isActiveWindow", return_value=False),
        ):
            d.alert_operator()
            tray.return_value.showMessage.assert_called_once_with(
                "FiroMM", "Trading needs attention. Check your orders.", tray.Warning
            )
            d.alert_operator(completed=True)
            tray.return_value.showMessage.assert_called_with(
                "FiroMM", "Session ended. Review the receipt.", tray.Information
            )

    def test_fresh_profile_offers_public_prices_paper_and_key_setup(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        d = self.dialog()
        self.assertIn("Paper trading", d.access_title.text())
        self.assertTrue(d.market.toggle.isVisible() and d.market.toggle.isEnabled())
        self.assertEqual(d.market.toggle.text(), "Connect prices")
        self.assertFalse(d.setup.notify_end.isChecked() or d.market.timer.isActive())
        with patch.object(d, "manage_keys") as keys:
            self.assertTrue(d.keys.isVisible() and d.keys.isEnabled())
            self.assertTrue(d.setup.forward.isVisible())
            for widget in (d.permission, d.phrase, d.suggest, d.balances, d.diagnostics, d.preview):
                self.assertFalse(widget.isVisible())
            d.keys.click()
            keys.assert_called_once()
        self.clients["MEXC"].assert_not_called()

    def test_suggestions_are_read_only_and_require_a_separate_preview(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                d = self.dialog(venue)
                d.mode.select("Two-sided range")
                for field in (
                    *d.fields.values(),
                    d.mode,
                    d.exchange,
                    d.suggest,
                    d.phrase,
                    d.permission,
                ):
                    self.assertTrue(field.toolTip(), field.accessibleName())
                d.suggest.click()
                self.clients[venue].assert_not_called()
                self.unlock(d, d.suggest)
                self.wait(lambda d=d: d.control is None)
                client = self.clients[venue].return_value
                client.preflight.assert_called_once()
                client.submit.assert_not_called()
                client.test_order.assert_not_called()
                self.assertEqual(d.dashboard.available[0].text(), "50 FIRO")
                self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
                self.assertIsNone(saved(self.profile, venue=venue))
                plan = d.read_plan()
                self.assertEqual((plan.target_firo, plan.total, plan.width), (50, D("2.4"), 100))
                self.assertFalse(plan.private_updates)
                self.assertTrue(d.held.unlocked and not d.phrase.isVisible())
                d.preview.click()
                self.wait(d.start.isVisible)
                self.assertEqual(client.preflight.call_count, 2)
                client.submit.assert_not_called()
                d.stop.click()
                self.wait(lambda d=d: d.control is None)
                d.close()

    def test_manual_suggestions_size_limits_for_the_retained_order(self):
        snap = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["mexc"]
        bid, bid_qty = map(D, snap["depth"]["bids"][0])
        ask, ask_qty = map(D, snap["depth"]["asks"][0])
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value = replace(
            client.preflight.return_value,
            rules=mexc_feed._rules(snap["defaultSymbols"], snap["exchangeInfo"]),
            bid=bid,
            bid_qty=bid_qty,
            ask=ask,
            ask_qty=ask_qty,
            firo=D(1000),
            total_firo=D(1000),
            usdt=D(1000),
            total_usdt=D(1000),
            fee=D(".002"),
        )
        d = self.dialog()
        for mode, price, low, high in (
            ("Limit buy", "", D(1000), D(1010)),
            ("Limit sell", "0.6", D("989.98"), D(1000)),
        ):
            with self.subTest(mode=mode):
                d.mode.select(mode)
                d.fields["total"].setText("10")
                d.fields["limit"].setText(price)
                self.unlock(d, d.suggest)
                self.wait(lambda: d.control is None)
                plan = d.read_plan()
                self.assertEqual((plan.limit, plan.total), (D(price) if price else bid, 10))
                self.assertEqual((plan.limits.min_firo, plan.limits.max_firo), (low, high))
                self.assertEqual(plan.limits.daily_usdt, plan.limit * 10)
                self.assertIsNone(d.setup.limits_issue())
                trading.preview(plan, market, self.profile)
        client.submit.assert_not_called()

    def test_manual_order_keeps_tighter_edits_and_warns_in_limits(self):
        d = self.dialog()
        d.mode.select("Limit buy")
        d.fields["total"].setText("10")
        d.fields["max_firo"].setText("55")
        d.fields["daily_usdt"].setText("4")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["max_firo"].text(), "55")
        self.assertEqual(d.setup.limits_issue().field, "max_firo")
        self.assertIn("Review", d.check_buttons["Limits"].text())
        d.fields["max_firo"].setText("60")
        self.assertEqual(d.fields["daily_usdt"].text(), "4")
        self.assertEqual(d.setup.limits_issue().field, "daily_usdt")
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_paced_total_conflicts_with_generated_limits(self):
        client = self.clients["NonKYC"].return_value
        for mode, field, capacity in (
            ("Buyback", "max_firo", "4.9"),
            ("Liquidation", "min_firo", "2.4"),
        ):
            with self.subTest(mode=mode):
                d = self.dialog("NonKYC")
                d.mode.select(mode)
                d.fields["total"].setText("20")
                self.unlock(d, d.suggest)
                self.wait(lambda d=d: d.control is None)
                plan = d.read_plan()
                self.assertEqual(plan.total, D(20))
                issue = d.setup.limits_issue()
                self.assertIsNotNone(issue)
                self.assertEqual(issue.field, field)
                self.assertIn(f"{capacity} FIRO", str(issue))
                self.assertIn("20 FIRO", str(issue))
                self.assertIn(str(issue), d.status.text())
                self.assertIn("Review", d.check_buttons["Limits"].text())
                d.preview.click()
                self.wait(d.start.isVisible)
                self.assertIn(str(issue), d.status.text())
                self.assertEqual(d.plan.limits, plan.limits)
                d.stop.click()
                self.wait(lambda d=d: d.control is None)
                # A typed limit can be more restrictive than the generated one.
                d.fields["daily_usdt"].setText("2")
                d.suggest.click()
                self.wait(lambda d=d: d.control is None)
                self.assertEqual(d.read_plan().limits.daily_usdt, D(2))
                self.assertEqual(d.setup.limits_issue().field, "daily_usdt")
                d.fields["total"].setText("0")
                self.assertIsNone(d.setup.limits_issue())
                self.assertNotIn("Review", d.check_buttons["Limits"].text())
                d.fields["daily_usdt"].clear()
                d.close()
        client.submit.assert_not_called()

    def test_nonkyc_simple_balance_check_fills_both_steps_without_arming(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        client = self.clients["NonKYC"].return_value
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        client.preflight.assert_called_once()
        self.assertFalse(d.problems)
        plan = d.read_plan()
        self.assertEqual((plan.total, plan.clip), (D("2.4"), D("2.4")))
        self.assertIsNone(plan.target_firo)
        self.assertEqual(d.setup.spread.text(), "2")
        self.assertTrue(d.setup.range_note.isVisible())
        self.assertIn("Session cap", d.setup.labels["total"].text())
        d.setup.forward.click()
        self.assertTrue(d.setup.limits_page)
        self.assertTrue(all(d.fields[k].text() for k in trade_dialog._LIMITS))
        self.assertIn("2.4 FIRO per order", d.dashboard.metrics[0].note.text())
        self.assertIsNone(saved(self.profile, venue="NonKYC"))
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
        client.submit.assert_not_called()
        d.lock_now.click()
        for k in ("total", "clip", *trade_dialog._LIMITS):
            self.assertFalse(d.fields[k].text() or d.fields[k].isUndoAvailable())

    def nonkyc_range(self, *, firo=100, bid_qty=500):
        # Keep the captured prices and increments. Supply enough synthetic depth
        # to isolate sizing and form behavior from the separate depth guard.
        sample = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"]
        book = sample["book"]
        client = self.clients["NonKYC"].return_value
        client.preflight.return_value = replace(
            client.preflight.return_value,
            rules=nonkyc_feed._rules(sample["market"], book["timestamp"]),
            bid=D(book["bids"][0]["price"]),
            ask=D(book["asks"][0]["price"]),
            bid_qty=D(bid_qty),
            fee=D("0.002"),
            firo=D(firo),
            total_firo=D(firo),
        )
        self.addCleanup(client.submit.assert_not_called)
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        return d, client

    def test_unlimited_suggest_and_preview_fund_the_current_depth_share(self):
        d = self.dialog()
        d.mode.select("Two-sided range")
        client = self.clients["MEXC"].return_value
        client.preflight.return_value = replace(
            client.preflight.return_value, bid_qty=D(40), ask_qty=D(40), usdt=D(3), total_usdt=D(3)
        )
        d.fields["total"].setText("0")
        d.fields["clip"].setText("10")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().clip, 10)
        self.assertIsNone(d.setup.sizing_issue())
        d.setup.forward.click()
        d.preview.click()
        self.wait(d.start.isVisible)
        for tile in d.dashboard.sides.values():
            self.assertIn("2 FIRO", tile.value.text())
        client.submit.assert_not_called()

    def test_nonkyc_unlock_shows_funds_and_explains_thin_depth_before_confirmation(self):
        d, client = self.nonkyc_range()
        d.resize(1024, 680)
        client.preflight.return_value = replace(
            client.preflight.return_value,
            rules=Rules(D(".00001"), D(".0001"), D(0), D(1)),
            bid=D(".57045"),
            ask=D(".58198"),
            bid_qty=D("2.02610000"),
            ask_qty=D("2.01340000"),
            total_firo=D("107.5"),
            total_usdt=D("103.75"),
        )
        d.permission.click()
        self.assertIn("check balances", d.unlock_button.text())
        d.phrase.setText(self.phrase)
        d.unlock_button.click()
        self.wait(lambda: d.control is None)
        self.app.processEvents()
        client.preflight.assert_called_once()
        self.assertTrue(d.dashboard.balances.isVisible())
        self.assertFalse(d.scroll.isAncestorOf(d.dashboard.balances))
        self.assertEqual([v.text() for v in d.dashboard.available], ["100 FIRO", "100 USDT"])
        self.assertEqual(
            [v.text() for v in d.dashboard.unavailable], ["7.5 unavailable", "3.75 unavailable"]
        )
        self.assertTrue(d.review_fixed.isVisible())
        self.assertFalse(d.setup.fixed_size.isChecked() or d.start.isVisible())
        self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
        self.assertTrue(
            d.scroll.viewport()
            .rect()
            .contains(d.review_fixed.mapTo(d.scroll.viewport(), d.review_fixed.rect().center()))
        )
        self.assertIn("minimum 1.7531 FIRO", d.status.text())
        self.assertIn("minimum 1.7183 FIRO", d.status.text())
        self.assertNotIn("0 FIRO and 1 USDT", d.status.text())
        self.assertTrue(d.fields["daily_usdt"].text())
        d.fields["clip"].setText("2")
        d.setup.forward.click()
        d.preview.click()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.dashboard.balances.isVisible() and d.review_fixed.isVisible())
        self.assertIn("35.0620 FIRO needed", d.status.text())
        self.assertIn("34.3660 FIRO needed", d.status.text())
        d.review_fixed.click()
        self.assertTrue(d.setup.fixed_size.isVisible())
        self.assertFalse(d.setup.fixed_size.isChecked() or d.start.isVisible())
        self.assertEqual(client.preflight.call_count, 2)
        d.setup.fixed_size.click()
        self.assertFalse(d.review_fixed.isVisible())
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertIn("real orders on NonKYC", d.consent.text())
        self.assertIn("Fixed size ignores market depth", d.consent.text())
        self.assertNotIn("Unlimited", d.consent.text())
        self.assertFalse(d.dashboard.balances.isVisible())
        for tile in d.dashboard.sides.values():
            self.assertIn("2 FIRO", tile.value.text())
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.dashboard.balances.isVisible())
        d.exchange.setCurrentText("MEXC")
        self.assertFalse(d.dashboard.balances.isVisible())
        self.assertFalse(any(item.text() for item in d.dashboard.available))
        self.clients["MEXC"].assert_not_called()
        self.assertIsNone(saved(self.profile, venue="NonKYC"))

    def test_permission_after_local_unlock_checks_balances_once_and_lock_discards_result(self):
        d = self.dialog("NonKYC")
        client = self.clients["NonKYC"].return_value
        d.phrase.setText(self.phrase)
        d.unlock_button.click()
        client.preflight.assert_not_called()
        self.assertFalse(d.dashboard.balances.isVisible())
        self.assertIn("Check balances", d.permission.text())
        d.permission.click()
        d.timer.stop()
        self.wait(lambda: not d.control.events.empty())
        d.lock_now.click()
        d.receive()
        self.assertFalse(d.control or d.held.unlocked or d.dashboard.balances.isVisible())
        self.assertIsNone(d.setup.budget.balance)
        client.preflight.assert_called_once()
        client.submit.assert_not_called()

    def test_unlimited_one_way_suggestions_respect_the_entered_price(self):
        for mode, limit, quote in (
            ("Liquidation", "1.20", "1.20"),
            ("Liquidation", "0.90", "1.02"),
            ("Buyback", "0.90", "0.90"),
        ):
            with self.subTest(mode=mode, limit=limit):
                d = self.dialog()
                d.mode.select(mode)
                client = self.clients["MEXC"].return_value
                market = client.preflight.return_value = replace(
                    client.preflight.return_value, usdt=D("9.1"), total_usdt=D("9.1")
                )
                d.fields["limit"].setText(limit)
                d.fields["total"].setText("0")
                d.fields["clip"].setText("10")
                self.unlock(d, d.suggest)
                self.wait(lambda dialog=d: dialog.control is None)
                plan = d.read_plan()
                self.assertEqual(plan.limit, D(limit))
                self.assertEqual(plan.limits.daily_usdt, 10 * D(quote))
                _, orders, _ = trading.preview_details(plan, market, self.profile)
                self.assertEqual(orders[0].price, D(quote))
                client.submit.assert_not_called()
                d.close()

    def test_manual_suggestions_warn_about_mark_loss_without_widening_the_stop(self):
        d = self.dialog()
        d.mode.select("Limit buy")
        d.fields["total"].setText("40")
        d.fields["limit"].setText("1.04")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["loss_usdt"].text(), "1.5")
        self.assertIn("daily loss stop", d.status.text())
        self.assertIn("Review", d.check_buttons["Limits"].text())
        d.fields["limit"].setText("1.01")
        self.assertIsNone(d.setup.limits_issue())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_thin_book_fixed_size_and_zero_cap_require_explicit_review(self):
        d, client = self.nonkyc_range()
        book = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"][
            "book"
        ]
        client.preflight.return_value = replace(
            client.preflight.return_value,
            bid_qty=D(book["bids"][0]["quantity"]),
            ask_qty=D(book["asks"][0]["quantity"]),
        )
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertFalse(d.fields["clip"].text() or d.setup.fixed_size.isChecked())
        self.assertIn("Fixed size", d.status.text())
        self.assertIn("minimum 1.7664 FIRO", d.status.text())
        self.assertIn("minimum 1.7314 FIRO", d.status.text())
        self.assertIn("depth", d.setup.feedback.text())
        self.assertTrue(d.review_fixed.isVisible())
        self.assertIn("depth", d.operation_status.detail.text())
        self.assertEqual(d.operation_status.action.text(), "Review fixed size")
        d.operation_status.action.click()
        self.assertFalse(d.setup.fixed_size.isChecked())
        d.setup.fixed_size.click()
        self.assertIn("Check balances", d.setup.sizing_note.text())
        d.fields["total"].selectAll()
        QTest.keyClicks(d.fields["total"], "0")
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.problems)
        plan = d.read_plan()
        self.assertTrue(plan.fixed_size and plan.unlimited)
        self.assertGreaterEqual(plan.clip, D("1.7664"))
        self.assertEqual(d.dashboard.metrics[0].value.text(), "Unlimited")
        d.setup.advanced.click()
        self.assertFalse(d.fields["participation"].isEnabled())
        d.setup.simple.click()
        d.setup.forward.click()
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(d.whole_session.cap.text(), "Unlimited")
        self.assertIn("per order", d.whole_session.amount_title.text())
        self.assertIn("fixed size", d.dashboard.summary.text())
        self.assertIn("Unlimited", d.dashboard.summary.text())
        self.assertTrue(d.dashboard.outlook.isVisible())
        self.assertIn("After a full buy", d.dashboard.outlook.text())
        self.assertIn("After a full sell", d.dashboard.outlook.text())
        self.assertLess(d.dashboard.outlook.y(), d.dashboard.metrics[0].y())
        with patch.object(trade_dialog, "Session") as session:
            session.return_value.run.return_value = "Session ended."
            self.assertIn("real orders on NonKYC", d.consent.text())
            self.assertIn("Fixed size ignores market depth", d.consent.text())
            self.assertIn("Unlimited session volume", d.consent.text())
            self.assertTrue(d.confirm.isHidden())
            self.assertTrue(d.start.isEnabled())
            session.assert_not_called()
            QTest.mouseClick(d.start, Qt.LeftButton)
            self.wait(lambda: d.control is None)
            self.assertEqual(session.call_args.args[2], plan)

    def test_fixed_suggestions_leave_inventory_sizing_off_and_warn_on_a_manual_target(self):
        d, client = self.nonkyc_range()
        d.fields["total"].setText("0")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["target_firo"].text(), "100")
        d.setup.fixed_size.click()
        self.assertFalse(d.fields["target_firo"].text() or d.fields["skew_bp"].text())
        d.fields["target_firo"].setText("98")
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertIn("Inventory sizing", d.status.text())
        self.assertEqual(d.read_plan().target_firo, 98)
        d.fields["target_firo"].clear()
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertIsNone(d.read_plan().target_firo)
        self.assertNotIn("Inventory sizing", d.status.text())
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)

    def test_suggest_ticks_one_sided_quoting_only_with_its_own_target(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        box, target = d.setup.one_sided, d.fields["target_firo"]

        def suggest():
            self.unlock(d, d.suggest)
            self.wait(lambda: d.control is None)

        for retire in (
            d.setup.fixed_size.click,
            lambda: d.apply_preset("clear"),
            lambda: d.exchange.setCurrentText("MEXC"),
            d.lock_now.click,
        ):
            suggest()
            self.assertEqual(target.text(), "50")
            self.assertTrue(box.isChecked() and d.read_plan().one_sided)
            # Whatever retires the suggested target takes the tick along.
            retire()
            self.assertFalse(box.isChecked() or target.text())
            d.setup.fixed_size.setChecked(False)
            d.exchange.setCurrentText("NonKYC")
        # A target the member typed is theirs, and so is the box beside it.
        target.setText("49")
        suggest()
        self.assertFalse(box.isChecked())
        box.setChecked(True)
        d.lock_now.click()
        self.assertTrue(box.isChecked())
        self.assertEqual(target.text(), "49")
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_a_typed_skew_is_not_remembered_without_the_suggested_target_it_ran_with(self):
        d = self.dialog("NonKYC")
        client = self.clients["NonKYC"].return_value
        d.setup.advanced.click()
        d.mode.select("Two-sided range")
        skew, target = d.fields["skew_bp"], d.fields["target_firo"]
        ids = {"buy": "bid1", "sell": "ask1"}
        client.submit.side_effect = lambda t: Report(ids[t.side], D(0), False, "Open")
        client.cancel.side_effect = lambda t: Report(ids[t.side], D(0), True, "Canceled")

        def stored():
            return trade_drafts.load(self.profile)["NonKYC"]["modes"]["Two-sided range"]

        # A skew typed before any target is an unfinished entry and is kept as one.
        skew.setText("15")
        d.exchange.setCurrentText("MEXC")
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual((skew.text(), stored().get("skew_bp")), ("15", "15"))
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual((target.text(), skew.text(), d.problems), ("50", "15", {}))
        d.preview.click()
        self.wait(d.start.isVisible)
        d.start.click()
        self.wait(lambda: client.submit.called)
        d.stop.click()
        self.wait(lambda: d.control is None)
        d.return_button.click()
        # The suggested target is not remembered, so the skew that needs it is not either.
        self.assertFalse(target.text() or skew.text() or d.problems)
        self.assertNotIn("skew_bp", stored())

    def test_a_risk_level_fills_the_plan_from_one_amount_and_a_lock_clears_it(self):
        d, client = self.nonkyc_range(firo=1000)
        book = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["nonkyc"][
            "book"
        ]
        market = client.preflight.return_value = replace(
            client.preflight.return_value,
            bid_qty=D(book["bids"][0]["quantity"]),
            ask_qty=D(book["asks"][0]["quantity"]),
            usdt=D(500),
            total_usdt=D(500),
        )
        setup, amount, mode = d.setup, d.fields["depth_usdt"], "Two-sided range"
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        # Without a level, two FIRO at each best price are too little for a share of them.
        self.assertEqual(d.response_title.text(), "Not enough depth to quote")
        self.assertFalse(setup.level_limits.isVisible() or amount.isVisible())
        setup.by_budget.click()
        setup.level.setCurrentText("Balanced")
        # The level leaves one entry. It replaces the sizing and pricing inputs and the step.
        replaced = ("clip", "total", "participation", "lower", "upper", "minutes", "fee_pct")
        options = (setup.fixed_size, setup.unlimited, setup.by_budget, setup.spread, setup.forward)
        self.assertFalse(any(w.isVisible() for w in (*options, *(d.fields[k] for k in replaced))))
        self.assertTrue(amount.isVisible() and d.preview.parentWidget() is setup)
        self.assertIn("up to 50", setup.labels["depth_usdt"].text())
        self.assertEqual(amount.placeholderText(), "10% of your smaller balance")
        self.assertIn("about 1.2% either way", d.hint.text())
        self.assertFalse(d.problems)

        def check(book, entered):
            self.unlock(d, d.balances)
            self.wait(lambda: d.control is None)
            plan = trading.suggest("NonKYC", mode, book, entered=entered, level="Balanced")
            # The form holds the whole plan, and both switches that it needs are ticked.
            self.assertEqual(d.read_plan(), plan)
            self.assertTrue(setup.fixed_size.isChecked() and setup.one_sided.isChecked())

        # With no amount: a tenth of the smaller free balance, which is the 500 USDT here.
        check(market, {})
        self.assertEqual(d.response_title.text(), "Balances checked")
        self.assertFalse(d.review_fixed.isVisible())
        self.assertIn(
            "Balanced: one buy and one sell order of up to 85.3709 FIRO each", d.status.text()
        )
        tile = d.dashboard.metrics[0]
        self.assertEqual((tile.title.text(), tile.value.text()), ("Each side · USDT", "About 48.82"))
        self.assertIn("85.3709 FIRO per order", tile.note.text())
        self.assertIn("Balanced risk level", d.dashboard.summary.text())
        # The day's limits can be read, not typed. The chart cannot move the range either.
        d.check_buttons["Limits"].click()
        self.assertTrue(setup.level_limits.isVisible())
        self.assertTrue(
            all(d.fields[k].isReadOnly() and d.fields[k].text() for k in trade_dialog._LIMITS)
        )
        lower = d.fields["lower"].text()
        d._set_prices({"lower": "0.5"})
        self.assertEqual(d.fields["lower"].text(), lower)
        # The Strategy step returns to the one entry of its page.
        d.check_buttons["Strategy"].click()
        self.assertTrue(amount.hasFocus() and not setup.limits_page)
        d.lock_now.click()
        self.assertFalse(setup.fixed_size.isChecked() or setup.one_sided.isChecked())
        cleared = ("clip", "target_firo", *trade_dialog._LIMITS)
        self.assertFalse(any(d.fields[k].text() for k in cleared))
        # The next check plans the amount entered, around the prices it reads.
        amount.setText("25")
        self.assertEqual(tile.value.text(), "25")
        higher = replace(market, bid=market.bid + D("0.004"), ask=market.ask + D("0.004"))
        client.preflight.return_value = higher
        check(higher, {"depth_usdt": D(25)})
        self.assertNotEqual(d.fields["lower"].text(), lower)
        # A refused amount is named in money, and no advice points at an input out of sight.
        amount.setText("51")
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertIn("51 USDT on each side is above the 50 USDT", d.status.text())
        self.assertFalse(d.fields["clip"].text() or setup.sizing_note.isVisible())

    def test_a_level_preview_plans_at_its_own_prices_and_is_reviewed_in_the_days_terms(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Active")
        amount = d.fields["depth_usdt"]
        # Preview needs no filled form, only an amount that is a number or left blank.
        self.assertFalse(d.problems or d.fields["clip"].text())
        amount.setText("ten")
        self.assertEqual(d.problems["Strategy"].field, "depth_usdt")
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertIs(d.setup.invalid, amount)
        self.assertIn("Keep on each side (USDT)", d.setup.feedback.text())
        amount.setText("20")
        self.unlock(d, d.test_order)
        self.wait(lambda: d.control is None)
        self.assertIn("Test accepted for buy 19.6 FIRO", d.status.text())
        # The prices have moved, and Active's 720 minutes now reach past midnight UTC.
        before_midnight = EPOCH + DAY_MS - 700 * 60_000
        market = replace(
            client.preflight.return_value, bid=D("1.10"), ask=D("1.12"), server_ms=before_midnight
        )
        client.preflight.return_value = market
        d.preview.click()
        self.wait(d.start.isVisible)
        plan = d.plan
        level = {"entered": {"depth_usdt": D(20)}, "level": "Active"}
        self.assertEqual(plan, trading.suggest("MEXC", "Two-sided range", market, **level))
        self.assertEqual((plan.lower, plan.upper), (D("1.09"), D("1.13")))
        # The day's terms stand where the general lines on volume and depth stood.
        terms = d.dashboard.terms
        shown = (d.consent.text(), d.status.text(), d.dashboard.summary.text())
        self.assertTrue(terms.isVisible() and not d.dashboard.outlook.isVisible())
        for general in ("Unlimited session volume", "No session volume cap", "ixed size"):
            self.assertNotIn(general, " ".join(shown))
        for part in (
            "Active: one buy and one sell order of up to 17.8 FIRO each, about 19.76 USDT",
            "Today's limits: up to 17.8 FIRO more or 17.8178 FIRO less than you hold now",
            "They are set with today's first order and can then only be tightened",
            "Loss stop: if this account is worth about 5.97 USDT less",
            "It ends after 720 min, at midnight UTC, when today's order value is used, or at the",
            "latest when the price has moved about 1.2% either way. It ends sooner if other",
            "If this computer sleeps or FiroMM crashes: up to two orders of about 19.76 USDT each",
            "stay on MEXC and can still fill until you cancel them there.",
            "Not prevented in this version: (1) An order fills and the price keeps going",
            "(2) The price jumps away and comes back. Each fill can be up to",
        ):
            self.assertIn(part, terms.text())
        # The most one order can be worth is its full size at the range ceiling.
        most = f"{d.plan.clip * d.plan.upper:.2f}"
        self.assertEqual(most, "20.11")
        self.assertIn(
            f"Each order is worth up to {most} USDT, however few other orders the market has.", shown[0]
        )
        self.assertIn("placed again, as far as today's limits allow, until the session ends.", shown[0])
        # With the midnight cut this is the longest line beside Start. An outage can outlast
        # every cancellation attempt, so the line promises none for a level either.
        self.assertIn("Midnight UTC ends it in about 700 min.", shown[0])
        self.assertIn("but only once its open orders are verified closed.", shown[0])
        self.assertNotIn("cancels its open orders", shown[0])
        summary = d.whole_session
        self.assertEqual(
            (summary.cap_title.text(), summary.cap.text()), ("Each side", f"Up to {most} USDT")
        )
        with patch.object(trade_dialog, "Session") as session:
            session.return_value.run.return_value = "Session ended."
            d.start.click()
            self.wait(lambda: d.control is None)
            # The session trades the very plan that was reviewed.
            self.assertIs(session.call_args.args[2], plan)
        client.submit.assert_not_called()

    def test_a_level_under_limits_saved_today_says_that_its_own_are_not_in_force(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        policy = Limits(D(40), D(60), D(80), D(4))
        assess(self.profile, policy, market, (), market.fee, commit=True, venue="NonKYC")
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Cautious")
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan.limits, policy)
        self.assertIn(
            "They were set with today's first order and can only be tightened until midnight UTC. "
            "Cautious sets no new limits today.",
            d.dashboard.terms.text(),
        )
        client.submit.assert_not_called()

    def test_a_level_and_its_amount_are_remembered_beside_the_entries_for_custom(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["clip"].setText("3")
        d.fields["daily_usdt"].setText("60")
        level, amount = d.setup.level, d.fields["depth_usdt"]
        level.setCurrentText("Cautious")
        amount.setText("12")
        # A level starts from a blank form. What was entered for Custom waits in the draft.
        self.assertFalse(d.fields["clip"].text() or d.fields["daily_usdt"].text())
        d.exchange.setCurrentText("Biconomy")
        self.assertEqual((level.currentText(), amount.text(), level.isVisible()), ("Custom", "", False))
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual((level.currentText(), amount.text()), ("Cautious", "12"))
        d.close()
        stored = trade_drafts.load(self.profile)["NonKYC"]
        self.assertEqual((stored["level"], stored["depth_usdt"]), ("Cautious", "12"))
        self.assertEqual(
            (stored["modes"]["Two-sided range"], stored["limits"]),
            ({"clip": "3"}, {"daily_usdt": "60"}),
        )
        d = self.dialog("NonKYC")
        level, amount = d.setup.level, d.fields["depth_usdt"]
        self.assertEqual((d.setup.risk_level(), amount.text()), ("Cautious", "12"))
        # Advanced keeps today's whole path with the entries for Custom. So does Custom.
        for leave, back in (
            (d.setup.advanced.click, d.setup.simple.click),
            (lambda: level.setCurrentIndex(0), lambda: level.setCurrentIndex(1)),
        ):
            leave()
            self.assertEqual((d.fields["clip"].text(), d.fields["daily_usdt"].text()), ("3", "60"))
            self.assertTrue(d.fields["clip"].isVisible() and not amount.isVisible())
            back()
            self.assertFalse(d.fields["clip"].text() or d.fields["daily_usdt"].text())
        # Saved settings are entries of one's own, so loading or clearing them ends the level.
        d.apply_preset("clear")
        self.assertEqual((level.currentText(), amount.text()), ("Custom", ""))
        self.assertNotIn("NonKYC", trade_drafts.load(self.profile))
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_limits_typed_for_custom_stay_typed_after_a_look_at_a_level(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        # A session used the daily order value and the loss stop that the member typed. A
        # leading zero is the same limit, so it stays typed as well.
        used = Limits(D(40), D(60), D(6), D("1.2"))
        assess(self.profile, used, market, (), market.fee, commit=True, venue="NonKYC")
        typed = {"daily_usdt": "06", "loss_usdt": "1.2"}
        draft = {"mode": "Two-sided range", "modes": {}, "limits": typed}
        self.assertTrue(trade_drafts.save(self.profile, {"NonKYC": draft}))
        d = self.dialog("NonKYC")
        level = d.setup.level
        for leave in (lambda: level.setCurrentIndex(0), d.setup.advanced.click):
            level.setCurrentText("Balanced")
            leave()
            # Away from the level the two are the member's own again. A lock leaves them.
            self.unlock(d, d.balances)
            self.wait(lambda: d.control is None)
            d.lock_now.click()
            self.assertEqual({k: d.fields[k].text() for k in typed}, typed)
        d.close()
        self.assertEqual(trade_drafts.load(self.profile)["NonKYC"]["limits"], typed)
        client.submit.assert_not_called()

    def test_limits_typed_for_custom_return_after_a_level_while_they_are_as_tight(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        # A level's session saved the day's limits. The member had typed others for Custom.
        assess(
            self.profile,
            Limits(D(38), D(62), D(15), D("3.7")),
            market,
            (),
            market.fee,
            commit=True,
            venue="NonKYC",
        )
        typed = {"min_firo": "45", "max_firo": "55", "daily_usdt": "20", "loss_usdt": "1"}
        draft = {"mode": "Two-sided range", "modes": {}, "limits": typed, "level": "Balanced"}
        self.assertTrue(trade_drafts.save(self.profile, {"NonKYC": draft}))
        d = self.dialog("NonKYC")
        # Under the level the four fields stay blank until its own check fills them.
        self.assertEqual({d.fields[k].text() for k in typed}, {""})
        d.setup.level.setCurrentIndex(0)
        # Each typed limit that is at least as tight returns. The looser daily value does not.
        kept = {k: v for k, v in typed.items() if k != "daily_usdt"}
        self.assertEqual({k: d.fields[k].text() for k in typed}, kept | {"daily_usdt": "15"})
        d.close()
        self.assertEqual(trade_drafts.load(self.profile)["NonKYC"]["limits"], kept)
        client.submit.assert_not_called()

    def test_leaving_a_level_unticks_its_switches_and_frees_the_limits(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["clip"].setText("3")
        setup, level = d.setup, d.setup.level
        level.setCurrentText("Balanced")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        for leave in (
            lambda: level.setCurrentIndex(0),
            setup.advanced.click,
            lambda: d.mode.select("Buyback"),
        ):
            self.assertTrue(setup.fixed_size.isChecked() and setup.one_sided.isChecked())
            self.assertTrue(all(d.fields[k].isReadOnly() for k in ("min_firo", "loss_usdt")))
            leave()
            # Neither switch, no target and no read-only limit outlives the level.
            self.assertFalse(setup.risk_level())
            self.assertFalse(setup.fixed_size.isChecked() or setup.one_sided.isChecked())
            self.assertFalse(d.fields["target_firo"].text() or d.fields["min_firo"].text())
            self.assertFalse(any(d.fields[k].isReadOnly() for k in ("min_firo", "loss_usdt")))
            # Back under the level, and a new check for the next way out.
            d.mode.select("Two-sided range")
            setup.simple.click()
            level.setCurrentText("Balanced")
            d.balances.click()
            self.wait(lambda: d.control is None)
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_a_level_is_not_in_effect_for_another_goal(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Active")
        d.mode.select("Buyback")
        self.assertEqual((d.setup.risk_level(), d._draft_level), ("", ""))
        self.assertTrue(d.fields["total"].isVisible() and not d.fields["depth_usdt"].isVisible())
        self.assertIn("Total FIRO is required", str(d.problems["Strategy"]))
        d.mode.select("Two-sided range")
        self.assertEqual(d.setup.risk_level(), "Active")

    def test_a_level_preview_is_not_bound_by_limits_of_an_earlier_utc_day(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        old = Limits(D(49), D(51), D(3), D("0.5"))
        assess(self.profile, old, market, (), market.fee, commit=True, venue="NonKYC")
        later = client.preflight.return_value = replace(market, server_ms=EPOCH + DAY_MS)
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Balanced")
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan, trading.suggest("NonKYC", "Two-sided range", later, level="Balanced"))
        self.assertNotEqual(d.plan.limits, old)
        self.assertIn("They are set with today's first order", d.dashboard.terms.text())
        client.submit.assert_not_called()

    def test_under_a_level_the_limit_fields_stay_blank_until_its_own_check_fills_them(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        first = Limits(D(40), D(60), D(80), D(4))
        assess(self.profile, first, market, (), market.fee, commit=True, venue="NonKYC")
        later = replace(market, server_ms=EPOCH + DAY_MS)
        own = trading.suggest("NonKYC", "Two-sided range", later, level="Balanced").limits
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Balanced")

        def shown():
            return [d.fields[k].text() for k in trade_dialog._LIMITS]

        def discarded_preview():
            self.unlock(d, d.preview)
            self.wait(d.start.isVisible)
            d.stop.click()
            self.wait(lambda: d.control is None)

        # The day the limits were saved, and the day after.
        for today, limits in ((market, first), (later, own)):
            client.preflight.return_value = today
            # Before a check the form knows no exchange day, so it shows the limits of none.
            # A preview plans its own and writes nothing into the form.
            self.assertEqual(shown(), [""] * 4)
            discarded_preview()
            self.assertEqual(shown(), [""] * 4)
            self.unlock(d, d.balances)
            self.wait(lambda: d.control is None)
            # Limits saved today bind the level. Those of an earlier day give way to its own.
            self.assertEqual(d.read_plan().limits, limits)
            discarded_preview()
            self.assertEqual(d.read_plan().limits, limits)
            d.lock_now.click()
        client.submit.assert_not_called()

    def test_edited_spread_updates_the_budget_minimum_without_an_exchange_call(self):
        d, client = self.nonkyc_range()
        d.setup.fixed_size.click()
        d.setup.by_budget.click()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        b = d.setup.budget
        b.inventory.setText("1.76")
        self.assertFalse(b.apply.isEnabled())
        d.setup.spread.setText("0.6")
        self.assertTrue(b.apply.isEnabled())
        b.apply.click()
        self.assertEqual(d.read_plan().total, D("1.7564"))
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)
        d.setup.spread.setText("8")
        self.assertFalse(b.apply.isEnabled())
        self.assertIn("1.8216 FIRO", b.result.text())
        self.assertTrue(d.setup.budget_pending())
        with self.assertRaisesRegex(TradingError, "minimum"):
            d.read_plan()
        client.preflight.assert_called_once()

    def test_same_range_budget_after_switching_modes(self):
        d = self.dialog("NonKYC")
        self.configure(d, "Two-sided range")
        client = self.clients["NonKYC"].return_value
        client.preflight.return_value = replace(
            client.preflight.return_value, rules=Rules(D(".01"), D(".1"), D(0), D(1))
        )
        d.fields["total"].setText("1")
        d.fields["clip"].setText("1")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        b = d.setup.budget
        before = b.balance, b.rules, d.setup.values()
        d.setup.simple.click()

        def check_size():
            self.assertEqual(before, (b.balance, b.rules, d.setup.values()))
            self.assertIsNotNone(b.free_balances())
            d.setup.by_budget.click()
            b.cash.setText("1.21")
            b.inventory.setText("1.01")
            self.assertEqual(b.bid_quote(), D(".99"))
            self.assertIn("1.1 FIRO", b.result.text())
            self.assertFalse(b.apply.isEnabled())

        check_size()
        d.setup.by_budget.click()
        d.mode.select("Limit buy")
        d.mode.select("Two-sided range")
        check_size()
        d.exchange.setCurrentText("MEXC")
        self.assertIsNone(b.touch)
        client.preflight.assert_called_once()
        client.submit.assert_not_called()

    def test_spread_invalidated_budget_cannot_return_on_expiry_lock_or_switch(self):
        for action in ("expire", "lock", "switch"):
            with self.subTest(action=action):
                d, _ = self.nonkyc_range()
                d.setup.spread.setText("2")
                d.setup.fixed_size.click()
                d.setup.by_budget.click()
                self.unlock(d, d.balances)
                self.wait(lambda d=d: d.control is None)
                budget = d.setup.budget
                budget.inventory.setText("1.8")
                budget.apply.click()
                self.assertEqual(d.fields["total"].text(), "1.7964")
                d.setup.spread.setText("3")
                self.assertFalse(d.setup.budget_pending())
                d.setup.spread.setText("10")
                self.assertIn("1.8408 FIRO", budget.result.text())
                self.assertFalse(d.fields["total"].text())
                if action == "expire":
                    budget.expiry.timeout.emit()
                    self.assertIsNone(budget.touch)
                    self.assertTrue(d.setup.budget_pending())
                    self.assertEqual(budget.apply.text(), "Apply size")
                elif action == "lock":
                    d.lock_now.click()
                    self.assertIsNone(budget.touch)
                else:
                    d.mode.select("Limit sell")
                d.close()
                draft = trade_drafts.load(self.profile)["NonKYC"]["modes"]["Two-sided range"]
                self.assertNotIn("total", draft)

    def test_daily_limit_can_cover_a_current_pair_below_the_range_ceiling(self):
        d, client = self.nonkyc_range()
        d.setup.fixed_size.click()
        d.fields["total"].setText("0")
        d.fields["clip"].setText("1.8")
        d.fields["daily_usdt"].setText("2.1")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        plan = d.read_plan()
        self.assertEqual(plan.limits.daily_usdt, D("2.1"))
        self.assertEqual(plan.clip, D("1.8"))
        trading.preview(plan, client.preflight.return_value, self.profile)
        d.fields["clip"].setText("4")
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertIn("exceed the daily order value", d.status.text())
        self.assertEqual(d.read_plan().clip, 4)
        with self.assertRaisesRegex(TradingError, "Daily"):
            trading.preview(d.read_plan(), client.preflight.return_value, self.profile)

    def test_ceiling_estimate_cannot_shrink_generated_total_below_an_affordable_fixed_order(self):
        d, client = self.nonkyc_range()
        d.setup.fixed_size.click()
        d.fields["clip"].setText("1.85")
        d.fields["daily_usdt"].setText("2.15")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        plan = d.read_plan()
        self.assertEqual(plan.clip, D("1.85"))
        self.assertGreaterEqual(plan.total, plan.clip)
        self.assertEqual(plan.limits.daily_usdt, D("2.15"))
        trading.preview(plan, client.preflight.return_value, self.profile)

    def test_uncapped_draft_cannot_leak_into_a_budget_or_another_strategy(self):
        d, _ = self.nonkyc_range()
        d.fields["total"].setText("0")
        d.setup.fixed_size.click()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertTrue(d.read_plan().unlimited)
        d.setup.by_budget.click()
        self.assertTrue(d.setup.budget_pending())
        self.assertTrue(d.setup.budget.apply.isEnabled())
        d.setup.budget.apply.click()
        self.assertGreater(d.read_plan().total, 0)
        d.setup.by_budget.click()
        d.fields["total"].setText("0.00")
        d.mode.select("Buyback")
        self.assertFalse(d.setup.fixed_size.isChecked() or d.fields["total"].text())
        d.mode.select("Two-sided range")
        self.assertFalse(d.setup.fixed_size.isChecked())
        d.setup.fixed_size.click()
        d.lock_now.click()
        self.assertFalse(d.setup.fixed_size.isChecked())

    def test_retyping_suggested_order_maximum_keeps_it_through_refresh_review_and_lock(self):
        d, client = self.nonkyc_range(bid_qty=40)
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        clip = d.fields["clip"]
        self.assertEqual(clip.text(), "2")
        for amount in ("3", "2"):
            clip.selectAll()
            QTest.keyClicks(clip, amount)
        client.preflight.return_value = replace(client.preflight.return_value, bid_qty=D(500))
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(clip.text(), "2")
        d.setup.forward.click()
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan.clip, D(2))
        d.stop.click()
        self.wait(lambda: d.control is None)
        d.lock_now.click()
        self.assertEqual(clip.text(), "2")
        self.assertFalse(clip.isUndoAvailable())
        d.close()
        draft = trade_drafts.load(self.profile)["NonKYC"]["modes"]["Two-sided range"]
        self.assertEqual(draft["clip"], "2")

    def test_daily_draft_cap_warns_before_preview_and_limits_new_suggestions(self):
        d, client = self.nonkyc_range()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().clip, D("4.99"))
        d.setup.forward.click()
        daily = d.fields["daily_usdt"]
        daily.selectAll()
        QTest.keyClicks(daily, "4")
        self.assertIn("Daily order value is 4 USDT", d.setup.sizing_note.text())
        self.assertIn("Review", d.check_buttons["Limits"].text())
        d.close()
        self.assertIsNone(saved(self.profile, venue="NonKYC"))
        restored = self.dialog("NonKYC")
        self.unlock(restored, restored.balances)
        self.wait(lambda: restored.control is None)
        for action in (None, restored.suggest):
            if action:
                action.click()
                self.wait(lambda: restored.control is None)
            plan = restored.read_plan()
            self.assertEqual(plan.limits.daily_usdt, D(4))
            self.assertLessEqual(2 * plan.upper * plan.clip, D(4))
            self.assertNotIn("Review", restored.check_buttons["Limits"].text())
            trading.preview(plan, client.preflight.return_value, self.profile)
        self.assertIsNone(saved(self.profile, venue="NonKYC"))

    def test_range_budget_below_suggested_bid_minimum_cannot_be_applied(self):
        d, client = self.nonkyc_range(firo=35)
        d.setup.by_budget.click()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        b = d.setup.budget
        self.assertEqual((b.cash.text(), b.inventory.text()), ("5", "1.75"))
        self.assertIn("1.7465 FIRO", d.status.text())
        self.assertIn("1.7664 FIRO at 0.56613 USDT", b.result.text())
        self.assertFalse(b.apply.isEnabled())
        self.assertNotIn("choose Apply size", d.status.text())
        b.share(10)
        self.assertTrue(b.apply.isEnabled())
        b.apply.click()
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().total, D("3.493"))
        # A new bid can also invalidate a previously accepted budget.
        client.preflight.return_value = replace(
            client.preflight.return_value, bid=D("0.27"), ask=D("0.28")
        )
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.setup.budget_pending())
        self.assertFalse(b.apply.isEnabled())
        self.assertNotIn("apply your budget again", d.status.text())

    def test_nonkyc_small_balance_keeps_price_help_and_accepts_explicit_budget(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        client = self.clients["NonKYC"].return_value
        client.preflight.return_value = replace(
            client.preflight.return_value,
            rules=Rules(D(".00001"), D(".0001"), D(0), D(1)),
            bid=D(".54999"),
            ask=D(".56"),
            fee=D(".002"),
            firo=D(30),
            total_firo=D(30),
            usdt=D(50),
            total_usdt=D(50),
        )
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertIn("1.4970 FIRO", d.status.text())
        self.assertIn("1.8201 FIRO", d.status.text())
        self.assertFalse(d.fields["total"].text() or d.fields["clip"].text())
        self.assertEqual((d.fields["fee_pct"].text(), d.setup.spread.text()), ("0.2", "2"))
        self.assertTrue(d.fields["lower"].text() and d.fields["upper"].text())
        d.setup.by_budget.click()
        b = d.setup.budget
        self.assertEqual((b.cash.text(), b.inventory.text()), ("2.5", "1.5"))
        self.assertFalse(b.apply.isEnabled())
        b.share(10)
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "2.994")
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().total, D("2.994"))
        self.assertTrue(d.fields["daily_usdt"].text())
        before = d.setup.values()
        d.setup.forward.click()
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.setup.values(), before)
        self.assertNotIn("1.4970 FIRO", d.status.text())
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)
        self.assertFalse(d.setup.budget_pending())
        self.assertIsNone(saved(self.profile, venue="NonKYC"))
        client.submit.assert_not_called()

    def test_balance_check_sizes_missing_controls_for_the_typed_cap(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["total"].setText("10")
        d.fields["loss_usdt"].setText("1")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        plan = d.read_plan()
        self.assertEqual((plan.total, plan.clip), (10, 10))
        self.assertEqual(plan.limits, Limits(D("39.99"), D(60), D("21.4"), D(1)))
        self.assertIsNone(plan.target_firo)
        self.assertFalse(d.problems)
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_balance_recheck_flags_retained_limits_using_total_holdings(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        client = self.clients["NonKYC"].return_value
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        before = d.setup.values()
        check = d.check_buttons["Limits"]
        for total, field in ((30, "min_firo"), (60, "max_firo")):
            with self.subTest(total=total):
                client.preflight.return_value = replace(
                    client.preflight.return_value, firo=D(30), total_firo=D(total)
                )
                d.balances.click()
                self.wait(lambda: d.control is None)
                self.assertEqual(d.setup.values(), before)
                self.assertIn(f"{total} FIRO are outside", d.status.text())
                self.assertIn("Review", check.text())
                check.click()
                self.assertTrue(d.fields[field].hasFocus())
                self.assertIn("Suggest from balances", d.setup.sizing_note.text())
        # Free inventory is still 30, but another 20 is locked on the venue.
        client.preflight.return_value = replace(client.preflight.return_value, total_firo=D(50))
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertNotIn("Review", check.text())
        self.assertFalse(d.setup.sizing_note.text())
        d.fields["min_firo"].setText("51")
        self.assertIn("Review", check.text())
        d.setup.budget.expiry.timeout.emit()
        self.assertNotIn("Review", check.text())
        self.assertFalse(d.setup.sizing_note.text())
        self.assertEqual(d.fields["min_firo"].text(), "51")
        client.submit.assert_not_called()

    def test_correcting_an_invalid_cap_reduces_only_a_valid_generated_maximum(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        cap = d.fields["total"]
        # 1 FIRO meets the minimum at the ceiling but fails at the actual 0.99 bid.
        for raw, expected in (
            ("1.55", "2.4"),
            ("1.6", "1.6"),
            ("0.9", "1.6"),
            ("1", "1.6"),
            ("1.5", "1.5"),
        ):
            with self.subTest(raw=raw):
                cap.setText(raw)
                cap.editingFinished.emit()
                self.assertEqual(d.fields["clip"].text(), expected)
                if raw == "1":
                    self.assertIn("minimum of 1.1 FIRO at 0.99 USDT", d.setup.sizing_note.text())
                    self.assertEqual(d.setup.sizing_issue().field, "total")
                    self.assertNotIn("or less", str(d.problems["Strategy"]))
        client = self.clients["NonKYC"].return_value
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)
        client.submit.assert_not_called()

    def test_limits_warn_about_full_range_fills_after_a_fee_edit(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        d.fields["fee_pct"].setText("0.2")
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertIn("Inventory limits may stop fills", d.status.text())
        self.assertEqual(d.fields["min_firo"].text(), "47.5976")
        d.setup.advanced.click()
        d.check_buttons["Limits"].click()
        self.assertTrue(d.fields["min_firo"].hasFocus())
        self.assertTrue(d.setup.sizing_note.isVisible())
        self.assertIn("Suggest from balances", d.setup.sizing_note.text())
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["min_firo"].text(), "47.5952")
        self.assertNotIn("Review", d.check_buttons["Limits"].text())
        client = self.clients["NonKYC"].return_value
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)
        client.submit.assert_not_called()

    def test_range_suggestions_keep_the_chosen_depth_share_separate_from_funds(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.advanced.click()
        d.fields["participation"].setText("1")
        d.setup.simple.click()
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        client.preflight.return_value = replace(market, ask_qty=D(50))
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertIn("1% of the best ask depth", d.status.text())
        self.assertEqual(d.fields["total"].text(), "2.4")
        self.assertFalse(d.fields["clip"].text())
        client.preflight.return_value = replace(market, ask_qty=D(150))
        d.suggest.click()
        self.wait(lambda: d.control is None)
        plan = d.read_plan()
        self.assertEqual((plan.clip, plan.total, plan.participation), (D("1.5"), D("2.4"), 1))
        trading.preview(plan, client.preflight.return_value, self.profile)
        client.submit.assert_not_called()

    def test_mexc_suggestion_checks_a_smaller_typed_order_maximum(self):
        d = self.dialog()
        d.mode.select("Two-sided range")
        client = self.clients["MEXC"].return_value
        client.preflight.return_value = replace(
            client.preflight.return_value,
            check_order_limits=trading.mexc_trade._PriceLimits(D(2), None, None),
        )
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertIn("price or value limits", d.status.text())
        self.assertIsNotNone(d.setup.budget.balance)
        d.fields["clip"].setText("1.5")
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().clip, D("1.5"))
        trading.preview(d.read_plan(), client.preflight.return_value, self.profile)
        client.submit.assert_not_called()

    def test_lock_keeps_edits_without_restoring_old_suggestions_on_undo(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        total = d.fields["total"]
        total.selectAll()
        QTest.keyClicks(total, "1.8")
        self.assertTrue(total.isUndoAvailable())
        d.lock_now.click()
        self.assertFalse(total.isUndoAvailable())
        total.undo()
        self.assertEqual(total.text(), "1.8")
        d.close()
        draft = trade_drafts.load(self.profile)["NonKYC"]["modes"]["Two-sided range"]
        self.assertEqual(draft["total"], "1.8")

    def test_balance_check_uses_displayed_fee_and_ignores_optional_skew(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["fee_pct"].setText("0.01")
        d.setup.spread.setText("0.70246913578246")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertIn("exceeds your maximum fee", d.status.text())
        self.assertFalse(d.fields["total"].text())
        d.fields["fee_pct"].setText("0.1")
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().width, D("35.123456789123"))
        self.assertFalse(d.fields["skew_bp"].text() or d.fields["target_firo"].text())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_nonkyc_refresh_replaces_pending_budgets_and_retires_hidden_suggested_total(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        client = self.clients["NonKYC"].return_value
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        b = d.setup.budget

        def refresh(funds, old, new):
            self.assertEqual(d.fields["total"].text(), old)
            d.setup.by_budget.click()
            self.assertEqual(b.quote()[0], D(old))
            client.preflight.return_value = replace(
                client.preflight.return_value, firo=D(funds), total_firo=D(funds)
            )
            d.suggest.click()
            self.wait(lambda: d.control is None)
            self.assertTrue(d.setup.budget_pending())
            self.assertEqual(d.fields["clip"].text(), new)
            self.assertEqual(b.quote(), (D(new), D(b.cash.text()), D(b.inventory.text())))

        refresh(30, "2.4", "1.4")
        d.setup.by_budget.click()
        self.assertFalse(d.fields["total"].text())
        d.suggest.click()
        self.wait(lambda: d.control is None)
        refresh(80, "1.4", "3.9")
        b.apply.click()
        self.assertEqual(d.read_plan().total, D("3.9"))
        client.submit.assert_not_called()

    def test_nonkyc_thin_book_retires_generated_order_size_on_refresh(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        client = self.clients["NonKYC"].return_value
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertTrue(d.fields["clip"].text())
        client.preflight.return_value = replace(client.preflight.return_value, ask_qty=D(10))
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertIn("ask depth", d.status.text())
        self.assertIn("0.5 FIRO", d.status.text())
        self.assertFalse(d.fields["clip"].text())
        self.assertTrue(d.fields["daily_usdt"].text())
        self.assertEqual(d.problems["Strategy"].field, "clip")
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertEqual(client.preflight.call_count, 2)
        client.submit.assert_not_called()

    def test_nonkyc_budget_keeps_edits_and_reduces_only_generated_order_cap(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["lower"].setText("0.9")
        d.fields["upper"].setText("1.1")
        d.setup.spread.setText("2.5")
        d.fields["loss_usdt"].setText("0.6")
        d.setup.by_budget.click()
        b = d.setup.budget
        b.cash.setText("2")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(b.cash.text(), "2")
        self.assertTrue(b.inventory.text() and b.explanation.isVisible())
        self.assertIn("Session cap", b.result.text())
        self.assertIn("Review both budgets and choose Apply size", d.status.text())
        self.assertTrue(d.setup.budget_pending())
        self.assertFalse(d.fields["total"].text())
        self.assertEqual(d.fields["clip"].text(), "1.8")
        b.apply.click()
        plan = d.read_plan()
        self.assertEqual((plan.lower, plan.upper, plan.width), (D(".9"), D("1.1"), 125))
        self.assertEqual(plan.limits.loss_usdt, D(".6"))
        b.cash.setText("1.7")
        b.apply.click()
        self.assertEqual(d.read_plan().clip, D("1.5"))
        d.fields["clip"].setText("1.7")
        b.cash.setText("1.6")
        b.apply.click()
        self.assertEqual(d.fields["clip"].text(), "1.7")
        self.assertIn("1.4 FIRO per side", str(d.problems["Strategy"]))
        d.lock_now.click()
        self.assertFalse(b.inventory.text() or b.inventory.isUndoAvailable())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_advanced_nonkyc_balance_check_leaves_blank_fields_manual(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.setup.advanced.click()
        before = d.setup.values()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.setup.values(), before)
        self.assertIsNotNone(d.setup.budget.balance)
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_nonkyc_saved_limits_bound_generated_budgets_and_survive_lock(self):
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        policy = Limits(D(0), D("51.5"), D(80), D(4))
        assess(self.profile, policy, market, (), market.fee, commit=True, venue="NonKYC")
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().total, D("1.5"))
        d.setup.by_budget.click()
        b = d.setup.budget
        self.assertEqual(b.quote()[0], D("1.5"))
        b.share(10)
        b.apply.click()
        chosen = d.fields["total"].text()
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertIn("Saved limits allow at most 1.5", d.status.text())
        self.assertEqual(d.fields["total"].text(), chosen)
        self.assertEqual(d.problems["Strategy"].field, "clip")
        d.lock_now.click()
        self.assertEqual(d.fields["max_firo"].text(), "51.5")
        self.assertEqual(saved(self.profile, venue="NonKYC"), policy)
        client.submit.assert_not_called()

    def test_nonkyc_range_suggestions_respect_retained_price_and_fee(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["total"].setText("1.5")
        d.fields["upper"].setText("1.5")
        d.fields["fee_pct"].setText("0.3")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        plan = d.read_plan()
        self.assertEqual((plan.total, plan.clip), (D("1.5"), D("1.5")))
        self.assertEqual(plan.limits.daily_usdt, D("4.5"))
        self.assertEqual(plan.limits.min_firo, D("48.4955"))
        self.assertFalse(d.start.isVisible())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_refresh_keeps_edits_and_saved_limits_and_discards_old_suggestions(self):
        venue = "NonKYC"
        client = self.clients[venue].return_value
        market = client.preflight.return_value
        limits = Limits(D(0), D(100), D(80), D(4))
        assess(self.profile, limits, market, (), market.fee, commit=True, venue=venue)
        d = self.dialog(venue)
        d.mode.select("Two-sided range")
        d.fields["width"].setText("125")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().limits, limits)
        self.assertEqual(d.read_plan().width, 125)
        self.assertEqual(d.read_plan().skew_bp, 20)
        # A suggested skew that a kept half-width rejects is left blank.
        d.fields["width"].setText("25")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual((d.read_plan().width, d.read_plan().skew_bp), (25, 0))
        self.assertNotIn("skew", d.setup.rules_text())
        d.fields["skew_bp"].setText("0")
        self.assertNotIn("skew", d.setup.rules_text())
        d.fields["skew_bp"].clear()
        d.fields["width"].setText("125")
        d.fields["minutes"].setText("8")
        client.preflight.return_value = replace(market, firo=D(40))
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().total, D("1.9"))
        self.assertEqual(d.read_plan().minutes, 8)
        d.mode.select("Buyback")
        self.assertFalse(d.fields["total"].text() or d.fields["target_firo"].text())
        self.assertEqual(d.fields["minutes"].text(), "8")
        self.assertEqual(d.fields["daily_usdt"].text(), "80")
        d.exchange.setCurrentText("MEXC")
        self.assertFalse(any(f.text() for f in d.fields.values()) or d.status.text())

    def test_limits_bind_on_their_own_utc_day_and_a_later_suggestion_replaces_untyped_ones(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value

        def check(button):
            button.click()
            self.wait(lambda: d.control is None)
            return d.status.text()

        d.fields["daily_usdt"].setText("6")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        d.preview.click()
        self.wait(d.start.isVisible)
        d.start.click()
        self.wait(lambda: client.submit.called)
        check(d.stop)
        d.return_button.click()
        # The first order saved the limits. The draft keeps only the one that was typed.
        first = Limits(D(50), D("54.9"), D(6), D("1.5"))
        self.assertEqual(saved(self.profile), first)
        self.assertEqual(trade_drafts.load(self.profile)["MEXC"]["limits"], {"daily_usdt": "6"})
        # After a deposit on the same UTC day they still bind.
        client.preflight.return_value = deposit = replace(market, firo=D(70), total_firo=D(70))
        self.assertRegex(
            check(d.balances),
            r"set with today's first order\. You can only tighten them until midnight UTC "
            r"\(\d\d:\d\d here\)",
        )
        self.assertIn("outside the saved limits", check(d.suggest))
        self.assertEqual(d.read_plan().limits, first)
        # On the next day of the exchange clock, and after a withdrawal of 40 USDT, they are
        # only what the form still shows.
        client.preflight.return_value = replace(
            deposit, usdt=D(60), total_usdt=D(60), server_ms=EPOCH + DAY_MS
        )
        self.assertIn(
            "left from an earlier day. Suggest from balances replaces the ones you did not type.",
            check(d.balances),
        )
        self.assertEqual(d.read_plan().limits, first)
        # The old row's day of the month, then each change. The month name follows the locale.
        self.assertRegex(
            check(d.suggest),
            r"Limits for today replace those of 01 \S+: Minimum FIRO held 50 -> 70, "
            r"Maximum FIRO held 54\.9 -> 74\.9 \(looser\), Daily loss stop \(USDT\) 1\.5 -> 1\.3\.",
        )
        self.assertEqual(d.read_plan().limits, Limits(D(70), D("74.9"), D(6), D("1.3")))
        d.fields["total"].setText("6")
        self.assertIn("replaces only limits you did not type", str(d.setup.limits_issue()))
        client.submit.assert_called_once()

    def test_stopped_or_unavailable_lookup_cannot_populate_or_arm(self):
        d = self.dialog("Biconomy")
        client = self.clients[d.venue].return_value
        market = client.preflight.return_value
        self.unlock(d, d.suggest)
        self.assertFalse(d.suggest.isVisible())
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(any(f.text() for f in d.fields.values()))
        client.preflight.return_value = replace(market, bid_qty=D("0.1"))
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertIn("depth", d.status.text())
        self.assertFalse(any(f.text() for f in d.fields.values()))
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
        client.submit.assert_not_called()

    def test_diagnostics_distinguish_missing_assets_from_explicit_zero(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value
        client.preflight.return_value = replace(
            market, firo=D(0), total_firo=None, usdt=D(0), total_usdt=D(0)
        )
        self.unlock(d, d.test_mexc)
        self.wait(lambda: d.control is None)
        self.assertIn("Missing FIRO balance. Real orders are blocked.", d.status.text())
        client.submit.assert_not_called()

    def test_mexc_diagnostics_require_consent_and_cannot_arm_or_save_limits(self):
        d = self.dialog()
        self.assertFalse(d.test_mexc.isVisible() or d.test_order.isVisible())
        d.diagnostics.click()
        self.assertTrue(d.test_mexc.isVisible() and d.test_order.isVisible())
        self.assertFalse(any(field.text() for field in d.fields.values()))
        d.phrase.setText(self.phrase)
        d.test_mexc.click()
        self.assertFalse(d.phrase.text() or d.control)
        self.clients["MEXC"].assert_not_called()

        self.unlock(d, d.test_mexc)
        self.wait(lambda: d.control is None)
        client = self.clients["MEXC"].return_value
        client.preflight.assert_called_once()
        client.test_order.assert_not_called()
        self.assertIn("MEXC", d.status.text())
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible())

        self.configure(d, "Two-sided range")
        for name in trade_dialog._LIMITS:
            d.fields[name].clear()
        self.unlock(d, d.preview)
        self.assertIsNone(d.control)
        self.assertIn("Minimum FIRO", d.status.text())
        client.preflight.assert_called_once()
        self.unlock(d, d.test_order)
        self.wait(lambda: d.control is None)
        client.test_order.assert_called_once()
        bid = client.test_order.call_args.args[0]
        self.assertEqual((bid.side, bid.maker, bid.qty), ("buy", True, D(5)))
        self.assertIn("Test accepted", d.status.text())
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
        self.assertIsNone(saved(self.profile))
        self.assertIsNone(pending(self.profile))
        client.submit.assert_not_called()
        client.cancel.assert_not_called()

    def test_mexc_test_result_clears_on_order_strategy_and_key_changes(self):
        d = self.dialog()
        self.configure(d)
        for edit in (
            lambda: d.fields["total"].setText("25"),
            lambda: d.mode.select("Limit sell"),
        ):
            self.unlock(d, d.test_order)
            self.wait(lambda: d.control is None)
            self.assertIn("Test accepted", d.status.text())
            edit()
            self.assertFalse(d.status.text())

        self.assertFalse(d.fields["limit"].text())
        d.fields["limit"].setText("1.10")
        self.unlock(d, d.test_mexc)
        self.wait(lambda: d.control is None)
        self.assertIn("verified", d.status.text())

        def remove_key():
            vault = Vault(self.profile)
            vault.unlock(self.phrase)
            vault.remove(trading_slot("MEXC"))
            vault.lock()

        with patch.object(trade_dialog.KeyDialog, "exec", side_effect=remove_key):
            d.keys.click()
        self.assertFalse(d.status.text())
        self.unlock(d, d.preview)
        self.assertIn("MEXC trading", d.status.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_mexc_test_is_exclusive_and_stoppable(self):
        d = self.dialog()
        running = Event()

        def diagnose(client, market, control, plan):
            running.set()
            control.abort.wait(3)
            return "Test stopped."

        with patch.object(trade_dialog, "diagnose", side_effect=diagnose):
            self.unlock(d, d.test_mexc)
            self.assertTrue(running.wait(3))
            self.assertFalse(d.preview.isVisible() or d.test_order.isVisible() or d.start.isVisible())
            self.assertFalse(d.exchange.isEnabled() or d.keys.isEnabled() or d.form.isEnabled())
            d.arm()
            self.assertFalse(d.control.confirm.is_set())
            d.stop.click()
            self.wait(lambda: d.control is None)
        self.assertTrue(d.preview.isVisible() and d.test_mexc.isVisible())
        self.assertFalse(d.phrase.text() or d.confirm.text())
        self.assertTrue(d.held.unlocked)
        client = self.clients["MEXC"].return_value
        client.preflight.assert_called_once()
        client.test_order.assert_not_called()
        client.submit.assert_not_called()

    def test_limits_are_required_and_restore_separately_for_each_exchange(self):
        d = self.dialog()
        self.preview(d)
        self.assertIsNone(saved(self.profile))
        self.assertFalse(d.test_mexc.isVisible() or d.test_order.isVisible())
        d.fields["daily_usdt"].setText("9999")
        d.start.click()
        self.wait(lambda: self.clients["MEXC"].return_value.submit.called)
        d.stop.click()
        self.wait(lambda: d.control is None)
        limits = Limits(D(0), D(80), D(75), D(5))
        self.assertEqual(saved(self.profile), limits)
        d.close()
        restored = self.dialog()
        restored.setup.advanced.click()
        self.assertTrue(restored.limit_box.isVisible())
        # The saved daily limits win over the 9999 left in the form after the preview.
        for name in trade_dialog._LIMITS:
            self.assertEqual(D(restored.fields[name].text()), getattr(limits, name))
        restored.fields["daily_usdt"].setText("9999")
        for venue, daily in (("NonKYC", "60"), ("Biconomy", "50")):
            restored.exchange.setCurrentText(venue)
            self.assertFalse(restored.test_mexc.isVisible() or restored.test_order.isVisible())
            self.assertTrue(restored.limit_box.isVisible())
            self.assertFalse(any(restored.fields[name].text() for name in trade_dialog._LIMITS))
            self.configure(restored)
            restored.fields["daily_usdt"].clear()
            self.unlock(restored, restored.preview)
            self.assertIn("Daily order value", restored.status.text())
            self.assertIsNone(restored.control)
            self.clients[venue].assert_not_called()
            restored.fields["daily_usdt"].setText(daily)
            policy = restored.read_plan().limits
            self.assertEqual(policy, replace(limits, daily_usdt=D(daily)))
            market = self.clients[venue].return_value.preflight.return_value
            assess(self.profile, policy, market, (), market.fee, commit=True, venue=venue)
        for venue, daily in (("MEXC", "75"), ("NonKYC", "60"), ("Biconomy", "50")):
            restored.exchange.setCurrentText(venue)
            self.assertEqual(restored.fields["daily_usdt"].text(), daily)

    def test_quote_options_are_range_only_and_private_stream_is_mexc_only(self):
        d = self.dialog()
        d.setup.advanced.click()
        fields = [d.fields[name] for name in trade_dialog._QUOTE_OPTIONS]
        self.assertTrue(d.private_updates.isVisible())
        self.assertFalse(d.private_updates.isChecked() or any(f.isVisible() for f in fields))
        self.assertFalse(d.setup.one_sided.isVisible())
        self.configure(d, "Two-sided range")
        self.assertTrue(d.setup.one_sided.isVisible() and d.setup.one_sided.toolTip())
        self.assertTrue(all(f.isVisible() and not f.text() and f.placeholderText() for f in fields))
        plan = d.read_plan()
        self.assertEqual((plan.tolerance_bp, plan.max_age, plan.target_firo), (D(10), 180, None))
        d.fields["tolerance_bp"].setText("0")
        d.fields["max_age"].setText("24")
        d.fields["target_firo"].setText("42.5")
        d.private_updates.setChecked(True)
        plan = d.read_plan()
        self.assertEqual((plan.tolerance_bp, plan.max_age, plan.target_firo), (D(0), 24, D("42.5")))
        self.assertTrue(plan.private_updates)
        self.assertEqual(d.read_plan(test_order=True), replace(plan, private_updates=False))
        self.assertFalse(plan.one_sided)
        d.setup.one_sided.setChecked(True)
        self.assertEqual(d.read_plan(), replace(plan, one_sided=True))
        self.assertIn("One side alone", d.setup.rules_text())
        self.configure(d, "Buyback")
        self.assertFalse(d.setup.one_sided.isChecked() or d.setup.one_sided.isVisible())
        self.assertFalse(
            d.private_updates.isChecked() or any(f.isVisible() or f.text() for f in fields)
        )
        self.assertIsNone(d.read_plan().target_firo)
        d.private_updates.setChecked(True)
        for venue in ("NonKYC", "Biconomy"):
            d.exchange.setCurrentText(venue)
            self.configure(d, "Two-sided range")
            self.assertFalse(d.private_updates.isChecked() or d.private_updates.isVisible())
            self.assertTrue(all(f.isVisible() and not f.text() for f in fields))
            d.fields["tolerance_bp"].setText("7")
            d.fields["max_age"].setText("120")
            d.fields["target_firo"].setText("42.5")
            plan = d.read_plan()
            self.assertEqual(
                (plan.tolerance_bp, plan.max_age, plan.target_firo), (D(7), 120, D("42.5"))
            )
            self.assertFalse(plan.private_updates)
            self.assertIn(f"{venue} limits can take liquidity", d.hint.text())
            d.begin("test")
            d.begin("test_order")
            self.assertIsNone(d.control)
        for hint in (
            "approved Biconomy V3",
            "asset.read",
            "spot.read",
            "spot.write",
            "Disable transfers",
        ):
            self.assertIn(hint, d.details.text())
        for client in self.clients.values():
            client.assert_not_called()

    def test_invalid_quote_settings_fail_before_unlock(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        for field, value in (
            ("max_age", "60.5"),
            ("max_age", "23"),
            ("max_age", "601"),
            ("tolerance_bp", "NaN"),
            ("tolerance_bp", "100.1"),
            ("target_firo", "0"),
            ("target_firo", "80"),
        ):
            with self.subTest(field=field, value=value):
                d.fields[field].setText(value)
                self.unlock(d, d.preview)
                self.assertIsNone(d.control)
                self.assertTrue(d.status.text())
                d.fields[field].clear()
        self.clients["MEXC"].assert_not_called()

    def test_private_updates_are_per_session_and_require_trade_confirmation(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        with patch.object(trade_dialog, "Session") as session:
            session.return_value.run.return_value = "Session ended."
            d.private_updates.setChecked(True)
            self.unlock(d, d.test_order)
            self.wait(lambda: d.control is None)
            self.assertFalse(d.private_updates.isChecked())
            self.assertIn("Test accepted", d.status.text())
            d.private_updates.click()
            self.assertFalse(d.status.text())
            d.fields["max_age"].setText("120")
            d.fields["tolerance_bp"].setText("7.5")
            d.fields["target_firo"].setText("40")
            self.preview(d, "Two-sided range")
            self.assertIn("7.5 bp", d.status.text())
            self.assertIn("target 40 FIRO", d.status.text())
            self.assertIn("REST checks continue", d.status.text())
            self.assertFalse(d.private_updates.isEnabled())
            self.assertEqual(d.findChild(QScrollArea).horizontalScrollBar().maximum(), 0)
            self.assertGreater(d.private_updates.y(), d.limit_box.geometry().bottom())
            minimum = d.fields["min_firo"]
            self.assertGreaterEqual(minimum.height(), minimum.minimumSizeHint().height())
            session.assert_not_called()
            d.operation_status.action.click()
            self.assertFalse(d.control.confirm.is_set())
            d.start.click()
            self.wait(lambda: d.control is None)
            session.assert_called_once()
            self.assertIs(
                session.call_args.kwargs["preview_depth"], self.clients["MEXC"].return_value.last_depth
            )
            plan = session.call_args.args[2]
            self.assertTrue(plan.private_updates)
            self.assertEqual(plan.max_age, 120)
            self.assertFalse(d.private_updates.isChecked() or d.read_plan().private_updates)

    def test_mexc_confirmation_cannot_cross_into_another_utc_day(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value
        client.preflight.side_effect = (market, replace(market, server_ms=market.server_ms + DAY_MS))
        self.preview(d)
        d.start.click()
        self.wait(lambda: d.control is None)
        self.assertIn("UTC", d.status.text())
        client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))
        self.assertIsNone(saved(self.profile))

    def balance_transfer(self, venue="MEXC"):
        d = self.dialog(venue)
        self.configure(d)
        client = self.clients[venue].return_value
        market = client.preflight.return_value
        assess(self.profile, d.read_plan().limits, market, (), market.fee, commit=True, venue=venue)
        transfer = replace(market, firo=D(52), total_firo=D(52), server_ms=EPOCH + DAY_MS)
        return d, client, transfer

    def test_transfer_confirmation_requires_the_right_exchange(self):
        for venue in ("NonKYC", "Biconomy"):
            with self.subTest(venue=venue):
                d, client, transfer = self.balance_transfer(venue)
                fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
                client.preflight.side_effect = [transfer, fresh, fresh]
                self.unlock(d, d.preview)
                self.wait(d.confirm_transfer.isVisible)
                self.assertIn(venue, d.consent.text())
                self.assertTrue(d.start.isHidden() and d.confirm.isHidden())
                d.exchange.setCurrentText("MEXC")
                self.assertEqual(d.exchange.currentText(), venue)
                d.operation_status.action.click()
                self.assertFalse(d.control.confirm.is_set())
                d.confirm_transfer.click()
                self.wait(lambda d=d: d.control is None)
                self.assertIn(f"{venue} balances confirmed", d.status.text())
                self.preview(d)
                self.assertIn(venue, d.whole_session.venue.text())
                d.stop.click()
                self.wait(lambda d=d: d.control is None)
                client.submit.assert_not_called()
                d.close()

    def test_external_fill_reconciliation_requires_separate_consent_before_trading(self):
        venue = "Biconomy"
        d, client, next_day = self.balance_transfer(venue)
        ticket = Ticket(venue, "buy", D("1.01"), D(3), new_id())
        key = self.entries[venue].key
        reserve(self.profile, ticket, key)
        verify_closed(
            self.profile,
            key,
            ticket,
            "CLOSED " + ticket.client_id,
            server_ms=EPOCH,
            sampled_at=monotonic(),
        )
        after = replace(next_day, usdt=D("97.99"), total_usdt=D("97.99"))
        updated = replace(after, server_ms=after.server_ms + 12_000)
        client.preflight.side_effect = [after, updated, updated]
        with patch.object(trade_dialog, "Session") as session:
            self.unlock(d, d.preview)
            self.wait(d.confirm_fills.isVisible)
            self.assertTrue(d.start.isHidden() and d.confirm.isHidden())
            self.assertIn(ticket.client_id, d.status.text())
            self.assertNotIn("FILLS", d.status.text())
            self.assertTrue(d.confirm_transfer.isVisible())
            self.assertIn("Biconomy", d.consent.text())
            for button in (d.confirm_transfer, d.confirm_fills):
                self.assertFalse(button.isDefault() or button.autoDefault() or button.hasFocus())
                QTest.keyClick(button, Qt.Key_Return)
                self.assertFalse(d.control.confirm.is_set())
            d.confirm_fills.click()
            self.wait(lambda: d.control is None)
            self.assertIn("external fills", d.status.text())
            self.assertFalse(d.phrase.text() or d.confirm.text())
            self.preview(d)
            d.confirm_fills.click()
            self.assertFalse(d.control.confirm.is_set())
            d.stop.click()
            self.wait(lambda: d.control is None)
            session.assert_not_called()
        client.submit.assert_not_called()

    def test_balance_confirmation_cannot_arm_or_carry_over_to_a_new_preview(self):
        d, client, transfer = self.balance_transfer()
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, fresh, fresh]
        with patch.object(trade_dialog, "Session") as session:
            self.unlock(d, d.preview)
            self.wait(d.confirm_transfer.isVisible)
            self.assertEqual(d.confirm_transfer.text(), "Confirm transfer")
            self.assertIn("MEXC", d.consent.text())
            self.assertIn("no orders", d.consent.text())
            self.assertIn("Confirm in", d.clock.text())
            self.assertIn("52", d.status.text())
            self.assertTrue(d.start.isHidden() and d.confirm_fills.isHidden() and d.confirm.isHidden())
            d.start.click()
            d.confirm_fills.click()
            self.assertFalse(d.control.confirm.is_set())
            client.preflight.assert_called_once()
            d.confirm_transfer.click()
            self.wait(lambda: d.control is None)
            self.assertIn("confirmed", d.status.text())
            self.assertEqual(client.preflight.call_count, 2)
            self.assertFalse(d.phrase.text() or d.confirm.text())
            self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
            self.assertEqual(d.start.text(), "Start real trading")
            self.assertNotIn("Unlock", d.status.text())
            self.preview(d)
            self.assertEqual(d.stop.text(), "Discard preview")
            d.confirm_transfer.click()
            self.assertFalse(d.control.confirm.is_set())
            d.stop.click()
            self.assertIn("No orders sent", d.operation_status.detail.text())
            self.wait(lambda: d.control is None)
            session.assert_not_called()
        client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_stop_during_balance_recheck_discards_confirmation(self):
        d, client, transfer = self.balance_transfer()
        client.preflight.return_value = transfer
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        self.assertEqual(d.stop.text(), "Stop balance check")
        checking, release = Event(), Event()

        def recheck():
            checking.set()
            release.wait(3)
            return replace(transfer, server_ms=transfer.server_ms + 12_000)

        client.preflight.side_effect = recheck
        with patch.object(trade_dialog, "confirm_balances") as confirm:
            d.confirm_transfer.click()
            self.wait(checking.is_set)
            d.stop.click()
            self.assertIn("No orders sent", d.operation_status.detail.text())
            release.set()
            self.wait(lambda: d.control is None)
            confirm.assert_not_called()
        client.submit.assert_not_called()

    def test_failed_balance_recheck_does_not_approve_a_transfer(self):
        d, client, transfer = self.balance_transfer()
        changed = replace(transfer, firo=D(53), total_firo=D(53), server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, changed, transfer]
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        d.confirm_transfer.click()
        self.wait(lambda: d.control is None)
        self.assertNotIn("balances confirmed", d.status.text())
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        self.assertTrue(d.start.isHidden())
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(client.preflight.call_count, 3)
        client.submit.assert_not_called()

    def test_broken_recent_fill_log_does_not_hide_recovery_for_a_live_order(self):
        old = Ticket("NonKYC", "buy", D(1), D(3), new_id())
        reserve(self.profile, old, self.entries["NonKYC"].key)
        reconcile(self.profile, old, Report("old", D(0), True, "Canceled"), fills=())
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
            db.execute("ALTER TABLE nonkyc_fills DROP COLUMN quote")

        d = self.dialog()
        self.assertEqual(d.stage.text(), "Recovery")
        self.assertTrue(d.cancel.isVisible() and d.query.isVisible())
        self.assertIn("Recent order log unavailable", d.status.text())
        self.assertFalse(d.log.isVisible() or d.preview.isVisible())
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        self.clients["MEXC"].return_value.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        self.assertIn("Recent order log unavailable", d.status.text())
        d.return_button.click()
        self.assertEqual(d.stage.text(), "Check orders")
        self.assertFalse(d.preview.isVisible())

    def test_recovery_prioritizes_live_sell_over_earlier_closed_buy(self):
        bid = Ticket("MEXC", "buy", D(1), D(10), new_id())
        ask = Ticket("MEXC", "sell", D(2), D(10), new_id())
        key = self.entries["MEXC"].key
        reserve(self.profile, bid, key)
        reconcile(self.profile, bid, Report("buy1", D(0), False, "NEW"))
        reserve(self.profile, ask, key, bid)
        reconcile(self.profile, ask, Report("sell1", D(0), False, "NEW"))
        reconcile(self.profile, bid, Report("buy1", D(1), True, "PARTIALLY_CANCELED", D(1)))
        d = self.dialog()
        self.assertEqual(d.order, ask)
        self.assertTrue(d.cancel.isVisible() and d.query.isVisible())
        self.assertIn("sell", d.status.text())
        self.assertIn("Cancel pending", d.status.text())
        self.assertIn("Awaiting fills", d.log.toPlainText())
        client = self.clients["MEXC"].return_value
        client.cancel.side_effect = [TimeoutError(), Report("sell1", D(0), True, "CANCELED")]
        client.fills.side_effect = TimeoutError
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.order, ask)
        self.assertLess(d.status.text().index("Cancel pending"), d.status.text().index("fills"))
        self.assertEqual(d.status.text().count("Cancel pending"), 1)
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.order, bid)
        self.assertTrue(d.query.isVisible())
        self.assertFalse(d.cancel.isVisible() or d.external.isVisible())
        self.assertIn("Check status", d.status.text())
        self.assertNotIn("Cancel pending", d.status.text())
        client.submit.assert_not_called()

    def test_known_mexc_fills_require_reconciliation_instead_of_manual_release(self):
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        reconcile(self.profile, order, Report("123", D(1), False, "PARTIALLY_FILLED"))
        d = self.dialog()
        self.assertTrue(d.query.isVisible() and d.cancel.isVisible())
        self.assertFalse(d.test_mexc.isVisible() or d.test_order.isVisible() or d.preview.isVisible())
        self.assertFalse(d.external.isVisible() or d.confirm.isVisible())
        self.assertIn("reconcile", d.status.text())
        self.assertEqual(pending(self.profile), order)
        self.clients["MEXC"].assert_not_called()
        client = self.clients["MEXC"].return_value
        client.query.return_value = Report("123", D(1), True, "PARTIALLY_CANCELED", D(1))
        client.fills.return_value = (Fill("567", EPOCH, D(1), D(1), D(1), D("0.001"), "USDT", False),)
        self.unlock(d, d.query)
        self.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        self.assertIn("0.001 USDT", d.log.toPlainText())
        self.assertFalse(d.preview.isVisible() or d.test_mexc.isVisible() or d.test_order.isVisible())
        client.submit.assert_not_called()

    def test_biconomy_fee_waits_for_live_side_then_requires_explicit_exchange_verification(self):
        key = self.entries["Biconomy"].key
        for asset in ("FIRO", "USDT"):
            with self.subTest(asset=asset):
                bid = Ticket("Biconomy", "buy", D(1), D(10), new_id())
                ask = Ticket("Biconomy", "sell", D(2), D(10), new_id())
                order_id = "buy" + asset
                reserve(self.profile, bid, key)
                reconcile(self.profile, bid, Report(order_id, D(0), False, "NEW"))
                reserve(self.profile, ask, key, bid)
                reconcile(self.profile, ask, Report("sell" + asset, D(0), False, "NEW"))
                fill = Fill("trade" + asset, EPOCH, D(1), D(1), D(1), D("0.001"), "UNKNOWN", True)
                reconcile(
                    self.profile, bid, Report(order_id, D(1), True, "CANCELED", D(1)), fills=(fill,)
                )
                d = self.dialog("Biconomy")
                self.assertEqual(d.order, ask)
                self.assertTrue(d.query.isVisible() and d.cancel.isVisible())
                self.assertFalse(d.external.isVisible() or d.confirm.isVisible())
                self.assertIn("Cancel pending", d.status.text())
                factory = self.clients["Biconomy"]
                client = factory.return_value
                client.cancel.return_value = Report("sell" + asset, D(0), True, "CANCELED")
                client.fills.return_value = (fill,)
                self.unlock(d, d.cancel)
                self.wait(lambda d=d: d.control is None)
                client.cancel.assert_called_once_with(ask)
                factory.reset_mock()
                self.assertEqual(d.order, bid)
                self.assertFalse(d.cancel.isVisible() or d.query.isVisible() or d.preview.isVisible())
                self.assertTrue(d.external.isVisible() and d.confirm.isVisible())
                for detail in (order_id, bid.client_id, "0.001"):
                    self.assertIn(detail, d.status.text())
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.No) as warning:
                    for invalid in ("CLOSED " + bid.client_id, "FEE BTC", "FEE FIRO ", "fee usdt"):
                        d.confirm.setText(invalid)
                        d.external.click()
                    warning.assert_not_called()
                    d.confirm.setText(f"FEE {asset}")
                    d.external.click()
                    self.assertIn(f"0.001 {asset}", warning.call_args.args[2])
                    self.assertIn(order_id, warning.call_args.args[2])
                    warning.return_value = QMessageBox.Yes
                    d.lock_now.click()
                    self.assertFalse(d.confirm.text())
                    self.assertIn(order_id, d.status.text())
                    self.assertIn("0.001", d.status.text())
                    d.confirm.setText(f"FEE {asset}")
                    d.external.click()
                    self.assertIsNone(d.control)
                    self.assertEqual(pending(self.profile), bid)
                    self.assertIn(order_id, d.status.text())
                    self.unlock(d, d.external)
                    self.wait(lambda d=d: d.control is None)
                self.assertIsNone(pending(self.profile))
                self.assertIn(f"fees 0.001 {asset}", d.log.toPlainText())
                self.assertFalse(
                    d.external.isVisible() or d.confirm.isVisible() or d.preview.isVisible()
                )
                factory.assert_not_called()
                d.close()

    def test_biconomy_missing_sell_ack_does_not_hide_cancel_for_the_known_buy(self):
        key = self.entries["Biconomy"].key
        bid = Ticket("Biconomy", "buy", D(1), D(10), new_id())
        ask = Ticket("Biconomy", "sell", D(2), D(10), new_id())
        reserve(self.profile, bid, key)
        reconcile(self.profile, bid, Report("123", D(0), False, "NEW"))
        reserve(self.profile, ask, key, bid)
        d = self.dialog("Biconomy")
        self.assertTrue(d.cancel.isVisible() and d.query.isVisible())
        self.assertFalse(d.external.isVisible())
        client = self.clients["Biconomy"].return_value
        client.cancel.side_effect = [Report("123", D(0), True, "CANCELED"), TradingError("No ID")]
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        client.cancel.assert_any_call(bid)
        self.assertEqual(d.order, ask)
        self.assertTrue(d.external.isVisible())
        self.assertIn(ask.client_id, d.status.text())
        self.assertFalse(d.query.isVisible() or d.cancel.isVisible())

    def test_lost_ack_requires_public_clock_and_stops_the_verified_exchange(self):
        for venue in ("NonKYC", "Biconomy"):
            with self.subTest(venue=venue):
                order = Ticket(venue, "buy", D(1), D(10), new_id())
                reserve(self.profile, order, self.entries[venue].key)
                d = self.dialog(venue)
                self.assertTrue(d.confirm.isVisible() and d.external.isVisible())
                if venue == "Biconomy":
                    self.assertIn(f"cannot look up local ticket {order.client_id}", d.status.text())
                    self.assertFalse(d.query.isVisible() or d.cancel.isVisible())
                factory = self.clients[venue]
                factory.return_value.server_ms.return_value = EPOCH
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
                    d.confirm.setText("CLOSED " + order.client_id)
                    self.unlock(d, d.external)
                    self.wait(lambda d=d: d.control is None)
                self.assertIsNone(factory.call_args.args[0])
                factory.return_value.server_ms.assert_called_once()
                self.assertIsNone(pending(self.profile))
                self.assertIn(f"{venue} orders are blocked until midnight UTC", d.status.text())
                d.close()
                fresh = self.dialog(venue)
                self.configure(fresh)
                self.unlock(fresh, fresh.preview)
                self.wait(lambda fresh=fresh: fresh.control is None)
                self.assertIn("Manual closure", fresh.status.text())
                factory.return_value.submit.assert_not_called()
                fresh.close()

    def test_no_consent_or_missing_trading_key_cannot_use_read_only_key(self):
        d = self.dialog()
        self.configure(d)
        d.phrase.setText(self.phrase)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertFalse(d.phrase.text() or d.start.isVisible())
        vault = Vault(self.profile)
        vault.unlock(self.phrase)
        vault.remove(trading_slot("MEXC"))
        vault.lock()
        self.unlock(d, d.unlock_button)
        self.assertIn("Save a dedicated MEXC trading entry", d.status.text())
        d.lock_now.click()
        self.unlock(d, d.preview)
        self.assertIn("MEXC trading", d.status.text())
        d.lock_now.click()
        vault.unlock(self.phrase)
        for venue in TRADING_VENUES:
            if venue != "MEXC":
                vault.remove(trading_slot(venue))
        vault.lock()
        self.unlock(d, d.unlock_button)
        self.assertFalse(d.held.unlocked or d.key_timer.isActive() or d.lock_now.isVisible())
        self.assertIn("No trading keys", d.status.text())
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_arm_requires_exact_venue_and_executes_only_the_previewed_plan(self):
        for venue, other, side in (
            ("MEXC", "NonKYC", "buy"),
            ("NonKYC", "MEXC", "sell"),
            ("Biconomy", "MEXC", "buy"),
        ):
            with self.subTest(venue=venue):
                d = self.dialog(venue)
                self.preview(d, "Limit " + side)
                client = self.clients[venue].return_value
                d.exchange.setCurrentText(other)
                self.assertEqual(d.exchange.currentText(), venue)
                self.assertIn(venue, d.whole_session.venue.text())
                self.assertFalse(d.control.confirm.is_set())
                d.fields["total"].setText("30")
                QTest.mouseClick(d.start, Qt.LeftButton)
                # A second activation cannot start another session.
                d.start.click()
                self.wait(lambda client=client: client.submit.called)
                self.assertFalse(d.start.isVisible() or d.confirm.text())
                order = client.submit.call_args.args[0]
                self.assertEqual((order.venue, order.side, order.qty), (venue, side, D(10)))
                self.assertEqual(pending(self.profile), order)
                d.stop.click()
                self.wait(lambda d=d: d.control is None)
                client.submit.assert_called_once()
                client.cancel.assert_called_once_with(order)
                self.assertIsNone(pending(self.profile))
                # The keys stay unlocked. Another session still needs its own preview and click.
                self.assertTrue(d.held.unlocked and d.permission.isChecked())
                self.assertFalse(d.start.isVisible() or d.confirm.isVisible())
                d.close()
                self.assertFalse(d.held.unlocked or d.permission.isChecked())

    def test_strategy_controls_and_stale_preview_cannot_send(self):
        d = self.dialog("NonKYC")
        for mode in ("Buyback", "Two-sided range", "Liquidation"):
            self.configure(d, mode)
            total = d.fields["total"]
            title = "Total FIRO per side" if mode == "Two-sided range" else "Total FIRO"
            self.assertEqual(total.accessibleName(), title)
            self.assertEqual(d.setup.labels["total"].text(), title)
            self.assertTrue(d.fields["clip"].isVisible())
            self.assertEqual(d.fields["limit"].isVisible(), mode != "Two-sided range")
            self.assertEqual(d.fields["lower"].isVisible(), mode == "Two-sided range")
            self.assertEqual(d.read_plan().mode, mode)
        self.preview(d, "Two-sided range")
        d.control.beat -= 4
        d.start.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.confirm.text() or d.start.isVisible())
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_passphrase_timeout_and_close_disarm_preview(self):
        d = self.dialog()
        QTest.keyClicks(d.phrase, self.phrase)
        self.assertTrue(d.timeout.isActive())
        self.assertEqual(d.timeout.interval(), 60_000)
        d.timeout.start(5)
        self.wait(lambda: not d.phrase.text())
        self.preview(d, "Liquidation")
        self.assertFalse(d.close_button.isEnabled())
        d.close()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.confirm.text() or d.phrase.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()
        # The first close only stopped the preview. Leaving the screen locks the keys.
        self.assertTrue(d.isVisible() and d.held.unlocked)
        d.close()
        self.assertFalse(d.isVisible() or d.log.toPlainText() or d.status.text())
        self.assertFalse(d.held.unlocked or d.permission.isChecked())

    def test_delayed_passphrase_timer_cannot_unlock(self):
        d = self.dialog()
        QTest.keyClicks(d.phrase, self.phrase)
        with patch("firomm.key_dialog.time.monotonic", return_value=monotonic() + 61):
            d.unlock_button.click()
        self.assertFalse(d.phrase.text() or d.held.unlocked)

    def test_unconfirmed_preview_expires_even_with_a_healthy_ui(self):
        d = self.dialog()
        self.preview(d)
        self.assertTrue(d.start.isEnabled())
        with (
            patch.object(d.control, "is_set", return_value=False),
            patch.object(trade_dialog, "time", monotonic=lambda: monotonic() + 61),
        ):
            self.wait(lambda: d.control is None)
        self.assertIn("expired", d.status.text())
        self.assertFalse(d.whole_session.isVisible())
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible() or d.confirm.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_start_click_at_deadline_cannot_confirm_an_expired_preview(self):
        d = self.dialog()
        self.preview(d)
        control = d.control
        control.deadline = monotonic()
        d.start.click()
        self.assertFalse(control.confirm.is_set())
        self.wait(lambda: d.control is None)
        self.assertIn("expired", d.status.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_start_click_rechecks_permission_before_authorizing_orders(self):
        d = self.dialog()
        self.preview(d)
        control = d.control
        d.permission.setChecked(False)
        d.start.click()
        self.assertFalse(control.confirm.is_set() or d.held.unlocked)
        self.wait(lambda: d.control is None)
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_whole_session_stays_beside_confirmation_when_scrolled_or_restyled(self):
        d = self.dialog()
        d.resize(1024, 680)
        self.preview(d, "Two-sided range")
        self.app.processEvents()
        summary = d.whole_session
        self.assertEqual(summary.cap.text(), "10 FIRO")
        self.assertEqual(summary.amount.text(), "12.024 USDT")
        self.assertEqual(summary.duration.text(), "1 min")
        self.assertFalse(d.scroll.isAncestorOf(summary))
        bar = d.scroll.verticalScrollBar()
        self.assertGreater(bar.maximum(), 0)
        before = summary.geometry()
        bar.setValue(bar.maximum())
        self.app.processEvents()
        self.assertEqual(summary.geometry(), before)
        d.header.toggle.click()
        self.app.processEvents()
        self.assertTrue(summary.isVisible() and d.rect().contains(summary.geometry()))
        self.assertLess(summary.geometry().bottom(), d.consent.geometry().top())
        self.assertLess(d.consent.geometry().right(), d.start.geometry().left())
        self.assertTrue(d.rect().contains(d.start.geometry()))
        self.assertTrue(d.start.isEnabled())
        self.assertFalse(d.control.confirm.is_set())
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(summary.isVisible())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_esc_still_discards_a_preview_and_leaves_an_idle_page(self):
        d = self.dialog()
        self.preview(d)
        self.assertNotIn("Midnight", d.consent.text())
        QTest.keyClick(d.scroll, Qt.Key_Escape)
        self.assertTrue(d.control.abort.is_set())
        self.wait(lambda: d.control is None)
        QTest.keyClick(d, Qt.Key_Escape)
        self.assertFalse(d.isVisible())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_consent_says_when_midnight_utc_will_cut_the_session_short(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        # One minute to midnight for a one-minute plan: a session starts 12 s or more later.
        client.preflight.return_value = replace(client.preflight.return_value, server_ms=EPOCH - 60_000)
        self.configure(d)
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertIn("Midnight UTC ends it in about 1 min.", d.consent.text())

    def test_return_cannot_start_trading_and_a_fresh_preview_never_focuses_start(self):
        d = self.dialog()
        self.preview(d)
        self.assertTrue(d.scroll.hasFocus())
        self.assertFalse(d.start.isDefault() or d.start.autoDefault())
        QTest.keyClick(d.focusWidget(), Qt.Key_Space)
        for target in (d.scroll, d, d.start):
            target.setFocus()
            QTest.keyClick(target, Qt.Key_Return)
            QTest.keyClick(target, Qt.Key_Enter)
            self.assertFalse(d.control.confirm.is_set())
        d.lock_now.click()
        self.wait(lambda: d.control is None)
        d.fields["total"].setText("12")
        self.unlock(d, d.preview)
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan.total, D(12))
        self.assertTrue(d.scroll.hasFocus())
        self.assertTrue(d.start.isEnabled())
        self.assertFalse(d.control.confirm.is_set())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_recovery_needs_unlocked_keys_and_locking_requires_the_passphrase_again(self):
        order = Ticket("NonKYC", "sell", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["NonKYC"].key)
        d = self.dialog("NonKYC")
        self.assertFalse(d.preview.isVisible() or d.start.isVisible())
        self.assertIn(order.client_id, d.log.toPlainText())
        self.assertTrue(d.query.isVisible() and d.cancel.isVisible())
        self.assertTrue(d.phrase.isVisible() and d.unlock_button.isVisible())
        d.query.click()
        self.assertIsNone(d.control)
        self.clients["NonKYC"].assert_not_called()
        self.unlock(d, d.query)
        self.wait(lambda: d.control is None)
        client = self.clients["NonKYC"].return_value
        client.query.assert_called_once_with(order)
        self.assertEqual(pending(self.profile), order)
        self.assertTrue(d.held.unlocked and d.lock_now.isVisible())
        d.lock_now.click()
        self.assertIn("Unresolved sell", d.status.text())
        self.assertFalse(d.held.unlocked or d.permission.isChecked())
        d.cancel.click()
        d.permission.setChecked(True)
        d.cancel.click()
        self.assertIsNone(d.control)
        client.cancel.assert_not_called()
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        client.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.profile))
        self.assertFalse(d.preview.isVisible() or d.start.isVisible())
        client.submit.assert_not_called()
        self.clients["MEXC"].assert_not_called()

    def test_recovery_does_not_point_at_cancel_pending_while_the_exchange_refuses_requests(self):
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        client.cancel_attempted = False
        client.cancel.side_effect = ReadError("MEXC rate limit.", status=429, retry_after=3600)
        self.unlock(d, d.cancel)
        self.wait(lambda: d.control is None)
        self.assertEqual(
            d.status.text(),
            "Unresolved buy on MEXC may still be live. Check the exchange directly.\n"
            "No cancellation request was sent for the buy. "
            "MEXC is refusing requests for about 60 more min. "
            "Cancel pending cannot work until then; cancel on the exchange website if you can.",
        )
        # An ordinary failure still names the button, with the reason on the second line.
        client.cancel.side_effect = ReadError(
            "MEXC read failed. Check the connection and response format."
        )
        d.cancel.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(
            d.status.text(),
            "Unresolved buy on MEXC may still be live. "
            "Use Cancel pending or check the exchange directly.\n"
            "No cancellation request was sent for the buy. "
            "Reason: MEXC read failed. Check the connection and response format.",
        )
        self.assertEqual(pending(self.profile), order)

    def test_external_verification_needs_exact_id_and_confirmation(self):
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        d = self.dialog()
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.No) as warning:
            d.confirm.setText("CLOSED " + new_id())
            d.external.click()
            warning.assert_not_called()
            d.confirm.setText("CLOSED " + order.client_id)
            d.external.click()
            self.assertEqual(pending(self.profile), order)
            warning.return_value = QMessageBox.Yes
            factory = self.clients["MEXC"]
            client = factory.return_value
            client.server_ms.side_effect = [TradingError("No clock"), EPOCH]
            self.unlock(d, d.external)
            self.wait(lambda: d.control is None)
            self.assertEqual(pending(self.profile), order)
            self.assertIn("No clock", d.status.text())
            d.confirm.setText("CLOSED " + order.client_id)
            self.unlock(d, d.external)
            self.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        self.assertIsNone(saved(self.profile))
        self.assertEqual(client.server_ms.call_count, 2)
        for call in factory.call_args_list:
            self.assertIsNone(call.args[0])
        client.preflight.assert_not_called()
        client.submit.assert_not_called()
        client.cancel.assert_not_called()

    def test_manual_closure_counts_clock_request_time_against_midnight(self):
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        entry = self.entries["MEXC"]
        reserve(self.profile, order, entry.key)
        with patch.object(trade_dialog, "time") as clock, patch("firomm.execution.time", clock):
            clock.monotonic.return_value = 100
            clock.time.return_value = 100
            control = trade_dialog._Control(Event())

            def delayed():
                clock.monotonic.return_value = 100.5
                return EPOCH - 300

            self.clients["MEXC"].return_value.server_ms.side_effect = delayed
            trade_dialog._run(
                self.profile,
                entry,
                "MEXC",
                None,
                "verify",
                control,
                (order, "CLOSED " + order.client_id),
            )
        self.assertEqual(pending(self.profile), order)
        self.assertIn("expired", control.events.get_nowait()[1])

    def test_cannot_rearm_after_profile_lock_loss(self):
        d = self.dialog()
        self.preview(d)
        d.invalidate()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.isVisible())
        d.begin("preview")
        self.assertIsNone(d.control)
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_failed_journal_can_retry_and_recovers_the_actual_venue(self):
        worker = Mock(profile=self.profile)
        worker.poll.return_value = View("PAPER", "Stopped", False, Config(), (), ())
        w = Window(worker)
        self.addCleanup(w.close)
        with (
            patch("firomm.ui.pending", side_effect=TradingError),
            patch.object(QMessageBox, "warning") as warning,
        ):
            w.poll()
        warning.assert_not_called()
        self.assertIn("Verify your exchanges", w.notice.text())
        self.assertTrue(w.real.isEnabled())
        self.assertEqual(w.real.text(), "Check real orders")
        ticket = Ticket("NonKYC", "buy", D(1), D(3), new_id())
        reserve(self.profile, ticket, self.entries["NonKYC"].key)
        w.real.click()
        self.assertEqual(w.real_dialog.venue, "NonKYC")
        self.assertEqual(w.real.text(), "Resolve real orders")
        self.assertFalse(w.notice.text())

    def test_failed_profile_start_warns_before_any_order_recovery(self):
        worker = Mock(profile=self.profile)
        worker.poll.return_value = View("PAPER", "Error", False, Config(), (), (), "Profile busy.")
        w = Window(worker)
        self.addCleanup(w.close)
        w.poll()
        self.assertFalse(w.real.isEnabled())
        self.assertIn("Check the exchange", w.notice.text())
        self.assertIn("Profile busy", w.notice.text())

    def open_desk(self):
        worker = Worker(self.profile)
        w = Window(worker)

        def close_desk():
            # Finish cancellation before the mock exchange clients are removed.
            if w.real_dialog and w.real_dialog.control:
                self.close_dialog(w.real_dialog)
            w.close()

        self.addCleanup(worker.close)
        self.addCleanup(close_desk)
        worker.start()
        w.resize(1024, 768)
        w.show()
        self.wait(lambda: w.view is not None)
        self.assertIn("Firo Market Maker", w.windowTitle())
        self.assertTrue(w.real_dialog.isVisible())
        self.assertFalse(w.paper_page.isVisible())
        return w

    def test_worker_failure_disarms_before_qt_polls_and_retains_profile_until_close(self):
        w = self.open_desk()
        d = w.real_dialog
        self.preview(d)
        with patch.object(w.worker, "handle", side_effect=RuntimeError("disk error")):
            w.worker.send(Command("pause"))
            self.assertTrue(w.worker.failed.wait(3))
        # Do not pump Qt until after trying to arm and acquire the same profile.
        d.start.click()
        self.assertFalse(d.control.confirm.is_set())
        with self.assertRaisesRegex(RuntimeError, "Profile busy"):
            Store(self.profile)
        self.wait(lambda: w.view.status == "Error" and w.real_dialog is None)
        self.clients["MEXC"].return_value.submit.assert_not_called()
        w.close()
        w.worker.close()
        with closing(Store(self.profile)):
            self.assertIsNone(pending(self.profile))

    def test_real_is_default_and_venue_change_drops_the_typed_passphrase_and_consent(self):
        w = self.open_desk()
        d = w.real_dialog
        self.assertEqual(d.venue, "MEXC")
        self.assertTrue(d.preview.isVisible() and d.keys.isEnabled())
        self.assertFalse(d.start.isVisible() or d.control)
        self.assertFalse(d.permission.isChecked() or d.phrase.text())
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        d.private_updates.setChecked(True)
        QTest.keyClick(d.phrase, Qt.Key_F12)
        self.assertFalse(d.phrase.text() or d.permission.isChecked() or d.private_updates.isChecked())
        self.configure(d, "Buyback")
        d.permission.setChecked(True)
        d.phrase.setText(self.phrase)
        d.exchange.setCurrentText("NonKYC")
        self.assertEqual(d.venue, "NonKYC")
        self.assertIn("NonKYC trading", d.details.text())
        self.assertIn("NonKYC limits", d.hint.text())
        self.assertFalse(d.permission.isChecked() or d.phrase.text() or d.held.unlocked)
        # NonKYC has no draft yet. MEXC keeps its own.
        self.assertFalse(any(f.text() for f in d.fields.values()))
        d.exchange.setCurrentText("MEXC")
        self.assertEqual((d.mode.currentData(), d.fields["total"].text()), ("Buyback", "10"))
        d.exchange.setCurrentText("NonKYC")
        self.assertFalse(any(f.text() for f in d.fields.values()))

        def check_key_slot():
            dialog = self.app.activeModalWidget()
            try:
                self.assertEqual(dialog.venue.currentText(), "NonKYC trading")
            finally:
                dialog.reject()

        QTimer.singleShot(0, check_key_slot)
        d.keys.click()
        for client in self.clients.values():
            client.assert_not_called()
        self.preview(d, "Buyback")
        self.assertFalse(d.exchange.isEnabled() or d.keys.isEnabled())
        d.halt()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.exchange.isEnabled() and d.keys.isEnabled())
        d.close_button.click()
        self.assertIsNone(w.real_dialog)
        self.assertEqual(w.windowTitle(), "Firo Market Maker   /   Paper trading")
        self.assertTrue(w.setup.next.isVisible())
        self.assertTrue(w.real.isVisible())
        w.real.click()
        self.assertEqual(w.real_dialog.venue, "NonKYC")
        self.assertFalse(w.real_dialog.permission.isChecked())

    def test_startup_pins_unresolved_venue_without_contacting_it(self):
        order = Ticket("NonKYC", "buy", D(1), D(3), new_id())
        reserve(self.profile, order, self.entries["NonKYC"].key)
        w = self.open_desk()
        d = w.real_dialog
        self.assertEqual(d.venue, "NonKYC")
        self.assertEqual(d.exchange.currentText(), "NonKYC")
        self.assertTrue(d.query.isVisible() and d.keys.isEnabled())
        self.assertFalse(d.exchange.isEnabled() or d.preview.isVisible())
        self.assertEqual(pending(self.profile), order)
        d.phrase.setText(self.phrase)
        w.showMinimized()
        self.wait(w.isMinimized)
        w.showNormal()
        self.wait(d.isVisible)
        self.assertFalse(d.phrase.text())
        self.assertIn(order.client_id, d.log.toPlainText())
        self.assertIn("Unresolved", d.status.text())
        for client in self.clients.values():
            client.assert_not_called()

    def test_completed_startup_recovery_restores_saving_setup_preferences(self):
        order = Ticket("MEXC", "buy", D(1), D(3), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        w = self.open_desk()
        d = w.real_dialog
        self.unlock(d, d.cancel)
        self.wait(d.return_button.isVisible)
        self.assertIsNone(w.unresolved)
        self.assertEqual(w.real.text(), "Real trading")
        d.return_button.click()
        d.exchange.setCurrentText("Biconomy")
        d.setup.advanced.click()
        d.setup.notify_end.setChecked(True)
        d.market.window_size.setCurrentIndex(2)
        w.close()
        w.worker.close()
        again = self.open_desk().real_dialog
        self.assertEqual(again.venue, "Biconomy")
        self.assertTrue(again.setup.advanced.isChecked())
        self.assertTrue(again.setup.notify_end.isChecked())
        self.assertEqual(again.market.window_size.currentIndex(), 2)

    def test_recovery_during_simulation_returns_to_paper_and_preserves_venue(self):
        order = Ticket("MEXC", "buy", D(1), D(3), new_id())
        reserve(self.profile, order, self.entries["MEXC"].key)
        worker = Mock(profile=self.profile, failed=Event())
        worker.poll.return_value = View("PAPER", "Running", False, Config(), (), ())
        w = Window(worker)
        self.addCleanup(w.close)
        w.show()
        w.poll()
        w.last_trading_venue = "Biconomy"
        self.unlock(w.real_dialog, w.real_dialog.cancel)
        self.wait(lambda: w.real_dialog is None)
        self.assertTrue(w.paper_page.isVisible())
        self.assertIsNone(w.unresolved)
        self.assertFalse(w.real.isEnabled())
        w.close()
        self.assertEqual(trade_presets.preferences(self.profile)["venue"], "Biconomy")

    def test_switch_back_from_paper_and_f12_cancels_the_order(self):
        w = self.open_desk()
        w.real_dialog.close_button.click()
        # Simulate a wide paper toolbar regardless of the runner's font metrics.
        w.context.setMinimumWidth(1400)
        self.app.processEvents()
        w.feed_source.setCurrentText("Compare")
        self.assertFalse(w.real.isEnabled())
        w.feed_source.setCurrentText("MEXC")
        w.real.click()
        d = w.real_dialog
        self.assertTrue(d.isVisible())
        client = self.clients["MEXC"].return_value
        self.preview(d, "Buyback")
        self.assertGreater(d.width(), 1024)
        self.assertEqual(d.width(), w.real_page.width())
        self.assertLessEqual(d.setup.width(), 540)
        self.assertLessEqual(d.height(), 768)
        self.assertEqual(d.setup.scroll.horizontalScrollBar().maximum(), 0)
        self.assertEqual(d.scroll.horizontalScrollBar().maximum(), 0)
        self.assertTrue(d.header.rect().contains(d.stop.geometry()))
        d.start.click()
        self.wait(lambda: client.submit.called)
        self.assertTrue(d.held.unlocked)
        w.showMinimized()
        self.wait(w.isMinimized)
        self.assertFalse(d.control.abort.is_set())
        self.assertFalse(d.held.unlocked)
        w.showNormal()
        self.wait(d.stop.isVisible)
        client.cancel.assert_not_called()
        # Esc leaves a confirmed session running. Only Stop and cancel or F12 ends it.
        for key in (Qt.Key_Escape, Qt.Key_Cancel):
            QTest.keyClick(d.stop, key)
            self.assertFalse(d.control.abort.is_set())
        QTest.keyClick(d.stop, Qt.Key_F12)
        self.wait(lambda: d.control is None)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertIsNone(pending(self.profile))

    def open_keys(self, d):
        # Exercise local unlock without starting a signed read. This helper
        # stages the consent state for tests of subsequent, explicit actions.
        d.phrase.setText(self.phrase)
        d.unlock_button.click()
        d.permission.setChecked(True)
        self.assertTrue(d.held.unlocked and d.permission.isChecked() and d.key_timer.isActive())
        self.assertFalse(d.phrase.text() or d.phrase.isVisible())

    def test_one_unlock_covers_every_action_until_the_keys_are_locked(self):
        d = self.dialog()
        factory, client = self.clients["MEXC"], self.clients["MEXC"].return_value
        self.assertEqual(d.access_title.text(), "Unlock trading keys")
        self.assertTrue(d.phrase.isVisible() and d.unlock_button.isVisible())
        self.assertFalse(d.lock_now.isVisible() or d.held.unlocked)
        for field in (d.unlock_button, d.lock_now):
            self.assertTrue(field.toolTip())
        # A missing or wrong passphrase unlocks nothing and is never kept.
        for attempt in ("", sample()):
            d.phrase.setText(attempt)
            d.unlock_button.click()
            self.assertFalse(d.held.unlocked or d.phrase.text())
            self.assertTrue(d.status.text() and d.phrase.isVisible())
        d.phrase.setText(self.phrase)
        QTest.keyClick(d.phrase, Qt.Key_Return)
        self.assertTrue(d.held.unlocked and d.lock_now.isVisible())
        self.assertFalse(d.phrase.text() or d.phrase.isVisible() or d.unlock_button.isVisible())
        self.assertEqual(d.access_title.text(), "Trading keys unlocked")
        self.assertRegex(d.lock_state.text(), r"Locks in (5:00|4:5\d) without input")
        factory.assert_not_called()
        # Unlocking is not consent. Each exchange keeps its own permission check.
        self.configure(d)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertIn("permissions", d.status.text())
        factory.assert_not_called()
        d.permission.setChecked(True)
        d.diagnostics.click()
        self.assertTrue(d.test_mexc.isVisible())
        d.test_mexc.click()
        self.wait(lambda: d.control is None)
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(factory.call_args.args[0], self.entries["MEXC"])
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(client.preflight.call_count, 2)
        self.assertTrue(d.held.unlocked and d.permission.isChecked())
        d.lock_now.click()
        self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.key_timer.isActive())
        self.assertIn("locked", d.status.text())
        d.permission.setChecked(True)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertIn("passphrase", d.status.text())
        self.assertEqual(client.preflight.call_count, 2)
        client.submit.assert_not_called()

    def test_unlocked_keys_lock_when_idle_asleep_stopped_hidden_or_changed(self):
        d = self.dialog()
        idle = trade_dialog.KEY_IDLE
        self.open_keys(d)
        # Only input inside this screen restarts the idle clock.
        d.held._seen -= idle - 2
        d.key_tick()
        self.assertTrue(d.held.unlocked)
        self.assertRegex(d.lock_state.text(), r"Locks in 0:0[12] without input")
        QTest.keyClick(d.fields["total"], Qt.Key_1)
        self.assertGreater(d.held.remaining(), idle - 2)
        d.held._seen -= idle
        d.key_tick()
        self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.key_timer.isActive())
        self.assertIn("5 minutes without input", d.status.text())
        self.assertTrue(d.phrase.isVisible() and not d.lock_now.isVisible())

        self.open_keys(d)
        d.held._offset += 10
        d.key_tick()
        self.assertFalse(d.held.unlocked)
        self.assertIn("slept", d.status.text())

        # An action never uses keys that should already have locked.
        self.configure(d)
        self.open_keys(d)
        d.key_timer.stop()
        d.held._seen -= idle
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertFalse(d.held.unlocked or d.permission.isChecked())
        self.assertIn("without input", d.status.text())

        self.open_keys(d)
        d.halt()
        self.assertFalse(d.held.unlocked or d.permission.isChecked())

        self.open_keys(d)
        with patch.object(trade_dialog.KeyDialog, "exec"):
            d.keys.click()
        self.assertFalse(d.held.unlocked or d.permission.isChecked())

        self.open_keys(d)
        d.close()
        self.assertFalse(d.held.unlocked or d.key_timer.isActive())
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_input_before_the_next_timer_tick_cannot_revive_expired_keys(self):
        d = self.dialog()
        self.configure(d)
        self.open_keys(d)
        d.key_timer.stop()
        d.held._seen -= trade_dialog.KEY_IDLE
        QTest.mouseClick(d.preview, Qt.LeftButton)
        self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.control)
        self.clients["MEXC"].assert_not_called()

        self.open_keys(d)
        d.key_timer.stop()
        d.held._offset += 10
        QTest.keyClick(d.fields["total"], Qt.Key_1)
        self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.held.consent)

    def test_lock_during_preflight_discards_late_checks(self):
        for name in ("suggest", "balances", "preview", "test_mexc", "test_order"):
            with self.subTest(action=name):
                self.check_lock_during_preflight(name)

    def check_lock_during_preflight(self, name):
        d = self.dialog()
        if name != "suggest":
            self.configure(d)
        self.open_keys(d)
        client = self.clients["MEXC"].return_value
        checking, resume = Event(), Event()

        def delayed_market():
            checking.set()
            resume.wait(5)
            return client.preflight.return_value

        client.preflight.side_effect = delayed_market
        getattr(d, name).click()
        control = d.control
        try:
            self.wait(checking.is_set)
            self.assertTrue(d.lock_now.isVisible() and d.lock_now.isEnabled())
            QTest.mouseClick(d.lock_now, Qt.LeftButton)
            self.assertFalse(d.held.unlocked or d.permission.isChecked())
        finally:
            resume.set()
        self.wait(lambda: d.control is None or d.start.isVisible())
        self.assertIsNone(d.control)
        self.assertFalse(d.start.isVisible() or d.confirm.isVisible() or control.confirm.is_set())
        self.assertNotIn("Free", d.status.text())
        self.assertIsNone(d.setup.budget.balance)
        if name == "suggest":
            self.assertFalse(d.fields["total"].text() or d.fields["daily_usdt"].text())
        client.test_order.assert_not_called()
        client.submit.assert_not_called()
        d.close()

    def test_lock_discards_queued_response_and_preserves_a_confirmed_session(self):
        d = self.dialog()
        self.open_keys(d)
        client = self.clients["MEXC"].return_value
        d.diagnostics.click()
        d.test_mexc.click()
        d.timer.stop()
        self.wait(lambda: not d.control.events.empty())
        d.lock_now.click()
        d.receive()
        self.assertIsNone(d.control)
        self.assertNotIn("Free", d.status.text())

        self.preview(d)
        d.start.click()
        self.wait(lambda: client.submit.called)
        self.assertTrue(d.lock_now.isVisible())
        d.lock_now.click()
        self.assertFalse(d.held.unlocked or d.control.abort.is_set())
        d.stop.click()
        self.wait(lambda: d.control is None)
        client.cancel.assert_called_once()

    def test_auto_prices_resume_on_setup_only_and_never_unlock_keys(self):
        d = self.dialog("NonKYC")
        self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Yes))
        read = self.enterContext(
            patch("firomm.trade_market.read_depth", side_effect=trade_dialog.ReadError("Paused"))
        )
        d.market.auto_connect.click()
        d.market.thread.join(2)
        self.assertTrue(d.market.timer.isActive())
        self.assertFalse(d.held.unlocked or d.permission.isChecked())
        self.clients["NonKYC"].assert_not_called()
        self.unlock(d, d.balances)
        self.assertFalse(d.market.timer.isActive())
        self.wait(lambda: d.control is None)
        self.assertTrue(d.market.timer.isActive())
        self.configure(d)
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertFalse(d.market.timer.isActive())
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertTrue(d.market.timer.isActive())
        d.halt()
        self.assertFalse(d.market.timer.isActive() or d.held.unlocked)
        d.close()
        again = self.dialog("NonKYC")
        self.assertTrue(again.market.timer.isActive())
        self.assertFalse(again.held.unlocked or again.permission.isChecked())
        again.market.toggle.click()
        self.assertFalse(again.market.auto_connect.isChecked() or again.market.timer.isActive())
        self.assertTrue(all(c.args[0] == "NonKYC" for c in read.call_args_list))
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_public_connection_cannot_authorize_a_preview_or_follow_a_venue_change(self):
        d = self.dialog()
        self.enterContext(patch.object(QMessageBox, "question", return_value=QMessageBox.Yes))
        with patch(
            "firomm.trade_market.read_depth", side_effect=trade_dialog.ReadError("Paused")
        ) as read:
            d.market.toggle.click()
            d.market.thread.join(2)
            self.assertTrue(d.market.timer.isActive())
            self.assertFalse(d.held.unlocked or d.permission.isChecked() or d.control)
            self.clients["MEXC"].assert_not_called()
            d.halt()
            self.assertFalse(d.market.timer.isActive())
            d.market.toggle.click()
            d.market.thread.join(2)
            d.exchange.setCurrentText("NonKYC")
            self.assertFalse(d.market.timer.isActive())
            self.assertEqual(d.market.venue, "NonKYC")
            self.assertTrue(read.call_args.args[1].is_set())
            self.assertEqual(read.call_count, 2)
            d.market.toggle.click()
            d.market.thread.join(2)
            self.preview(d)
            self.assertTrue(read.call_args.args[1].is_set())
            self.assertFalse(d.market.timer.isActive() or d.market.isVisible())
            self.assertTrue(d.checked_market.isVisible())
            self.assertIn("Your buy", d.checked_market.plot.accessibleName())
            self.assertIn("USDT daily turnover left", d.checked_market.impact.text())
            self.assertIn("FIRO held before fees", d.checked_market.impact.text())
            self.assertFalse(d.orders.isVisible() or d.presets.isVisible())
            self.clients["NonKYC"].return_value.submit.assert_not_called()
            d.stop.click()
            self.wait(lambda: d.control is None)
            self.assertTrue(d.market.isVisible() and d.orders.isVisible())
            self.assertFalse(d.market.timer.isActive() or d.checked_market.isVisible())

    def test_chart_edits_only_change_draft_and_require_new_budget_approval(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        budget = d.setup.budget
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value

        def read(venue, stop, on_rules):
            on_rules(market.rules)
            return market.display_book(venue, monotonic())

        with (
            patch.object(QMessageBox, "question", return_value=QMessageBox.Yes),
            patch("firomm.trade_market.read_depth", side_effect=read) as depth,
        ):
            d.market.toggle.click()
            d.market.thread.join(2)
            d.market.tick()
            self.app.processEvents()
            d.fields["limit"].setText("1.0000")
            budget.cash.setText("10")
            budget.apply.click()
            self.assertEqual(d.read_plan().total, D("9.9"))
            d.setup.forward.click()
            plot = d.market.plot
            for side in (0, 1):
                pos = plot._price_rect(side, 0).center().toPoint()
                QTest.mouseClick(plot, Qt.LeftButton, pos=pos)
                if side == 0:  # Same number with a different format should be a no-op.
                    self.assertEqual(d.fields["limit"].text(), "1.0000")
                    self.assertTrue(d.setup.limits_page)
                    self.assertFalse(d.setup.budget_pending())
            self.assertFalse(d.setup.limits_page)
            self.assertTrue(d.setup.budget_pending())
            self.assertEqual(d.fields["limit"].text(), "1.02")
            self.assertEqual(d.dashboard.metrics[0].value.text(), "—")
            self.clients["MEXC"].assert_not_called()
            depth.assert_called_once()
            budget.apply.click()
            self.assertEqual(d.read_plan().total, D("9.7"))
            self.unlock(d, d.preview)
            self.wait(d.start.isVisible)
            d.market.prices_edited.emit({"limit": "0.99"})
            self.assertEqual(d.plan.limit, D("1.02"))
            self.assertEqual(d.fields["limit"].text(), "1.02")
            client.submit.assert_not_called()

    def test_sizing_advice_expires_on_lock_and_does_not_become_a_field_error(self):
        d = self.dialog()
        self.configure(d)
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        d.fields["total"].setText("120")
        check = d.check_buttons["Strategy"]
        self.assertIn("Review", check.text())
        self.assertIn("100 USDT free", check.toolTip())
        check.click()
        self.assertTrue(d.fields["total"].hasFocus())
        self.assertIsNone(d.setup.invalid)
        d.lock_now.click()
        self.assertNotIn("100 USDT free", check.toolTip())
        self.assertNotIn("100 USDT free", d.setup.sizing_note.text())

    def test_check_balances_sizes_a_budget_without_applying_a_suggestion(self):
        d = self.dialog()
        self.assertEqual(set(d.problems), {"Strategy", "Limits"})
        d.check_buttons["Limits"].click()
        self.assertTrue(d.limit_box.isVisible())
        self.assertIs(d.setup.invalid, d.fields["min_firo"])
        d.check_buttons["Strategy"].click()
        self.assertIs(d.setup.invalid, d.fields["total"])
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        before = d.setup.values()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.setup.values(), before)
        self.assertIn("Size step 0.1 FIRO", d.status.text())
        self.assertNotIn("Private MEXC updates", d.status.text())
        self.assertIsNotNone(d.setup.budget.balance)
        self.assertFalse(d.start.isVisible())
        self.assertIsNone(saved(self.profile))
        client = self.clients["MEXC"].return_value
        d.setup.budget.share(10)
        d.preview.click()
        self.assertIsNone(d.control)
        client.preflight.assert_called_once()
        d.setup.budget.apply.click()
        self.assertEqual(d.read_plan().total, D("9.8"))
        self.assertFalse(d.problems)
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan.total, D("9.8"))
        self.assertEqual(client.preflight.call_count, 2)
        client.submit.assert_not_called()
        d.lock_now.click()
        self.wait(lambda: d.control is None)
        self.assertIsNone(d.setup.budget.balance)

    def test_balance_check_reports_reset_of_private_updates(self):
        d = self.dialog()
        self.configure(d)
        d.private_updates.setChecked(True)
        self.assertTrue(d.read_plan().private_updates)
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertFalse(d.read_plan().private_updates)
        self.assertIn("Private MEXC updates are off", d.status.text())
        self.assertNotIn("Settings unchanged", d.status.text())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_missing_balance_never_becomes_a_zero_or_a_budget_shortcut(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        zero = replace(client.preflight.return_value, firo=D(0), total_firo=D(0))
        client.preflight.return_value = zero
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.available[0].text(), "0 FIRO")
        self.assertIsNotNone(d.setup.budget.balance)
        for asset in ("FIRO", "USDT"):
            with self.subTest(asset=asset):
                key = asset.lower()
                client.preflight.return_value = replace(zero, **{key: D(0), "total_" + key: None})
                d.balances.click()
                self.wait(lambda: d.control is None)
                self.assertIn(f"Missing {asset} balance", d.status.text())
                self.assertNotIn("Free on", d.status.text())
                self.assertTrue(d.dashboard.balances.isHidden())
                self.assertIsNone(d.setup.budget.balance)
                self.assertTrue(d.setup.budget.shortcuts.isHidden())
        client.submit.assert_not_called()

    def test_missing_balance_still_retires_applied_size_under_new_step(self):
        d = self.dialog("NonKYC")
        d.mode.select("Two-sided range")
        d.fields["upper"].setText("1.2")
        d.fields["fee_pct"].setText("0.2")
        d.setup.by_budget.click()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        b = d.setup.budget
        b.cash.setText("7")
        b.inventory.setText("30")
        b.apply.click()
        self.assertEqual(d.fields["total"].text(), "5.8")
        client = self.clients["NonKYC"].return_value
        market = client.preflight.return_value
        client.preflight.return_value = replace(
            market, rules=replace(market.rules, step=D(1)), firo=D(0), total_firo=None
        )
        d.balances.click()
        self.wait(lambda: d.control is None)
        self.assertIn("Missing FIRO", d.status.text())
        self.assertIsNone(b.balance)
        self.assertTrue(b.shortcuts.isHidden())
        self.assertEqual(b.quote()[0], 5)
        self.assertTrue(d.setup.budget_pending())
        self.assertFalse(d.fields["total"].text())
        d.exchange.setCurrentText("MEXC")
        d.exchange.setCurrentText("NonKYC")
        self.assertFalse(d.fields["total"].text())
        self.assertNotIn("total", trade_drafts.load(self.profile)["NonKYC"]["modes"]["Two-sided range"])
        client.submit.assert_not_called()

    def test_rejected_preview_retires_size_under_superseded_step(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        b = d.setup.budget
        b.cash.setText("7")
        b.apply.click()
        self.assertEqual(d.read_plan().total, D("6.9"))
        client = self.clients["MEXC"].return_value
        original = client.preflight.return_value
        client.preflight.return_value = replace(original, rules=replace(original.rules, step=D(1)))
        d.preview.click()
        self.wait(lambda: d.control is None)
        self.assertIn("multiples of 1", d.status.text())
        self.assertIn("6 FIRO", b.result.text())
        self.assertTrue(d.setup.budget_pending())
        b.expiry.timeout.emit()
        self.assertTrue(d.setup.budget_pending())
        self.assertFalse(d.fields["total"].text())
        d.close()
        self.assertNotIn("total", trade_drafts.load(self.profile)["MEXC"]["modes"]["Limit buy"])
        client.submit.assert_not_called()

    def test_balance_expiry_or_disconnect_cannot_save_an_invalidated_size(self):
        for public in (False, True):
            with self.subTest(public=public):
                d = self.dialog()
                self.configure(d)
                d.setup.simple.click()
                d.setup.by_budget.click()
                b = d.setup.budget
                b.cash.setText("7")
                b.apply.click()
                self.assertEqual(d.read_plan().total, D("6.916859350605"))
                client = self.clients["MEXC"].return_value
                if public:
                    d.market.rules_changed.emit(client.preflight.return_value.rules)
                else:
                    self.unlock(d, d.balances)
                    self.wait(lambda d=d: d.control is None)
                    self.assertIn("apply your budget again", d.status.text())
                self.assertIn("6.9 FIRO", b.result.text())
                self.assertIn("Strategy", d.problems)
                if not public:
                    b.expiry.timeout.emit()
                    self.assertIn("Strategy", d.problems)
                    d.preview.click()
                    self.assertIsNone(d.control)
                    client.preflight.assert_called_once()
                d.close()
                saved_draft = trade_drafts.load(self.profile)["MEXC"]
                self.assertNotIn("total", saved_draft["modes"]["Limit buy"])
                client.submit.assert_not_called()

    def test_discard_preview_cannot_restore_superseded_balance_rules(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        client = self.clients["MEXC"].return_value
        latest = client.preflight.return_value
        original = replace(latest, usdt=D(70), total_usdt=D(70), rules=replace(latest.rules, step=D(1)))
        client.preflight.side_effect = [original, latest]
        self.unlock(d, d.balances)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.available[1].text(), "70 USDT")
        b = d.setup.budget
        b.cash.setText("7")
        self.assertIn("6 FIRO", b.result.text())
        d.market.rules_changed.emit(latest.rules)
        b.apply.click()
        self.assertEqual(d.read_plan().total, D("6.9"))
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(d.plan.total, D("6.9"))
        checked_at = d.control.checked_at
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.read_plan().total, D("6.9"))
        self.assertEqual(d.dashboard.available[1].text(), "100 USDT")
        self.assertEqual(b.balance[:3], (latest.usdt, latest.firo, checked_at))
        self.assertTrue(b.shortcuts.isVisible())
        d.close()
        draft = trade_drafts.load(self.profile)["MEXC"]["modes"]["Limit buy"]
        self.assertEqual(draft["total"], "6.9")
        client.submit.assert_not_called()

    def test_discard_preview_does_not_renew_expired_balance_shortcuts(self):
        d = self.dialog()
        self.preview(d)
        d.control.checked_at -= 61
        checked_at = d.control.checked_at
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.dashboard.balance_checked_at, checked_at)
        self.assertTrue(d.dashboard.balances.isVisible())
        self.assertIsNone(d.setup.budget.balance)
        self.assertTrue(d.setup.budget.shortcuts.isHidden())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_applied_budget_survives_identical_suggestion_refresh_and_exchange_change(self):
        d = self.dialog()
        d.mode.select("Limit buy")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        suggested = d.fields["total"].text()
        d.setup.by_budget.click()
        for cash, expected in (("3.5", "3.4"), ("5", suggested)):
            with self.subTest(cash=cash):
                d.setup.budget.cash.setText(cash)
                d.setup.budget.apply.click()
                self.assertEqual(d.fields["total"].text(), expected)
                d.suggest.click()
                self.wait(lambda: d.control is None)
                self.assertEqual(d.read_plan().total, D(expected))
                self.assertFalse(d.setup.budget_pending())
        d.exchange.setCurrentText("NonKYC")
        d.exchange.setCurrentText("MEXC")
        self.assertFalse(d.setup.by_budget.isChecked())
        self.assertEqual(d.fields["total"].text(), suggested)
        self.assertFalse(d.fields["limit"].text() or d.fields["fee_pct"].text())
        saved_draft = trade_drafts.load(self.profile)["MEXC"]
        self.assertEqual(saved_draft["modes"]["Limit buy"], {"total": suggested})
        self.assertEqual(saved_draft["limits"], {})
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_changed_suggested_price_requires_a_new_applied_size(self):
        d = self.dialog()
        d.mode.select("Limit buy")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        d.setup.by_budget.click()
        d.setup.budget.cash.setText("3.5")
        d.setup.budget.apply.click()
        client = self.clients["MEXC"].return_value
        original = client.preflight.return_value
        client.preflight.return_value = replace(original, bid=D("1.01"))
        d.suggest.click()
        self.wait(lambda: d.control is None)
        # Even if rounding produces the same size, the cost has changed.
        self.assertTrue(d.setup.budget_pending())
        self.assertFalse(d.fields["total"].text())
        self.assertIn("apply your budget again", d.status.text())
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertEqual(client.preflight.call_count, 2)
        d.setup.budget.apply.click()
        self.assertEqual(d.read_plan().limit, D("1.01"))
        client.submit.assert_not_called()

    def test_manual_refresh_reprices_the_budget_before_suggesting_limits(self):
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value
        for cash, bid, expected in ((None, "1.01", "98.9"), ("3.50", "0.9", "3.8")):
            with self.subTest(cash=cash):
                client.preflight.return_value = market
                d = self.dialog()
                d.mode.select("Limit buy")
                self.unlock(d, d.suggest)
                self.wait(lambda d=d: d.control is None)
                d.setup.by_budget.click()
                budget = d.setup.budget
                if cash:
                    budget.cash.setText(cash)
                else:
                    budget.share(100)
                budget.apply.click()
                self.assertEqual(d.fields["total"].text(), "3.4" if cash else "99.9")
                client.preflight.return_value = replace(market, bid=D(bid))
                d.suggest.click()
                self.wait(lambda d=d: d.control is None)
                self.assertEqual(d.fields["limit"].text(), bid)
                self.assertFalse(d.fields["total"].text())
                self.assertTrue(d.setup.budget_pending())
                self.assertEqual(budget.quote()[0], D(expected))
                self.assertIn("apply your budget again", d.status.text())
                budget.apply.click()
                plan = d.read_plan()
                self.assertEqual(plan.limits.max_firo, 50 + D(expected))
                self.assertEqual(plan.limits.daily_usdt, D(expected) * D(bid))
                trading.preview(plan, client.preflight.return_value, self.profile)
                d.close()
        client.submit.assert_not_called()

    def test_manual_sale_refresh_uses_current_fee_and_step_for_inventory(self):
        d = self.dialog()
        d.mode.select("Limit sell")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        d.setup.by_budget.click()
        budget = d.setup.budget
        budget.share(100)
        budget.apply.click()
        self.assertEqual(d.fields["total"].text(), "49.9")
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value
        client.preflight.return_value = replace(
            market, fee=D(".008"), rules=replace(market.rules, step=D(".25"))
        )
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.fields["total"].text())
        self.assertTrue(d.setup.budget_pending())
        budget.apply.click()
        plan = d.read_plan()
        self.assertEqual((plan.total, plan.limits.min_firo), (D("49.5"), D(".104")))
        self.assertEqual(plan.limits.daily_usdt, D("50.49"))
        trading.preview(plan, client.preflight.return_value, self.profile)
        client.submit.assert_not_called()

    def test_budget_below_new_minimum_loses_applied_size_but_gets_current_price(self):
        d = self.dialog()
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        d.setup.by_budget.click()
        budget = d.setup.budget
        budget.cash.setText("1.01")
        budget.apply.click()
        self.assertEqual(d.fields["total"].text(), "1")
        client = self.clients["MEXC"].return_value
        client.preflight.return_value = replace(client.preflight.return_value, bid=D("1.01"))
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["limit"].text(), "1.01")
        self.assertFalse(d.fields["total"].text() or budget.apply.isEnabled())
        self.assertIn("minimum", budget.result.text())
        client.submit.assert_not_called()

    def test_budget_edits_clear_diagnostics_but_public_refresh_does_not(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        self.unlock(d, d.test_order)
        self.wait(lambda: d.control is None)
        self.assertIn("Test accepted", d.status.text())
        d.setup.by_budget.click()
        self.assertFalse(d.status.text())
        rules = self.clients["MEXC"].return_value.preflight.return_value.rules
        d.market.rules_changed.emit(rules)
        d.setup.budget.cash.setText("2")
        d.setup.budget.apply.click()
        d.test_order.click()
        self.wait(lambda: d.control is None)
        d.market.rules_changed.emit(rules)
        d.market.rules_changed.emit(None)
        self.assertIn("Test accepted", d.status.text())
        d.setup.budget.cash.setText("3")
        self.assertFalse(d.status.text())
        self.assertTrue(d.setup.budget_pending())

    def test_locks_clear_balance_results_shortcuts_and_unedited_amounts(self):
        w = self.open_desk()
        d = w.real_dialog
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        b = d.setup.budget
        for action, use_max in (
            ("F12", False),
            ("minimize", False),
            ("F12", True),
            ("minimize", True),
            ("idle", True),
            ("lock", True),
            ("revoke", True),
        ):
            with self.subTest(action=action, use_max=use_max):
                self.unlock(d, d.balances)
                self.wait(lambda: d.control is None)
                self.assertTrue(d.dashboard.balances.isVisible())
                self.assertEqual(d.dashboard.available[1].text(), "100 USDT")
                if use_max:
                    b.share(100)
                    self.assertEqual(b.cash.text(), "100")
                if action == "F12":
                    QTest.keyClick(d, Qt.Key_F12)
                elif action == "minimize":
                    w.showMinimized()
                    self.wait(w.isMinimized)
                    w.showNormal()
                    self.wait(d.isVisible)
                elif action == "idle":
                    d.held._seen -= trade_dialog.KEY_IDLE
                    d.key_tick()
                elif action == "lock":
                    d.lock_now.click()
                else:
                    d.permission.click()
                self.assertEqual(d.held.unlocked, action == "revoke")
                self.assertFalse(d.permission.isChecked() or b.balance or b.cash.text())
                self.assertNotIn("Free", b.source.text() + d.status.text())
                self.assertTrue(d.dashboard.balances.isHidden())
                self.assertFalse(any(item.text() for item in d.dashboard.available))
                self.assertFalse(b.shortcuts.isVisible())
        self.clients["MEXC"].return_value.submit.assert_not_called()

    def test_pending_budget_neither_displays_nor_remembers_an_old_manual_size(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        d.setup.budget.cash.setText("2")
        self.assertTrue(d.fields["total"].isHidden())
        self.assertEqual(d.dashboard.metrics[0].value.text(), "—")
        d.exchange.setCurrentText("NonKYC")
        d.exchange.setCurrentText("MEXC")
        self.assertFalse(d.fields["total"].text() or d.setup.by_budget.isChecked())
        d.setup.by_budget.click()
        d.setup.budget.cash.setText("2")
        d.setup.budget.apply.click()
        size = d.fields["total"].text()
        self.assertEqual(d.dashboard.metrics[0].value.text(), size)
        d.mode.select("Limit sell")
        d.mode.select("Limit buy")
        self.assertTrue(size)
        self.assertEqual(d.fields["total"].text(), size)

    def test_preset_replaces_only_strategy_and_clear_keeps_journal_limits(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        client = self.clients["MEXC"].return_value
        market = client.preflight.return_value
        limits = d.read_plan().limits
        assess(self.profile, limits, market, (), market.fee, commit=True)
        d.private_updates.setChecked(True)
        d.setup.one_sided.setChecked(True)
        d.apply_preset(
            {
                "mode": "Limit sell",
                "venue": "MEXC",
                "fields": {"limit": "1.1", "total": "2", "minutes": "15", "fee_pct": "0.2"},
            }
        )
        self.assertEqual((d.mode.currentData(), d.read_plan().total), ("Limit sell", D(2)))
        self.assertFalse(d.private_updates.isChecked() or d.setup.one_sided.isChecked())
        self.assertEqual(d.read_plan().limits, limits)
        d.apply_preset("clear")
        self.assertFalse(d.fields["limit"].text() or d.fields["total"].text())
        self.assertEqual(d.fields["daily_usdt"].text(), "75")
        self.assertEqual(saved(self.profile), limits)
        self.assertFalse(d.control or d.held.unlocked)
        self.clients["MEXC"].assert_not_called()

    def test_clearing_drafts_discards_undo_and_redo_history(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        d.setup.simple.click()
        d.setup.spread.selectAll()
        QTest.keyClicks(d.setup.spread, "4")
        d.fields["total"].selectAll()
        QTest.keyClicks(d.fields["total"], "12")
        d.fields["total"].undo()
        self.assertTrue(d.fields["total"].isRedoAvailable())
        d.apply_preset("clear")
        for field in (*d.fields.values(), d.setup.spread):
            self.assertFalse(field.isUndoAvailable() or field.isRedoAvailable(), field.accessibleName())
            field.undo()
            field.redo()
            self.assertFalse(field.text())
        self.assertNotIn("MEXC", trade_drafts.load(self.profile))

    def test_real_display_preferences_restore_without_authorizing_or_connecting(self):
        w = self.open_desk()
        d = w.real_dialog
        self.assertEqual(d.header.toggle.accessibleName(), "Use light theme")
        d.header.toggle.click()
        self.assertTrue(w.property("lightTheme"))
        d.exchange.setCurrentText("Biconomy")
        d.setup.advanced.click()
        d.setup.notify_end.setChecked(True)
        d.market.window_size.setCurrentIndex(2)
        self.open_keys(d)
        w.close()
        w.worker.close()
        again = self.open_desk()
        self.assertTrue(again.property("lightTheme"))
        self.assertEqual(again.real_dialog.header.toggle.accessibleName(), "Use dark theme")
        self.assertTrue(again.real_dialog.setup.advanced.isChecked())
        self.assertTrue(again.real_dialog.setup.notify_end.isChecked())
        self.assertEqual(again.real_dialog.market.window_size.currentIndex(), 2)
        self.assertEqual(again.real_dialog.venue, "Biconomy")
        self.assertFalse(again.real_dialog.held.unlocked or again.real_dialog.permission.isChecked())
        self.assertFalse(again.real_dialog.market.timer.isActive())
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_selling_available_inventory_has_an_advisory_fee_buffer(self):
        d = self.dialog()
        self.configure(d, "Limit sell")
        d.setup.simple.click()
        market = self.clients["MEXC"].return_value.preflight.return_value
        for free, advice in (
            ("9.99", "Reduce the sell size"),
            ("10", "Consider keeping 10.02 FIRO free"),
            ("10.02", ""),
        ):
            with self.subTest(free=free):
                book = replace(market, firo=D(free), total_firo=D(11))
                d.setup.set_balances(book)
                if advice:
                    self.assertIn(advice, d.setup.sizing_note.text())
                else:
                    self.assertIsNone(d.setup.sizing_issue())
                if D(free) >= 10:
                    trading.preview_details(d.read_plan(), book, self.profile)

    def test_preset_rechecks_budget_after_market_rule_change_even_during_naming(self):
        d = self.dialog()
        self.configure(d)
        d.setup.simple.click()
        d.setup.by_budget.click()
        d.fields["limit"].setText("1.00")
        d.setup.budget.cash.setText("10")
        rules = self.clients["MEXC"].return_value.preflight.return_value.rules

        def name(*args):
            d.market.rules_changed.emit(rules)
            return "Stale", True

        def save(dialog):
            if not during_name:
                d.market.rules_changed.emit(rules)
            with patch.object(QInputDialog, "getText", side_effect=name) as prompt:
                dialog.save_current()
                self.assertEqual(prompt.called, during_name)
            self.assertIn("Apply the budget", dialog.notice.text())
            return 0

        for during_name in (False, True):
            with self.subTest(during_name=during_name):
                d.market.rules_changed.emit(replace(rules, step=D("0.01")))
                d.setup.budget.apply.click()
                self.assertEqual(d.read_plan().total, D("9.98"))
                with patch.object(trade_dialog.PresetDialog, "exec", save):
                    d.open_presets()
                self.assertTrue(d.setup.budget_pending())
                self.assertFalse(trade_presets.read_presets(self.profile))

    def test_confirmation_rechecks_keys_before_authorizing_balance_changes(self):
        d, client, transfer = self.balance_transfer()
        client.preflight.return_value = transfer
        self.unlock(d, d.preview)
        self.wait(d.confirm_transfer.isVisible)
        self.assertTrue(d.confirm_transfer.isEnabled())
        control = d.control
        d.key_timer.stop()
        d.held._offset += 10
        # Programmatic activation bypasses both the input filter and the timer.
        d.confirm_transfer.click()
        self.assertFalse(control.confirm.is_set() or d.held.unlocked or d.permission.isChecked())
        self.wait(lambda: d.control is None)
        client.preflight.assert_called_once()
        client.submit.assert_not_called()

    def test_consent_is_asked_once_per_exchange_and_ends_with_the_unlock(self):
        d = self.dialog()
        self.unlock(d, d.test_mexc)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.held.consent, {"MEXC"})
        d.exchange.setCurrentText("NonKYC")
        self.assertTrue(d.held.unlocked)
        self.assertFalse(d.permission.isChecked() or d.phrase.isVisible())
        self.assertIn("NonKYC trading", d.details.text())
        self.configure(d)
        d.preview.click()
        self.assertIsNone(d.control)
        self.assertIn("permissions", d.status.text())
        self.clients["NonKYC"].assert_not_called()
        d.permission.setChecked(True)
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertEqual(self.clients["NonKYC"].call_args.args[0], self.entries["NonKYC"])
        d.stop.click()
        self.wait(lambda: d.control is None)
        d.exchange.setCurrentText("MEXC")
        self.assertTrue(d.permission.isChecked())
        d.permission.setChecked(False)
        self.assertEqual(d.held.consent, {"NonKYC"})
        d.lock_now.click()
        d.exchange.setCurrentText("NonKYC")
        self.assertFalse(d.permission.isChecked() or d.held.consent)
        self.clients["NonKYC"].return_value.submit.assert_not_called()

    def test_range_settings_restore_without_enabling_optional_order_behavior(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        d.fields["target_firo"].setText("35")
        d.fields["skew_bp"].setText("20")
        d.setup.one_sided.setChecked(True)
        d.private_updates.setChecked(True)
        d.exchange.setCurrentText("NonKYC")
        self.assertFalse(d.setup.one_sided.isChecked() or d.private_updates.isChecked())
        self.assertFalse(d.fields["skew_bp"].text() or d.fields["target_firo"].text())
        d.exchange.setCurrentText("MEXC")
        plan = d.read_plan()
        self.assertEqual((plan.target_firo, plan.skew_bp), (35, 20))
        self.assertFalse(plan.one_sided or plan.private_updates)

    def test_price_undo_cannot_carry_a_limit_between_strategies(self):
        d = self.dialog("NonKYC")
        for first, other in (("Limit buy", "Limit sell"), ("Liquidation", "Buyback")):
            with self.subTest(first=first):
                d.mode.select(first)
                price = d.fields["limit"]
                price.setText("1.01")
                d.mode.select(other)
                self.assertFalse(price.isUndoAvailable())
                price.undo()
                self.assertFalse(price.text())
                price.setText("1.25")
                d.mode.select(first)
                self.assertEqual(price.text(), "1.01")
                d.mode.select(other)
                self.assertEqual(price.text(), "1.25")
                self.assertFalse(price.isUndoAvailable())

    def test_settings_are_remembered_for_each_exchange_and_strategy(self):
        d = self.dialog()
        self.configure(d, "Two-sided range")
        d.fields["width"].setText("125")
        d.mode.select("Limit sell")
        # An entry shared by two strategies carries over until the second has its own.
        self.assertEqual(d.fields["total"].text(), "10")
        d.fields["total"].setText("3")
        d.fields["limit"].setText("1.5")
        d.exchange.setCurrentText("NonKYC")
        self.assertFalse(any(f.text() for f in d.fields.values()))
        d.mode.select("Buyback")
        d.fields["total"].setText("7")
        d.fields["minutes"].setText("soon")
        d.exchange.setCurrentText("MEXC")
        self.assertEqual(d.mode.currentData(), "Limit sell")
        self.assertEqual((d.fields["total"].text(), d.fields["limit"].text()), ("3", "1.5"))
        self.assertEqual(d.fields["daily_usdt"].text(), "75")
        d.mode.select("Two-sided range")
        self.assertEqual((d.fields["total"].text(), d.fields["width"].text()), ("10", "125"))
        d.exchange.setCurrentText("NonKYC")
        # Within one visit even a mistyped entry comes back as it was left.
        self.assertEqual((d.fields["total"].text(), d.fields["minutes"].text()), ("7", "soon"))
        d.close()

        stored = (self.profile / trade_drafts.NAME).read_text(encoding="utf8")
        for secret in (self.phrase, *(v for e in self.entries.values() for v in (e.key, e.secret))):
            self.assertNotIn(secret, stored)
        self.assertNotIn("soon", stored)
        again = self.dialog("NonKYC")
        self.assertEqual(again.mode.currentData(), "Buyback")
        self.assertEqual((again.fields["total"].text(), again.fields["minutes"].text()), ("7", ""))
        again.exchange.setCurrentText("MEXC")
        again.setup.advanced.click()
        self.assertEqual(again.mode.currentData(), "Two-sided range")
        plan = again.read_plan()
        self.assertEqual((plan.total, plan.width, plan.limits.daily_usdt), (10, 125, 75))
        again.mode.select("Limit sell")
        self.assertEqual(again.read_plan().limit, D("1.5"))
        self.assertFalse(again.held.unlocked or again.permission.isChecked())
        again.close()

        # A damaged file costs only the reminder.
        (self.profile / trade_drafts.NAME).write_text("{not json", encoding="utf8")
        fresh = self.dialog()
        self.assertFalse(any(f.text() for f in fresh.fields.values()))
        self.assertTrue(fresh.preview.isVisible())
        for factory in self.clients.values():
            factory.assert_not_called()

    def test_stopping_during_the_request_wait_does_not_save_suggestions(self):
        self.enterContext(patch.object(trade_dialog, "INTERVAL", 12))
        d = self.dialog()
        d.fields["minutes"].setText("3")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertTrue(d.fields["total"].text() and d.fields["daily_usdt"].text())
        d.preview.click()
        self.wait(d.start.isVisible)
        d.start.click()
        self.assertTrue(d.control.confirm.is_set())
        d.lock_now.click()
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertFalse(d.fields["total"].text() or d.fields["daily_usdt"].text())
        self.assertEqual(d.fields["minutes"].text(), "3")
        self.clients["MEXC"].return_value.submit.assert_not_called()
        d.close()
        again = self.dialog()
        self.assertEqual(again.fields["minutes"].text(), "3")
        self.assertFalse(again.fields["total"].text() or again.fields["daily_usdt"].text())

    def test_unsaved_draft_warning_clears_after_retry(self):
        d = self.dialog()
        self.configure(d)
        with patch.object(trade_drafts, "save", return_value=False):
            d.exchange.setCurrentText("NonKYC")
            self.assertTrue(d.draft_warning.isVisible())
        d.exchange.setCurrentText("MEXC")
        self.assertFalse(d.draft_warning.isVisible())
        self.assertEqual(trade_drafts.load(self.profile)["MEXC"]["limits"]["daily_usdt"], "75")

    def test_generated_values_are_remembered_only_once_a_session_uses_them(self):
        d = self.dialog()
        client = self.clients["MEXC"].return_value
        d.fields["minutes"].setText("3")
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        total = d.fields["total"].text()
        self.assertTrue(total and d.fields["daily_usdt"].text())
        # Leaving the screen keeps what was typed, not what was generated.
        d.close()
        d = self.dialog()
        self.assertEqual(d.fields["minutes"].text(), "3")
        self.assertFalse(d.fields["total"].text() or d.fields["daily_usdt"].text())
        self.unlock(d, d.suggest)
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["total"].text(), total)
        d.exchange.setCurrentText("NonKYC")
        d.exchange.setCurrentText("MEXC")
        self.assertEqual(d.fields["minutes"].text(), "3")
        self.assertFalse(d.fields["total"].text() or d.fields["daily_usdt"].text())
        # The same unlock and consent fetch a new draft, preview it and start it.
        d.suggest.click()
        self.wait(lambda: d.control is None)
        self.assertEqual(d.fields["total"].text(), total)
        d.preview.click()
        self.wait(d.start.isVisible)
        d.start.click()
        self.wait(lambda: client.submit.called)
        d.stop.click()
        self.wait(lambda: d.control is None)
        self.assertIsNone(pending(self.profile))
        d.close()
        again = self.dialog()
        self.assertEqual((again.fields["total"].text(), again.fields["minutes"].text()), (total, "3"))
        self.assertTrue(again.fields["daily_usdt"].text())
        again.unlock_button.click()
        self.assertFalse(again.held.unlocked)
        client.submit.assert_called_once()

    def test_a_refused_first_leg_ends_in_review_and_leaves_the_day_open(self):
        d = self.dialog()
        self.preview(d, "Two-sided range")
        client = self.clients["MEXC"].return_value
        # MEXC answers the create with HTTP 400, and the lookup of that exact order as well.
        client.post_attempted, client.post_refused, client.post_refused_code = True, 400, 30004
        client.lookup_refused = 400
        client.submit.side_effect = trading.ReadError("MEXC read refused (HTTP 400).", status=400)
        client.cancel.side_effect = trading.ReadError("MEXC read refused (HTTP 400).", status=400)
        with patch.object(d, "alert_operator") as alert:
            d.start.click()
            self.wait(lambda: d.control is None)
            alert.assert_called_once_with()
        refusal = (
            "MEXC refused the buy order (HTTP 400, exchange code 30004). That order was not placed. "
            "Check the order settings, balances and exchange status, then preview again."
        )
        self.assertEqual(d.stage.text(), "Stopped")
        self.assertIn("Session needs review", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.detail.text(), refusal)
        self.assertEqual(d.status.text(), refusal)
        self.assertTrue(d.return_button.isVisible())
        # Nothing is left to recover: the ticket is closed and no recovery control is offered.
        self.assertFalse(d.cancel.isVisible() or d.query.isVisible() or d.external.isVisible())
        self.assertIsNone(pending(self.profile))
        self.assertIn("Rejected HTTP 400", d.log.toPlainText())
        # The bid went out once and was looked up three times. The ask was never sent.
        client.submit.assert_called_once()
        bid = client.submit.call_args.args[0]
        self.assertEqual([c.args for c in client.cancel.call_args_list], [(bid,)] * 3)
        self.assertEqual(client.submit.call_args.args[0].side, "buy")
        # The same UTC day stays open. A second preview reaches the review.
        d.return_button.click()
        self.assertEqual(d.stage.text(), "Setup")
        d.preview.click()
        self.wait(d.start.isVisible)
        self.assertIn("Review before trading", d.operation_status.heading.text())
        client.submit.assert_called_once()
