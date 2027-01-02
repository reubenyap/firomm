"""A setup read refuses at an existing stop but cannot lock the day or adopt new operator limits."""

import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

from firomm import live_limits, trade_dialog, trading
from firomm.execution import TradingError, pending
from firomm.model import TRADING_VENUES
from firomm.reads import ReadError
from firomm.vault import Entry
from tests.test_trading import BOOK, CEILINGS, LIMITS, MANUAL

DIP = replace(BOOK, bid=D("0.44"), ask=D("0.4402"))
AT_STOP = (
    "Daily loss stop: at a bid of 0.44 USDT the account is worth no more than today's loss stop "
    "allows, so no order can be placed now. Check again if the price recovers. Only a running "
    "session blocks trading until midnight UTC."
)


class SetupChecks(unittest.TestCase):
    def setUp(self):
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))

    def run_check(self, profile, venue, action, market, *, on_read=None, **level):
        factory = Mock()
        client = factory.return_value
        control = trade_dialog._Control(Event())

        def preflight():
            if on_read:
                on_read(control)
            return market

        client.preflight.side_effect = preflight
        plan = None
        if level:
            plan = "Two-sided range"  # A level sizes its own plan for this goal.
        elif action == "suggest":
            plan = "Limit buy"
        elif action in ("preview", "test_order"):
            plan = replace(MANUAL, venue=venue)
        with patch.dict(trading.CLIENTS, {venue: factory}, clear=True):
            trade_dialog._run(
                profile, Entry("fixture", "fixture"), venue, plan, action, control, **level
            )
        client.preflight.assert_called_once_with()
        client.submit.assert_not_called()
        client.cancel.assert_not_called()
        self.assertFalse(control.confirm.is_set())
        stage, result = control.events.get_nowait()
        self.assertEqual(stage, "done")
        self.assertTrue(control.events.empty())
        return result, client

    def test_stopping_at_preflight_return_reports_the_stop_without_arming_or_locking(self):
        for venue in TRADING_VENUES:
            actions = ["balances_read", "preview", "suggest"]
            if venue == "MEXC":
                actions.extend(["test", "test_order"])
            for action in actions:
                with self.subTest(venue=venue, action=action), TemporaryDirectory() as folder:
                    profile = Path(folder)
                    live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True, venue=venue)
                    journal = profile / "real-orders.sqlite"
                    before = journal.read_bytes()
                    with patch.object(trade_dialog, "preview_details") as preview:
                        result, client = self.run_check(
                            profile, venue, action, DIP, on_read=lambda c: c.set()
                        )
                    preview.assert_not_called()
                    client.test_order.assert_not_called()
                    self.assertIsNone(pending(profile))
                    self.assertEqual(result, AT_STOP)
                    # Nothing was saved, so the same UTC day is open once the bid is back.
                    self.assertEqual(journal.read_bytes(), before)
                    trading.preview(replace(MANUAL, venue=venue), BOOK, profile)

    def test_interrupted_read_cannot_adopt_settings_or_expose_account_data(self):
        with TemporaryDirectory() as folder:
            profile = Path(folder)
            for action in ("balances_read", "preview", "suggest", "test", "test_order"):
                with self.subTest(action=action):
                    result, client = self.run_check(
                        profile, "MEXC", action, DIP, on_read=lambda c: c.set()
                    )
                    self.assertEqual(result, "Stopped. No orders were sent.")
                    client.test_order.assert_not_called()
                    self.assertFalse(list(profile.iterdir()))

    def test_a_stopped_manual_verification_still_points_to_the_exchange(self):
        for action in ("verify", "settle"):
            with self.subTest(action=action), TemporaryDirectory() as folder:
                factory = Mock()
                control = trade_dialog._Control(Event())
                factory.return_value.server_ms.side_effect = control.set
                with patch.dict(trading.CLIENTS, {"MEXC": factory}, clear=True):
                    trade_dialog._run(
                        Path(folder), Entry("fixture", "fixture"), "MEXC", None, action, control, ()
                    )
                result = "Stopped. Check the exchange for any outstanding orders."
                self.assertEqual(control.events.get_nowait(), ("done", result))

    def test_no_stop_from_unverified_response_or_failed_profile(self):
        def rejected(control):
            control.set()
            raise ReadError("Expired before the check completed.")

        for event in (rejected, lambda c: c.worker_failed.set()):
            with self.subTest(event=event), TemporaryDirectory() as folder:
                profile = Path(folder)
                live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True)
                with patch.object(trade_dialog, "check_saved_stop") as check:
                    self.run_check(profile, "MEXC", "balances_read", DIP, on_read=event)
                check.assert_not_called()
                trading.preview(MANUAL, BOOK, profile)

    def test_any_authenticated_setup_check_refuses_at_the_stop_and_only_a_session_locks_it(self):
        for venue in TRADING_VENUES:
            checks = ["balances_read", "suggest"]
            if venue == "MEXC":
                checks.extend(["test", "test_order"])
            for action in checks:
                with self.subTest(venue=venue, action=action), TemporaryDirectory() as folder:
                    profile = Path(folder)
                    plan = replace(MANUAL, venue=venue)
                    live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True, venue=venue)
                    journal = profile / "real-orders.sqlite"
                    before = journal.read_bytes()
                    result, client = self.run_check(profile, venue, action, DIP)
                    self.assertEqual(result, AT_STOP)
                    client.test_order.assert_not_called()
                    self.assertIsNone(pending(profile))
                    # Nothing was saved, so the same UTC day is open once the bid is back.
                    self.assertEqual(journal.read_bytes(), before)
                    self.assertIn("Limit buy", trading.preview(plan, BOOK, profile))
                    # A session's own check locks the day. The setup check then reports it as before.
                    with self.assertRaisesRegex(TradingError, "wait until the next UTC day") as locked:
                        live_limits.assess(profile, LIMITS, DIP, (), BOOK.fee, commit=True, venue=venue)
                    result, _ = self.run_check(profile, venue, action, BOOK)
                    self.assertEqual(result, str(locked.exception))

    def test_a_level_preview_refused_while_sizing_still_names_the_stop_first_and_saves_nothing(self):
        for venue, ceiling in CEILINGS.items():
            with self.subTest(venue=venue), TemporaryDirectory() as folder:
                profile = Path(folder)
                live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True, venue=venue)
                journal = profile / "real-orders.sqlite"
                before = journal.read_bytes()
                level = {"entered": {"depth_usdt": ceiling + 1}, "level": "Balanced"}
                # Sizing refuses this amount, and the stop is checked before a level is sized.
                result, _ = self.run_check(profile, venue, "preview", BOOK, **level)
                self.assertIn(f"{ceiling + 1} USDT on each side is above the {ceiling} USDT", result)
                result, _ = self.run_check(profile, venue, "preview", DIP, **level)
                self.assertEqual(result, AT_STOP)
                self.assertEqual(journal.read_bytes(), before)

    def test_no_policy_or_new_day_does_not_set_a_baseline_or_confirm_transfers(self):
        with TemporaryDirectory() as folder:
            profile = Path(folder)
            result, _ = self.run_check(profile, "MEXC", "balances_read", DIP)
            self.assertEqual(result, (None, DIP))
            self.assertFalse(list(profile.iterdir()))
            live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True)
            tomorrow = replace(
                DIP, server_ms=BOOK.server_ms + live_limits.DAY_MS, total_usdt=D(110), usdt=D(110)
            )
            result, _ = self.run_check(profile, "MEXC", "balances_read", tomorrow)
            self.assertEqual(result, (None, tomorrow))
            with self.assertRaises(live_limits.BalanceMismatch):
                trading.preview(MANUAL, tomorrow, profile)
            self.assertIn("Limit buy", trading.preview(MANUAL, BOOK, profile))

    def test_only_the_same_venue_meets_the_stop_and_missing_totals_cannot_hide_it(self):
        with TemporaryDirectory() as folder:
            profile = Path(folder)
            live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True)
            result, _ = self.run_check(profile, "NonKYC", "balances_read", DIP)
            self.assertEqual(result, (None, DIP))
            result, _ = self.run_check(profile, "MEXC", "test", replace(DIP, total_firo=None))
            self.assertEqual(result, AT_STOP)
            trading.preview(MANUAL, BOOK, profile)

    def test_setup_does_not_consume_a_deferred_mark_or_adopt_draft_values(self):
        with TemporaryDirectory() as folder:
            profile = Path(folder)
            risk = live_limits.assess(profile, LIMITS, BOOK, (), BOOK.fee, commit=True)
            risk.defer_mark(profile, D("0.54"))
            result, _ = self.run_check(profile, "MEXC", "balances_read", BOOK)
            self.assertEqual(result, (None, BOOK))
            with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db:
                self.assertEqual(
                    db.execute("SELECT pending_bid, stopped FROM mexc_days").fetchone(), ("0.54", 0)
                )
            self.assertEqual(live_limits.saved(profile), LIMITS)
