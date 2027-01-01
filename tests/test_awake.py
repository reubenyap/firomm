"""The stay-awake request is best effort, held only for a confirmed session and released once."""

import os
import sys
import unittest
from contextlib import contextmanager
from dataclasses import replace
from decimal import Decimal as D
from threading import current_thread, get_ident
from types import SimpleNamespace
from unittest.mock import Mock, call, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from firomm import awake, trade_dialog
from firomm.execution import Report, Ticket, new_id, pending, reserve
from tests import borrow
from tests import test_trade_dialog as fixtures

NOTE = (
    "FiroMM asks this computer to stay awake while the session runs. "
    "Closing the lid, sleep or power loss still leaves orders live on the exchange."
)


class Number:
    """Stand-in for ctypes.c_uint32. The fake byref() hands the same object to the framework."""

    def __init__(self, value=0):
        self.value = value


def mac_ctypes(*, status=0, strings=(101, 102), number=77):
    core, iokit = Mock(), Mock()
    core.CFStringCreateWithCString.side_effect = list(strings)

    def create(kind, level, reason, out):
        out.value = number
        return status

    iokit.IOPMAssertionCreateWithName.side_effect = create
    iokit.IOPMAssertionRelease.return_value = 0
    ctypes = Mock(c_uint32=Number, byref=lambda value: value)
    ctypes.CDLL.side_effect = {awake._IOKIT: iokit, awake._CORE_FOUNDATION: core}.__getitem__
    return ctypes, core, iokit


def windows_ctypes(previous=0x80000000):
    ctypes = Mock()
    state = ctypes.windll.kernel32.SetThreadExecutionState
    state.return_value = previous
    return ctypes, state


@contextmanager
def platform(name, ctypes):
    with (
        patch.object(awake, "sys", SimpleNamespace(platform=name)),
        patch.dict(sys.modules, {"ctypes": ctypes}),
    ):
        yield


