"""MEXC order recovery, exact fills and UTC limits using isolated journals."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from firomm import trading
from firomm.execution import (
    Fill,
    Report,
    Ticket,
    TradingError,
    can_verify,
    history,
    new_id,
    outstanding,
    pending,
    reconcile,
    reserve,
    verify_closed,
)
from firomm.live_limits import DAY_MS, Limits, assess, saved
from firomm.model import EPOCH
from firomm.trading import Session, preview, resolve
from firomm.vault import Entry
from tests.test_trading import BOOK, LIMITS, MANUAL, RANGE, fills, report


class JournalTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.path = self.profile / "real-orders.sqlite"
        self.entry = Entry("test-key", "test-secret")
        self.ticket = Ticket("MEXC", "buy", D(".56"), D(5), new_id())
        self.first = Fill("a", EPOCH, D(".54"), D(2), D("1.08"), D(".002"), "FIRO", True)
        self.second = Fill("b", EPOCH + 1, D(".55"), D(3), D("1.65"), D(".003"), "USDT", False)
        self.order = Report("ex1", D(5), True, "FILLED", D("2.73"))
        self.client = Mock()
        self.enterContext(patch.dict(trading.CLIENTS, {"MEXC": Mock(return_value=self.client)}))
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))

    def assess(self, book=BOOK, limits=LIMITS, orders=(), *, commit=True):
        return assess(self.profile, limits, book, orders, D(".002"), commit=commit)

    def test_upgrade_and_retry_after_missing_trade_snapshot(self):
        reserve(self.profile, self.ticket, self.entry.key)
        # Model a 0.4 intent acknowledged by the venue just before process loss.
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE orders DROP COLUMN quote")
            db.execute("ALTER TABLE orders DROP COLUMN quote_filled")
        self.client.query.return_value = self.order
        self.client.fills.side_effect = [TimeoutError(), (self.first,), (self.second, self.first)]
        for _ in range(2):
            with self.assertRaisesRegex(TradingError, "Unresolved"):
                resolve(self.profile, self.entry, "MEXC", cancel=False)
            self.assertIn("Awaiting fills", history(self.profile))
            self.assertFalse(can_verify(self.profile, self.ticket))
            self.assertEqual(pending(self.profile), self.ticket)
            with self.assertRaises(TradingError):
                verify_closed(
                    self.profile, self.entry.key, self.ticket, "CLOSED " + self.ticket.client_id
                )
        resolve(self.profile, self.entry, "MEXC", cancel=False)
        self.assertIsNone(pending(self.profile))
        self.client.submit.assert_not_called()
        self.client.cancel.assert_not_called()
        self.assertIn("2.73 USDT gross, fees 0.002 FIRO, 0.003 USDT", history(self.profile))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT COUNT(*) FROM mexc_fills").fetchone()[0], 2)
        self.assertNotIn(self.entry.key.encode(), self.path.read_bytes())

    def test_partial_fill_replay_is_idempotent_and_revisions_roll_back(self):
        reserve(self.profile, self.ticket, self.entry.key)
        partial = Report("ex1", D(2), False, "PARTIALLY_FILLED", D("1.08"))
        for _ in range(2):
            reconcile(self.profile, self.ticket, partial, fills=(self.first,))
        self.assertIn("1.08 USDT", history(self.profile))
        for bad in (
            (self.second,),
            (self.first, self.first, self.second),
            (self.second, replace(self.first, fee=D("0.001"))),
            (self.first, replace(self.second, price=D(".57"), quote=D("1.71"))),
            (self.first, replace(self.second, quote=D("1.6501"))),
            (self.first, replace(self.second, fee=D(-1))),
            (self.first, replace(self.second, fee_asset="<b>")),
            (self.first, replace(self.second, trade_id="")),
        ):
            with self.subTest(bad=bad), self.assertRaises(TradingError):
                reconcile(self.profile, self.ticket, self.order, fills=bad)
            self.assertEqual(pending(self.profile), self.ticket)
            self.assertIn("1.08 USDT", history(self.profile))
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, self.second))
        other = replace(self.ticket, client_id=new_id())
        reserve(self.profile, other, self.entry.key)
        with self.assertRaises(TradingError):
            reconcile(
                self.profile,
                other,
                replace(self.order, order_id="ex2"),
                fills=(self.first, self.second),
            )
        self.assertEqual(outstanding(self.profile), (other,))

    def test_final_quote_survives_restart_and_missing_fields(self):
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(self.profile, self.ticket, self.order)
        no_quote = replace(self.order, quote=None)
        reconcile(self.profile, self.ticket, no_quote)
        for revised in (
            replace(self.order, quote=D("2.70")),
            replace(self.order, terminal=False),
            replace(self.order, order_id="wrong"),
        ):
            with self.assertRaises(TradingError):
                reconcile(self.profile, self.ticket, revised)
        with self.assertRaisesRegex(TradingError, "totals"):
            reconcile(
                self.profile,
                self.ticket,
                no_quote,
                fills=(self.first, replace(self.second, price=D(".54"), quote=D("1.62"))),
            )
        reconcile(self.profile, self.ticket, no_quote, fills=(self.first, self.second))
        self.assertIsNone(pending(self.profile))

    def test_budget_uses_limit_but_balances_use_actual_prices_and_fee_assets(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, self.second))
        with self.assertRaisesRegex(TradingError, "balances"):
            self.assess()
        updated = replace(BOOK, total_firo=D("104.998"), total_usdt=D("97.267"), usdt=D(97))
        risk = self.assess(updated)
        self.assertEqual(risk.used, D("2.80"))
        self.assertEqual(risk.equity(updated.bid), D("97.267") + D("104.998") * BOOK.bid)
        less = replace(LIMITS, daily_usdt=D("5.59"))
        with self.assertRaisesRegex(TradingError, "limit value"):
            self.assess(updated, less, (self.ticket,), commit=False)
        self.assess(updated, replace(less, daily_usdt=D("5.6")), (self.ticket,))
        self.assertEqual(self.assess(replace(updated, server_ms=EPOCH + DAY_MS)).used, 0)

    def test_late_fill_counts_toward_cap_and_foreign_fee_blocks_trading(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key)
        old = replace(self.first, time_ms=EPOCH - DAY_MS)
        reconcile(self.profile, self.ticket, Report("ex1", D(2), True, "CANCELED"), fills=(old,))
        updated = replace(BOOK, total_firo=D("101.998"), total_usdt=D("98.92"), usdt=D(98))
        self.assertEqual(self.assess(updated).used, D("1.12"))
        other = replace(self.ticket, client_id=new_id())
        reserve(self.profile, other, self.entry.key)
        foreign = replace(self.second, fee_asset="MX")
        reconcile(self.profile, other, Report("ex2", D(3), True, "CANCELED"), fills=(foreign,))
        with self.assertRaisesRegex(TradingError, "another asset"):
            self.assess(updated)
        self.assertIn("0.003 MX", history(self.profile))

    def test_confirmed_limits_persist_and_only_tighten_within_exchange_day(self):
        self.assertIn("UTC day", preview(MANUAL, BOOK, self.profile))
        self.assertIsNone(saved(self.profile))
        self.assertFalse(self.path.exists())
        self.assess()
        tight = Limits(D(10), D(110), D(15), D(7))
        self.assess(limits=tight)
        self.assertEqual(saved(self.profile), tight)
        for field in ("min_firo", "max_firo", "daily_usdt", "loss_usdt"):
            with self.subTest(field=field), self.assertRaisesRegex(TradingError, "tightened"):
                self.assess(limits=replace(tight, **{field: getattr(LIMITS, field)}))
        with self.assertRaisesRegex(TradingError, "backwards"):
            self.assess(replace(BOOK, server_ms=EPOCH - DAY_MS))
        self.assess(replace(BOOK, server_ms=EPOCH + DAY_MS))
        self.assertEqual(saved(self.profile), LIMITS)

    def test_loss_latches_on_preview_only_against_confirmed_threshold(self):
        self.assess()
        down = replace(BOOK, bid=BOOK.bid - D(".01"))
        with self.assertRaises(TradingError):
            self.assess(down, replace(LIMITS, loss_usdt=D(".8")), commit=False)
        self.assertEqual(saved(self.profile), LIMITS)
        self.assess()
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            self.assess(replace(BOOK, bid=BOOK.bid - D(".10")), commit=False)
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            self.assess()
        self.assess(replace(BOOK, server_ms=EPOCH + DAY_MS))

    def test_both_sides_reserve_independent_inventory_and_daily_limit(self):
        pair = replace(RANGE, venue="MEXC")
        tickets = pair.quotes(BOOK, {"buy": D(0), "sell": D(0)}, 0)
        for limit in (
            replace(LIMITS, max_firo=D("103.99")),
            replace(LIMITS, min_firo=D(96)),
            replace(LIMITS, daily_usdt=D("4.39")),
        ):
            with self.subTest(limit=limit), self.assertRaises(TradingError):
                self.assess(BOOK, limit, tickets, commit=False)
        self.assess(BOOK, replace(LIMITS, max_firo=D(104), min_firo=D("95.99")), tickets)
        with self.assertRaisesRegex(TradingError, "loss stop"):
            self.assess(
                BOOK, replace(saved(self.profile), loss_usdt=D(".01")), (self.ticket,), commit=False
            )

    def test_unknown_balances_and_manual_recovery_do_not_reset_risk(self):
        for invalid in ({"server_ms": None}, {"total_firo": None}, {"total_usdt": D(1)}):
            with self.assertRaises(TradingError):
                self.assess(replace(BOOK, **invalid))
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key)
        verify_closed(
            self.profile,
            self.entry.key,
            self.ticket,
            "CLOSED " + self.ticket.client_id,
            server_ms=EPOCH,
        )
        with self.assertRaisesRegex(TradingError, "Manual closure"):
            self.assess()
        self.assess(replace(BOOK, server_ms=EPOCH + DAY_MS))

    def test_manual_closure_stops_current_exchange_day_without_opening_balance(self):
        for previous in (None, LIMITS):
            with self.subTest(previous=previous), TemporaryDirectory() as temp:
                profile = Path(temp)
                if previous:
                    assess(profile, previous, BOOK, (), D(".002"), commit=True)
                reserve(profile, self.ticket, self.entry.key)
                verify_closed(
                    profile,
                    self.entry.key,
                    self.ticket,
                    "CLOSED " + self.ticket.client_id,
                    server_ms=EPOCH + DAY_MS,
                )
                self.assertEqual(saved(profile), previous)
                self.assertIsNone(pending(profile))
                with self.assertRaisesRegex(TradingError, "Manual closure"):
                    preview(MANUAL, replace(BOOK, server_ms=EPOCH + DAY_MS), profile)
                preview(MANUAL, replace(BOOK, server_ms=EPOCH + 2 * DAY_MS), profile)

    def test_preview_latches_saved_loss_before_limit_edit_or_range_rejection(self):
        for plan in (
            replace(MANUAL, limits=replace(LIMITS, loss_usdt=D(11))),
            replace(RANGE, venue="MEXC", limits=LIMITS),
        ):
            with self.subTest(plan=plan), TemporaryDirectory() as temp:
                profile = Path(temp)
                assess(profile, LIMITS, BOOK, (), D(".002"), commit=True)
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, replace(BOOK, bid=D(".44"), ask=D(".45")), profile)
                self.assertEqual(saved(profile), LIMITS)
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(MANUAL, BOOK, profile)

    def session(self, plan=MANUAL, **kw):
        return Session(self.profile, self.entry, plan, Event(), Mock(), **kw)

    def test_session_requires_limits_even_without_preview(self):
        with self.assertRaisesRegex(TradingError, "limits"):
            self.session(replace(MANUAL, limits=None)).run()
        self.client.preflight.assert_not_called()
        self.client.submit.assert_not_called()

    def test_recheck_both_resting_and_filled_bid_against_second_balance(self):
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, min_firo=D(95)))
        self.client.preflight.side_effect = [BOOK, replace(BOOK, total_firo=D(96), firo=D(96))] * 2
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        self.client.fills.side_effect = fills
        for done in (False, True):
            with self.subTest(filled=done):
                self.client.submit.side_effect = lambda t, done=done: report(
                    t, t.qty if done else 0, terminal=done
                )
                with self.assertRaisesRegex(TradingError, "balances"):
                    self.session(plan).run()
                self.client.submit.assert_called_once()
                self.assertEqual(self.client.submit.call_args.args[0].side, "buy")
                self.assertEqual(self.client.cancel.call_count, int(not done))
                self.assertIsNone(pending(self.profile))
                self.client.reset_mock()

    def test_racing_partial_before_ask_is_canceled_and_reconciled(self):
        plan = replace(RANGE, venue="MEXC", limits=LIMITS)
        self.client.preflight.side_effect = [
            BOOK,
            replace(BOOK, total_firo=D("100.5"), total_usdt=D("99.72775"), usdt=D(97)),
        ]
        self.client.submit.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, D(".5"), terminal=True)
        self.client.fills.side_effect = fills
        with self.assertRaisesRegex(TradingError, "balances changed"):
            self.session(plan).run()
        self.client.submit.assert_called_once()
        bid = self.client.submit.call_args.args[0]
        self.client.cancel.assert_called_once_with(bid)
        self.assertEqual(bid.side, "buy")
        self.assertIsNone(pending(self.profile))
        total = bid.price * D(".5")
        recovered = replace(BOOK, total_firo=D("100.5"), total_usdt=D(100) - total, usdt=D(99))
        self.assertEqual(self.assess(recovered).used, total)

    def test_no_resubmission_on_failure_between_final_status_and_ledger_write(self):
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        self.client.fills.side_effect = TimeoutError
        with self.assertRaisesRegex(TradingError, "Unresolved MEXC fills"):
            self.session().run()
        ticket = pending(self.profile)
        self.assertIsNotNone(ticket)
        self.client.fills.assert_called_once()
        with self.assertRaisesRegex(TradingError, "Resolve"):
            self.session().run()
        self.client.query.side_effect = self.client.submit.side_effect
        self.client.fills.side_effect = fills
        resolve(self.profile, self.entry, "MEXC", cancel=False)
        self.client.submit.assert_called_once()
        self.assertIsNone(pending(self.profile))
        with self.assertRaisesRegex(TradingError, "balances"):
            self.session().run()
        self.client.submit.assert_called_once()

    def test_active_stop_cancels_and_remains_latched_across_sessions(self):
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = report
        self.client.prices.return_value = (D(".44"), D(".45"))
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        with (
            patch.object(Session, "_wait", return_value=True),
            self.assertRaisesRegex(TradingError, "Daily loss stop"),
        ):
            self.session().run()
        self.client.cancel.assert_called_once()
        self.assertIsNone(pending(self.profile))
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            self.session().run()
        self.client.submit.assert_called_once()

    def test_cancel_both_before_new_history_requests_and_recover_each(self):
        plan = replace(RANGE, venue="MEXC", limits=LIMITS)
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, 1, terminal=True)
        self.client.fills.side_effect = lambda t, r: () if t.side == "buy" else fills(t, r)
        with (
            patch.object(Session, "_wait", return_value=False),
            self.assertRaisesRegex(TradingError, "Unresolved MEXC fills"),
        ):
            self.session(plan).run()
        events = [call[0] for call in self.client.method_calls if call[0] in ("cancel", "fills")]
        self.assertEqual(events, ["cancel", "cancel", "fills", "fills"])
        self.assertEqual([t.side for t in outstanding(self.profile)], ["buy"])
        self.client.query.side_effect = self.client.cancel.side_effect
        self.client.fills.side_effect = fills
        resolve(self.profile, self.entry, "MEXC", cancel=False)
        self.assertFalse(outstanding(self.profile))
        self.assertEqual(self.client.submit.call_count, 2)

    def test_session_expires_before_next_utc_day_even_with_long_duration(self):
        self.client.preflight.return_value = replace(BOOK, server_ms=EPOCH + DAY_MS - 500)
        self.client.submit.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        now = 0

        def advance(seconds):
            nonlocal now
            now += seconds
            return False

        session = self.session()
        with (
            patch.object(trading, "time") as clock,
            patch.object(session.stop, "wait", side_effect=advance),
        ):
            clock.monotonic.side_effect = lambda: now
            session.run()
        self.assertEqual(now, 0.5)
        self.client.cancel.assert_called_once()
        self.client.query.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_preflight_latency_cannot_extend_exchange_day(self):
        now = 0

        def delayed():
            nonlocal now
            now += 0.6
            return replace(BOOK, server_ms=EPOCH + DAY_MS - 400)

        self.client.preflight.side_effect = delayed
        with patch.object(trading, "time") as clock:
            clock.monotonic.side_effect = lambda: now
            self.session(preview_ms=EPOCH).run()
        self.client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))
        self.assertIsNone(saved(self.profile))

    def test_reprice_after_partial_latches_actual_loss_on_updated_position(self):
        plan = replace(MANUAL, limits=replace(LIMITS, loss_usdt=D(5), daily_usdt=D("2.8")))
        self.client.preflight.return_value = BOOK
        self.client.prices.side_effect = [(BOOK.bid, BOOK.ask), (D(".50"), D(".51"))]
        self.client.submit.side_effect = report
        self.client.query.side_effect = lambda t: report(t, 2)
        self.client.cancel.side_effect = lambda t: report(t, 2, terminal=True)
        self.client.fills.side_effect = fills
        session = self.session(plan)
        with (
            patch.object(Session, "_wait", return_value=True),
            self.assertRaisesRegex(TradingError, "Daily loss stop"),
        ):
            session.run()
        self.assertEqual(session.exposure.firo, D(102))
        self.assertEqual(session.exposure.usdt, D("98.88"))
        self.assertEqual(session.exposure.orders[0].qty, D(3))
        self.assertEqual(session.exposure.used, D("1.12"))
        self.client.cancel.assert_called_once()
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            self.assess(
                replace(BOOK, total_firo=D(102), usdt=D("98.88"), total_usdt=D("98.88")), plan.limits
            )

    def test_manual_partial_snapshot_and_terminal_report_do_not_duplicate(self):
        self.client.preflight.return_value = BOOK
        self.client.prices.return_value = BOOK.bid, BOOK.ask
        self.client.submit.side_effect = report
        self.client.query.side_effect = lambda t: report(t, 2)
        self.client.cancel.side_effect = lambda t: report(t, 2, terminal=True)
        self.client.fills.side_effect = fills
        polls = iter([True, True, False])

        def wait(_):
            if self.client.query.call_count:
                self.assertIn("1.12 USDT gross", history(self.profile))
            return next(polls)

        with patch.object(Session, "_wait", wait):
            self.session().run()
        self.assertEqual(self.client.fills.call_count, 2)
        self.assertIsNone(pending(self.profile))
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT count(*) FROM mexc_fills").fetchone()[0], 1)
