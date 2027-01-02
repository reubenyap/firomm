"""MEXC range maintenance and optional private wakeups with a simulated clock."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, patch

from firomm import trading
from firomm.execution import TradingError, outstanding, pending
from firomm.trading import Session, preview
from firomm.vault import Entry
from tests.test_trading import BOOK, LIMITS, MANUAL, RANGE, fills, price_book, report

PAIR = replace(RANGE, venue="MEXC", limits=LIMITS)
EMPTY = {"buy": D(0), "sell": D(0)}


class QuoteTests(unittest.TestCase):
    def test_inventory_only_reduces_the_side_adding_to_imbalance(self):
        plan = replace(PAIR, target_firo=D(80))
        for held, expected in ((40, (4, 2)), (80, (4, 4)), (100, (2, 4)), (116, ()), (120, ())):
            with self.subTest(held=held):
                book = replace(BOOK, total_firo=D(held), firo=D(held))
                pair = plan.quotes(book, EMPTY, 0)
                self.assertEqual(tuple(t.qty for t in pair), expected)
                if pair:
                    self.assertEqual([t.price for t in pair], [D(".5445"), D(".5555")])
        # Total includes locked FIRO. Until a smaller clip is due, size down
        # from the depth cap, without ever increasing either leg.
        thin = replace(BOOK, firo=D(20), bid_qty=D("37.55"))
        bid, ask = plan.quotes(thin, EMPTY, 0)
        self.assertEqual((bid.qty, ask.qty), (D("1.87"), D(4)))
        self.assertEqual(plan.quotes(BOOK, {"buy": D("4.1"), "sell": D(0)}, 0)[0].qty, D("1.9"))
        with self.assertRaisesRegex(TradingError, "balance"):
            plan.quotes(replace(BOOK, total_firo=None), EMPTY, 0)

    def test_price_skew_moves_both_quotes_toward_the_target(self):
        plan = replace(PAIR, target_firo=D(80), skew_bp=D(40))
        for held, expected in (
            (40, ("0.5455", "0.5567")),
            (80, ("0.5445", "0.5555")),
            (100, ("0.5434", "0.5544")),
        ):
            with self.subTest(held=held):
                book = replace(BOOK, total_firo=D(held), firo=D(held))
                pair = plan.quotes(book, EMPTY, 0)
                self.assertEqual(tuple(t.price for t in pair), tuple(map(D, expected)))
                self.assertTrue(plan.retain(book, EMPTY, pair))
        # The shift stops at a range bound that the unshifted quote fits.
        long = replace(BOOK, total_firo=D(100))
        self.assertEqual(replace(plan, lower=D("0.5440"))._prices(long), (D("0.5440"), D("0.5544")))
        short = replace(BOOK, total_firo=D(40))
        self.assertEqual(replace(plan, upper=D("0.5560"))._prices(short), (D("0.5455"), D("0.5560")))
        with self.assertRaisesRegex(TradingError, "inside the confirmed range"):
            replace(plan, lower=D("0.5446"))._prices(long)
        # A shifted quote stays at or behind the best price.
        wide = replace(BOOK, bid=D("0.54"), ask=D("0.56"))
        self.assertEqual(plan._prices(wide), (D("0.5400"), D("0.5600")))
        # The full shift applies at a limit. The nearer quote still clears the
        # fee ceiling: 0.5511 would net below the 0.55 midpoint.
        widest = replace(plan, skew_bp=D(80))
        for held, expected in ((120, ("0.5401", "0.5512")), (0, ("0.5488", "0.5600"))):
            with self.subTest(held=held):
                bid, ask = widest._prices(replace(BOOK, total_firo=D(held)))
                self.assertEqual((bid, ask), tuple(map(D, expected)))
                self.assertLess(bid, D("0.55") * D("0.998"))
                self.assertGreater(ask * D("0.998"), D("0.55"))

    def test_one_side_quotes_alone_only_when_inventory_sizing_drops_the_other(self):
        limits = replace(LIMITS, min_firo=D(60))
        plan = replace(PAIR, limits=limits, target_firo=D(80), skew_bp=D(40), one_sided=True)
        for held, expected in (
            (62, [("buy", D(4), D("0.5464"))]),
            (100, [("buy", D(2), D("0.5434")), ("sell", D(4), D("0.5544"))]),
            (116, [("sell", D(4), D("0.5536"))]),
            (120, [("sell", D(4), D("0.5533"))]),
        ):
            with self.subTest(held=held):
                book = replace(BOOK, total_firo=D(held), firo=D(held))
                pair = plan.quotes(book, EMPTY, 0)
                self.assertEqual([(t.side, t.qty, t.price) for t in pair], expected)
                if len(pair) == 1:
                    self.assertEqual(replace(plan, one_sided=False).quotes(book, EMPTY, 0), ())
        # Nor is a side with nothing left on a venue without minimums.
        free = replace(BOOK, rules=replace(BOOK.rules, min_qty=D(0), min_value=D(0)), total_firo=D(100))
        self.assertEqual(plan.quotes(free, {"buy": plan.total, "sell": D(0)}, 0), ())
        # Thin depth is no reason to quote alone, even combined with a partly used cap.
        for depth in (5, 25, 30):
            with self.subTest(depth=depth):
                long = replace(BOOK, total_firo=D(100), bid_qty=D(depth))
                self.assertEqual(plan.quotes(long, EMPTY, 0), ())
        # A resting pair is canceled, never compared, once the plan is one order.
        flat = replace(plan, skew_bp=D(0))
        pair = flat.quotes(replace(BOOK, total_firo=D(70), firo=D(70)), EMPTY, 0)
        self.assertEqual([t.qty for t in pair], [4, 2])
        self.assertFalse(flat.retain(replace(BOOK, total_firo=D(62), firo=D(62)), EMPTY, pair))
        self.assertIn("one side alone", preview(replace(plan, venue="NonKYC"), BOOK))
        for change in ({"target_firo": None, "skew_bp": D(0)}, {"one_sided": 1}):
            with self.subTest(change=change), self.assertRaises(TradingError):
                replace(plan, **change)

    def test_small_unscaled_cap_never_permits_a_lone_sale(self):
        # At these prices 1.83 FIRO clears 1 USDT on the ask only. Even
        # above target, the cap alone is enough to rule out a bid.
        for venue in ("MEXC", "NonKYC", "Biconomy"):
            plan = replace(PAIR, venue=venue, target_firo=D(100), one_sided=True, clip=D("1.83"))
            for held in (99, 100, 101, 116):
                with self.subTest(venue=venue, held=held):
                    book = replace(BOOK, total_firo=D(held), firo=D(held))
                    self.assertEqual(plan.quotes(book, EMPTY, 0), ())
            # One more step makes the full bid tradable. Inventory sizing
            # alone can now remove it above target.
            enough = replace(plan, clip=D("1.84"))
            self.assertEqual(len(enough.quotes(BOOK, EMPTY, 0)), 2)
            high = replace(BOOK, total_firo=D(116), firo=D(116))
            self.assertEqual([t.side for t in enough.quotes(high, EMPTY, 0)], ["sell"])

    def test_wait_reason_ignores_the_side_omitted_for_inventory(self):
        plan = replace(PAIR, target_firo=D(80), one_sided=True)
        book = replace(BOOK, total_firo=D(116), firo=D(116), ask_qty=D(5))
        self.assertIn("ask depth", trading._wait_reason(plan, book, EMPTY, 0))
        with self.assertRaises(TradingError) as error:
            preview(plan, book)
        self.assertIn("sell at", str(error.exception))
        self.assertNotIn("buy at", str(error.exception))

    def test_inventory_size_floors_only_after_scaling_in_whole_steps(self):
        # At either boundary 22.08 * 2 / 24 is exactly 184 steps. Rounding
        # the ratio first can lose a step and put the bid below 1 USDT.
        size = D("22.08")
        plan = replace(
            PAIR,
            limits=replace(LIMITS, min_firo=D(72)),
            total=size,
            clip=size,
            target_firo=D(96),
        )
        for held, expected in (
            ("118", (D("1.84"), size)),
            ("118.000000000001", ()),
            ("74", (size, D("1.84"))),
            ("73.999999999999", (size, D("1.83"))),
        ):
            with self.subTest(held=held):
                book = replace(BOOK, total_firo=D(held), firo=D(held), bid_qty=D(300), ask_qty=D(300))
                pair = plan.quotes(book, EMPTY, 0)
                self.assertEqual(tuple(t.qty for t in pair), expected)

    def test_mexc_range_ask_covers_the_fee_on_proceeds_inside_the_bracket(self):
        book = replace(BOOK, rules=replace(BOOK.rules, tick=D(".00001")), bid=D(".5488"), ask=D(".549"))
        # The ordinary tick-rounded ask of .55 nets exactly the midpoint.
        plan = replace(PAIR, width=D("20.01"))
        mid = (book.bid + book.ask) / 2
        self.assertEqual(D(".55") * (1 - book.fee), mid)
        _, ask = plan.quotes(book, EMPTY, 0)
        self.assertEqual(ask.price, D(".55001"))
        self.assertGreater(ask.price * (1 - book.fee), mid)
        with self.assertRaisesRegex(TradingError, "range"):
            replace(plan, upper=D(".55")).quotes(book, EMPTY, 0)
        for venue in ("NonKYC", "Biconomy"):
            self.assertEqual(replace(plan, venue=venue).quotes(book, EMPTY, 0)[1].price, ask.price)

    def test_both_retention_and_second_leg_need_a_strict_fee_margin(self):
        def book(mid):
            return replace(
                BOOK,
                rules=replace(BOOK.rules, tick=D(".00001")),
                bid=D(mid) - D(".0001"),
                ask=D(mid) + D(".0001"),
            )

        plan = replace(PAIR, width=D(25))
        for initial, moved, keep in (
            (".54971", ".54999", False),  # .55109 ask nets .54998782 USDT
            (".54862", ".54890", False),  # ask at break-even
            (".54862", ".54889", True),
            (".55028", ".55000", False),  # bid at break-even
            (".55028", ".55001", True),
        ):
            with self.subTest(initial=initial, moved=moved):
                pair = plan.quotes(book(initial), EMPTY, 0)
                self.assertEqual(plan.retain(book(moved), EMPTY, pair), keep)
                self.assertEqual(plan.retain(book(moved), EMPTY, pair, bid_only=True), keep)

    def test_options_are_bounded_and_previewed(self):
        for change in (
            {"max_age": 23},
            {"max_age": 601},
            {"max_age": D(60)},
            {"tolerance_bp": D("NaN")},
            {"tolerance_bp": D("-0.1")},
            {"tolerance_bp": D(101)},
            {"target_firo": D(0)},
            {"target_firo": D(120)},
            {"target_firo": D("NaN")},
            {"target_firo": D(70), "limits": None},
            {"skew_bp": D(40)},
            {"target_firo": D(80), "skew_bp": D(81)},
            {"target_firo": D(80), "skew_bp": D("NaN")},
            {"target_firo": D(80), "skew_bp": D(-1)},
            {"target_firo": D(80), "skew_bp": 40},
            {"private_updates": 1},
        ):
            with self.subTest(change=change), self.assertRaises(TradingError):
                replace(PAIR, **change)
        with self.assertRaises(TradingError):
            replace(MANUAL, target_firo=D(80), limits=LIMITS)
        skewed = replace(RANGE, target_firo=D(80), skew_bp=D(40))
        self.assertIn("target 80 FIRO / price skew up to 40 bp", preview(skewed, BOOK))
        for venue in ("NonKYC", "Biconomy"):
            self.assertIn(
                "target 80 FIRO", preview(replace(RANGE, venue=venue, target_firo=D(80)), BOOK)
            )
        with self.assertRaises(TradingError):
            replace(RANGE, private_updates=True)
        plan = replace(PAIR, private_updates=True, target_firo=D(80), max_age=60, tolerance_bp=D(0))
        with patch.object(trading, "PrivateStream") as stream:
            summary = preview(plan, BOOK)
            stream.assert_not_called()
        for term in ("0 bp", "60s", "target 80 FIRO", "Private MEXC", "buy 2", "sell 4"):
            self.assertIn(term, summary)

    def test_drift_size_and_fee_independently_invalidate_the_pair(self):
        pair = PAIR.quotes(BOOK, EMPTY, 0)
        small = replace(BOOK, bid=D(".5500"), ask=D(".5502"))
        self.assertTrue(PAIR.retain(small, EMPTY, pair))
        self.assertFalse(replace(PAIR, tolerance_bp=D(0)).retain(small, EMPTY, pair))
        self.assertTrue(replace(PAIR, tolerance_bp=D(0)).retain(BOOK, EMPTY, pair))
        self.assertFalse(PAIR.retain(replace(BOOK, bid_qty=D(30)), EMPTY, pair))
        self.assertFalse(PAIR.retain(replace(BOOK, bid=D(".5509"), ask=D(".5511")), EMPTY, pair))
        # Price drift fits the widest tolerance but the fee ceiling consumes the edge.
        broad = replace(PAIR, tolerance_bp=D(100))
        self.assertFalse(broad.retain(replace(BOOK, bid=D(".545"), ask=D(".5452")), EMPTY, pair))
        with self.assertRaisesRegex(TradingError, "fee"):
            PAIR.retain(replace(BOOK, fee=D(".003")), EMPTY, pair)

    def test_nonkyc_can_hold_the_fee_with_the_bid_principal(self):
        pair = RANGE.quotes(BOOK, EMPTY, 0)
        bid, _ = pair
        budget = RANGE.buy_cost(RANGE.total)
        held = bid.price * bid.qty * (1 + BOOK.fee)
        tight = replace(BOOK, total_usdt=budget, usdt=budget - held)
        for bid_only in (True, False):
            with self.subTest(bid_only=bid_only):
                self.assertTrue(RANGE.retain(tight, EMPTY, pair, bid_only=bid_only))
                with self.assertRaisesRegex(TradingError, "USDT"):
                    RANGE.retain(
                        replace(tight, usdt=tight.usdt - D(".0001")), EMPTY, pair, bid_only=bid_only
                    )
        with self.assertRaisesRegex(TradingError, "USDT"):
            RANGE.quotes(tight, EMPTY, 0)  # A new order still needs free funds.

    def test_only_our_reservations_are_available_for_comparison(self):
        pair = PAIR.quotes(BOOK, EMPTY, 0)
        tight = replace(BOOK, firo=D(2), usdt=PAIR.buy_cost(PAIR.total) - pair[0].price * pair[0].qty)
        self.assertTrue(PAIR.retain(tight, EMPTY, pair))
        with self.assertRaisesRegex(TradingError, "FIRO"):
            PAIR.retain(replace(tight, firo=D(1)), EMPTY, pair)
        with self.assertRaisesRegex(TradingError, "USDT"):
            PAIR.retain(replace(tight, usdt=tight.usdt - D(".01")), EMPTY, pair)


class MaintenanceTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.now = 0
        self.stop = Event()
        self.events = []
        self.entry = Entry("fixture", "fixture")
        clock = self.enterContext(patch.object(trading, "time"))
        clock.monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        self.private = self.enterContext(patch.object(trading, "PrivateStream"))
        self.hint = Event()
        self.private.return_value.changed = self.hint
        self.private.return_value.throttled = False
        self.budget = self.enterContext(patch.object(trading, "can_poll_orders", return_value=True))
        self.client = Mock()
        self.enterContext(patch.dict(trading.CLIENTS, {"MEXC": lambda *args: self.client}))
        self.client.preflight.return_value = BOOK
        self.client.prices.return_value = price_book()
        self.client.submit.side_effect = report
        self.client.query.side_effect = report
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        self.client.fills.side_effect = fills

    def wait(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def session(self, plan=PAIR):
        return Session(self.profile, self.entry, plan, self.stop, self.events.append)

    def test_unchanged_quotes_retain_ids_until_age_then_reconcile_before_replacing(self):
        orders = []

        def submit(ticket):
            orders.append((self.now, ticket))
            self.assertIn(ticket, outstanding(self.profile))
            return report(ticket)

        self.client.submit.side_effect = submit
        self.session(replace(PAIR, max_age=61)).run()
        self.assertEqual([at for at, _ in orders], [0, 0, 73, 73])
        self.assertEqual(sum(line.startswith("Scheduled refresh") for line in self.events), 1)
        self.assertEqual(self.now, 120)
        self.assertEqual(len({t.client_id for _, t in orders}), 4)
        self.assertEqual([c.args[0] for c in self.client.cancel.call_args_list], [t for _, t in orders])
        checks = [
            c.kwargs["resting"] for c in self.client.preflight.call_args_list if "resting" in c.kwargs
        ]
        self.assertEqual(
            checks, [tuple(t for _, t in orders[:2])] * 5 + [tuple(t for _, t in orders[2:])] * 3
        )
        self.assertIsNone(pending(self.profile))
        self.private.assert_not_called()

    def test_external_cancellation_during_cleanup_stops_after_settling_both_legs(self):
        for venue in ("NonKYC", "MEXC", "Biconomy"):
            for trigger in ("age", "opposite fill"):
                with self.subTest(venue=venue, trigger=trigger), TemporaryDirectory() as directory:
                    self.now = 0
                    self.client.reset_mock()
                    self.client.prices.return_value = price_book(venue=venue)
                    self.client.query.side_effect = (
                        (lambda t: report(t, 1) if t.side == "buy" else report(t))
                        if trigger == "opposite fill"
                        else report
                    )

                    def cancel(ticket, trigger=trigger):
                        # An order already closed at the venue returns before
                        # any cancellation request. The other leg still needs cleanup.
                        external = ticket.side == ("buy" if trigger == "age" else "sell")
                        self.client.cancel_attempted = not external
                        filled = 1 if trigger == "opposite fill" and ticket.side == "buy" else 0
                        return report(ticket, filled, terminal=True)

                    self.client.cancel.side_effect = cancel
                    plan = replace(PAIR, venue=venue, max_age=24)
                    session = Session(Path(directory), self.entry, plan, self.stop, self.events.append)
                    with (
                        patch.dict(trading.CLIENTS, {venue: lambda *args: self.client}),
                        self.assertRaisesRegex(TradingError, "closed early"),
                    ):
                        session.run()
                    self.assertEqual(self.client.submit.call_count, 2)
                    self.assertEqual(self.client.cancel.call_count, 2)
                    self.assertEqual(self.now, 24 if trigger == "age" else 12)
                    self.assertIsNone(pending(session.profile))
                    self.assertEqual(session.filled["buy"], trigger == "opposite fill")

    def test_undersized_bid_cannot_submit_a_sell_below_target(self):
        self.client.preflight.return_value = replace(BOOK, total_firo=D(99), firo=D(99))
        plan = replace(PAIR, target_firo=D(100), one_sided=True, clip=D("1.83"))
        with self.assertRaisesRegex(TradingError, "buy at"):
            self.session(plan).run()
        self.client.submit.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_mexc_diagnostic_tests_the_lone_sell(self):
        self.client.preflight.return_value = replace(BOOK, total_firo=D(116), firo=D(116))
        plan = replace(PAIR, target_firo=D(80), one_sided=True)
        result = trading.diagnose(self.client, self.client.preflight(), self.stop, plan)
        self.client.test_order.assert_called_once()
        self.assertEqual(self.client.test_order.call_args.args[0].side, "sell")
        self.assertIn("Test accepted for sell", result)
        self.assertNotIn("Only the bid", result)
        self.client.submit.assert_not_called()

    def test_a_lone_quote_rests_like_a_slice_and_is_replaced_each_cycle(self):
        held = replace(BOOK, total_firo=D(116), firo=D(116))
        self.client.preflight.return_value = held
        self.session(replace(PAIR, target_firo=D(80), one_sided=True)).run()
        sent = [c.args[0] for c in self.client.submit.call_args_list]
        self.assertEqual({(t.side, t.qty, t.price) for t in sent}, {("sell", D(4), D("0.5555"))})
        self.assertEqual([c.args[0] for c in self.client.cancel.call_args_list], sent)
        self.assertGreater(len(sent), 1)
        self.assertFalse(any(c.kwargs for c in self.client.preflight.call_args_list))
        self.assertIn("Quoting only the sell toward the target.", " ".join(self.events))
        self.assertIsNone(pending(self.profile))
        # A fill ends the cycle and the next one sizes from the new holdings.
        self.client.submit.reset_mock()
        self.client.query.side_effect = lambda t: report(t, t.qty, terminal=True)
        after = replace(
            held, total_firo=D(112), firo=D(112), total_usdt=D("102.222"), usdt=D("102.222")
        )
        self.client.preflight.side_effect = [held, after, after, after, after, after, after]
        self.now = 0
        self.session(replace(PAIR, target_firo=D(80), one_sided=True, minutes=1)).run()
        self.assertEqual(self.client.submit.call_args_list[0].args[0].side, "sell")
        self.assertIsNone(pending(self.profile))

    def test_a_lone_quote_retires_on_a_partial_fill_and_wakes_on_private_updates(self):
        held = replace(BOOK, total_firo=D(116), firo=D(116))
        after = replace(
            held, total_firo=D(115), firo=D(115), total_usdt=D("100.5555"), usdt=D("100.5555")
        )
        plan = replace(PAIR, target_firo=D(80), one_sided=True, minutes=1)
        canceled = []

        def cancel(ticket):
            canceled.append(self.now)
            self.stop.set()
            return report(ticket, 1, terminal=True)

        self.client.preflight.side_effect = [held] + [after] * 9
        self.client.query.side_effect = lambda t: report(t, 1)
        self.client.cancel.side_effect = cancel
        self.session(plan).run()
        self.assertEqual(canceled, [12])  # The first status check, not the end of the slice.
        self.assertIsNone(pending(self.profile))

        checked = []
        self.now = 0
        self.stop.clear()
        self.hint.set()
        self.client.preflight.side_effect = None
        self.client.preflight.return_value = after
        self.client.query.side_effect = lambda t: (checked.append(self.now), report(t))[1]
        self.client.cancel.side_effect = lambda t: report(t, terminal=True)
        self.session(replace(plan, private_updates=True)).run()
        self.assertEqual(checked[:2], [0, 12])
        self.assertIsNone(pending(self.profile))

    def test_lone_quote_age_includes_submission_and_status_latency(self):
        self.client.preflight.return_value = replace(BOOK, total_firo=D(116), firo=D(116))
        plan = replace(PAIR, target_firo=D(80), one_sided=True, max_age=24)
        canceled = []

        def delayed(ticket):
            self.now += 4
            return report(ticket)

        def cancel(ticket):
            canceled.append(self.now)
            self.stop.set()
            return report(ticket, terminal=True)

        self.client.submit.side_effect = self.client.query.side_effect = delayed
        self.client.cancel.side_effect = cancel
        self.session(plan).run()
        self.assertEqual(canceled, [24])
        self.client.query.assert_called_once()
        self.client.prices.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_session_expiry_during_ask_preflight_needs_successful_cleanup(self):
        self.enterContext(patch.dict(trading.CLIENTS, {"NonKYC": lambda *args: self.client}))
        self.enterContext(patch.object(trading, "read_delay", return_value=0))

        def preflight(allow=None, bounds=None):
            if allow:
                self.now = 61
                raise trading.nonkyc_trade.OperationCanceled("NonKYC request stopped.")
            return BOOK

        self.client.preflight.side_effect = preflight
        for confirmed in (True, False):
            with self.subTest(confirmed=confirmed), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.now = 0
                self.client.reset_mock()
                self.client.cancel.side_effect = lambda t, done=confirmed: report(t, terminal=done)
                session = self.session(replace(RANGE, minutes=1))
                if confirmed:
                    self.assertIn("Session ended.", session.run())
                else:
                    with self.assertRaisesRegex(TradingError, "may still be live"):
                        session.run()
                self.client.submit.assert_called_once()
                # An unconfirmed cancellation is asked again eight times, never a create.
                self.assertEqual(self.client.cancel.call_count, 1 if confirmed else 9)
                self.assertEqual(pending(self.profile) is None, confirmed)

    def test_early_request_interruption_is_not_normal_expiry(self):
        self.client.preflight.side_effect = trading.mexc_trade.OperationCanceled("Interrupted")
        with self.assertRaisesRegex(trading.mexc_trade.OperationCanceled, "Interrupted"):
            self.session().run()
        self.client.submit.assert_not_called()

    def test_a_stop_during_a_request_ends_normally_unless_cleanup_finds_a_problem(self):
        def interrupted(ticket):
            self.stop.set()
            raise trading.mexc_trade.OperationCanceled("MEXC order operation canceled.")

        self.client.query.side_effect = interrupted
        self.assertIn("Session ended.", self.session().run())
        self.assertEqual(self.client.cancel.call_count, 2)
        self.assertIsNone(pending(self.profile))
        # An order that closed without our cancellation is still reported.
        self.stop.clear()
        self.client.cancel_attempted = False
        with self.assertRaisesRegex(TradingError, "closed early"):
            self.session().run()

    def test_only_a_stop_or_the_sessions_end_explains_an_interrupted_settled_price_check(self):
        self.client.query.side_effect = lambda t: report(t, t.qty, terminal=True)
        for cause in ("stop", "end", None):
            with self.subTest(cause=cause), TemporaryDirectory() as folder:
                self.profile, self.now = Path(folder), 0
                self.stop.clear()

                def interrupted(*, rules, cause=cause):
                    if cause == "stop":
                        self.stop.set()
                    elif cause == "end":
                        self.now = 121
                    raise trading.mexc_trade.OperationCanceled("MEXC order operation canceled.")

                self.client.prices.side_effect = interrupted
                session = self.session(replace(PAIR, total=D(8)))
                if cause:
                    self.assertEqual(session.run(), "Session ended. Bought 4 FIRO, sold 0 FIRO.")
                else:
                    with self.assertRaises(trading.mexc_trade.OperationCanceled):
                        session.run()
                self.assertIsNone(pending(self.profile))

    def test_a_stop_during_cleanup_does_not_explain_an_earlier_interruption(self):
        self.client.query.side_effect = trading.mexc_trade.OperationCanceled("Interrupted")

        def cancel(ticket):
            self.stop.set()
            return report(ticket, terminal=True)

        self.client.cancel.side_effect = cancel
        with self.assertRaisesRegex(trading.mexc_trade.OperationCanceled, "Interrupted"):
            self.session().run()
        self.assertIsNone(pending(self.profile))

    def test_age_during_status_check_cleans_up_and_requotes(self):
        session = self.session(replace(PAIR, max_age=24, minutes=1))
        real = trading.mexc_trade.Client(self.entry, session, self.profile)

        def query(ticket):
            if self.now == 12:
                real._start = self.now
                self.now = 25
                real._remaining()
            return report(ticket)

        self.client.query.side_effect = query
        with patch.object(trading.mexc_trade, "time", trading.time):
            session.run()
        self.assertTrue(any(line.startswith("Scheduled refresh") for line in self.events))
        self.assertEqual(self.now, 60)
        self.assertEqual(self.client.submit.call_count, 4)
        self.assertEqual(self.client.cancel.call_count, 4)
        self.assertIsNone(pending(self.profile))

    def test_timeout_at_quote_expiry_pauses_and_is_no_scheduled_refresh(self):
        session = self.session(replace(PAIR, max_age=24, minutes=1))
        real = trading.mexc_trade.Client(self.entry, session, self.profile)

        def query(ticket):
            real._start = self.now
            self.now += 26
            real._remaining()

        self.client.query.side_effect = query
        with patch.object(trading.mexc_trade, "time", trading.time):
            self.assertIn("Session ended.", session.run())
        # The operation ran out of time at 38 s, past the quote age. That is a failed request:
        # both quotes are cancelled and the session pauses before its second pair.
        self.assertFalse(any(line.startswith("Scheduled refresh") for line in self.events))
        self.assertIn(
            "Paused. MEXC gave no usable answer. FiroMM has no orders on the exchange. Next check in 12 s.",
            self.events,
        )
        self.assertEqual(self.now, 60)
        self.assertEqual(self.client.submit.call_count, 4)
        self.assertEqual(self.client.cancel.call_count, 4)
        self.assertIsNone(pending(self.profile))

    def test_repricing_waits_for_confirmation_of_both_cancellations(self):
        moved = replace(BOOK, ask=D(".5521"), bid=D(".5519"))
        self.client.preflight.side_effect = [BOOK, BOOK, moved]
        self.client.cancel.side_effect = lambda t: report(t, terminal=t.side == "buy")
        with self.assertRaisesRegex(TradingError, "may still be live"):
            self.session().run()
        self.assertEqual(self.now, 12)
        self.assertEqual(self.client.submit.call_count, 2)
        # Both sides once, then eight more attempts for the unconfirmed ask alone.
        self.assertEqual(self.client.cancel.call_count, 10)
        self.assertEqual(pending(self.profile).side, "sell")

    def test_immediate_bid_fill_requires_a_new_plan_before_selling(self):
        updated = replace(
            BOOK,
            bid=D(".5550"),
            ask=D(".5552"),
            firo=D(104),
            total_firo=D(104),
            usdt=D("97.822"),
            total_usdt=D("97.822"),
        )
        self.client.preflight.side_effect = [BOOK, updated]
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        session = self.session()
        with patch.object(session, "_wait", return_value=False):
            session.run()
        self.client.submit.assert_called_once()
        self.client.fills.assert_called_once()
        self.assertEqual(session.exposure.firo, D(104))
        self.assertEqual(session.exposure.orders, ())
        self.assertIsNone(pending(self.profile))

    def test_immediate_bid_fill_stops_on_out_of_range_second_book(self):
        outside = replace(
            BOOK,
            bid=D(".6099"),
            ask=D(".6101"),
            firo=D(104),
            total_firo=D(104),
            usdt=D("97.822"),
            total_usdt=D("97.822"),
        )
        self.client.preflight.side_effect = [BOOK, outside]
        self.client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        with (
            patch.object(Session, "_wait", return_value=False),
            self.assertRaisesRegex(TradingError, "Midpoint outside"),
        ):
            self.session().run()
        self.client.submit.assert_called_once()
        self.client.fills.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_submission_fill_retires_pair_before_wait_or_history(self):
        for side, qty, private in (
            ("sell", 4, True),
            ("sell", 4, False),
            ("sell", 2, False),
            ("buy", 2, True),
        ):
            with self.subTest(side=side, qty=qty, private=private), TemporaryDirectory() as td:
                self.check_submission_fill(Path(td), side, qty, private)

    def check_submission_fill(self, profile, side, qty, private):
        self.profile = profile
        self.stop.clear()
        self.client.reset_mock()
        self.now = 0
        self.hint.set()
        actions = []

        def result(ticket, *, canceled=False):
            filled = qty if ticket.side == side else 0
            return report(ticket, filled, terminal=canceled or filled == ticket.qty)

        def cancel(ticket):
            actions.append((ticket.side, self.now))
            return result(ticket, canceled=True)

        def history(ticket, status):
            actions.append(("history", self.now))
            self.now += 9
            self.stop.set()
            return fills(ticket, status)

        self.client.submit.side_effect = self.client.query.side_effect = result
        self.client.fills.side_effect = history
        self.client.cancel.side_effect = cancel
        session = self.session(replace(PAIR, private_updates=private))
        session.run()
        expected = [("buy", 0)]
        if side == "sell" and qty < 4:
            expected.append(("sell", 0))
        self.assertEqual(actions, [*expected, ("history", 0)])
        self.assertEqual(session.filled[side], qty)
        self.assertEqual(self.client.submit.call_count, 1 if side == "buy" else 2)
        self.client.query.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_ask_fill_cannot_restart_with_uncertain_bid(self):
        self.client.submit.side_effect = lambda t: (
            report(t, t.qty, terminal=True) if t.side == "sell" else report(t)
        )
        self.client.cancel.side_effect = TradingError("Unknown bid status")
        with self.assertRaisesRegex(TradingError, "may still be live"):
            self.session().run()
        self.assertEqual(self.now, 0)
        self.assertEqual(self.client.submit.call_count, 2)
        self.client.fills.assert_called_once()
        self.assertEqual(pending(self.profile).side, "buy")

    def test_slow_second_preflight_cannot_submit_after_bid_expires(self):
        def delay(allow=None, bounds=None):
            if allow:
                self.now = 25
            return BOOK

        def cancel(t):
            self.stop.set()
            return report(t, terminal=True)

        self.client.preflight.side_effect = delay
        self.client.cancel.side_effect = cancel
        self.session(replace(PAIR, max_age=24)).run()
        self.client.submit.assert_called_once()
        self.client.cancel.assert_called_once_with(self.client.submit.call_args.args[0])
        self.assertIsNone(pending(self.profile))

    def test_recheck_new_depth_before_sending_ask(self):
        self.client.preflight.side_effect = [BOOK, replace(BOOK, bid_qty=D(30))]
        self.client.cancel.side_effect = lambda t: report(t)
        with self.assertRaises(TradingError):
            self.session().run()
        self.client.submit.assert_called_once()
        # The bid still reports open, so its cancellation is repeated for the whole window.
        self.assertEqual(self.client.cancel.call_count, 9)
        self.assertEqual(pending(self.profile).side, "buy")

    def test_balance_drift_stops_both_legs(self):
        self.client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, total_firo=D(101))]
        with self.assertRaisesRegex(TradingError, "balances changed"):
            self.session().run()
        self.assertEqual(self.client.cancel.call_count, 2)
        self.assertIsNone(pending(self.profile))

    def test_retention_does_not_bypass_measured_loss(self):
        self.client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, bid=D(".44"), ask=D(".58"))]
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            self.session().run()
        self.assertEqual(self.client.cancel.call_count, 2)
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            preview(PAIR, BOOK, self.profile)

    def test_full_request_window_delays_only_the_settled_mark(self):
        # Two rapid partial fills and a disconnected stream can consume the
        # last local requests. Keep cancellation ahead of history and the wait.
        def status(ticket, *, canceled=False):
            return report(ticket, 2 if canceled or ticket.side == "sell" else 0, terminal=canceled)

        def mark(*, rules):
            self.assertEqual(self.now, 10)
            self.assertEqual(rules, BOOK.rules)
            self.stop.set()
            return price_book()

        def delay():
            self.assertEqual(self.now, 0)
            self.assertEqual(self.client.cancel.call_count, 2)
            self.assertEqual(self.client.fills.call_count, 2)
            self.assertIsNone(pending(self.profile))
            return 10

        self.client.submit.side_effect = status
        self.client.cancel.side_effect = lambda t: status(t, canceled=True)
        self.client.prices.side_effect = mark
        session = self.session()
        with patch.object(trading, "depth_delay", side_effect=delay):
            session.run()
        self.client.prices.assert_called_once()
        self.assertEqual(session.filled, {"buy": 2, "sell": 2})
        self.assertEqual(session.exposure.orders, ())

    def test_closed_pair_uses_settled_inventory_for_loss_stop(self):
        # At this bid the initial position is 0.01 USDT above the stop.
        # The two FIRO bought at .5445 take the position through it.
        self.client.query.side_effect = lambda t: report(t, 2)
        self.client.cancel.side_effect = lambda t: report(t, 2 if t.side == "buy" else 0, terminal=True)
        self.client.prices.return_value = price_book(".45", ".55")
        session = self.session()
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            session.run()
        self.assertEqual(session.exposure.firo, 102)
        self.assertEqual(session.exposure.orders, ())
        self.assertEqual(
            [c[0] for c in self.client.method_calls][-4:], ["cancel", "cancel", "fills", "prices"]
        )
        self.assertIsNone(pending(self.profile))
        recovered = replace(BOOK, total_firo=D(102), total_usdt=D("98.911"), usdt=D("98.911"))
        with self.assertRaisesRegex(TradingError, "Daily loss"):
            preview(PAIR, recovered, self.profile)

    def test_partial_ends_pair_and_cannot_hang_or_refill_early(self):
        self.client.query.side_effect = lambda t: report(t, int(t.side == "sell"))

        def cancel(ticket):
            self.stop.set()
            return report(ticket, int(ticket.side == "sell"), terminal=True)

        self.client.cancel.side_effect = cancel
        session = self.session()
        session.run()
        self.assertEqual(self.now, 12)
        self.assertEqual(session.filled["sell"], 1)
        self.assertEqual(self.client.cancel.call_count, 2)
        self.assertIsNone(pending(self.profile))

    def test_private_hints_only_accelerate_authoritative_reads(self):
        times = []

        def query(t):
            times.append(self.now)
            self.hint.set()
            return report(t, t.qty, terminal=True) if self.now == 12 else report(t)

        self.hint.set()
        self.client.query.side_effect = query
        session = self.session(replace(MANUAL, private_updates=True))
        session.run()
        self.assertEqual(times, [0, 12])
        self.assertEqual(session.filled["buy"], MANUAL.total)
        self.client.fills.assert_called_once()
        self.client.submit.assert_called_once()
        self.private.return_value.start.assert_called_once()
        self.private.return_value.close.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_stream_can_never_use_reserved_cancel_budget(self):
        self.hint.set()
        self.budget.return_value = False
        self.client.query.side_effect = lambda t: report(t, t.qty, terminal=True)
        self.session(replace(MANUAL, private_updates=True)).run()
        self.assertEqual(self.now, 12)
        self.client.query.assert_called_once()

    def test_early_fill_cancels_before_history_and_disconnects_after_cleanup(self):
        self.hint.set()
        self.client.query.side_effect = lambda t: report(t, t.qty, terminal=True)

        def cancel(t):
            self.private.return_value.close.assert_not_called()
            self.stop.set()
            return report(t, terminal=True)

        self.client.cancel.side_effect = cancel
        session = self.session(replace(PAIR, private_updates=True))
        session.run()
        self.assertEqual(session.filled["buy"], 4)
        self.assertEqual(self.now, 0)
        self.assertEqual([c[0] for c in self.client.method_calls][-3:], ["query", "cancel", "fills"])
        self.private.return_value.close.assert_called_once()
        self.assertIsNone(pending(self.profile))

    def test_throttle_during_listener_close_preserves_both_warnings(self):
        self.hint.set()
        self.client.query.side_effect = TradingError("Lookup failed")
        self.client.cancel.side_effect = TradingError("No final status")
        stream = self.private.return_value

        def close():
            # Deleting the listen key can receive a 429 after cleanup failed.
            stream.throttled = True

        stream.close.side_effect = close
        with self.assertRaises(TradingError) as failure:
            self.session(replace(PAIR, private_updates=True)).run()
        self.assertIn(trading.OPEN_WARNING, str(failure.exception))
        self.assertIn(trading.THROTTLED, str(failure.exception))
        self.assertEqual(len(outstanding(self.profile)), 2)

    def test_private_updates_cannot_restart_after_uncertain_cancellation(self):
        self.hint.set()
        self.client.query.side_effect = TradingError("Lookup failed")
        self.client.cancel.side_effect = TradingError("No final status")
        plan = replace(PAIR, private_updates=True)
        with self.assertRaisesRegex(TradingError, "may still be live"):
            self.session(plan).run()
        self.private.return_value.close.assert_called_once()
        # Cleanup repeats both cancellations for the whole window. Neither create is repeated.
        self.assertEqual(self.client.cancel.call_count, 18)
        self.assertEqual(self.client.submit.call_count, 2)
        with self.assertRaisesRegex(TradingError, "Resolve"):
            self.session(plan).run()
        self.private.assert_called_once()
        self.assertEqual(self.client.submit.call_count, 2)
        self.assertEqual(len(outstanding(self.profile)), 2)
