"""MEXC order recovery, exact fills and UTC limits using isolated journals."""

import sqlite3
import time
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
    BookRejected,
    Fill,
    Report,
    Ticket,
    TradingError,
    can_verify,
    history,
    new_id,
    outside_book,
    outstanding,
    pending,
    reconcile,
    reserve,
    verify_closed,
)
from firomm.live_limits import (
    DAY_MS,
    BalanceMismatch,
    Limits,
    assess,
    check_saved_stop,
    confirm_balances,
    saved,
    saved_day,
)
from firomm.model import EPOCH, TRADING_VENUES, Book
from firomm.trading import Session, preview, resolve
from firomm.vault import Entry
from tests.test_trading import BOOK, LIMITS, MANUAL, RANGE, fills, price_book, report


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
            with self.assertRaisesRegex(TradingError, "Known MEXC fills"):
                verify_closed(
                    self.profile,
                    self.entry.key,
                    self.ticket,
                    "CLOSED " + self.ticket.client_id,
                    server_ms=EPOCH,
                    sampled_at=time.monotonic(),
                )
            self.assertEqual(pending(self.profile), self.ticket)
        resolve(self.profile, self.entry, "MEXC", cancel=False)
        self.assertIsNone(pending(self.profile))
        self.client.submit.assert_not_called()
        self.client.cancel.assert_not_called()
        self.client.query.assert_called_once_with(self.ticket)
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

    def test_invalid_recorded_price_cannot_reduce_daily_turnover(self):
        limits = replace(LIMITS, daily_usdt=D(5))
        self.assess(limits=limits)
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, self.second))
        updated = replace(BOOK, total_firo=D("104.998"), total_usdt=D("97.267"), usdt=D(97))
        with self.assertRaisesRegex(TradingError, "limit value"):
            self.assess(updated, limits, (self.ticket,))
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE orders SET price='0.01'")
        with self.assertRaisesRegex(TradingError, "Invalid MEXC execution"):
            self.assess(updated, limits, (self.ticket,))

    def test_damaged_execution_cannot_latch_a_false_daily_stop(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, self.second))
        for change in (
            "UPDATE mexc_fills SET quote='40' WHERE trade_id='a'",
            "UPDATE orders SET quote='7'",
            "UPDATE orders SET venue='NonKYC'",
            "DELETE FROM orders",
            "DELETE FROM mexc_fills WHERE trade_id='b'",
        ):
            with self.subTest(change=change), TemporaryDirectory() as folder:
                copy = Path(folder) / self.path.name
                copy.write_bytes(self.path.read_bytes())
                with closing(sqlite3.connect(copy)) as db, db:
                    db.execute(change)
                with self.assertRaises(TradingError) as error:
                    check_saved_stop(copy.parent, BOOK, venue="MEXC")
                self.assertNotIn("Daily loss stop", str(error.exception))
                with closing(sqlite3.connect(copy)) as db:
                    self.assertEqual(db.execute("SELECT stopped FROM mexc_days").fetchone(), (0,))

    def test_legacy_quantity_only_closure_still_requires_a_valid_order(self):
        reserve(self.profile, self.ticket, self.entry.key)
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("UPDATE orders SET terminal=1, status='Filled', filled='6'")
        with self.assertRaisesRegex(TradingError, "Invalid real order state"):
            self.assess()
        self.assertIsNone(saved(self.profile))

    def test_missing_whole_settlements_cannot_reset_turnover_on_a_flat_round_trip(self):
        limits = replace(LIMITS, daily_usdt=D("5.50"))
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue), TemporaryDirectory() as folder:
                profile = Path(folder)
                assess(profile, limits, BOOK, (), BOOK.fee, venue=venue, commit=True)
                for side in ("buy", "sell"):
                    ticket = Ticket(venue, side, D(".55"), D(5), new_id())
                    reserve(profile, ticket, self.entry.key)
                    closed = report(ticket, ticket.qty, terminal=True)
                    reconcile(profile, ticket, closed, fills=fills(ticket, closed))
                order = replace(ticket, client_id=new_id())
                with self.assertRaisesRegex(TradingError, "limit value"):
                    assess(profile, limits, BOOK, (order,), BOOK.fee, venue=venue)
                table = venue.lower() + "_fills"
                for change in (f"DELETE FROM {table}", f"DROP TABLE {table}"):
                    with closing(sqlite3.connect(profile / self.path.name)) as db, db:
                        db.execute(change)
                    with self.assertRaisesRegex(TradingError, "Incomplete settled order"):
                        assess(profile, limits, BOOK, (order,), BOOK.fee, venue=venue, commit=True)
                    tomorrow = replace(BOOK, server_ms=EPOCH + DAY_MS)
                    with self.assertRaisesRegex(TradingError, "Incomplete settled order"):
                        assess(profile, limits, tomorrow, (), BOOK.fee, venue=venue)

    def test_lost_single_sale_cannot_latch_a_false_stop_or_block_another_venue(self):
        self.assess()
        sale = Ticket("MEXC", "sell", D(".55"), D(10), new_id())
        reserve(self.profile, sale, self.entry.key)
        closed = report(sale, sale.qty, terminal=True)
        reconcile(self.profile, sale, closed, fills=fills(sale, closed))
        # The actual mark is down 9.44 USDT. Ignoring the sale gives a loss of 10.49.
        mark = replace(
            BOOK,
            bid=D(".445"),
            ask=D(".446"),
            firo=D(90),
            total_firo=D(90),
            usdt=D("105.5"),
            total_usdt=D("105.5"),
        )
        check_saved_stop(self.profile, mark, venue="MEXC")
        with closing(sqlite3.connect(self.path)) as db, db:
            db.execute("DELETE FROM mexc_fills")
        with self.assertRaisesRegex(TradingError, "Incomplete settled order"):
            check_saved_stop(self.profile, mark, venue="MEXC")
        with closing(sqlite3.connect(self.path)) as db:
            self.assertEqual(db.execute("SELECT stopped FROM mexc_days").fetchone(), (0,))
        self.assertEqual(assess(self.profile, LIMITS, BOOK, (), BOOK.fee, venue="NonKYC").used, 0)

    def test_unusable_fill_times_cannot_clear_the_order_or_advance_the_day(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key, server_ms=EPOCH)
        reconcile(self.profile, self.ticket, self.order)
        for stamp in ((EPOCH + DAY_MS) // 1000, EPOCH - DAY_MS, EPOCH - 2_001):
            with self.subTest(stamp=stamp):
                with self.assertRaisesRegex(TradingError, "execution|predates"):
                    reconcile(
                        self.profile,
                        self.ticket,
                        self.order,
                        fills=(self.first, replace(self.second, time_ms=stamp)),
                    )
                self.assertEqual(pending(self.profile), self.ticket)
        # Corrected venue data can still settle an order after a restart.
        recent = replace(self.first, time_ms=EPOCH - 2_000)
        reconcile(self.profile, self.ticket, self.order, fills=(recent, self.second))
        self.assertIsNone(pending(self.profile))

    def test_rollover_revalidates_stored_times_even_if_balances_match(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key, server_ms=EPOCH)
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, self.second))
        tomorrow = replace(
            BOOK, total_firo=D("104.998"), total_usdt=D("97.267"), usdt=D(97), server_ms=EPOCH + DAY_MS
        )
        with closing(sqlite3.connect(self.path)) as db:
            for bad in (EPOCH - DAY_MS, (EPOCH + DAY_MS) // 1000):
                with db:
                    db.execute("UPDATE mexc_fills SET time_ms=? WHERE trade_id='b'", (bad,))
                with self.assertRaisesRegex(TradingError, "execution|predates"):
                    self.assess(tomorrow)
                self.assertEqual(db.execute("SELECT count(*) FROM mexc_days").fetchone(), (1,))

    def test_one_order_spanning_midnight_counts_only_todays_fills_after_rollover(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key, server_ms=EPOCH)
        tomorrow = replace(self.second, time_ms=self.second.time_ms + DAY_MS)
        reconcile(self.profile, self.ticket, self.order, fills=(self.first, tomorrow))
        updated = replace(
            BOOK,
            total_firo=D("104.998"),
            total_usdt=D("97.267"),
            usdt=D(97),
            server_ms=tomorrow.time_ms,
        )
        for _ in range(2):
            risk = self.assess(updated)
            self.assertEqual(risk.used, self.ticket.price * tomorrow.qty)
            self.assertEqual(risk.firo, updated.total_firo)
            self.assertEqual(risk.usdt, updated.total_usdt)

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

    def test_saved_limits_come_with_the_exchange_day_they_belong_to(self):
        self.assertEqual(saved_day(self.profile), (None, None))
        self.assess(replace(BOOK, server_ms=EPOCH + DAY_MS + 5))
        self.assertEqual(saved_day(self.profile), (LIMITS, EPOCH // DAY_MS + 1))

    def test_loss_latches_without_commit_only_against_confirmed_threshold(self):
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

    def test_missing_balance_rejects_preview_without_hiding_a_saved_loss(self):
        for venue in ("MEXC", "NonKYC"):
            for asset in ("total_firo", "total_usdt"):
                with self.subTest(venue=venue, asset=asset), TemporaryDirectory() as tmp:
                    profile = Path(tmp)
                    plan = replace(MANUAL, venue=venue)
                    assess(profile, LIMITS, BOOK, (), BOOK.fee, venue=venue, commit=True)
                    missing = replace(BOOK, **{asset: None})
                    with self.assertRaisesRegex(TradingError, "Need total"):
                        preview(plan, missing, profile)
                    preview(plan, BOOK, profile)
                    low = replace(missing, bid=D(".4"), ask=D(".41"))
                    with self.assertRaisesRegex(TradingError, "Daily loss stop: at a bid of 0.4 USDT"):
                        preview(plan, low, profile)
                    # A preview saves nothing, so the day is open once the bid is back.
                    preview(plan, BOOK, profile)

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
            sampled_at=time.monotonic(),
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
                    sampled_at=time.monotonic(),
                )
                self.assertEqual(saved(profile), previous)
                self.assertIsNone(pending(profile))
                with self.assertRaisesRegex(TradingError, "Manual closure"):
                    preview(MANUAL, replace(BOOK, server_ms=EPOCH + DAY_MS), profile)
                later = replace(BOOK, server_ms=EPOCH + 2 * DAY_MS)
                preview(MANUAL, later, profile)
                transfer = replace(later, total_firo=D(103))
                if previous:
                    with self.assertRaises(BalanceMismatch) as caught:
                        preview(MANUAL, transfer, profile)
                    self.assertEqual(caught.exception.closed_ids, (self.ticket.client_id,))
                    fresh = replace(transfer, server_ms=transfer.server_ms + 12_000)
                    confirm_balances(profile, transfer, fresh)
                    with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db:
                        row = db.execute("SELECT external_ids FROM mexc_balances").fetchone()
                    self.assertIsNone(row[0])
                preview(MANUAL, transfer, profile)

    def test_preview_at_the_stop_refuses_without_locking_the_day_and_a_session_then_locks_it(self):
        dip = replace(BOOK, bid=D(".44"), ask=D(".45"))
        saved = (
            "today's loss stop allows, so no order can be placed now. Check again if the price "
            "recovers. Only a running session blocks trading until midnight UTC."
        )
        own = (
            "the loss stop entered for this preview allows. It is tighter than the one saved today. "
            "No order can be placed with it now."
        )
        for plan, book, stop in (
            # The saved stop comes before the refusal of a looser limit or of the range.
            (replace(MANUAL, limits=replace(LIMITS, loss_usdt=D(11))), dip, saved),
            (replace(RANGE, venue="MEXC", limits=LIMITS), dip, saved),
            # Only the tighter stop of this preview is met, and that one was never saved.
            (
                replace(MANUAL, limits=replace(LIMITS, loss_usdt=D(9))),
                replace(BOOK, bid=D(".455"), ask=D(".46")),
                own,
            ),
        ):
            with self.subTest(plan=plan), TemporaryDirectory() as temp:
                self.profile = Path(temp)
                journal = self.profile / self.path.name
                self.assess()
                before = journal.read_bytes()
                with self.assertRaises(TradingError) as refused:
                    preview(plan, book, self.profile)
                self.assertEqual(
                    str(refused.exception),
                    f"Daily loss stop: at a bid of {book.bid} USDT the account is worth no more than "
                    + stop,
                )
                self.assertEqual(journal.read_bytes(), before)
                preview(MANUAL, BOOK, self.profile)
                # The first account check of a confirmed session locks the day before any order.
                self.client.preflight.return_value = dip
                with self.assertRaisesRegex(TradingError, "wait until the next UTC day"):
                    self.session().run()
                self.client.submit.assert_not_called()
                with self.assertRaisesRegex(TradingError, "wait until the next UTC day"):
                    preview(MANUAL, BOOK, self.profile)

    def test_preview_leaves_a_deferred_bid_for_the_next_session_to_latch(self):
        def day():
            with closing(sqlite3.connect(self.path)) as db:
                return db.execute("SELECT pending_bid, stopped FROM mexc_days").fetchone()

        risk = self.assess()
        # A bid that is no loss at settled holdings. Only a session may clear it.
        risk.defer_mark(self.profile, D(".5"))
        preview(MANUAL, BOOK, self.profile)
        self.assertEqual(day(), ("0.5", 0))
        # A session's own check passes at that bid and clears it.
        self.assess(commit=False)
        self.assertEqual(day(), (None, 0))
        # The totals seen with this bid hid a loss that the settled holdings show.
        risk.defer_mark(self.profile, D(".44"), (D(100), D(110)))
        # The saved bid stays for the day. Below it, at it and above it the refusal names it.
        lower = replace(BOOK, bid=D(".43"), ask=D(".44"))
        for book in (lower, replace(BOOK, bid=D(".44"), ask=D(".45")), BOOK):
            with self.assertRaisesRegex(
                TradingError,
                "a session saved a bid of 0.44 USDT before its orders were settled. "
                "At that bid .* no order can be placed until the next UTC day",
            ):
                preview(MANUAL, book, self.profile)
        self.assertEqual(day(), ("0.44", 0))
        # The bid is back, yet the next session still meets the saved one before any order.
        self.client.preflight.return_value = BOOK
        with self.assertRaisesRegex(TradingError, "wait until the next UTC day"):
            self.session().run()
        self.client.submit.assert_not_called()
        self.assertEqual(day()[1], 1)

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

    def test_fully_filled_bid_is_marked_even_if_second_balances_lag(self):
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, loss_usdt=D("1.102")))
        weak = replace(BOOK, bid=D(".5389"), ask=D(".5455"))
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        self.client.fills.side_effect = fills
        for result in (weak, BookRejected("No external ask", weak.bid)):
            with self.subTest(result=result), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.preflight.side_effect = [BOOK, result]
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    self.session(plan).run()
                self.assertIsNone(pending(self.profile))
                self.client.cancel.assert_not_called()
                rebound = replace(BOOK, total_firo=D(104), usdt=D("97.822"), total_usdt=D("97.822"))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, rebound, self.profile)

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

    def test_balance_race_marks_settled_fills_even_after_recovery_and_price_rebound(self):
        # At .5389 the prior position loses 1.10. The half FIRO bid fill
        # at .5445 takes the loss to 1.1028, just through the saved stop.
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, loss_usdt=D("1.102")))
        settled = replace(
            BOOK, firo=D("100.5"), total_firo=D("100.5"), usdt=D("99.72775"), total_usdt=D("99.72775")
        )
        weak = replace(settled, bid=D(".5389"), ask=D(".5455"))
        self.client.submit.side_effect = report
        self.client.query.side_effect = report
        self.client.cancel.side_effect = lambda t: report(
            t, D(".5") if t.side == "buy" else 0, terminal=True
        )
        for resting, delay in ((False, False), (True, False), (False, True)):
            with self.subTest(resting=resting, delay=delay), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.reset_mock()
                self.client.preflight.side_effect = [BOOK, BOOK, weak] if resting else [BOOK, weak]
                self.client.fills.side_effect = TimeoutError if delay else fills
                error = "Unresolved MEXC fills" if delay else "Daily loss"
                with (
                    patch.object(Session, "_wait", return_value=True),
                    self.assertRaisesRegex(TradingError, error),
                ):
                    self.session(plan).run()
                self.assertEqual(self.client.submit.call_count, 2 if resting else 1)
                self.assertEqual(self.client.cancel.call_count, 2 if resting else 1)
                if delay:
                    self.assertFalse(can_verify(self.profile, pending(self.profile)))
                    self.client.fills.side_effect = fills
                    resolve(self.profile, self.entry, "MEXC", cancel=False)
                self.assertIsNone(pending(self.profile))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, settled, self.profile)
                preview(plan, replace(settled, server_ms=EPOCH + DAY_MS), self.profile)

    def test_sale_during_cancellation_cannot_erase_a_measured_loss(self):
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, loss_usdt=D("1.102")))
        # The account already reflects half a FIRO bought at .5445. At .5389
        # the loss is 1.1028. A later half FIRO sale at .5555 reduces it to 1.0945.
        weak = replace(
            BOOK,
            bid=D(".5389"),
            ask=D(".5455"),
            total_firo=D("100.5"),
            usdt=D(97),
            total_usdt=D("99.72775"),
        )
        rejected = BookRejected("No external ask", weak.bid)
        rejected.totals = weak.total_firo, weak.total_usdt
        self.client.submit.side_effect = self.client.query.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, D(".5"), terminal=True)
        self.client.fills.side_effect = fills
        for result in (weak, rejected):
            with self.subTest(result=result), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.reset_mock()
                self.client.preflight.side_effect = [BOOK, BOOK, result]
                with (
                    patch.object(Session, "_wait", return_value=True),
                    self.assertRaisesRegex(TradingError, "Daily loss"),
                ):
                    self.session(plan).run()
                self.assertEqual(self.client.cancel.call_count, 2)
                self.assertIsNone(pending(self.profile))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, replace(BOOK, total_usdt=D("100.0055")), self.profile)

    def test_working_order_risk_latches_only_if_cancellation_confirms_loss(self):
        # Both reads still show the original position. A .5 FIRO fill raises
        # the loss from 1.10 to 1.1028, but an unfilled cancellation must not stop the day.
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, loss_usdt=D("1.102")))
        weak = replace(BOOK, bid=D(".5389"), ask=D(".5455"))
        self.client.submit.side_effect = report
        self.client.fills.side_effect = fills
        for qty in (D(0), D(".5")):
            with self.subTest(qty=qty), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.reset_mock()
                self.client.preflight.side_effect = [BOOK, weak]
                self.client.cancel.side_effect = lambda t, qty=qty: report(t, qty, terminal=True)
                error = "Daily loss" if qty else "Working orders"
                with self.assertRaisesRegex(TradingError, error):
                    self.session(plan).run()
                self.client.submit.assert_called_once()
                self.client.cancel.assert_called_once()
                self.assertIsNone(pending(self.profile))
                if qty:
                    settled = replace(BOOK, total_firo=D("100.5"), usdt=D(99), total_usdt=D("99.72775"))
                    with self.assertRaisesRegex(TradingError, "Daily loss"):
                        preview(plan, settled, self.profile)
                else:
                    preview(plan, BOOK, self.profile)

    def test_rejected_book_marks_racing_fill_at_settlement_or_recovery(self):
        plan = replace(RANGE, venue="MEXC", limits=replace(LIMITS, loss_usdt=D(11)))
        settled = replace(BOOK, total_firo=D("100.5"), usdt=D(99), total_usdt=D("99.72775"))

        def snapshot(allow=None, bounds=None):
            if not allow:
                return BOOK
            # Only our remaining size sits above the external bid. Stripping
            # it rejects the midpoint and exposes a 10.99 loss before fills,
            # 11.04225 once the half FIRO purchase is included.
            bids = ((allow.price, allow.qty - D(".5")), (D(".44"), D(100)))
            book = Book("MEXC", bids, ((D(".55"), D(100)),), EPOCH)
            outside_book(book, (allow,), bounds)
            self.fail("Expected range refusal")

        self.client.preflight.side_effect = snapshot
        self.client.submit.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, D(".5"), terminal=True)
        for delay in (False, True):
            with self.subTest(delay=delay), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.reset_mock()
                self.client.fills.side_effect = TimeoutError if delay else fills
                error = "Unresolved MEXC fills" if delay else "Daily loss"
                with self.assertRaisesRegex(TradingError, error):
                    self.session(plan).run()
                self.client.submit.assert_called_once()
                self.client.cancel.assert_called_once()
                if delay:
                    self.client.fills.side_effect = fills
                    resolve(self.profile, self.entry, "MEXC", cancel=False)
                self.assertIsNone(pending(self.profile))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, settled, self.profile)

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
        self.client.query.side_effect = report
        self.client.prices.return_value = price_book(".44", ".45")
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
        self.client.prices.side_effect = [price_book(), price_book(".50", ".51")]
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

    def test_outside_range_latches_external_bid_on_both_checks(self):
        plan = replace(RANGE, venue="MEXC", limits=LIMITS)
        self.client.submit.side_effect = self.client.query.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)

        def cross(active, bounds, *, own_ask_only=False):
            bid = (active[0].price, active[0].qty)
            asks = ((D(".55"), D(100)),)
            if len(active) == 2:
                asks = ((active[1].price, active[1].qty),)
                if not own_ask_only:
                    asks += ((D(".56"), D(100)),)
            outside_book(Book("MEXC", (bid, (D(".44"), D(100))), asks, EPOCH), active, bounds)
            self.fail("Expected range refusal")

        for first, missing in ((True, False), (False, False), (False, True)):
            with self.subTest(second_preflight=first, missing_ask=missing), TemporaryDirectory() as td:
                profile = Path(td)

                def snapshot(allow=None, bounds=None, resting=(), first=first, missing=missing):
                    if resting:
                        return cross(resting, bounds, own_ask_only=missing)
                    return cross((allow,), bounds) if allow and first else BOOK

                self.client.preflight.side_effect = snapshot
                with (
                    patch.object(Session, "_wait", return_value=True),
                    self.assertRaisesRegex(TradingError, "Daily loss"),
                ):
                    Session(profile, self.entry, plan, Event(), Mock()).run()
                self.assertEqual(self.client.cancel.call_count, 1 if first else 2)
                self.assertIsNone(pending(profile))
                with self.assertRaisesRegex(TradingError, "Daily loss"):
                    preview(plan, BOOK, profile)
                self.client.reset_mock()

    def test_partial_at_submission_is_in_first_loss_mark(self):
        for side, price, bid, stop, breached in (
            ("buy", ".54", ".50", 5, True),
            ("sell", ".56", ".4495", 10, False),
        ):
            with self.subTest(side=side), TemporaryDirectory() as td:
                profile = Path(td)
                plan = replace(
                    MANUAL,
                    mode="Limit " + side,
                    limit=D(price),
                    limits=replace(LIMITS, loss_usdt=D(stop)),
                )
                self.client.preflight.return_value = BOOK
                self.client.submit.side_effect = self.client.query.side_effect = lambda t: report(t, 2)
                self.client.cancel.side_effect = lambda t: report(t, 2, terminal=True)
                self.client.fills.side_effect = fills
                self.client.prices.return_value = price_book(bid, ".56")
                session = Session(profile, self.entry, plan, Event(), Mock())
                with patch.object(Session, "_wait", side_effect=[True, False]):
                    if breached:
                        with self.assertRaisesRegex(TradingError, "Daily loss"):
                            session.run()
                        with self.assertRaisesRegex(TradingError, "Daily loss"):
                            preview(plan, BOOK, profile)
                    else:
                        session.run()
                        latest = replace(
                            BOOK, firo=D(98), total_firo=D(98), usdt=D("101.12"), total_usdt=D("101.12")
                        )
                        preview(plan, latest, profile)
                self.assertIsNone(pending(profile))

    def test_completed_ask_retires_bid_before_settlement_and_loss_mark(self):
        plan = replace(RANGE, venue="MEXC", limits=LIMITS)
        self.client.preflight.return_value = BOOK
        self.client.fills.side_effect = fills
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        # Marking 100 FIRO at .4498 would stop the day. The 4 FIRO sale at
        # .5555 prevents that loss once the bid is confirmed canceled.
        self.client.prices.return_value = price_book(".4498", ".56")

        def completed_ask(t):
            return report(t, t.qty, terminal=True) if t.side == "sell" else report(t)

        for immediate in (True, False):
            with self.subTest(immediate=immediate), TemporaryDirectory() as td:
                profile = Path(td)
                self.client.reset_mock()
                self.client.submit.side_effect = completed_ask if immediate else report
                self.client.query.side_effect = completed_ask
                session = Session(profile, self.entry, plan, Event(), Mock())
                waits = [False] if immediate else [True, False]
                with patch.object(Session, "_wait", side_effect=waits):
                    session.run()
                self.client.prices.assert_called_once_with(rules=BOOK.rules)
                remaining = self.client.cancel.call_args.args[0]
                self.assertEqual(remaining.side, "buy")
                self.assertEqual(session.exposure.orders, ())
                self.assertEqual(
                    [call[0] for call in self.client.method_calls][-3:], ["cancel", "fills", "prices"]
                )
                self.assertEqual(session.exposure.firo, D(96))
                self.assertEqual(session.exposure.usdt, D("102.222"))
                self.client.fills.assert_called_once()
                self.client.cancel.assert_called_once_with(remaining)
                self.assertIsNone(pending(profile))
                latest = replace(
                    BOOK, firo=D(96), total_firo=D(96), usdt=D("102.222"), total_usdt=D("102.222")
                )
                preview(plan, latest, profile)

    def test_resting_depth_uses_remainder_not_original_ticket(self):
        plan = replace(MANUAL, limit=D(".54"), limits=replace(LIMITS, loss_usdt=D(5)))
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = report
        self.client.query.side_effect = lambda t: report(t, 4)
        self.client.fills.side_effect = fills
        self.client.cancel.side_effect = lambda t: report(t, 4, terminal=True)
        book = Book("MEXC", ((D(".54"), D(3)), (D(".48"), D(100))), ((D(".56"), D(100)),), EPOCH)

        def mark(active, bounds):
            visible = outside_book(book, active, bounds)
            self.assertEqual(visible.bids[0], (D(".54"), D(2)))
            return visible

        self.client.prices.side_effect = mark
        with patch.object(Session, "_wait", side_effect=[True, True, False]):
            self.session(plan).run()
        self.assertEqual(self.client.prices.call_count, 2)
        self.assertEqual(self.client.cancel.call_args.args[0].qty, 5)
        self.assertIsNone(pending(self.profile))

    def test_overnight_fill_must_be_in_balances_before_new_day(self):
        limits = replace(LIMITS, max_firo=D(105))
        self.assess(limits=limits)
        reserve(self.profile, self.ticket, self.entry.key)
        day = EPOCH + DAY_MS
        late = replace(self.order, quote=D("2.80"))
        trade = replace(fills(self.ticket, late)[0], time_ms=day + 1000)
        reconcile(self.profile, self.ticket, late, fills=(trade,))
        stale = replace(BOOK, server_ms=day + 4000)
        newer = replace(stale, server_ms=day + 16000)
        plan = replace(MANUAL, limits=limits)
        with self.assertRaisesRegex(TradingError, "balances differ"):
            preview(plan, stale, self.profile)
        with self.assertRaisesRegex(TradingError, "balances differ"):
            confirm_balances(self.profile, stale, newer)
        self.client.preflight.return_value = newer
        with self.assertRaisesRegex(TradingError, "balances differ"):
            self.session(plan).run()
        self.client.submit.assert_not_called()
        current = replace(newer, total_firo=D(105), total_usdt=D("97.20"), usdt=D("97.20"))
        with self.assertRaisesRegex(TradingError, "inventory"):
            preview(plan, current, self.profile)
        self.assertEqual(self.assess(current, limits).used, D("2.80"))

    def test_explicit_transfer_confirmation_cannot_reset_a_started_day(self):
        self.assess()
        changed = replace(BOOK, total_firo=D(102))
        with self.assertRaisesRegex(TradingError, "current MEXC day"):
            confirm_balances(self.profile, changed, replace(changed, server_ms=EPOCH + 12_000))
        day = replace(changed, server_ms=EPOCH + DAY_MS)
        with self.assertRaises(BalanceMismatch):
            self.assess(day, commit=False)
        for invalid in (
            day,
            replace(day, server_ms=EPOCH + 2 * DAY_MS),
            replace(day, server_ms=day.server_ms + 12000, total_firo=D(101)),
        ):
            with self.assertRaisesRegex(TradingError, "changed"):
                confirm_balances(self.profile, day, invalid)
        later = replace(day, server_ms=day.server_ms + 12000)
        reserve(self.profile, self.ticket, self.entry.key)
        with self.assertRaisesRegex(TradingError, "pending"):
            confirm_balances(self.profile, day, later)
        reconcile(self.profile, self.ticket, Report("ex1", D(0), True, "CANCELED"))
        confirm_balances(self.profile, day, later)
        with self.assertRaisesRegex(TradingError, "balances differ"):
            self.assess(replace(later, total_firo=D(109)))
        self.assertEqual(self.assess(later).firo, D(102))

    def test_external_balances_are_bound_to_the_reviewed_manual_closures(self):
        self.assess()
        sell = Ticket("MEXC", "sell", D(".60"), D(2), new_id())
        other = replace(self.ticket, venue="Biconomy", client_id=new_id())
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(self.profile, self.ticket, Report("ex1", D(0), False, "New"))
        reserve(self.profile, sell, self.entry.key, allow=self.ticket)
        for ticket in (self.ticket, sell, other):
            if ticket == other:
                reserve(self.profile, other, self.entry.key)
            verify_closed(
                self.profile,
                self.entry.key,
                ticket,
                "CLOSED " + ticket.client_id,
                server_ms=EPOCH,
                sampled_at=time.monotonic(),
            )
        ids = (self.ticket.client_id, sell.client_id)
        changed = replace(BOOK, total_firo=D(102), total_usdt=D("98.9"), usdt=D("98.9"))
        with self.assertRaisesRegex(TradingError, "current MEXC day"):
            confirm_balances(
                self.profile, changed, replace(changed, server_ms=EPOCH + 12_000), external_ids=ids
            )
        day = replace(changed, server_ms=EPOCH + DAY_MS)
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, day, self.profile)
        self.assertEqual(caught.exception.closed_ids, ids)
        with self.assertRaisesRegex(TradingError, "balances or day changed"):
            confirm_balances(self.profile, day, replace(fresh, total_firo=D(103)), external_ids=ids)
        for wrong in (ids[:1], (*ids, other.client_id)):
            with self.assertRaisesRegex(TradingError, "tickets changed"):
                confirm_balances(self.profile, day, fresh, external_ids=wrong)
        confirm_balances(self.profile, day, fresh, external_ids=ids)
        with closing(sqlite3.connect(self.path)) as db:
            row = db.execute("SELECT base,cash,external_ids FROM mexc_balances").fetchone()
        self.assertEqual(row, ("102", "98.9", ",".join(ids)))
        self.assertEqual(self.assess(fresh).used, 0)
        # A later, unrelated change cannot reuse these tickets.
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, replace(BOOK, server_ms=EPOCH + 2 * DAY_MS), self.profile)
        self.assertFalse(caught.exception.closed_ids)

    def test_unfilled_manual_closure_still_allows_a_verified_transfer_on_upgrade(self):
        self.assess()
        reserve(self.profile, self.ticket, self.entry.key)
        verify_closed(
            self.profile,
            self.entry.key,
            self.ticket,
            "CLOSED " + self.ticket.client_id,
            server_ms=EPOCH,
            sampled_at=time.monotonic(),
        )
        with closing(sqlite3.connect(self.path)) as db:
            db.execute("ALTER TABLE orders DROP COLUMN closed_day")
            db.execute("""CREATE TABLE mexc_balances (
                day INTEGER PRIMARY KEY, base TEXT NOT NULL, cash TEXT NOT NULL, after_fill INTEGER NOT NULL
            )""")
        day = replace(BOOK, server_ms=EPOCH + DAY_MS, total_firo=D(103))
        with self.assertRaises(BalanceMismatch) as caught:
            preview(MANUAL, day, self.profile)
        self.assertFalse(caught.exception.closed_ids)
        fresh = replace(day, server_ms=day.server_ms + 12_000)
        confirm_balances(self.profile, day, fresh)
        with closing(sqlite3.connect(self.path)) as db:
            self.assertIsNone(db.execute("SELECT external_ids FROM mexc_balances").fetchone()[0])
        self.assertEqual(self.assess(fresh).firo, 103)

    def test_untradable_paced_order_does_not_lock_policy(self):
        plan = replace(
            MANUAL, mode="Buyback", minutes=60, clip=D(5), participation=D(10), limit=D(".54")
        )
        self.client.preflight.return_value = BOOK
        for limits in (replace(LIMITS, daily_usdt=D(".5")), replace(LIMITS, max_firo=D(101))):
            impossible = replace(plan, limits=limits)
            with self.assertRaises(TradingError):
                preview(impossible, BOOK, self.profile)
            with self.assertRaises(TradingError):
                self.session(impossible).run()
            self.assertIsNone(saved(self.profile))
        self.client.submit.assert_not_called()
        # The entire clip need not fit today as long as a valid smaller slice can.
        self.assertIn(
            "Waiting",
            preview(replace(plan, limits=replace(LIMITS, daily_usdt=D("1.10"))), BOOK, self.profile),
        )

    def test_paced_order_can_jump_past_minimum_without_locking_unusable_cap(self):
        plan = replace(
            MANUAL,
            mode="Buyback",
            minutes=5,
            clip=D(5),
            participation=D(10),
            limit=D(".54"),
            limits=replace(LIMITS, daily_usdt=D("1.01")),
        )
        # The minimum fits, but the first scheduled slice is 2 FIRO at t=84.
        self.client.preflight.return_value = BOOK
        self.assertIn("Waiting", preview(plan, BOOK, self.profile))
        with patch.object(trading, "time") as clock:
            clock.monotonic.return_value = 0
            session = self.session(plan)

            def advance():
                clock.monotonic.return_value += trading.INTERVAL
                return True

            with (
                patch.object(session, "_wait", side_effect=advance),
                self.assertRaisesRegex(TradingError, "Daily MEXC limit"),
            ):
                session.run()
            self.assertEqual(clock.monotonic.return_value, 84)
        self.client.submit.assert_not_called()
        self.assertIsNone(saved(self.profile))

    def test_unconfirmed_cancel_takes_priority_over_missing_history(self):
        plan = replace(RANGE, venue="MEXC", limits=LIMITS)
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = report

        def cancel(t):
            if t.side == "sell":
                raise TimeoutError
            return report(t, 1, terminal=True)

        self.client.cancel.side_effect = cancel
        self.client.fills.side_effect = TimeoutError
        with (
            patch.object(Session, "_wait", return_value=False),
            patch.object(trading, "_pause"),
            self.assertRaisesRegex(TradingError, "may still be live.*fills"),
        ):
            self.session(plan).run()
        self.assertEqual(pending(self.profile).side, "sell")
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        self.client.fills.side_effect = fills
        resolve(self.profile, self.entry, "MEXC", cancel=True)
        # Both sides once, eight retries of the ask in cleanup, then the manual cancellation.
        self.assertEqual(self.client.cancel.call_count, 11)
        self.assertEqual(self.client.cancel.call_args.args[0].side, "sell")
        self.client.query.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_manual_partial_snapshot_and_terminal_report_do_not_duplicate(self):
        self.client.preflight.return_value = BOOK
        self.client.prices.return_value = price_book()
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