class HoldTests(unittest.TestCase):
    def assert_no_op(self, hold):
        self.assertFalse(hold.active)
        hold()
        hold()
        self.assertFalse(hold.active)

    def test_macos_takes_one_named_assertion_and_releases_it_once_by_id(self):
        ctypes, core, iokit = mac_ctypes()
        with platform("darwin", ctypes):
            hold = awake.hold()
            self.assertTrue(hold.active)
            # Fixed system paths only. Nothing is looked up by name.
            self.assertEqual(
                ctypes.CDLL.call_args_list, [call(awake._IOKIT), call(awake._CORE_FOUNDATION)]
            )
            for path in (awake._IOKIT, awake._CORE_FOUNDATION):
                self.assertTrue(path.startswith("/System/Library/Frameworks/"), path)
            self.assertEqual(
                core.CFStringCreateWithCString.call_args_list[0],
                call(None, b"PreventUserIdleSystemSleep", 0x08000100),
            )
            iokit.IOPMAssertionCreateWithName.assert_called_once()
            kind, level, reason, _ = iokit.IOPMAssertionCreateWithName.call_args.args
            self.assertEqual((kind, level, reason), (101, 255, 102))
            # The framework keeps its own copies of both strings.
            self.assertEqual(core.CFRelease.call_args_list, [call(101), call(102)])
            iokit.IOPMAssertionRelease.assert_not_called()
            hold()
            iokit.IOPMAssertionRelease.assert_called_once_with(77)
            self.assertFalse(hold.active)
            hold()
            iokit.IOPMAssertionRelease.assert_called_once_with(77)

    def test_macos_refusal_or_any_failure_gives_a_working_no_op(self):
        def refused():
            return mac_ctypes(status=-536870212)  # kIOReturnError

        def no_type_string():
            return mac_ctypes(strings=(None, 102))

        def no_reason_string():
            return mac_ctypes(strings=(101, None))

        def missing_framework():
            ctypes, core, iokit = mac_ctypes()
            ctypes.CDLL.side_effect = OSError("image not found")
            return ctypes, core, iokit

        def failing_call():
            ctypes, core, iokit = mac_ctypes()
            iokit.IOPMAssertionCreateWithName.side_effect = OSError("bad call")
            return ctypes, core, iokit

        released = {refused: [101, 102], no_type_string: [102], no_reason_string: [101]}
        for build in (refused, no_type_string, no_reason_string, missing_framework, failing_call):
            with self.subTest(case=build.__name__):
                ctypes, core, iokit = build()
                with platform("darwin", ctypes):
                    self.assert_no_op(awake.hold())
                iokit.IOPMAssertionRelease.assert_not_called()
                if build in released:
                    # No string outlives the attempt.
                    self.assertEqual(
                        [c.args[0] for c in core.CFRelease.call_args_list], released[build]
                    )
                if build in (no_type_string, no_reason_string):
                    iokit.IOPMAssertionCreateWithName.assert_not_called()
        with self.subTest(case="ctypes unavailable"), platform("darwin", None):
            self.assert_no_op(awake.hold())

    def test_a_failing_release_is_swallowed_and_not_repeated(self):
        ctypes, _, iokit = mac_ctypes()
        iokit.IOPMAssertionRelease.side_effect = OSError("gone")
        with platform("darwin", ctypes):
            hold = awake.hold()
            self.assertTrue(hold.active)
            hold()
            hold()
        self.assertFalse(hold.active)
        iokit.IOPMAssertionRelease.assert_called_once_with(77)

    def test_windows_sets_and_restores_the_thread_execution_state(self):
        ctypes, state = windows_ctypes()
        with platform("win32", ctypes):
            hold = awake.hold()
            self.assertTrue(hold.active)
            # ES_CONTINUOUS | ES_SYSTEM_REQUIRED. The display may still turn off.
            state.assert_called_once_with(0x80000001)
            hold()
            self.assertEqual(state.call_args_list, [call(0x80000001), call(0x80000000)])
            self.assertFalse(hold.active)
            hold()
            self.assertEqual(state.call_count, 2)

    def test_windows_refusal_or_any_failure_gives_a_working_no_op(self):
        refused, state = windows_ctypes(previous=0)
        with self.subTest(case="refused"), platform("win32", refused):
            self.assert_no_op(awake.hold())
            state.assert_called_once_with(0x80000001)
        failing, state = windows_ctypes()
        state.side_effect = OSError("bad call")
        with self.subTest(case="failing call"), platform("win32", failing):
            self.assert_no_op(awake.hold())
        with self.subTest(case="no windll"), platform("win32", SimpleNamespace()):
            self.assert_no_op(awake.hold())
        with self.subTest(case="ctypes unavailable"), platform("win32", None):
            self.assert_no_op(awake.hold())

    def test_other_platforms_never_touch_ctypes(self):
        for name in ("linux", "freebsd14", "cygwin"):
            ctypes = Mock()
            with self.subTest(platform=name), platform(name, ctypes):
                self.assert_no_op(awake.hold())
                self.assertEqual(ctypes.mock_calls, [])

    def test_this_platform_never_raises(self):
        # The real call on this machine, whatever it supports. No fake can catch a bad signature.
        hold = awake.hold()
        self.assertIsInstance(hold.active, bool)
        if sys.platform in ("darwin", "win32"):
            # hold() hides every failure. Only a granted request shows that the call works.
            self.assertTrue(hold.active, f"The stay-awake request was refused on {sys.platform}.")
        hold()
        hold()
        self.assertFalse(hold.active)


