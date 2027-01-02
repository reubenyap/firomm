"""The persistent status view routes through existing controls and never arms a session."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from itertools import chain, repeat
from threading import Event
from unittest.mock import patch

from firomm import nonkyc_trade, trade_dialog
from firomm.execution import Report, Ticket, new_id, outstanding, reconcile, reserve
from firomm.model import EPOCH
from firomm.reads import ReadError
from firomm.trading import SessionUpdate
from tests import borrow
from tests import test_trade_dialog as fixtures
from tests.test_trading import BOOK, RANGE, price_book, report


class TradingStatusTests(unittest.TestCase):
    def setUp(self):
        self.harness = borrow(self, fixtures.TradeDialogTests)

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

    def test_long_detail_is_cut_at_a_sentence_end_and_kept_whole_in_the_tooltip(self):
        panel = self.dialog().operation_status
        warning = (
            "Unresolved buy on MEXC may still be live. Check the exchange directly. "
            "No cancellation request was sent for the buy. "
            "Reason: MEXC read failed. Check the connection and response format. "
            "MEXC answered the buy order with HTTP 400, exchange code 30004. "
            "Check the order settings, balances and exchange status, then preview again."
        )
        panel.display("Recovery required", warning)
        shown = panel.detail.text()
        self.assertLessEqual(len(shown), 261)
        self.assertTrue(
            shown.endswith("MEXC answered the buy order with HTTP 400, exchange code 30004. …"), shown
        )
        self.assertEqual(panel.detail.toolTip(), warning)
        # The usual warning during an exchange pause still fits, with its last sentence.
        paused = (
            "Unresolved buy on MEXC may still be live. Check the exchange directly. "
            "No cancellation request was sent for the buy or sell. "
            "MEXC is refusing requests for about 60 more min. "
            "Cancel pending cannot work until then; cancel on the exchange website if you can."
        )
        panel.display("Recovery required", paused)
        self.assertEqual(panel.detail.text(), paused)
        # A text with no sentence end in reach is cut hard, and so is one whose only
        # sentence end comes too early to say anything.
        panel.display("Recovery required", "x" * 300)
        self.assertEqual(panel.detail.text(), "x" * 257 + "…")
        panel.display("Recovery required", "Short. " + "x" * 300)
        self.assertEqual(panel.detail.text(), ("Short. " + "x" * 300)[:257] + "…")
        panel.display("Recovery required", "Short text.")
        self.assertEqual(panel.detail.text(), "Short text.")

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
        self.assertEqual(d.operation_status.action.text(), "View order details")
        self.assertTrue(d.confirm.isHidden())
        self.assertTrue(d.start.isEnabled())
        d.operation_status.action.click()
        self.assertFalse(d.control.confirm.is_set())
        client = self.harness.clients[d.venue].return_value
        client.preflight.assert_called_once()
        client.submit.assert_not_called()
        self.assertFalse(d.start.hasFocus())
        bar = d.scroll.verticalScrollBar()
        self.assertEqual(bar.value(), min(d.response.y(), bar.maximum()))

    def test_order_details_hint_shows_a_risk_levels_sentences_before_the_order_review(self):
        d = self.dialog()
        d.mode.select("Two-sided range")
        d.setup.level.setCurrentText("Balanced")
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.start.isVisible)
        self.assertEqual(d.operation_status.action.text(), "View order details")
        d.operation_status.action.click()
        # The sentences stand above the order review card. The page stops at their first line.
        terms, view = d.dashboard.terms, d.scroll.viewport()
        self.assertEqual(terms.mapTo(view, terms.rect().topLeft()).y(), 0)
        self.assertGreater(d.response.mapTo(view, d.response.rect().topLeft()).y(), 0)
        self.assertFalse(d.control.confirm.is_set())
        self.harness.clients[d.venue].return_value.submit.assert_not_called()

    def test_balance_review_hint_never_records_totals(self):
        d, client, transfer = self.harness.balance_transfer("NonKYC")
        client.preflight.return_value = transfer
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.confirm_transfer.isVisible)
        self.assertIn("Review balance difference", d.operation_status.heading.text())
        self.assertTrue(d.operation_status.action.isHidden())
        d.operation_status.action.click()
        self.assertFalse(d.control.confirm.is_set())
        self.assertFalse(d.confirm_transfer.hasFocus())
        client.preflight.assert_called_once()
        client.submit.assert_not_called()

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

    def test_a_paused_session_says_so_and_stop_still_ends_it(self):
        d = self.dialog("MEXC")
        client = self.harness.clients["MEXC"].return_value
        market = client.preflight.return_value
        # A one-shot order is never placed twice, so its review promises no pause.
        self.harness.preview(d)
        self.assertNotIn("no usable answer", d.consent.text())
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        # After the review no account check of the confirmed session gets an answer.
        unanswered = ReadError("MEXC read timed out.", transient=True)
        client.preflight.side_effect = chain([market], repeat(unanswered))
        self.harness.preview(d, "Two-sided range")
        # An outage can outlast every cancellation attempt, so the line promises no cancellation.
        self.assertIn(
            "If MEXC gives no usable answer, FiroMM waits and quotes again inside these limits, but only "
            "once its open orders are verified closed. Waiting does not extend the session.",
            d.consent.text(),
        )
        self.assertNotIn("cancels its open orders", d.consent.text())
        d.start.click()
        self.harness.wait(lambda: d.stage.text() == "Paused")
        self.assertEqual(d.operation_status.heading.text(), "MEXC · Paused")
        self.assertIn(
            "MEXC gave no usable answer. Next planned check in", d.operation_status.detail.text()
        )
        self.assertIn(
            "Paused. MEXC gave no usable answer. FiroMM has no orders on the exchange. Next check in 12 s.",
            d.activity.toPlainText(),
        )
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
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
        self.assertEqual(d.operation_status.action.text(), "View your orders")
        d.operation_status.action.click()
        self.assertFalse(d.control.abort.is_set())
        d.stop.click()
        self.assertTrue(d.control.abort.is_set())
        self.assertIn("Stopping", d.operation_status.heading.text())
        self.assertNotIn("Inventory limit", d.operation_status.detail.text())
        self.assertTrue(d.operation_status.action.isHidden())
        for phase in ("Cancelling", "Reconciling", "Check status"):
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

    def interrupted_query(self, *, fail_cancel=False):
        d = self.dialog()
        control = trade_dialog._Control(Event())
        control.confirm.set()
        control.wait = lambda _: False
        client = self.harness.clients[d.venue].return_value
        client.preflight.return_value = BOOK
        client.submit.side_effect = report

        def cancel(ticket):
            client.cancel_attempted = not (fail_cancel and ticket.side == "buy")
            if not client.cancel_attempted:
                raise TimeoutError
            return report(ticket, terminal=True)

        def interrupted(ticket):
            control.beat -= 4
            if control.is_set():
                raise nonkyc_trade.OperationCanceled("NonKYC request stopped.")
            return report(ticket)

        client.cancel.side_effect = cancel
        client.query.side_effect = interrupted
        with patch("firomm.trading._pause"):
            trade_dialog._run(
                self.harness.profile, self.harness.entries[d.venue], d.venue, RANGE, "preview", control
            )
        self.assertTrue(control.interrupted)
        # Cleanup asks eight more times for the buy whose cancellation could not be sent.
        self.assertEqual(client.cancel.call_count, 10 if fail_cancel else 2)
        stage, result = list(control.events.queue)[-1]
        self.assertEqual(stage, "done")
        self.assertIn("Desktop interrupted", result)
        self.assertIn("Check open orders", result)
        d.control = control
        for stage, update in list(control.events.queue):
            if stage == "snapshot":
                d.dashboard.running(RANGE, update)
        d.reset(result)
        return d

    def test_interrupted_session_keeps_the_warning_above_the_receipt(self):
        d = self.interrupted_query()
        self.assertFalse(outstanding(self.harness.profile))
        # The monitor valued the session while it ran. After an interruption the receipt does not.
        self.assertEqual([t.value.text() for t in d.dashboard.results], ["0", "—", "—"])
        self.assertIn("Session needs review", d.operation_status.heading.text())
        self.assertIn("Desktop interrupted", d.operation_status.detail.text())
        self.assertIn("Check open orders", d.operation_status.detail.text())
        self.assertIn("Session ended. Bought 0 FIRO", d.operation_status.detail.text())

    def test_interrupted_session_keeps_failed_cancellation_in_recovery(self):
        d = self.interrupted_query(fail_cancel=True)
        self.assertEqual([o.side for o in outstanding(self.harness.profile)], ["buy"])
        self.assertIn("Recovery required", d.operation_status.heading.text())
        self.assertIn("Unresolved buy", d.operation_status.detail.text())
        self.assertIn("No cancellation request was sent for the buy", d.operation_status.detail.text())
        self.assertIn("Desktop interrupted", d.operation_status.detail.text())
        self.assertEqual(d.status.text().count("may still be live"), 1)
        self.assertTrue(d.cancel.isVisible())

    def failed_fixed_session(self):
        d = self.dialog()
        self.harness.configure(d, "Two-sided range")
        d.setup.simple.click()
        d.setup.fixed_size.click()
        client = self.harness.clients[d.venue].return_value
        client.preflight.side_effect = [client.preflight.return_value, ReadError("Preflight error")]
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.start.isVisible)
        d.start.click()
        self.harness.wait(lambda: d.control is None)
        self.assertIn("Preflight error", d.operation_status.detail.text())
        client.submit.assert_not_called()
        return d

    def test_lock_clears_fixed_size_but_preserves_failed_session_receipt(self):
        for reason in ("idle", "manual", "minimize"):
            with self.subTest(reason=reason):
                d = self.failed_fixed_session()
                if reason == "idle":
                    d.held._seen -= trade_dialog.KEY_IDLE
                    d.key_tick()
                elif reason == "manual":
                    d.lock_now.click()
                else:
                    d.showMinimized()
                    self.harness.wait(d.isMinimized)
                    d.showNormal()
                self.harness.app.processEvents()
                self.assertFalse(d.held.unlocked or d.setup.fixed_size.isChecked())
                self.assertIn("Session needs review", d.operation_status.heading.text())
                self.assertIn("Preflight error", d.operation_status.detail.text())
                self.assertIn("Preflight error", d.status.text())
                d.return_button.click()
                self.assertNotIn("Preflight error", d.operation_status.detail.text())
                d.close()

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

    def test_thin_depth_does_not_override_a_mistyped_order_size(self):
        d, _ = self.harness.nonkyc_range(bid_qty=2)
        d.fields["clip"].setText("-1")
        self.harness.unlock(d, d.balances)
        self.harness.wait(lambda: d.control is None)
        self.assertTrue(d.review_fixed.isVisible())
        self.assertEqual(d.problems["Strategy"].field, "clip")
        self.assertEqual(d.operation_status.action.text(), "Review strategy")
        self.assertEqual(d.fields["clip"].text(), "-1")

    def test_thin_depth_checks_remaining_strategy_fields_before_offering_fixed_size(self):
        for field, invalid in (("lower", "x"), ("participation", "11")):
            with self.subTest(field=field):
                d, _ = self.harness.nonkyc_range(bid_qty=20)
                d.fields[field].setText(invalid)
                self.harness.unlock(d, d.balances)
                self.harness.wait(lambda dialog=d: dialog.control is None)
                self.assertFalse(d.fields["clip"].text())
                self.assertEqual(d.fields[field].text(), invalid)
                self.assertEqual(d.operation_status.action.text(), "Review strategy")
                d.operation_status.action.click()
                self.assertIs(d.setup.invalid, d.fields[field])
                self.assertTrue(d.fields[field].hasFocus())
                self.assertFalse(d.setup.fixed_size.isChecked())
                d.fields[field].clear()
                if field == "participation":
                    d.fields[field].setText("10")
                    d.balances.click()
                    self.harness.wait(lambda dialog=d: dialog.control is None)
                    self.assertEqual(d.fields["clip"].text(), "2")
                    self.assertFalse(d.setup.fixed_size.isChecked())
                    self.assertEqual(d.operation_status.action.text(), "Preview real orders")
                d.close()

    def test_fixed_size_is_not_a_remedy_for_missing_fields_or_insufficient_funds(self):
        d, client = self.harness.nonkyc_range(firo=1)
        self.assertEqual(d.operation_status.action.text(), "Review strategy")
        self.harness.unlock(d, d.balances)
        self.harness.wait(lambda: d.control is None)
        self.assertIn("free funds", d.status.text())
        self.assertTrue(d.review_fixed.isHidden())
        self.assertEqual(d.operation_status.action.text(), "Review strategy")
        market = client.preflight.return_value
        client.preflight.return_value = replace(market, firo=D(100), total_firo=D(100))
        d.balances.click()
        self.harness.wait(lambda: d.control is None)
        self.assertEqual(d.operation_status.action.text(), "Preview real orders")
        self.assertTrue(d.review_fixed.isHidden())
