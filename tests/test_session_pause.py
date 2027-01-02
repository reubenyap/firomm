"""A failed request ends the quote cycle, not the session. Real clients on the fake exchanges."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from http.client import IncompleteRead
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import MagicMock, Mock

from firomm import nonkyc_http, reads, trading
from firomm.biconomy_trade import BiconomyError
from firomm.execution import Ticket, TradingError, history, new_id, outstanding, pending, reserve
from firomm.mexc_http import MexcError
from firomm.model import EPOCH
from firomm.reads import ReadError
from firomm.trading import OPEN_WARNING, Plan, Session
from firomm.vault import Entry
from tests import borrow, test_cancel_retry
from tests.test_cancel_retry import LOST, MexcDesk, NonKycDesk
from tests.test_nonkyc_feed import depth, level
from tests.test_nonkyc_trade import INFO
from tests.test_refused_orders import RefusalScenarios
from tests.test_trading import RANGE, report

ENDED = "Session ended. Bought 0 FIRO, sold 0 FIRO."
READ_FAILED = "{venue} read failed. Check the connection and response format."
PAUSED = "Paused. {venue} gave no usable answer. FiroMM has no orders on the exchange."
# What each create of a pair met: our open sides, then the journal's unresolved sides.
PAIR = [("buy", [], ["buy"]), ("sell", ["buy"], ["buy", "sell"])]


class Watched:
    """A desk that records what each create met, with balances that follow the fills."""

    def setUp(self):
        super().setUp()
        self.created = []
        self.paused = []  # Per pause: the seconds it waits for and the requests sent before it.
        self.stop_when_paused = False
        place, answer = self.exchange._place, self.exchange._answer

        def placed(client_id, side, *order, **extra):
            unresolved = outstanding(self.profile)
            # The journal holds the intent before the order reaches the exchange.
            self.assertEqual(unresolved[-1].client_id, client_id)
            self.assertNotIn(client_id, self.exchange.orders)
            self.created.append((side, self.exchange.live(), [t.side for t in unresolved]))
            return place(client_id, side, *order, **extra)

        def answered(kind, *request):
            status, reply = answer(kind, *request)
            if kind in ("balances", "account"):
                key = "available" if kind == "balances" else "free"
                rows = reply if kind == "balances" else reply["balances"]
                rows = [
                    dict(row, **{key: str(D(row[key]) + change)})
                    for row, change in zip(rows, self.traded(), strict=True)
                ]
                reply = rows if kind == "balances" else dict(reply, balances=rows)
            return status, reply

        self.exchange._place, self.exchange._answer = placed, answered

    def traded(self):
        """The FIRO and USDT that the fills so far have added to the account."""
        firo = usdt = D(0)
        for order in self.exchange.orders.values():
            sign = 1 if order["side"] == "buy" else -1
            for trade in order["trades"]:
                firo += sign * D(trade.get("quantity", trade.get("qty")))
                usdt -= sign * D(trade.get("totalWithFee", trade.get("quoteQty")))
        return firo, usdt

    def wait(self, seconds):
        if self.updates[-1].phase == "Paused":
            # A pause begins with nothing open on the exchange and nothing unresolved.
            self.assertEqual((self.exchange.live(), outstanding(self.profile)), ([], ()))
            self.paused.append((seconds, len(self.exchange.requests)))
            if self.stop_when_paused:
                self.stop.set()
        return super().wait(seconds)

    def waited(self):
        return [seconds for seconds, _ in self.paused]

    def failing(self, kinds, action, *, after=0, times=1):
        """A fault for the fake exchange: requests of these kinds go wrong, after some good ones."""
        left = {"good": after, "bad": times}

        def fault(kind, side):
            if kind not in kinds or not left["bad"]:
                return None
            if left["good"]:
                left["good"] -= 1
                return None
            left["bad"] -= 1
            return action() if callable(action) else action

        return fault

    def late(self, seconds):
        """The reply arrives, this many seconds after the request left."""
        return lambda: setattr(self, "now", self.now + seconds)

    def run_with(self, fault, *, resting=True):
        """Run a session whose fault starts once both quotes rest, or with its first request."""
        if resting:
            return self.run_pair(lambda: setattr(self.exchange, "fault", fault))
        self.exchange.fault = fault
        return self.run_pair(None)


class PauseScenarios:
    """Each scenario runs on both venues through the real client and transport code."""

    def transient_faults(self):
        """One request that gets no usable answer: what happened, its kind and how to inject it."""
        yield "a status check that cannot connect", ("lookup",), OSError("unreachable"), {}
        yield "a status check whose reply is lost", ("lookup",), LOST, {}
        yield "a status check answered HTTP 502", ("lookup",), (502, {}, {}), {}
        yield "a status check that takes over five seconds", ("lookup",), self.late(6), {}
        yield "a balance read that times out", (self.balances,), TimeoutError(), {}
        yield "a depth read answered HTTP 500", (self.depth,), (500, {}, {}), {}
        yield "a depth reply that arrives after two seconds", (self.depth,), self.late(2.5), {}
        # The two status checks read the clock without timing it. The account check does.
        clocks = {"after": 2, "times": self.slow_clocks}
        yield "a slow public clock in the account check", ("time",), self.late(1.3), clocks
        yield "an account check that takes over 25 seconds", self.checks, self.late(4.5), {"times": 6}

    def test_one_failed_request_ends_the_quote_cycle_and_not_the_session(self):
        for label, kinds, action, options in self.transient_faults():
            with self.subTest(fault=label):
                self.setUp()  # Every case gets a desk of its own.
                outcome = self.run_with(self.failing(kinds, action, **options))
                # It quoted again after the pause, so the end names no unanswered check.
                self.assertEqual(outcome, ENDED)
                # Each bid met no open order of ours and a journal with nothing else
                # unresolved. So both closures were verified before the second pair.
                self.assertEqual(self.created, PAIR * 2)
                self.assertEqual(self.exchange.count("cancel"), 4)
                self.assertEqual(self.exchange.live(), [])
                self.assertIsNone(pending(self.profile))
                pauses = [line for line in self.lines if line.startswith("Paused.")]
                self.assertEqual(pauses, [PAUSED.format(venue=self.venue) + " Next check in 12 s."])
                self.assertEqual(self.lines.count("Quoting again."), 1)
                self.assertEqual(self.waited(), [12])
                # It ended at its confirmed time. The pause moved nothing.
                elapsed = self.now - self.updates[0].started
                self.assertAlmostEqual(elapsed, self.plan.minutes * 60, places=6)

    def test_a_refusal_a_rate_limit_or_a_limit_reached_still_ends_the_session(self):
        venue = self.venue
        failed = READ_FAILED.format(venue=venue)

        def another_order():
            rows = self.exchange._answer("orders", "GET", "", None)[1]
            other = {key: "other" for key in rows[0] if key.lower().endswith("id")}
            return 200, {}, [*rows, dict(rows[0], **other)]

        for label, kinds, action, text in (
            ("a rate limit", ("lookup",), (429, {"Retry-After": "1"}, {}), f"{venue} rate limit."),
            ("a client error", ("lookup",), (401, {}, {}), f"{venue} read refused (HTTP 401)."),
            ("an error in the reply", (self.balances,), (200, {}, {"error": {"code": 1}}), failed),
            ("a page that is not JSON", (self.fees,), (200, {}, b"<html>busy</html>"), failed),
            ("the network guard", ("lookup",), PermissionError("Network disabled"), failed),
            ("another order on the account", ("orders",), another_order, self.other_order),
            (
                "a fee above the ceiling",
                (self.fees,),
                self.dear,
                "The exchange fee exceeds the confirmed ceiling.",
            ),
            (
                "the loss stop",
                (self.depth,),
                lambda: self.book("0.2", "0.21", 11),
                f"Daily loss stop. Check {venue} orders and wait until the next UTC day.",
            ),
        ):
            with self.subTest(end=label):
                self.setUp()  # Every case gets a desk of its own.
                outcome = self.run_with(self.failing(kinds, action))
                self.assertIsInstance(outcome, (TradingError, ReadError))
                self.assertEqual(str(outcome), text)
                self.assertEqual(self.created, PAIR)
                self.assertEqual(self.exchange.live(), [])
                self.assertIsNone(pending(self.profile))
                self.assertEqual(self.paused, [])
                self.assertFalse(any(line.startswith("Paused.") for line in self.lines))

    def test_a_rate_limit_or_a_refusal_met_while_cancelling_ends_the_session_too(self):
        refused = (401, {}, {})
        for label, unreachable, reply, retries in (
            ("a rate limit", 1, (429, {"Retry-After": "5"}, {}), [self.reported_pause(5) + 1]),
            ("a client error", 1, refused, [2]),
            # Neither lookup of the first attempt can connect. The second attempt is refused.
            ("a client error on the second attempt", 3, refused, [2, 5]),
        ):
            with self.subTest(met=label):
                self.setUp()  # Every case gets a desk of its own.
                # The status check cannot connect. A lookup of the cancellation that follows
                # gets this reply, and the next attempt closes both orders.
                replies = iter([OSError("unreachable")] * unreachable + [reply])
                fault = self.failing(("lookup",), replies.__next__, times=unreachable + 1)
                outcome = self.run_with(fault)
                # With both closures verified, the failed request ends the session as before.
                self.assertIsInstance(outcome, ReadError)
                self.assertEqual(str(outcome), READ_FAILED.format(venue=self.venue))
                self.assertEqual(self.waits(), retries)
                self.assertEqual(self.created, PAIR)
                self.assertEqual(self.exchange.count("cancel"), 2)
                self.assertEqual(self.exchange.live(), [])
                self.assertIsNone(pending(self.profile))
                self.assertEqual(self.paused, [])
                self.assertFalse(any(line.startswith("Paused.") for line in self.lines))

    def test_a_cancellation_the_exchange_refuses_outright_ends_the_session_too(self):
        for status in (401, 403):
            with self.subTest(status=status):
                self.setUp()  # Every case gets a desk of its own.
                met = []

                def fault(kind, side, status=status, met=met):
                    # The status check cannot connect. The first cancellation request that
                    # follows is refused, and the next attempt closes both orders.
                    if kind == "lookup" and not met:
                        met.append(kind)
                        return OSError("unreachable")
                    if kind == "cancel" and met == ["lookup"]:
                        met.append(kind)
                        return status, {}, {}
                    return None

                outcome = self.run_with(fault)
                # The venue client raises nothing for the refusal. The session still ends.
                self.assertIsInstance(outcome, ReadError)
                self.assertEqual(str(outcome), READ_FAILED.format(venue=self.venue))
                self.assertEqual(self.created, PAIR)
                self.assertEqual(self.exchange.live(), [])
                self.assertIsNone(pending(self.profile))
                self.assertEqual(self.paused, [])

    def test_a_failure_between_the_bid_and_the_ask_cancels_the_bid_before_the_pause(self):
        # The first account check reads the balances. The one before the ask cannot.
        lost = self.failing((self.balances,), TimeoutError(), after=1)
        self.assertEqual(self.run_with(lost, resting=False), ENDED)
        self.assertEqual(self.created, [("buy", [], ["buy"]), *PAIR])
        self.assertEqual(self.exchange.count("cancel"), 3)
        self.assertEqual(self.waited(), [12])
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_one_shot_order_still_ends_with_the_error(self):
        self.plan = Plan(
            self.venue,
            "Limit buy",
            D(5),
            1,
            self.plan.fee_pct,
            limit=D("0.54"),
            limits=self.plan.limits,
        )
        outcome = self.run_with(self.failing(("lookup",), OSError("unreachable")), resting=False)
        # A second cycle would place the whole order again, so the session ends as before.
        self.assertIsInstance(outcome, ReadError)
        self.assertEqual(str(outcome), READ_FAILED.format(venue=self.venue))
        self.assertEqual(self.created, [("buy", [], ["buy"])])
        self.assertEqual(self.paused, [])
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_stop_or_the_end_of_the_session_during_a_pause_sends_nothing_more(self):
        def slow():
            self.now += 4  # This status check fails after four seconds.
            return OSError("unreachable")

        # The last status check of the session starts one interval before its end.
        last = 2 * (self.plan.minutes * 60 // trading.INTERVAL - 2)
        for stop, good, failure in ((True, 0, OSError("unreachable")), (False, last, slow)):
            with self.subTest(stop=stop):
                self.setUp()  # Every case gets a desk of its own.
                self.stop_when_paused = stop
                fault = self.failing(("lookup",), failure, after=good)
                # A session that is still paused at its end says so.
                unanswered = f" {self.venue} gave no usable answer to the last check."
                self.assertEqual(self.run_with(fault), ENDED + unanswered)
                ((seconds, sent),) = self.paused
                self.assertEqual(len(self.exchange.requests), sent)
                self.assertEqual(self.created, PAIR)
                self.assertEqual(self.exchange.live(), [])
                # A next check is only announced when the session lasts long enough for it.
                line = PAUSED.format(venue=self.venue) + (" Next check in 12 s." if stop else "")
                self.assertIn(line, self.lines)
                self.assertNotIn("Quoting again.", self.lines)
                if not stop:
                    # The pause lasted the eight seconds left. The end time did not move.
                    self.assertEqual(seconds, 8)
                    self.assertEqual(self.now - self.updates[0].started, self.plan.minutes * 60)

    def test_a_session_that_never_gets_an_answer_still_ends_at_midnight_utc(self):
        self.exchange.fault = lambda kind, side: OSError("unreachable")
        # EPOCH is midnight UTC. The preview read the exchange clock 40 seconds before it.
        outcome = self.run_pair(None, preview_ms=EPOCH - 40_000)
        self.assertEqual(outcome, ENDED + " Stopped at midnight UTC, when the daily limits reset.")
        # The third pause lasted the four seconds left of the day, not of the session.
        self.assertEqual(self.waited(), [12, 24, 4])
        started = self.updates[0].started
        self.assertEqual(self.now - started, 40)
        # The monitor counted down to midnight from the start.
        self.assertEqual({update.deadline for update in self.updates}, {started + 40})
        self.assertEqual(self.created, [])

    def test_a_failed_request_that_comes_with_a_stop_request_ends_without_a_pause(self):
        def stopped():
            self.stop.set()
            return OSError("unreachable")

        self.assertEqual(self.run_with(self.failing(("lookup",), stopped)), ENDED)
        self.assertEqual(self.paused, [])
        self.assertFalse(any(line.startswith("Paused.") for line in self.lines))
        self.assertEqual(self.created, PAIR)
        self.assertEqual(self.exchange.live(), [])

    def test_a_failed_price_check_after_a_fill_pauses_before_the_next_pair(self):
        RefusalScenarios.settle_on_the_fake_clock(self)

        def filled():
            # One FIRO of the bid trades. Both quotes are cancelled and the fill is settled.
            # The price check that follows, with nothing on the exchange, gets HTTP 500.
            self.exchange.fill("buy", 1)
            self.exchange.fault = self.failing((self.depth,), (500, {}, {}))

        outcome = self.run_pair(filled)
        self.assertEqual(outcome, "Session ended. Bought 1 FIRO, sold 0 FIRO.")
        self.assertEqual(self.exchange.requests[self.paused[0][1] - 1][0], self.depth)
        self.assertEqual(self.waited(), [12])
        self.assertEqual(self.created, PAIR * 2)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_rate_limit_or_a_refusal_at_the_price_check_after_a_fill_ends_the_session(self):
        for label, reply, text in (
            ("a rate limit", (429, {"Retry-After": "1"}, {}), f"{self.venue} rate limit."),
            ("a client error", (401, {}, {}), f"{self.venue} read refused (HTTP 401)."),
        ):
            with self.subTest(met=label):
                self.setUp()  # Every case gets a desk of its own.
                RefusalScenarios.settle_on_the_fake_clock(self)

                def filled(reply=reply):
                    # One FIRO of the bid trades. Both quotes are cancelled and the fill is
                    # settled. The price check that follows gets this reply.
                    self.exchange.fill("buy", 1)
                    self.exchange.fault = self.failing((self.depth,), reply)

                outcome = self.run_pair(filled)
                self.assertIsInstance(outcome, ReadError)
                self.assertEqual(str(outcome), text)
                # That price check was the last request. No pause followed it.
                self.assertEqual(self.exchange.requests[-1][0], self.depth)
                self.assertEqual(self.paused, [])
                self.assertEqual(self.created, PAIR)
                self.assertEqual(self.exchange.live(), [])
                self.assertIsNone(pending(self.profile))

    def test_a_failed_price_check_after_a_refusal_met_while_cancelling_ends_the_session(self):
        RefusalScenarios.settle_on_the_fake_clock(self)

        def filled():
            # One FIRO of the bid trades and the status check sees it. The first lookup of the
            # cancellation is refused and the next attempt closes both quotes. The price
            # check that follows gets a server error.
            self.exchange.fill("buy", 1)
            refused = self.failing(("lookup",), (401, {}, {}), after=1)
            failed = self.failing((self.depth,), (500, {}, {}))
            self.exchange.fault = lambda kind, side: refused(kind, side) or failed(kind, side)

        outcome = self.run_pair(filled)
        # A pause would follow the server error alone. After the refusal it ends the session.
        self.assertIsInstance(outcome, ReadError)
        self.assertEqual(str(outcome), f"{self.venue} read refused (HTTP 500).")
        self.assertEqual(self.paused, [])
        self.assertEqual(self.created, PAIR)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_the_wait_doubles_with_each_failed_cycle_in_a_row_and_starts_over_after_a_good_one(self):
        self.plan = replace(self.plan, minutes=30)
        # Seven account checks in a row cannot read the clock. Nothing is on the exchange.
        outage = self.failing(("time",), OSError("unreachable"), times=7)
        # Much later one status check of the third pair fails, after a cycle without a failure.
        once = self.failing(("lookup",), OSError("unreachable"))

        def fault(kind, side):
            return outage(kind, side) or (once(kind, side) if len(self.created) == 4 else None)

        self.assertEqual(self.run_with(fault, resting=False), ENDED)
        waits = [12, 24, 48, 96, 192, 300, 300, 12]
        self.assertEqual(self.waited(), waits)
        said = [line.rpartition(" Next check in ")[2] for line in self.lines if "Paused." in line]
        self.assertEqual(said, [f"{wait} s." for wait in waits])
        # Seven clock reads and nothing else had gone out when the seventh pause began.
        self.assertEqual(self.paused[6][1], 7)
        self.assertEqual(self.created[:6], PAIR * 3)
        self.assertEqual(self.lines.count("Quoting again."), 2)
        self.assertEqual(self.exchange.live(), [])

    def test_a_capped_plan_never_fills_beyond_its_cap_across_a_pause(self):
        RefusalScenarios.settle_on_the_fake_clock(self)
        self.plan = replace(self.plan, total=self.cap)
        bids = []

        def taken():
            # Somebody sells into each bid in full as soon as both quotes rest.
            bid = next(o for o in self.exchange.orders.values() if o["open"] and o["side"] == "buy")
            bids.append(D(bid["qty"]))
            self.exchange.fill("buy", bid["qty"])
            if len(bids) == 1:
                # The status check after the first fill is lost.
                self.exchange.fault = self.failing(("lookup",), OSError("unreachable"))
            self.resting = taken

        outcome = self.run_pair(taken)
        self.assertEqual(
            outcome, f"Session ended. Bought {self.cap} FIRO, sold 0 FIRO. Reached the buy cap."
        )
        # The bid after the pause was sized by what the first fill had left of the cap.
        self.assertEqual(bids, [self.plan.clip, self.cap - self.plan.clip])
        self.assertEqual(self.traded()[0], self.cap)
        self.assertEqual(self.waited(), [12])
        self.assertEqual(self.created, PAIR * 2)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_buyback_never_orders_beyond_max_per_order_or_its_cap_across_a_pause(self):
        RefusalScenarios.settle_on_the_fake_clock(self)
        # 15 FIRO over three minutes, in orders of at most 5 FIRO.
        self.plan = Plan(
            self.venue,
            "Buyback",
            D(15),
            3,
            self.plan.fee_pct,
            limit=D("0.55"),
            clip=D(5),
            participation=D(10),
            limits=self.plan.limits,
        )
        bids = []

        def taken():
            # Somebody sells into each bid in full as soon as it rests.
            bid = next(o for o in self.exchange.orders.values() if o["open"])
            bids.append(D(bid["qty"]))
            self.exchange.fill("buy", bid["qty"])
            self.resting = taken

        # After the first bid, three account checks in a row cannot read the balances.
        self.exchange.fault = self.failing((self.balances,), TimeoutError(), after=1, times=3)
        outcome = self.run_pair(taken)
        self.assertEqual(outcome, "Session ended. Bought 15 FIRO, sold 0 FIRO. Reached the buy cap.")
        self.assertEqual(self.waited(), [12, 24, 48])
        # The schedule had released 3 FIRO at the start and 9 more when the pauses ended.
        # Each bid after them is still at most Max per order, and the last is what the cap left.
        self.assertEqual(bids, [3, 5, 5, 2])
        self.assertEqual(self.traded()[0], 15)
        self.assertEqual(self.created, [("buy", [], ["buy"])] * 4)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_risk_level_places_the_same_order_size_before_and_after_a_pause(self):
        market = trading.CLIENTS[self.venue](self.entry, Event()).preflight()
        self.now += trading.INTERVAL  # A session starts one interval after its account check.
        # Five USDT on each side. The level's own share of the NonKYC account is too small.
        entered = {"depth_usdt": D(5)}
        plan = trading.suggest(self.venue, "Two-sided range", market, entered=entered, level="Cautious")
        # The level's own sizes, range and limits, for three minutes instead of its hour.
        self.plan = replace(plan, minutes=3)
        self.assertEqual(self.run_with(self.failing(("lookup",), OSError("unreachable"))), ENDED)
        self.assertEqual(self.waited(), [12])
        # A pair before the pause and a pair after it, every order of the level's size.
        # The desk checked that the pause began with nothing open and nothing unresolved.
        self.assertEqual(self.created, PAIR * 2)
        sizes = [D(order["qty"]) for order in self.exchange.orders.values()]
        self.assertEqual(sizes, [self.plan.clip] * 4)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_failed_trade_read_in_cleanup_still_ends_the_session_with_its_own_error(self):
        RefusalScenarios.settle_on_the_fake_clock(self)
        lost = self.failing(("lookup",), OSError("unreachable"))
        unread = self.failing(("fills",), OSError("unreachable"), times=99)

        def filled():
            # One FIRO of the bid trades. The status check is lost, and so is every trade read.
            self.exchange.fill("buy", 1)
            self.exchange.fault = lambda kind, side: lost(kind, side) or unread(kind, side)

        outcome = self.run_pair(filled)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), trading.FILLS_UNVERIFIED.format(venue=self.venue))
        self.assertEqual(self.paused, [])
        self.assertEqual(self.created, PAIR)
        self.assertEqual(self.exchange.live(), [])
        self.assertEqual([ticket.side for ticket in outstanding(self.profile)], ["buy"])

    def test_an_older_order_book_keeps_the_session_paused_until_a_newer_one_arrives(self):
        self.plan = replace(self.plan, minutes=3)
        seen = []

        def older():
            # Three books older than the one both quotes were priced from. A bid priced
            # from any of them would cross the real ask.
            seen.append(len(self.created))
            return self.book("0.57499", "0.58500", 6 + len(seen))

        self.assertEqual(self.run_with(self.failing((self.depth,), older, times=3)), ENDED)
        # The first cancelled the resting pair. The next two met no order and placed none.
        self.assertEqual(seen, [2, 2, 2])
        self.assertEqual(self.waited(), [12, 24, 48])
        self.assertEqual(self.created, PAIR * 2)
        # The second pair has the prices of the first: both come from the newest book.
        for side in ("buy", "sell"):
            prices = {o["price"] for o in self.exchange.orders.values() if o["side"] == side}
            self.assertEqual(len(prices), 1)
        self.assertEqual(self.exchange.live(), [])


class NonKycPauseTests(Watched, NonKycDesk, PauseScenarios, unittest.TestCase):
    balances, depth, fees = "balances", "orderbook", "tradingfees"
    checks = ("info", "orders", "triggers", "balances", "tradingfees", "orderbook")
    slow_clocks = 2  # The client reads a slow public clock once more.
    cap = D(5)
    other_order = "Resolve all other NonKYC FIRO/USDT orders first."

    @staticmethod
    def dear():
        return 200, {}, {"makerFee": "0.15", "takerFee": "0.3"}

    def test_the_local_request_budget_does_not_end_a_session_after_a_short_outage(self):
        # The reply to the ask's create is lost and the link stays down for three seconds.
        # The cancellation attempts that follow share the ten-second request window with
        # both account checks, so FiroMM's own budget holds one request back. NonKYC itself
        # sent no rate limit, so the session pauses.
        down = {}

        def fault(kind, side):
            if not down:
                if (kind, side) == ("create", "sell"):
                    down["until"] = self.now + 3
                    return LOST
                return None
            return OSError("unreachable") if self.now < down["until"] else None

        self.assertEqual(self.run_with(fault, resting=False), ENDED)
        self.assertEqual(self.waits(), [2, 5, 4])
        self.assertEqual(self.waited(), [12])
        self.assertEqual(self.created, PAIR * 2)
        self.assertEqual(self.exchange.live(), [])

    def book(self, bid, ask, sequence, *, age=0):
        stamp = self.exchange.server_ms() - age
        levels = {"bids": [level(bid, "100")], "asks": [level(ask, "10")]}
        return 200, {}, depth(sequence=str(sequence), timestamp=stamp, marketid=INFO["id"], **levels)

    def transient_faults(self):
        yield from super().transient_faults()
        stale = (self.depth,), lambda: self.book("0.54999", "0.56", 10, age=2500), {}
        yield "a depth reply stamped more than two seconds ago", *stale

        def crowded():
            # Another window has used the request budget, so the slow clock is not read again.
            for _ in range(6):
                nonkyc_http._budget()
            self.now += 1.3

        yield "a slow public clock with no room to read it again", ("time",), crowded, {"after": 2}


class MexcPauseTests(Watched, MexcDesk, PauseScenarios, unittest.TestCase):
    balances, depth, fees = "account", "depth", "tradeFee"
    checks = ("defaultSymbols", "exchangeInfo", "selfSymbols", "account", "tradeFee", "orders")
    slow_clocks = 1
    cap = D(15)
    other_order = "Resolve all other FIRO/USDT orders on MEXC before trading."

    @staticmethod
    def dear():
        return 200, {}, {"code": 0, "data": {"makerCommission": 0, "takerCommission": 0.002}}

    def book(self, bid, ask, sequence):
        return 200, {}, {"lastUpdateId": sequence, "bids": [[bid, "100"]], "asks": [[ask, "100"]]}

    def test_a_book_with_under_a_millisecond_left_pauses_the_session_like_an_expired_one(self):
        # The first depth reply arrives half a millisecond before the book's two seconds end.
        late = self.failing((self.depth,), self.late(1.9995))
        self.assertEqual(self.run_with(late, resting=False), ENDED)
        # The bid was journaled and never sent. The pair after the pause is the first one placed.
        self.assertIn("/  Not sent  /", history(self.profile))
        self.assertEqual(self.waited(), [12])
        self.assertEqual(self.created, PAIR)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))


class LoopTests(unittest.TestCase):
    """The loop itself, with a scripted client or none."""

    def test_a_biconomy_session_pauses_for_the_same_failed_requests(self):
        # Biconomy has no fake exchange here. Its requests share the transport that sets the mark.
        desk = borrow(self, test_cancel_retry.CleanupTests)
        failed = iter([BiconomyError("Biconomy read timed out.", transient=True)])

        def query(ticket):
            if error := next(failed, None):
                raise error
            return report(ticket)

        desk.client.query.side_effect = query
        desk.client.cancel.side_effect = lambda ticket: report(ticket, terminal=True)
        self.assertEqual(desk.run_plan(replace(RANGE, venue="Biconomy")), ENDED)
        self.assertIn(PAUSED.format(venue="Biconomy") + " Next check in 12 s.", desk.lines)
        self.assertEqual(desk.client.submit.call_count, 4)
        self.assertEqual(desk.client.cancel.call_count, 4)
        self.assertIsNone(pending(desk.profile))

    def test_the_pause_refuses_while_an_order_is_open_or_unresolved(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        stop, lines = Mock(), []
        session = Session(profile, Entry("test-key", "test-secret"), RANGE, stop, lines.append)
        ticket = Ticket("NonKYC", "buy", D("0.54"), D(3), new_id())
        session.active[ticket.client_id] = ticket
        with self.assertRaises(TradingError) as caught:
            session._stand_aside()
        self.assertEqual(str(caught.exception), OPEN_WARNING)
        # Nothing tracked in memory, but the journal still holds an unresolved order.
        session.active.clear()
        reserve(profile, ticket, "test-key")
        with self.assertRaises(TradingError) as caught:
            session._stand_aside()
        self.assertEqual(str(caught.exception), OPEN_WARNING)
        self.assertEqual(lines, [])
        stop.wait.assert_not_called()


class TransientTests(unittest.TestCase):
    """Only a request that was cut off or met a server error may be tried again later."""

    def transient(self, *, status=200, headers=None, body=b"{}", request=None):
        connection = MagicMock()
        connection.request.side_effect = request
        response = connection.getresponse.return_value.__enter__.return_value
        response.status, response.length = status, 0
        response.getheader.side_effect = lambda name, default=None: (headers or {}).get(name, default)
        response.read.side_effect = body if isinstance(body, Exception) else [body]
        with self.assertRaises(ReadError) as caught:
            reads.read_json(
                lambda remaining: connection,
                "/api/v3/time",
                {},
                error=MexcError,
                defer_reads=Mock(),
                account_time=None,
            )
        return caught.exception.transient

    def test_a_cut_connection_and_a_server_error_are_marked_and_nothing_else(self):
        later = {"Retry-After": "30"}
        for expected, reply in (
            (True, {"request": OSError("network unreachable")}),
            (True, {"body": TimeoutError("timed out")}),
            (True, {"body": IncompleteRead(b"{")}),
            (True, {"status": 500}),
            (True, {"status": 503}),
            (True, {"status": 504}),
            # A rate limit, or a pause the exchange asks for, is never resumed over.
            (False, {"status": 503, "headers": later}),
            (False, {"status": 504, "headers": later}),
            (False, {"status": 429, "headers": later}),
            (False, {"status": 418}),
            (False, {"status": 400}),
            (False, {"status": 404}),
            # The network guard refused the connection.
            (False, {"request": PermissionError("Network access is disabled for this operation.")}),
            # A whole reply arrived and cannot be used.
            (False, {"body": b"<html>busy</html>"}),
            (False, {"body": b'{"error": {"code": 1}}'}),
            (False, {"body": b" " * (reads._LIMIT + 1)}),
        ):
            with self.subTest(**{key: str(value)[:40] for key, value in reply.items()}):
                self.assertIs(self.transient(**reply), expected)
