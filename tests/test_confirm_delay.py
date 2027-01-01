"""A confirm button that has only just appeared cannot be hit by a click aimed at what it replaced."""

import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from threading import Event
from time import monotonic, sleep
from unittest.mock import patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QPointF, Qt, QTimer
from PySide6.QtGui import QMouseEvent
from PySide6.QtTest import QTest

from firomm import trade_dialog
from firomm.execution import Ticket, new_id, pending, reserve, verify_closed
from firomm.model import EPOCH
from tests import borrow
from tests import test_trade_dialog as fixtures

# Read before any fixture replaces it.
SHIPPED_DELAY = trade_dialog.CONFIRM_DELAY_MS


class FirstPaint(QObject):
    """Notes the moment a widget is drawn for the first time."""

    def __init__(self, widget):
        super().__init__(widget)
        self.at = None
        widget.installEventFilter(self)

    def eventFilter(self, watched, event):
        if self.at is None and event.type() == QEvent.Paint:
            self.at = monotonic()
        return False


class ConfirmDelayTests(unittest.TestCase):
    def setUp(self):
        self.harness = borrow(self, fixtures.TradeDialogTests)
        # The shared fixture removes the wait. These tests run with the shipped value.
        self.enterContext(patch.object(trade_dialog, "CONFIRM_DELAY_MS", SHIPPED_DELAY))
        self.profile = self.harness.profile

    def pump(self, seconds):
        until = monotonic() + seconds
        while monotonic() < until:
            self.harness.app.processEvents()
            sleep(0.01)

    def review(self, d, mode="Limit buy"):
        """Preview without the shared helper's check that Start accepts a click at once."""
        self.harness.configure(d, mode)
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.start.isVisible)
        return monotonic()

    def click(self, button):
        """Every way a click can reach the button."""
        button.click()
        QTest.mouseClick(button, Qt.LeftButton)
        QTest.keyClick(button, Qt.Key_Space)

    def assert_waited(self, shown):
        # The exact interval is pinned where the wait is captured. Here a loaded machine
        # may notice the review late, so only rule out a button that was enabled at once.
        self.assertGreaterEqual(monotonic() - shown, SHIPPED_DELAY / 2000)

    def test_shipped_delay_is_one_second(self):
        self.assertEqual(SHIPPED_DELAY, 1000)

    def test_start_ignores_every_click_until_the_delay_has_passed(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value
        shown = self.review(d)
        control = d.control
        self.assertTrue(d.start.isVisible())
        self.assertFalse(d.start.isEnabled())
        self.assertFalse(d.start.isDefault() or d.start.autoDefault())
        self.click(d.start)
        d.arm()
        self.assertFalse(control.confirm.is_set() or d.monitoring)
        self.assertEqual(d.stage.text(), "Review")
        # The 60-second review countdown is unchanged and already running.
        self.assertIn("Confirm in", d.whole_session.countdown.text())
        self.assertGreater(control.deadline - shown, 55)
        self.assertLessEqual(control.deadline - shown, 60)
        self.harness.wait(d.start.isEnabled)
        self.assert_waited(shown)
        self.assertIs(d.control, control)
        self.assertFalse(control.confirm.is_set() or d.start.isDefault())
        client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))
        # The same click is accepted once the button has been on screen for the delay.
        QTest.mouseClick(d.start, Qt.LeftButton)
        self.assertTrue(control.confirm.is_set() and d.monitoring)
        self.harness.wait(lambda: client.submit.called)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        client.submit.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_confirm_transfer_ignores_every_click_until_the_delay_has_passed(self):
        d, client, transfer = self.harness.balance_transfer("NonKYC")
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, fresh]
        confirm = trade_dialog.confirm_balances
        with patch.object(trade_dialog, "confirm_balances", side_effect=confirm) as recorded:
            self.harness.unlock(d, d.preview)
            self.harness.wait(d.confirm_transfer.isVisible)
            shown = monotonic()
            control = d.control
            self.assertFalse(d.confirm_transfer.isEnabled())
            self.click(d.confirm_transfer)
            d._record_balances()
            self.assertFalse(control.confirm.is_set())
            self.assertEqual(d.stage.text(), "Balances")
            self.harness.wait(d.confirm_transfer.isEnabled)
            self.assert_waited(shown)
            # Nothing was read again or recorded while the button was held.
            client.preflight.assert_called_once()
            recorded.assert_not_called()
            QTest.mouseClick(d.confirm_transfer, Qt.LeftButton)
            self.assertTrue(control.confirm.is_set())
            self.harness.wait(lambda: d.control is None)
            recorded.assert_called_once()
        self.assertIn("NonKYC balances confirmed", d.status.text())
        client.submit.assert_not_called()

    def test_confirm_fills_and_fees_is_held_with_confirm_transfer(self):
        venue = "Biconomy"
        d, client, next_day = self.harness.balance_transfer(venue)
        ticket = Ticket(venue, "buy", D("1.01"), D(3), new_id())
        key = self.harness.entries[venue].key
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
        client.preflight.side_effect = [after, replace(after, server_ms=after.server_ms + 12_000)]
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.confirm_fills.isVisible)
        control = d.control
        self.assertTrue(d.confirm_transfer.isVisible())
        for button in (d.confirm_transfer, d.confirm_fills):
            self.assertFalse(button.isEnabled() or button.isDefault() or button.autoDefault())
            self.click(button)
        d._record_balances(fills=True)
        self.assertFalse(control.confirm.is_set())
        client.preflight.assert_called_once()
        self.harness.wait(d.confirm_fills.isEnabled)
        self.assertTrue(d.confirm_transfer.isEnabled())
        d.confirm_fills.click()
        self.harness.wait(lambda: d.control is None)
        self.assertIn("external fills", d.status.text())
        client.submit.assert_not_called()

    def waits(self, timers, count=1):
        """The waits the dialog has started, one per review: (milliseconds, context, callback).

        Each wait is started by a zero-delay call that is made when a confirm button is first
        drawn, so that it counts from that frame. It then runs in ten steps, each started by the
        one before. The timer is captured here. Let the frame be drawn and make the zero-delay
        calls in its place, once each. What is returned is the first step of each wait.
        """
        calls = timers.singleShot.call_args_list

        def started():
            for returned in [c for c in calls if c.args[0] == 0]:
                calls.remove(returned)
                returned.args[2]()
            return len([c for c in calls if c.args[0] == SHIPPED_DELAY // 10]) >= count

        self.harness.wait(started)
        return [c.args for c in calls if c.args[0] == SHIPPED_DELAY // 10]

    def end(self, timers, first_step):
        """Let a whole wait pass from its first step: ten steps, then the attempt to enable."""
        calls = timers.singleShot.call_args_list
        steps, step = 0, first_step
        while True:
            known = len(calls)
            step()
            steps += 1
            if len(calls) == known:
                break  # The last step asked for nothing more. It enabled, or declined to.
            milliseconds, _, step = calls.pop().args
            self.assertEqual(milliseconds, SHIPPED_DELAY // 10)
        self.assertEqual(steps, 10)

    def test_discarded_review_never_enables_the_next_one_early(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value
        # Capture each wait instead of letting it run, so its end can be replayed at any moment.
        with patch.object(trade_dialog, "QTimer") as timers:
            self.review(d)
            # Nothing is counted while the review is built. The call that starts the wait
            # belongs to the dialog, like the wait itself, so neither outlives it.
            self.assertFalse([c for c in timers.singleShot.call_args_list if c.args[0]])
            ((_, context, first),) = self.waits(timers)
            self.assertIs(context, d)
            self.assertTrue(all(c.args[1] is d for c in timers.singleShot.call_args_list))
            d.stop.click()
            self.end(timers, first)  # The wait ends while the discarded check is still stopping.
            self.assertFalse(d.start.isEnabled())
            self.harness.wait(lambda: d.control is None)
            self.end(timers, first)  # Or with no check at all.
            self.assertFalse(d.start.isEnabled())
            self.harness.unlock(d, d.preview)
            self.harness.wait(d.start.isVisible)
            _, (_, _, second) = self.waits(timers, 2)
            self.end(timers, first)  # Or after the next review has appeared.
            self.assertFalse(d.start.isEnabled())
            self.click(d.start)
            self.assertFalse(d.control.confirm.is_set())
            second()  # One step of ten is not the whole wait.
            self.assertFalse(d.start.isEnabled())
            timers.singleShot.call_args_list.pop()
            self.end(timers, second)
            self.assertTrue(d.start.isEnabled())
            d.stop.click()
            self.harness.wait(lambda: d.control is None)
        client.submit.assert_not_called()

    def test_locked_or_expired_review_is_never_enabled(self):
        def lock(d):
            d.lock_now.click()

        def expire(d):
            d.control.deadline = monotonic()

        for name, end in (("locked", lock), ("expired", expire)):
            d = self.harness.dialog()
            with self.subTest(name), patch.object(trade_dialog, "QTimer") as timers:
                self.review(d)
                ((_, _, first),) = self.waits(timers)
                end(d)
                self.end(timers, first)
                self.assertFalse(d.start.isEnabled())
                d.start.click()
                self.assertFalse(d.control.confirm.is_set())
                self.harness.wait(lambda dialog=d: dialog.control is None)
                self.end(timers, first)
                self.assertFalse(d.start.isEnabled())
                d.close()
        self.harness.clients["MEXC"].return_value.submit.assert_not_called()

    def test_busy_desktop_cannot_use_up_the_delay_before_the_button_is_drawn(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value
        drawn = FirstPaint(d.start)
        review = d.dashboard.review

        def slow_review(*args, **kwargs):
            # Busy for longer than the delay, and well under the three-second heartbeat limit.
            sleep(SHIPPED_DELAY / 1000 + 0.2)
            return review(*args, **kwargs)

        with patch.object(d.dashboard, "review", side_effect=slow_review):
            self.harness.configure(d)
            self.harness.unlock(d, d.preview)
            # Checked once the pass of the event loop that drew the button has ended.
            self.harness.wait(lambda: drawn.at is not None)
        control = d.control
        self.assertTrue(d.start.isVisible())
        self.assertFalse(d.start.isEnabled())
        self.click(d.start)
        d.arm()
        self.assertFalse(control.confirm.is_set() or d.monitoring)
        self.assertEqual(d.stage.text(), "Review")
        # The same review is enabled later, after a wait that counts from its first frame.
        self.harness.wait(d.start.isEnabled)
        self.assert_waited(drawn.at)
        self.assertIs(d.control, control)
        self.assertFalse(control.confirm.is_set())
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_slow_first_frame_cannot_use_up_the_delay_either(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value

        class SlowFrame(QObject):
            """Keeps the desktop busy while the button is drawn for the first time."""

            at = None

            def eventFilter(self, watched, event):
                if self.at is None and event.type() == QEvent.Paint:
                    sleep(SHIPPED_DELAY / 1000 + 0.2)
                    self.at = monotonic()
                return False

        # Installed before the review exists, so the dialog's own watcher sees the frame first.
        frame = SlowFrame(d.start)
        d.start.installEventFilter(frame)
        self.harness.configure(d)
        self.harness.unlock(d, d.preview)
        self.harness.wait(lambda: frame.at is not None)
        control = d.control
        self.assertTrue(d.start.isVisible())
        self.assertFalse(d.start.isEnabled())
        self.click(d.start)
        d.arm()
        self.assertFalse(control.confirm.is_set() or d.monitoring)
        self.harness.wait(d.start.isEnabled)
        self.assert_waited(frame.at)
        self.assertFalse(control.confirm.is_set())
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        client.submit.assert_not_called()

    def test_desktop_frozen_after_the_first_frame_cannot_use_up_the_delay(self):
        d = self.harness.dialog()
        client = self.harness.clients["MEXC"].return_value

        class Freeze(QObject):
            """Freezes the desktop right after the first frame. A click is queued meanwhile."""

            ended = None

            def eventFilter(self, watched, event):
                if self.ended is None and event.type() == QEvent.Paint:
                    self.ended = 0
                    # Queued behind the dialog's own call that starts the wait.
                    QTimer.singleShot(0, d, self.freeze)
                return False

            def freeze(self):
                centre = QPointF(d.start.rect().center())
                for kind, held in (
                    (QEvent.MouseButtonPress, Qt.LeftButton),
                    (QEvent.MouseButtonRelease, Qt.NoButton),
                ):
                    QCoreApplication.postEvent(
                        d.start,
                        QMouseEvent(
                            kind,
                            centre,
                            d.start.mapToGlobal(centre),
                            Qt.LeftButton,
                            held,
                            Qt.NoModifier,
                        ),
                    )
                sleep(SHIPPED_DELAY / 1000 + 0.2)
                self.ended = monotonic()

        # Installed before the review exists, so the dialog's own watcher sees the frame first.
        freeze = Freeze(d.start)
        d.start.installEventFilter(freeze)
        self.harness.configure(d)
        self.harness.unlock(d, d.preview)
        self.harness.wait(lambda: bool(freeze.ended))
        control = d.control
        # The queued click is handled now. The button it reaches is still disabled.
        self.pump(0.05)
        self.assertFalse(control.confirm.is_set() or d.monitoring)
        self.assertFalse(d.start.isEnabled())
        self.assertEqual(d.stage.text(), "Review")
        # The wait starts over from the moment the desktop is back.
        self.harness.wait(d.start.isEnabled)
        self.assert_waited(freeze.ended)
        self.assertFalse(control.confirm.is_set())
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        client.submit.assert_not_called()

    def test_zero_delay_enables_at_once_without_a_timer(self):
        d = self.harness.dialog()
        with (
            patch.object(trade_dialog, "CONFIRM_DELAY_MS", 0),
            patch.object(trade_dialog, "QTimer") as timers,
        ):
            self.review(d)
            self.assertTrue(d.start.isEnabled())
            # Only zero-delay deferrals of the dialog's own scrolling remain.
            self.assertFalse([c for c in timers.singleShot.call_args_list if c.args[0]])
            d.start.click()
            self.assertTrue(d.control.confirm.is_set())
            d.stop.click()
            self.harness.wait(lambda: d.control is None)

    def test_click_aimed_at_lock_now_cannot_start_a_session(self):
        d = self.harness.dialog("NonKYC")
        client = self.harness.clients["NonKYC"].return_value
        market = client.preflight.return_value
        checking, answer = Event(), Event()

        def slow_exchange():
            checking.set()
            answer.wait(5)
            return market

        self.harness.configure(d, "Limit sell")
        d.fields["limit"].setText("1.05")
        d.phrase.setText(self.harness.phrase)
        d.unlock_button.click()
        d.permission.setChecked(True)
        client.preflight.side_effect = slow_exchange
        d.preview.click()
        self.harness.wait(checking.is_set)
        self.harness.app.processEvents()
        # While the check loads, Lock now is the control in the bottom right corner.
        self.assertTrue(d.lock_now.isVisible() and d.lock_now.isEnabled())
        aim = d.lock_now.mapTo(d, d.lock_now.rect().center())
        answer.set()
        self.harness.wait(d.start.isVisible)
        # Whatever now sits under that point, the click that was on its way must not arm.
        target = d.childAt(aim) or d
        QTest.mouseClick(target, Qt.LeftButton, Qt.NoModifier, target.mapFrom(d, aim))
        self.assertFalse(d.monitoring)
        self.assertFalse(d.control is not None and d.control.confirm.is_set())
        # A second click on the same spot, as in a double click, changes nothing either.
        target = d.childAt(aim) or d
        QTest.mouseClick(target, Qt.LeftButton, Qt.NoModifier, target.mapFrom(d, aim))
        self.pump(0.3)
        self.assertFalse(d.monitoring)
        client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))
