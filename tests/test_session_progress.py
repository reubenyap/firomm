"""Dashboard snapshots use the existing signed checks and journal, never another feed."""

import unittest
from dataclasses import FrozenInstanceError, replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from firomm import live_limits, trading
from firomm.execution import BookRejected, TradingError, outstanding
from firomm.vault import Entry
from tests.test_trading import BOOK, MANUAL, RANGE, fills, price_book, report


class SessionProgressTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("fixture-key", "fixture-secret")
        self.stop = Event()
        self.updates = []
        self.messages = []
        self.now = 10
        self.enterContext(patch.object(trading, "time")).monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.client = Mock()
        self.enterContext(patch.dict(trading.CLIENTS, {"MEXC": lambda *args: self.client}, clear=True))
        self.client.preflight.return_value = BOOK
        self.client.submit.side_effect = self.client.query.side_effect = report
        self.client.fills.side_effect = fills
        self.client.prices.return_value = price_book()
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)

    def wait(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def run_plan(self, plan, update=None):
        return trading.Session(
            self.profile,
            self.entry,
            plan,
            self.stop,
            self.messages.append,
            on_update=update or self.updates.append,
        ).run()

    def test_preview_details_and_text_share_one_assessment_without_reservations(self):
        with patch.object(live_limits, "assess", wraps=live_limits.assess) as assess:
            text, pair, risk = trading.preview_details(RANGE, BOOK, self.profile)
            assess.assert_called_once()
        self.assertEqual(text, trading.preview(RANGE, BOOK, self.profile))
        self.assertEqual(risk.orders, pair)
        self.assertEqual(tuple(t.side for t in pair), RANGE.sides)
        for t in pair:
            self.assertIn(f"{t.side} {t.qty:f} at {t.price:f}", text)
        self.assertFalse(list(self.profile.iterdir()))

    def test_progress_includes_partials_once_and_keeps_original_reservation_until_closed(self):
        self.client.query.side_effect = lambda t: report(t, 1)
        self.client.cancel.side_effect = lambda t: report(t, 1, terminal=True)
        self.run_plan(MANUAL)
        self.assertIn("buy order open at 0.56 USDT   ·   Filled 0 of 5 FIRO", self.messages)
        self.assertIn("buy order open at 0.56 USDT   ·   Filled 1 of 5 FIRO", self.messages)
        self.assertIn(
            "buy order closed (Cancelled) at 0.56 USDT   ·   Filled 1 of 5 FIRO", self.messages
        )
        first = self.updates[0]
        self.assertEqual(first.started, 10)
        self.assertIsNone(first.checked_at)
        self.assertIsNone(first.market)
        self.assertIsNone(first.turnover)
        self.client.preflight.assert_called_once_with()
        self.assertEqual(self.client.query.call_count, 4)
        self.assertEqual(self.now, 70)
        working = [u for u in self.updates if u.active]
        self.assertEqual(working[0].active_reports, (None,))
        self.assertTrue(any(u.active_reports[0] and u.active_reports[0].filled for u in working))
        self.assertEqual({u.bought for u in working}, {0, 1})
        self.assertEqual({u.turnover for u in working}, {MANUAL.total * MANUAL.limit})
        self.assertTrue(any(u.exposure.used == MANUAL.limit for u in working))
        self.assertFalse(any(u.settled for u in working))
        settled = [pair for u in self.updates for pair in u.settled]
        self.assertEqual(len(settled), 1)
        side, fill = settled[0]
        self.assertEqual((side, fill.qty, fill.quote), ("buy", 1, MANUAL.limit))
        last = self.updates[-1]
        self.assertEqual(last.checked_at, 10)
        self.assertEqual(last.market, BOOK)
        self.assertEqual((last.active, last.active_reports), ((), ()))
        self.assertEqual((last.bought, last.sold, last.turnover), (1, 0, MANUAL.limit))
        self.assertNotIn(self.entry.key, repr(self.updates))
        self.assertNotIn(self.entry.secret, repr(self.updates))
        with self.assertRaises(FrozenInstanceError):
            first.started = 0

    def test_zero_padded_partial_fill_keeps_the_original_resting_period(self):
        qty = D("1.0000000000000000")
        self.client.query.side_effect = lambda t: report(t, qty)
        self.client.cancel.side_effect = lambda t: report(t, qty, terminal=True)
        self.run_plan(MANUAL)
        self.assertEqual((self.client.query.call_count, self.now), (4, 70))
        self.assertEqual(self.updates[-1].turnover, MANUAL.limit)
        self.assertFalse(outstanding(self.profile))

    def test_partial_fill_cannot_round_away_significant_excess_precision(self):
        qty = D("1.0000000000001")
        self.client.query.side_effect = lambda t: report(t, qty)
        self.client.cancel.side_effect = lambda t: report(t, qty, terminal=True)
        with self.assertRaisesRegex(TradingError, "Invalid FIRO/USDT order"):
            self.run_plan(MANUAL)
        self.client.cancel.assert_called_once()

    def test_session_rejects_an_execution_from_before_its_venue_clock_sample(self):
        self.client.preflight.return_value = replace(BOOK, server_ms=BOOK.server_ms + 5_000)
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.run_plan(MANUAL)
        self.assertEqual(len(outstanding(self.profile)), 1)
        self.assertFalse(any(update.settled for update in self.updates))

    def test_daily_turnover_includes_prior_sessions_but_quantities_start_over(self):
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        self.run_plan(MANUAL)
        self.updates.clear()
        held = BOOK.total_firo + MANUAL.total
        cost = MANUAL.total * MANUAL.limit
        cash = BOOK.total_usdt - cost
        self.client.preflight.return_value = replace(
            BOOK, firo=held, total_firo=held, usdt=cash, total_usdt=cash
        )
        self.run_plan(replace(MANUAL, mode="Limit sell"))
        self.assertEqual(next(u.turnover for u in self.updates if u.exposure), cost)
        last = self.updates[-1]
        self.assertEqual((last.bought, last.sold, last.turnover), (0, MANUAL.total, 2 * cost))
        self.assertEqual([side for u in self.updates for side, _ in u.settled], ["sell"])

    def test_resting_limit_refreshes_book_independently_of_the_account(self):
        books = [
            price_book(D(".55") + i * D(".01"), D(".56") + i * D(".01"), at=22000 + i * 12000)
            for i in range(4)
        ]
        self.client.prices.side_effect = books
        self.run_plan(MANUAL)
        samples = {u.book.at: u.book for u in self.updates if u.book}
        self.assertEqual(list(samples.values()), [price_book(), *books])
        self.assertEqual({u.checked_at for u in self.updates if u.market}, {10})
        self.assertEqual(self.updates[-1].market, BOOK)
        self.client.preflight.assert_called_once_with()
        self.assertEqual(self.client.prices.call_count, 4)
        self.client.submit.assert_called_once()
        self.client.cancel.assert_called_once()

    def test_stop_as_session_snapshot_arrives_cannot_hide_existing_loss(self):
        live_limits.assess(self.profile, MANUAL.limits, BOOK, (), BOOK.fee, commit=True)
        self.client.preflight.return_value = replace(BOOK, bid=D("0.44"), ask=D("0.4402"))

        def stop_on_account(update):
            if update.market:
                self.stop.set()

        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            self.run_plan(MANUAL, stop_on_account)
        self.client.submit.assert_not_called()
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            trading.preview(MANUAL, BOOK, self.profile)

    def test_stop_at_second_snapshot_keeps_the_loss_and_cancels_the_first_order(self):
        plan = replace(RANGE, venue="MEXC", lower=D("0.4"))
        dip = replace(BOOK, bid=D("0.44"), ask=D("0.4402"))
        self.client.preflight.side_effect = [BOOK, dip]

        def stop_after_bid(update):
            if update.market is dip:
                self.stop.set()

        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            self.run_plan(plan, stop_after_bid)
        self.client.submit.assert_called_once()
        self.client.cancel.assert_called_once_with(self.client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))
        with self.assertRaisesRegex(TradingError, "Daily loss stop"):
            trading.preview(plan, BOOK, self.profile)

    def test_last_snapshot_carries_the_bid_and_time_of_the_valuation_that_ended_the_session(self):
        low = replace(BOOK, bid=D("0.44"), ask=D("0.4402"))
        refused = BookRejected("No external ask after excluding our orders.", low.bid)
        for plan, read, script, published in (
            # A price check while the order rests, twelve seconds after the account check.
            (MANUAL, "prices", [price_book("0.44", "0.45")], low.bid),
            # A book the client refused is never published, yet the stop is measured at its bid.
            (MANUAL, "prices", [refused], BOOK.bid),
            # An account check while both quotes rest.
            (replace(RANGE, venue="MEXC"), "preflight", [BOOK, BOOK, low], low.bid),
        ):
            with self.subTest(read=read, published=published):
                self.profile = Path(self.enterContext(TemporaryDirectory()))
                self.now, self.updates = 10, []
                getattr(self.client, read).side_effect = script
                with self.assertRaisesRegex(TradingError, "Daily loss stop"):
                    self.run_plan(plan)
                self.assertFalse(outstanding(self.profile))
                last = self.updates[-1]
                self.assertEqual((last.mark, last.mark_at), (low.bid, 22))
                self.assertEqual(last.book.bids[0][0], published)

    def test_unrelated_book_stops_the_session_and_cancels_without_publishing_it(self):
        self.client.prices.return_value = price_book(venue="NonKYC")
        with self.assertRaisesRegex(TradingError, "order book"):
            self.run_plan(MANUAL)
        self.client.cancel.assert_called_once()
        self.assertFalse(any(u.book and u.book.venue != "MEXC" for u in self.updates))

    def test_session_countdown_respects_exchange_midnight(self):
        self.client.preflight.return_value = replace(BOOK, server_ms=BOOK.server_ms - 5000)
        self.assertIn("Stopped at midnight UTC", self.run_plan(MANUAL))
        self.assertEqual(self.updates[0].deadline, 70)
        self.assertEqual(self.updates[-1].deadline, 15)
        self.assertEqual(self.now, 15)
        self.client.query.assert_not_called()
        self.client.cancel.assert_called_once()

    def test_only_a_session_that_midnight_cut_short_says_so(self):
        plain = "Session ended. Bought 0 FIRO, sold 0 FIRO."

        def run(seconds_to_midnight, *, cancel_takes=0, stop=False, fill=0):
            self.now = 10
            self.stop.clear()
            self.profile = Path(self.enterContext(TemporaryDirectory()))
            self.client.preflight.return_value = replace(
                BOOK, server_ms=BOOK.server_ms - seconds_to_midnight * 1000
            )

            def query(ticket):
                if stop:
                    self.stop.set()
                return report(ticket, fill, terminal=fill == ticket.qty)

            def cancel(ticket):
                self.now += cancel_takes
                return report(ticket, terminal=True)

            self.client.query.side_effect = query
            self.client.cancel.side_effect = cancel
            return self.run_plan(MANUAL)

        # Cleanup that runs past the planned end still names midnight.
        self.assertIn("Stopped at midnight UTC", run(5, cancel_takes=100))
        # Not after a stop request, not when the duration ended it first, not a day away.
        self.assertEqual(run(30, stop=True, cancel_takes=25), plain)
        self.assertEqual(run(65, cancel_takes=10), plain)
        self.assertEqual(run(86400, fill=5), "Session ended. Bought 5 FIRO, sold 0 FIRO.")

    def test_a_cap_reason_is_not_replaced_by_the_midnight_sentence(self):
        self.client.preflight.return_value = replace(BOOK, server_ms=BOOK.server_ms - 30_000)

        def fill_late(ticket):
            if ticket.side == "buy" and self.now >= 34:
                self.now = 41  # Midnight was at 40.
                return report(ticket, ticket.qty, terminal=True)
            return report(ticket)

        self.client.query.side_effect = fill_late
        result = self.run_plan(replace(RANGE, venue="MEXC", total=D(4)))
        self.assertEqual(result, "Session ended. Bought 4 FIRO, sold 0 FIRO. Reached the buy cap.")

    def test_pair_tracks_both_sides_and_retains_unknown_submission_when_cancel_fails(self):
        def submit(ticket):
            if ticket.side == "sell":
                raise TimeoutError
            return report(ticket)

        def cancel(ticket):
            if ticket.side == "sell":
                raise TimeoutError
            return report(ticket, 1, terminal=True)

        self.client.submit.side_effect = submit
        self.client.cancel.side_effect = cancel
        with self.assertRaisesRegex(TradingError, "may still be live"):
            self.run_plan(replace(RANGE, venue="MEXC"))
        bid, ask = [c.args[0] for c in self.client.submit.call_args_list]
        pair = next(u for u in self.updates if len(u.active) == 2)
        self.assertEqual(pair.active, (bid, ask))
        self.assertEqual(pair.active_reports, (report(bid), None))
        self.assertEqual(pair.turnover, bid.qty * bid.price + ask.qty * ask.price)
        last = self.updates[-1]
        self.assertEqual(last.active, (ask,))
        self.assertEqual(last.active_reports, (None,))
        self.assertEqual(last.turnover, bid.price + ask.qty * ask.price)
        self.assertEqual(last.bought, 1)
        self.assertEqual(outstanding(self.profile), (ask,))
        cancels = self.client.cancel.call_args_list
        self.assertEqual(cancels[:2], self.client.submit.call_args_list)
        # Only the unknown ask is asked again, for the whole retry window.
        self.assertEqual(cancels[2:], cancels[1:2] * 8)

    def test_progress_failure_stops_new_orders_and_cannot_skip_cancellation(self):
        def broken(update):
            if update.active_reports and update.active_reports[0]:
                raise RuntimeError("internal details")

        self.run_plan(replace(RANGE, venue="MEXC"), broken)
        self.assertTrue(self.stop.is_set())
        self.client.submit.assert_called_once()
        self.client.cancel.assert_called_once_with(self.client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))
        self.assertIn("monitoring failed", " ".join(self.messages))
        self.assertNotIn("internal details", " ".join(self.messages))

    def test_paced_wait_distinguishes_time_from_insufficient_depth(self):
        plan = replace(MANUAL, mode="Buyback", minutes=3, clip=D(3), participation=D(5))
        text, orders, risk = trading.preview_details(plan, BOOK, self.profile)
        self.assertEqual(orders, ())
        self.assertEqual(risk.orders, ())
        self.assertIn("Waiting for the buy schedule", text)
        self.assertIn("Current buy size 1 FIRO, minimum 1.82 FIRO", text)
        self.client.preflight.side_effect = [BOOK, replace(BOOK, bid_qty=D(10))]
        with patch.object(trading.Session, "_wait", side_effect=[True, False]):
            self.run_plan(plan)
        self.assertIn("Waiting for the buy schedule", self.messages[0])
        self.assertIn("Next check in about 12 seconds", self.messages[0])
        self.assertIn("Waiting for more bid depth", self.messages[1])
        self.assertIn("0.5 FIRO, minimum 1.82 FIRO", self.messages[1])
        self.client.submit.assert_not_called()
        self.assertIsNone(live_limits.saved(self.profile))

    def test_quote_timestamps_separate_attempt_report_and_market_checks(self):
        def submit(ticket):
            self.now += 3
            return report(ticket)

        def query(ticket):
            self.now += 1
            return report(ticket)

        def prices(*args, **kwargs):
            self.now += 0.5
            return price_book(at=int(self.now * 1000))

        self.client.submit.side_effect = submit
        self.client.query.side_effect = query
        self.client.prices.side_effect = prices
        self.run_plan(MANUAL)

        submitting = next(u for u in self.updates if u.phase == "Submitting")
        self.assertEqual(submitting.active_since, (10,))
        self.assertEqual(submitting.active_checked_at, (None,))
        self.assertEqual(submitting.active_reports, (None,))
        acknowledged = next(u for u in self.updates if u.active_reports and u.active_reports[0])
        self.assertEqual(acknowledged.active_since, (10,))
        self.assertEqual(acknowledged.active_checked_at, (13,))
        waiting = next(u for u in self.updates if u.next_check is not None)
        self.assertEqual((waiting.phase, waiting.next_check), ("Quoting", 25))
        market_check = next(u for u in self.updates if u.book and u.book.at == 26500)
        self.assertEqual(market_check.active_since, (10,))
        self.assertEqual(market_check.active_checked_at, (26,))
        self.assertEqual(market_check.checked_at, 10)
        self.assertEqual(self.now, 70)
        self.client.preflight.assert_called_once_with()
        self.assertEqual(self.client.query.call_count, 4)
        self.assertEqual(self.client.prices.call_count, 4)
        self.client.submit.assert_called_once()
        self.client.cancel.assert_called_once()
        self.assertEqual(self.updates[-1].active_since, ())
        self.assertEqual(self.updates[-1].active_checked_at, ())
        self.assertIsNone(self.updates[-1].next_check)

    def test_quote_timing_uses_existing_lifetime_and_midnight_bound(self):
        plan = replace(RANGE, venue="MEXC", minutes=1)
        self.client.preflight.return_value = replace(BOOK, server_ms=BOOK.server_ms - 5000)
        self.run_plan(plan)
        working = [u for u in self.updates if u.active and u.quote_deadline is not None]
        self.assertTrue(working)
        self.assertEqual({u.quote_deadline for u in working}, {15})
        timed = [u for u in working if u.next_check is not None]
        self.assertTrue(timed)
        self.assertEqual({u.next_check for u in timed}, {15})
        self.assertEqual(self.now, 15)
        self.client.query.assert_not_called()
        self.assertEqual(self.client.cancel.call_count, 2)

    def test_waiting_progress_reuses_the_actual_skipped_cycle_reason(self):
        plan = replace(MANUAL, mode="Buyback", minutes=3, clip=D(3), participation=D(5))

        def stop_after_wait(seconds):
            self.now += seconds
            self.stop.set()
            return True

        with patch.object(self.stop, "wait", side_effect=stop_after_wait):
            self.run_plan(plan)
        waiting = next(u for u in self.updates if u.next_check is not None)
        self.assertEqual(waiting.phase, "Waiting")
        self.assertIn("Waiting for the buy schedule", waiting.reason)
        self.assertIn("minimum 1.82 FIRO", waiting.reason)
        self.assertEqual(waiting.next_check, 22)
        self.assertEqual(waiting.active, ())
        self.client.preflight.assert_called_once_with()
        self.client.submit.assert_not_called()

    def test_cancel_closure_and_reconciliation_are_distinct_progress(self):
        def cancel(ticket):
            self.assertEqual(self.updates[-1].phase, "Cancelling")
            self.assertIn(ticket, self.updates[-1].active)
            self.assertIn("Waiting for verified closure", self.updates[-1].reason)
            return report(ticket, 1, terminal=True)

        def trades(ticket, closed):
            self.assertEqual(self.updates[-1].phase, "Reconciling")
            self.assertEqual(self.updates[-1].active, ())
            self.assertIn("Reconciling fills and fees", self.updates[-1].reason)
            return fills(ticket, closed)

        self.client.cancel.side_effect = cancel
        self.client.fills.side_effect = trades
        self.run_plan(MANUAL)
        completed = [u for u in self.updates if u.settled]
        self.assertEqual(len(completed), 1)
        self.assertEqual(completed[0].phase, "Reconciled")
        self.assertEqual(completed[0].reason, "Fills and fees reconciled.")
        self.assertFalse(outstanding(self.profile))

    def test_failed_cancellation_cannot_claim_all_order_closures_are_verified(self):
        self.client.cancel.side_effect = TimeoutError
        with self.assertRaisesRegex(TradingError, "may still be live"):
            self.run_plan(MANUAL)
        last = self.updates[-1]
        self.assertEqual(last.phase, "Cancelling")
        self.assertEqual(len(last.active), 1)
        self.assertEqual(last.active_checked_at, (58,))
        self.assertEqual(last.active_since, (10,))
        self.assertIsNone(last.next_check)
        self.assertTrue(outstanding(self.profile))
        self.assertFalse(any(u.settled for u in self.updates))

    def test_progress_failure_before_submit_keeps_the_reservation_unsent(self):
        def broken(update):
            if update.phase == "Submitting":
                raise RuntimeError("internal details")

        self.run_plan(MANUAL, broken)
        self.client.submit.assert_not_called()
        self.client.cancel.assert_not_called()
        self.assertTrue(self.stop.is_set())
        self.assertFalse(outstanding(self.profile))
        self.assertNotIn("internal details", " ".join(self.messages))

    def test_failed_cleanup_display_and_its_notice_cannot_skip_either_cancel(self):
        def broken(update):
            if update.phase == "Cancelling":
                raise RuntimeError("internal monitor details")

        def notify(message):
            if message.startswith("Session monitoring failed"):
                raise RuntimeError("internal notice details")
            self.messages.append(message)

        trading.Session(
            self.profile,
            self.entry,
            replace(RANGE, venue="MEXC"),
            self.stop,
            notify,
            on_update=broken,
        ).run()
        self.assertTrue(self.stop.is_set())
        self.assertEqual(self.client.cancel.call_count, 2)
        self.assertFalse(outstanding(self.profile))
        self.assertNotIn("internal", " ".join(self.messages))

    def test_private_check_preserves_the_original_next_scheduled_check(self):
        changed = Event()
        changed.set()
        stream = Mock(changed=changed, throttled=False)
        with (
            patch.object(trading, "PrivateStream", return_value=stream),
            patch.object(trading, "can_poll_orders", return_value=True),
        ):
            self.run_plan(replace(MANUAL, private_updates=True))
        early = next(
            i
            for i, update in enumerate(self.updates)
            if update.reason == "Checking working orders after a private update."
        )
        next_check = next(u for u in self.updates[early + 1 :] if u.next_check is not None)
        self.assertEqual((next_check.phase, next_check.next_check), ("Quoting", 22))
        self.assertEqual(self.client.query.call_count, 5)
        self.client.preflight.assert_called_once_with()
        self.assertEqual(self.now, 70)


if __name__ == "__main__":
    unittest.main()
