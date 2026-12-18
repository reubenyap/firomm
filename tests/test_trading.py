"""Real-session control flow with a fake clock and exchanges, and a real temporary journal."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import Mock, call, patch

from firomm import trading
from firomm.execution import Fill, Market, Report, TradingError, history, outstanding, reserve
from firomm.live_limits import Limits
from firomm.model import EPOCH, Rules
from firomm.trading import Plan, Session, resolve
from firomm.vault import Entry

BOOK = Market(
    Rules(D("0.0001"), D("0.01"), D("0.1"), D(1)),
    D("0.5499"),
    D("0.5501"),
    D(100),
    D(100),
    D(100),
    D(100),
    D("0.002"),
    total_firo=D(100),
    total_usdt=D(100),
    server_ms=EPOCH,
)
LIMITS = Limits(D(0), D(120), D(20), D(10))
MANUAL = Plan("MEXC", "Limit buy", D(5), 1, D("0.2"), limit=D("0.56"), limits=LIMITS)
RANGE = Plan(
    "NonKYC",
    "Two-sided range",
    D(6),
    2,
    D("0.2"),
    clip=D(4),
    participation=D(10),
    lower=D("0.50"),
    upper=D("0.60"),
    width=D(100),
    limits=LIMITS,
)


def report(ticket, filled=0, *, terminal=False):
    status = "Open"
    if terminal:
        status = "Filled" if filled == ticket.qty else "Cancelled"
    return Report("id-" + ticket.client_id, D(filled), terminal, status)


def fills(ticket, response):
    return (
        Fill(
            "trade-" + ticket.client_id,
            EPOCH,
            ticket.price,
            response.filled,
            ticket.price * response.filled,
            D(0),
            "USDT",
            ticket.maker,
        ),
    )


class SessionTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("test-key", "test-secret")
        self.stop = Event()
        self.now = 0
        self.enterContext(patch.object(trading, "time")).monotonic.side_effect = lambda: self.now
        self.enterContext(patch.object(self.stop, "wait", side_effect=self.wait))
        self.clients = {"MEXC": Mock(), "NonKYC": Mock()}
        self.enterContext(patch.dict(trading.CLIENTS, self.clients, clear=True))
        for factory in self.clients.values():
            client = factory.return_value
            client.preflight.return_value = BOOK
            client.fills.side_effect = fills
            client.prices.return_value = (BOOK.bid, BOOK.ask)
            client.submit.side_effect = client.query.side_effect = report
            client.cancel.side_effect = lambda t: report(t, terminal=True)

    def wait(self, seconds):
        self.now += seconds
        return self.stop.is_set()

    def session(self, plan):
        return Session(self.profile, self.entry, plan, self.stop, Mock())

    def test_partial_firo_fee_over_ceiling_starts_cleanup_at_first_poll(self):
        client = self.clients["MEXC"].return_value
        client.query.side_effect = lambda ticket: report(ticket, 1)
        client.cancel.side_effect = lambda ticket: report(ticket, 1, terminal=True)

        def charged(ticket, response):
            (fill,) = fills(ticket, response)
            return (replace(fill, fee=D(".0021"), fee_asset="FIRO"),)

        client.fills.side_effect = charged
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            self.session(MANUAL).run()
        self.assertEqual(self.now, trading.INTERVAL)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))
        self.assertIn("fees 0.0021 FIRO", history(self.profile))

    def test_actual_fee_ceiling_includes_exact_limit_in_each_asset(self):
        fill = Fill("1", EPOCH, D(".50"), D(2), D(1), D(".002"), "USDT", True)
        MANUAL.check_fees((fill, replace(fill, fee=D(".004"), fee_asset="FIRO")))
        with self.assertRaisesRegex(TradingError, "charged.*fee ceiling"):
            MANUAL.check_fees((replace(fill, fee=D(".00200001")),))

    def test_manual_limit_is_reserved_before_submission_and_runs_once(self):
        def submit(ticket):
            self.assertEqual(outstanding(self.profile, self.entry.key), (ticket,))
            return report(ticket, 1)

        client = self.clients["MEXC"].return_value
        client.submit.side_effect = submit
        client.query.side_effect = lambda t: report(t, t.qty, terminal=True)
        session = self.session(MANUAL)
        session.run()
        ticket = client.submit.call_args.args[0]
        self.assertEqual(
            (ticket.side, ticket.qty, ticket.price, ticket.maker), ("buy", 5, MANUAL.limit, False)
        )
        client.validate.assert_called_once_with(ticket)
        client.cancel.assert_not_called()
        self.assertEqual(session.filled["buy"], 5)
        with self.assertRaises(TradingError):
            session.run()
        client.submit.assert_called_once()
        self.assertFalse(outstanding(self.profile))
        self.clients["NonKYC"].assert_not_called()

    def test_manual_order_expires_and_counts_the_last_partial_fill_only_once(self):
        factory = self.clients["NonKYC"]
        client = factory.return_value
        client.query.side_effect = lambda t: report(t, 1)
        client.cancel.side_effect = lambda t: report(t, 2, terminal=True)

        def executions(ticket, response):
            (first,) = fills(ticket, report(ticket, 1))
            if response.filled == 1:
                return (first,)
            return first, replace(first, trade_id="second")

        client.fills.side_effect = executions
        session = self.session(replace(MANUAL, venue="NonKYC", mode="Limit sell"))
        session.run()
        self.assertEqual(self.now, 60)
        self.assertTrue(session.is_set())
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(factory.call_args.args[1].is_set())
        self.assertEqual(session.filled, {"buy": 0, "sell": 2})
        self.assertFalse(outstanding(self.profile))

    def test_expiry_during_preflight_prevents_submission(self):
        def delayed():
            self.now += 61
            return BOOK

        client = self.clients["MEXC"].return_value
        client.preflight.side_effect = delayed
        self.session(MANUAL).run()
        client.submit.assert_not_called()
        self.assertFalse(outstanding(self.profile))

    def test_stop_during_reservation_records_unused_ticket_and_cancels_only_bid(self):
        def delayed(*args):
            reserve(*args)
            if args[1].side == "sell":
                self.stop.set()

        client = self.clients[RANGE.venue].return_value
        with patch.object(trading, "reserve", side_effect=delayed):
            self.session(RANGE).run()
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertIn("Not sent", history(self.profile))
        self.assertFalse(outstanding(self.profile))

    def test_release_only_proven_unsent_orders(self):
        client = self.clients["MEXC"].return_value
        client.submit.side_effect = TradingError("Expired")
        client.post_attempted = False
        with self.assertRaisesRegex(TradingError, "Expired"):
            self.session(MANUAL).run()
        self.assertFalse(outstanding(self.profile))
        client.cancel.assert_not_called()
        client.post_attempted = True
        client.cancel.side_effect = TimeoutError
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.session(MANUAL).run()
        self.assertEqual(outstanding(self.profile), (client.submit.call_args.args[0],))

    def test_stop_and_lost_ack_still_clean_up_without_retrying(self):
        def stopped(ticket):
            self.stop.set()
            raise TimeoutError

        factory = self.clients["MEXC"]
        client = factory.return_value
        client.submit.side_effect = stopped
        client.cancel.side_effect = lambda t: report(t, 1, terminal=True)
        session = self.session(MANUAL)
        with self.assertRaises(TimeoutError):
            session.run()
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(factory.call_args.args[1].is_set())
        self.assertEqual(session.filled["buy"], 1)
        self.assertFalse(outstanding(self.profile))

    def test_buyback_replaces_only_the_remaining_amount_after_cancellation(self):
        plan = Plan(
            "MEXC",
            "Buyback",
            D(10),
            1,
            D("0.2"),
            limit=D("0.56"),
            clip=D(6),
            participation=D(10),
            limits=LIMITS,
        )
        client = self.clients[plan.venue].return_value
        client.preflight.side_effect = [
            BOOK,
            replace(BOOK, total_firo=D(105), usdt=D("97.2505"), total_usdt=D("97.2505")),
        ]
        client.submit.side_effect = lambda t: (
            report(t, t.qty, terminal=True) if self.now else report(t, 2)
        )
        client.query.side_effect = lambda t: report(t, 3)
        client.cancel.side_effect = lambda t: report(t, 5, terminal=True)

        def executions(t, response):
            if t.qty != 6 or response.filled != 5:
                return fills(t, response)
            # The final two FIRO are a new execution after the observed partial.
            (first,) = fills(t, report(t, 3))
            (last,) = fills(t, report(t, 2))
            return first, replace(last, trade_id="late")

        client.fills.side_effect = executions
        session = self.session(plan)
        session.run()
        first, second = [c.args[0] for c in client.submit.call_args_list]
        self.assertEqual((first.qty, second.qty), (6, 5))
        self.assertTrue(first.maker and second.maker)
        self.assertNotEqual(first.client_id, second.client_id)
        client.cancel.assert_called_once_with(first)
        self.assertEqual(session.filled["buy"], plan.total)
        self.assertFalse(outstanding(self.profile))

    def test_liquidation_waits_for_a_valid_slice_and_leaves_subminimum_dust(self):
        plan = Plan(
            "NonKYC",
            "Liquidation",
            D(3),
            2,
            D("0.2"),
            limit=D("0.55"),
            clip=D(3),
            participation=D(10),
            limits=LIMITS,
        )
        client = self.clients[plan.venue].return_value
        client.submit.side_effect = lambda t: report(t, t.qty, terminal=True)
        client.preflight.side_effect = lambda: (
            replace(BOOK, total_firo=D("97.9"), firo=D("97.9"), total_usdt=D("101.15521"))
            if client.submit.called
            else BOOK
        )
        session = self.session(plan)
        session.run()
        client.submit.assert_called_once()
        ticket = client.submit.call_args.args[0]
        self.assertEqual((ticket.side, ticket.qty, ticket.maker), ("sell", D("2.1"), False))
        self.assertEqual(session.filled["sell"], ticket.qty)
        self.assertEqual(self.now, 120)
        self.assertFalse(outstanding(self.profile))

    def test_range_requotes_against_independent_fill_caps_then_stops(self):
        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = report
        client.query.side_effect = lambda t: report(t, 1)
        client.cancel.side_effect = lambda t: report(
            t, (3 if t.side == "buy" else 1) if self.now == 12 else t.qty, terminal=True
        )
        after = replace(BOOK, firo=D(102), total_firo=D(102), usdt=D("98.922"), total_usdt=D("98.922"))
        client.preflight.side_effect = [BOOK, BOOK, after, after]
        session = self.session(RANGE)
        session.run()
        bid, ask, next_bid, next_ask = tickets = [c.args[0] for c in client.submit.call_args_list]
        self.assertEqual([t.side for t in tickets], ["buy", "sell", "buy", "sell"])
        self.assertEqual([t.qty for t in tickets], [4, 4, 3, 4])
        self.assertEqual(len({t.client_id for t in tickets}), 4)
        self.assertLess(bid.price, ask.price)
        self.assertLess(next_bid.price, next_ask.price)
        self.assertEqual(
            client.preflight.call_args_list,
            [
                call(),
                call(allow=bid, bounds=(RANGE.lower, RANGE.upper)),
                call(),
                call(allow=next_bid, bounds=(RANGE.lower, RANGE.upper)),
            ],
        )
        self.assertEqual(session.filled, {"buy": 6, "sell": 5})
        self.assertFalse(outstanding(self.profile))

    def test_second_leg_rechecks_changed_depth_and_cleans_up_the_first(self):
        client = self.clients[RANGE.venue].return_value
        client.preflight.side_effect = [BOOK, replace(BOOK, ask_qty=D(1))]
        client.cancel.side_effect = lambda t: self.stop.set() or report(t, terminal=True)
        session = self.session(RANGE)
        session.run()
        session.notify.assert_any_call("The book changed before the ask. Canceling the bid.")
        client.submit.assert_called_once()
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertFalse(outstanding(self.profile))

    def test_range_stops_after_immediate_zero_fill_instead_of_selling_alone(self):
        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = lambda t: report(t, terminal=True)
        with self.assertRaisesRegex(TradingError, "closed early"):
            self.session(RANGE).run()
        client.submit.assert_called_once()
        self.assertEqual(client.submit.call_args.args[0].side, "buy")
        client.cancel.assert_not_called()
        self.assertFalse(outstanding(self.profile))

    def test_external_cancel_after_partial_fill_stops_requoting(self):
        client = self.clients[RANGE.venue].return_value
        client.query.side_effect = lambda t: report(t, 1, terminal=True)
        session = self.session(RANGE)
        with self.assertRaisesRegex(TradingError, "closed early"):
            session.run()
        self.assertEqual(client.submit.call_count, 2)
        client.cancel.assert_called_once_with(client.submit.call_args.args[0])
        self.assertEqual(session.filled, {"buy": 1, "sell": 0})
        self.assertFalse(outstanding(self.profile))

    def test_range_rechecks_cover_for_more_than_the_first_clip(self):
        client = self.clients[RANGE.venue].return_value
        for market in (replace(BOOK, usdt=D(3)), replace(BOOK, firo=D(5))):
            with self.subTest(market=market):
                client.preflight.return_value = market
                with self.assertRaisesRegex(TradingError, "Insufficient"):
                    self.session(RANGE).run()
                client.submit.assert_not_called()
                self.assertFalse(outstanding(self.profile))

    def test_range_stops_if_remaining_cover_disappears_between_cycles(self):
        client = self.clients[RANGE.venue].return_value
        client.query.side_effect = lambda t: report(t, 1)
        client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, firo=D(4), total_usdt=D("100.011"))]
        client.cancel.side_effect = lambda t: report(t, 1, terminal=True)
        session = self.session(RANGE)
        with self.assertRaisesRegex(TradingError, "Insufficient"):
            session.run()
        self.assertEqual(session.filled, {"buy": 1, "sell": 1})
        self.assertEqual(client.submit.call_count, 2)
        self.assertFalse(outstanding(self.profile))

    def test_midpoint_leaves_bracket_and_both_orders_are_cancelled(self):
        client = self.clients[RANGE.venue].return_value
        client.preflight.side_effect = [BOOK, BOOK, replace(BOOK, bid=D(".61"), ask=D(".62"))]
        with self.assertRaisesRegex(TradingError, "range"):
            self.session(RANGE).run()
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(
            client.preflight.call_args,
            call(
                resting=tuple(c.args[0] for c in client.submit.call_args_list),
                bounds=(RANGE.lower, RANGE.upper),
            ),
        )
        self.assertEqual(client.cancel.call_args_list, client.submit.call_args_list)
        self.assertFalse(outstanding(self.profile))

    def test_second_leg_timeout_and_unknown_first_cancel_block_new_sessions(self):
        def submit(ticket):
            if ticket.side == "sell":
                raise TimeoutError
            return report(ticket)

        def cancel(ticket):
            if ticket.side == "buy":
                raise TimeoutError
            return report(ticket, terminal=True)

        client = self.clients[RANGE.venue].return_value
        client.submit.side_effect = submit
        client.cancel.side_effect = cancel
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.session(RANGE).run()
        self.assertEqual(client.submit.call_count, 2)
        self.assertEqual(client.cancel.call_args_list, client.submit.call_args_list)
        bid = client.submit.call_args_list[0].args[0]
        self.assertEqual(outstanding(self.profile), (bid,))
        with self.assertRaises(TradingError):
            self.session(MANUAL).run()
        self.clients["MEXC"].assert_not_called()
        with self.assertRaises(TradingError):
            resolve(self.profile, self.entry, RANGE.venue, cancel=False)
        self.assertEqual(outstanding(self.profile), (bid,))
        client.cancel.side_effect = lambda t: report(t, terminal=True)
        resolve(self.profile, self.entry, RANGE.venue, cancel=True)
        self.assertFalse(outstanding(self.profile))
