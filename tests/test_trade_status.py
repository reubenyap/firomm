"""The persistent status view routes through existing controls and never arms a session."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from threading import Event
from unittest.mock import patch

from firomm import trade_dialog
from firomm.execution import Report, Ticket, new_id, reconcile, reserve
from firomm.model import EPOCH
from firomm.reads import ReadError
from firomm.trading import SessionUpdate
from tests import test_trade_dialog as fixtures
from tests.test_trading import BOOK, RANGE, price_book


class TradingStatusTests(unittest.TestCase):
    def setUp(self):
        self.harness = fixtures.TradeDialogTests()
        self.addCleanup(self.harness.doCleanups)
        self.harness.setUp()

    def dialog(self, venue="NonKYC"):
        return self.harness.dialog(venue)

    def complete(self, d):
        self.harness.configure(d)
        d.phrase.setText(self.harness.phrase)
        d.open_keys()  # Local unlock, with permissions still unchecked.
        self.assertFalse(d.permission.isChecked())
        d.permission.setChecked(True)  # A programmatic restore is not a balance-check click.
        self.assertIn("Ready to preview", d.operation_status.heading.text())

    def assert_no_requests(self):
        for client in self.harness.clients.values():
            client.assert_not_called()

    def test_panel_stays_outside_both_scrolling_panes(self):
        d = self.dialog()
        self.assertIs(d.operation_status.parentWidget(), d)
        self.assertIn("Strategy needs attention", d.operation_status.heading.text())
        d.setup.scroll.verticalScrollBar().setValue(d.setup.scroll.verticalScrollBar().maximum())
        d.scroll.verticalScrollBar().setValue(d.scroll.verticalScrollBar().maximum())
        self.harness.app.processEvents()
        self.assertTrue(d.operation_status.isVisible())
        self.assertTrue(d.rect().contains(d.operation_status.geometry()))
        d.operation_status.action.click()
        self.assertIsNotNone(d.setup.invalid)
        self.assert_no_requests()

    def test_access_hint_does_not_grant_permissions_or_read_an_account(self):
        d = self.dialog()
        self.harness.configure(d)
        self.assertIn("Unlock to preview", d.operation_status.heading.text())
        d.operation_status.action.click()
        self.assertTrue(d.phrase.hasFocus())
        d.phrase.setText(self.harness.phrase)
        d.open_keys()
        self.assertIn("Confirm permissions", d.operation_status.heading.text())
        d.operation_status.action.click()
        self.assertFalse(d.permission.isChecked())
        self.assert_no_requests()

    def test_preview_hint_uses_existing_preview_and_never_confirms(self):
        d = self.dialog()
        self.complete(d)
        d.operation_status.action.click()
        self.harness.wait(d.start.isVisible)
        self.assertIn("Review before trading", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.action.text(), "Review confirmation")
        d.confirm.setText("TRADE NonKYC")
        self.assertTrue(d.start.isEnabled())
        d.operation_status.action.click()
        self.assertFalse(d.control.confirm.is_set())
        client = self.harness.clients[d.venue].return_value
        client.preflight.assert_called_once()
        client.submit.assert_not_called()
        self.assertTrue(d.confirm.hasFocus())

    def test_retired_preview_hint_cannot_read_after_an_unpainted_lock(self):
        d = self.dialog()
        self.complete(d)
        d.held.lock()
        d._activate_status()
        self.assertIn("Unlock to preview", d.operation_status.heading.text())
        self.assert_no_requests()

    def test_failed_check_stays_visible_until_the_draft_is_reviewed(self):
        d = self.dialog()
        self.complete(d)
        client = self.harness.clients[d.venue].return_value
        client.preflight.side_effect = ReadError("Market unavailable. Retry the preview.")
        d.operation_status.action.click()
        self.harness.wait(lambda: d.control is None)
        self.assertIn("Review required", d.operation_status.heading.text())
        self.assertIn("Market unavailable", d.operation_status.detail.text())
        self.assertEqual(d.operation_status.action.text(), "View details")
        d.fields["limit"].setText("1.00")
        self.assertIn("Ready to preview", d.operation_status.heading.text())
        client.submit.assert_not_called()

    def test_wait_stop_and_cleanup_have_distinct_states_without_new_requests(self):
        d = self.dialog()
        d.control = trade_dialog._Control(Event())
        self.addCleanup(setattr, d, "control", None)
        d.control.confirm.set()
        d.monitoring = True
        d.plan = RANGE
        d.stop.show()
        d._status_update = SessionUpdate(
            100,
            None,
            None,
            None,
            D(0),
            D(0),
            (),
            phase="Waiting",
            reason="Inventory limit leaves no eligible pair.",
            next_check=115,
        )
        with patch.object(trade_dialog.time, "monotonic", return_value=110):
            d._refresh_status()
        self.assertIn("Waiting", d.operation_status.heading.text())
        self.assertIn("Inventory limit", d.operation_status.detail.text())
        self.assertIn("5s", d.operation_status.detail.text())
        d.operation_status.action.click()
        self.assertTrue(d.control.abort.is_set())
        self.assertIn("Stopping", d.operation_status.heading.text())
        self.assertNotIn("Inventory limit", d.operation_status.detail.text())
        self.assertTrue(d.operation_status.action.isHidden())
        for phase in ("Cancelling", "Reconciling"):
            d._status_update = replace(d._status_update, phase=phase, reason=phase + " tracked orders")
            d._refresh_status()
            self.assertIn(phase, d.operation_status.heading.text())
            self.assertNotIn("Session stopped", d.operation_status.heading.text())
        self.assert_no_requests()

    def test_recovery_distinguishes_live_exposure_from_missing_final_fills(self):
        d = self.dialog()
        ticket = Ticket("NonKYC", "buy", D(1), D(10), new_id())
        reserve(self.harness.profile, ticket, self.harness.entries[d.venue].key, server_ms=EPOCH)
        reconcile(self.harness.profile, ticket, Report("recovery-order", D(0), False, "Open"))
        d.reset()
        self.assertIn("Recovery required", d.operation_status.heading.text())
        self.assertFalse(d.cancel.isHidden())
        reconcile(self.harness.profile, ticket, Report("recovery-order", D(1), True, "Cancelled"))
        d.reset()
        self.assertIn("Fills need verification", d.operation_status.heading.text())
        self.assertEqual(d.operation_status.action.text(), "Check status")
        self.assertTrue(d.cancel.isHidden())
        self.assert_no_requests()

    def test_quote_ages_keep_advancing_during_a_pending_stop(self):
        d = self.dialog()
        d.control = trade_dialog._Control(Event())
        self.addCleanup(setattr, d, "control", None)
        d.control.confirm.set()
        d.monitoring = True
        d.plan = RANGE
        d.stop.show()
        ticket = Ticket("NonKYC", "buy", D(".54"), D(4), new_id())
        d._status_update = SessionUpdate(
            100,
            100,
            BOOK,
            None,
            D(0),
            D(0),
            (ticket,),
            (Report("test-order", D(0), False, "Open"),),
            deadline=200,
            book=price_book(venue="NonKYC", at=109000),
            phase="Quoting",
            active_since=(100,),
            active_checked_at=(105,),
        )
        with patch.object(trade_dialog.time, "monotonic", return_value=110):
            d.dashboard.running(RANGE, d._status_update)
            d.halt()
        with patch.object(trade_dialog.time, "monotonic", return_value=115):
            d.receive()
        self.assertIn("Attempt started 15s ago", d.dashboard.sides["buy"].note.text())
        self.assertIn("Status checked 10s ago", d.dashboard.sides["buy"].note.text())
        self.assertIn("No fresh external price", d.dashboard.sides["buy"].note.text())
        self.assertIn("Stopping", d.operation_status.heading.text())
        self.assertEqual(d.stage.text(), "Stopping")
        self.assertEqual(d.clock.text(), "")
        self.assert_no_requests()

    def test_interrupted_session_keeps_the_warning_above_the_receipt(self):
        d = self.dialog()
        d.control = trade_dialog._Control(Event())
        d.control.session_cursor = 0
        d.control.session_error = True
        d.reset("Desktop interrupted. Check open orders on the exchange. Session ended.")
        self.assertIn("Session needs review", d.operation_status.heading.text())
        self.assertIn("Desktop interrupted", d.operation_status.detail.text())
        self.assertIn("Check open orders", d.operation_status.detail.text())
        self.assert_no_requests()

    def test_retained_order_size_warning_stays_visible_after_suggestions(self):
        d = self.dialog()
        self.harness.configure(d, "Two-sided range")
        d.fields["clip"].setText("0.5")
        d.control = trade_dialog._Control(Event())
        self.addCleanup(setattr, d, "control", None)
        market = self.harness.clients[d.venue].return_value.preflight.return_value
        draft = trade_dialog._Suggestions(d.venue, d.mode.currentData(), {"total": D(10)}, "", False)
        d._apply_suggestions(draft, market)
        self.assertIn("Review required", d.operation_status.heading.text())
        self.assertIn("minimum", d.operation_status.detail.text())
        self.assertEqual(d.fields["clip"].text(), "0.5")
        self.assert_no_requests()