class SessionHoldTests(unittest.TestCase):
    def setUp(self):
        self.harness = borrow(self, fixtures.TradeDialogTests)
        self.client = self.harness.clients["MEXC"].return_value
        self.events = []
        self.hold = self.enterContext(patch.object(awake, "hold", side_effect=self.take))

    def note(self, kind):
        self.events.append(
            (
                kind,
                current_thread().name,
                get_ident(),
                self.client.submit.called,
                self.client.cancel.called,
            )
        )

    def take(self):
        self.note("hold")
        return Mock(side_effect=lambda: self.note("release"), active=True)

    def kinds(self):
        return [event[0] for event in self.events]

    def test_confirmed_session_holds_once_until_its_cancellation_has_ended(self):
        d = self.harness.dialog()
        self.harness.preview(d)
        self.assertEqual(self.events, [])
        d.start.click()
        self.harness.wait(lambda: self.client.submit.called)
        self.assertEqual(self.kinds(), ["hold"])
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        self.client.cancel.assert_called_once()
        held, released = self.events
        # Taken before the first order, released after the cancellation pass, on the session thread.
        self.assertEqual((held[0], held[1], held[3:]), ("hold", "real-spot", (False, False)))
        self.assertEqual(
            (released[0], released[1], released[3:]), ("release", "real-spot", (True, True))
        )
        self.assertEqual(held[2], released[2])
        self.assertNotEqual(held[2], get_ident())
        self.assertIsNone(pending(self.harness.profile))

    def test_session_that_ends_with_a_trading_error_still_releases_once(self):
        d = self.harness.dialog()
        self.client.submit.return_value = Report("bid1", D(0), True, "Canceled")
        self.harness.preview(d)
        d.start.click()
        self.harness.wait(lambda: d.control is None)
        self.assertIn("closed early", d.status.text())
        self.assertEqual(self.kinds(), ["hold", "release"])

    def test_session_that_fails_unexpectedly_still_releases_once(self):
        d = self.harness.dialog()
        self.harness.preview(d)
        with patch.object(trade_dialog, "Session") as session:
            session.return_value.run.side_effect = RuntimeError("boom")
            d.start.click()
            self.harness.wait(lambda: d.control is None)
        self.assertIn("stopped unexpectedly", d.status.text())
        self.assertNotIn("boom", d.status.text())
        self.assertEqual(self.kinds(), ["hold", "release"])
        self.client.submit.assert_not_called()

    def test_previews_balance_checks_and_recovery_never_hold(self):
        d = self.harness.dialog()
        self.harness.unlock(d, d.balances)
        self.harness.wait(lambda: d.control is None)
        self.harness.preview(d)
        d.stop.click()
        self.harness.wait(lambda: d.control is None)
        d.close()
        # A confirmed balance difference rechecks the account but starts no session.
        d, client, transfer = self.harness.balance_transfer("NonKYC")
        fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
        client.preflight.side_effect = [transfer, fresh]
        self.harness.unlock(d, d.preview)
        self.harness.wait(d.confirm_transfer.isVisible)
        self.assertNotIn("stay awake", d.consent.text())
        d.confirm_transfer.click()
        self.harness.wait(lambda: d.control is None)
        self.assertIn("balances confirmed", d.status.text())
        d.close()
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        reserve(self.harness.profile, order, self.harness.entries["MEXC"].key)
        d = self.harness.dialog()
        for action in (d.query, d.cancel):
            self.harness.unlock(d, action)
            self.harness.wait(lambda: d.control is None)
        self.client.cancel.assert_called_once_with(order)
        self.assertIsNone(pending(self.harness.profile))
        self.hold.assert_not_called()
        self.client.submit.assert_not_called()

    def test_review_says_what_the_request_cannot_do(self):
        d = self.harness.dialog()
        self.harness.preview(d)
        self.assertTrue(d.consent.isVisible())
        self.assertTrue(d.consent.text().endswith(NOTE), d.consent.text())
        self.assertIn("real orders on MEXC for the whole session", d.consent.text())
        # The row with Start still fits inside the page.
        self.harness.app.processEvents()
        self.assertTrue(d.rect().contains(d.consent.geometry()))
        self.assertTrue(d.rect().contains(d.start.geometry()))
        self.assertLess(d.consent.geometry().right(), d.start.geometry().left())
        self.hold.assert_not_called()
