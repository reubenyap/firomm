"""A refused order counts as not placed only once the exchange has repeatedly had no record of it."""

import json
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import MagicMock, Mock, patch

from firomm import execution, live_limits, reads, trading
from firomm.execution import (
    Report,
    Ticket,
    TradingError,
    history,
    mark_refused,
    outstanding,
    pending,
    reconcile,
    record_identity,
    reserve,
)
from firomm.mexc_http import MexcError
from firomm.reads import ReadError
from firomm.trading import OPEN_WARNING, Session, resolve
from firomm.vault import Entry
from tests.test_cancel_retry import LOST, WAITS, MexcDesk, NonKycDesk, Stored
from tests.test_nonkyc_trade import BALANCES
from tests.test_trading import BOOK, MANUAL, RANGE, fills, price_book, report

REFUSED = {400, 401, 403, 404, 405, 406, 410, 411, 413, 414, 415, 422}
ORDER_HINT = "Check the order settings, balances and exchange status, then preview again."
KEY_HINT = "Check that this API key is allowed to trade FIRO/USDT."
UNSENT = " No cancellation request was sent for the buy."
READ_FAILED = "MEXC read failed. Check the connection and response format."
NO_ORDER = " Reason: No such order."  # The scripted client's fixed text for a refused lookup.


def refused(venue, side, status, detail="", hint=ORDER_HINT):
    """The final text once the exchange has also refused the lookup of that order."""
    return (
        f"{venue} refused the {side} order (HTTP {status}{detail}). That order was not placed. {hint}"
    )


def existed(venue, side, status, detail=""):
    """The final text when cleanup found the order on the exchange and closed it."""
    return (
        f"{venue} answered the {side} order with HTTP {status}{detail}, but the order was on the "
        f"exchange. It is closed now. Check {venue} before trading again."
    )


def answered(venue, side, status, detail="", hint=ORDER_HINT):
    """What a warning about an unresolved order adds about the refusal."""
    return f" {venue} answered the {side} order with HTTP {status}{detail}. {hint}"


def asking_again(venue, side, status, wait, attempt):
    """The activity line while only a refused create is left and the exchange has not shown it."""
    return (
        f"{venue} answered the {side} order with HTTP {status}. Checking again in {wait} s "
        f"whether it holds such an order (attempt {attempt})."
    )


def recorded(venue, side, status, found):
    """The activity line written when a refusal is confirmed."""
    return (
        f"{venue} answered the {side} order with HTTP {status} and its lookup "
        f"with HTTP {found}. Recorded as rejected."
    )


class RefusalScenarios:
    """Each scenario runs on both venues through the real client and transport code."""

    def refuse(self, side, reply, *, lookup=None):
        """Answer the create of one side, and optionally every lookup of it, in a given way."""

        def fault(kind, hit):
            if (kind, hit) == ("create", side):
                return reply
            if (kind, hit) == ("lookup", side):
                return lookup(kind, hit) if callable(lookup) else lookup
            return None

        self.exchange.fault = fault

    def settle_on_the_fake_clock(self):
        """NonKYC waits for request capacity before it reads fills. Let that wait pass at once."""
        desk = self

        class Flag(Event):
            def wait(self, timeout=None):
                desk.now += timeout or 0
                return self.is_set()

        self.enterContext(patch.object(trading, "Event", Flag))

    def journal(self, side):
        (line,) = [line for line in history(self.profile).splitlines() if f" {side} " in line]
        return line

    def test_a_refused_bid_is_rejected_once_its_lookup_is_refused_and_never_blocks_the_day(self):
        other = 404 if self.no_order == 400 else 400
        for status, body, detail, hint, found in (
            (400, self.error_body(30004), ", exchange code 30004", ORDER_HINT, None),
            (400, {}, "", ORDER_HINT, other),
            (401, self.error_body(-2015), ", exchange code -2015", KEY_HINT, None),
            (403, b"<html>Forbidden</html>", "", KEY_HINT, 403),
            (422, self.error_body(10**9), "", ORDER_HINT, None),
        ):
            with self.subTest(status=status, body=body, found=found):
                self.now += 60  # Room in the local request budgets for another session.
                self.pauses.clear()
                sent = len(self.exchange.requests)
                self.refuse("buy", (status, {}, body), lookup=found and (found, {}, {}))
                outcome = self.run_pair(None)
                self.assertIsInstance(outcome, TradingError)
                self.assertEqual(str(outcome), refused(self.venue, "buy", status, detail, hint))
                # Cleanup asked three times for that exact order, over seven seconds. The
                # exchange held none, so nothing was cancelled. The ticket is closed in the journal.
                after = self.exchange.requests[sent:]
                self.assertEqual(after.count(("lookup", "buy")), 3)
                self.assertEqual(after[-1], ("lookup", "buy"))
                self.assertEqual(self.exchange.count("cancel"), 0)
                self.assertEqual((self.exchange.orders, self.waits()), ({}, [2, 5]))
                self.assertIsNone(pending(self.profile))
                self.assertIn(f"/  Rejected HTTP {status}  /", history(self.profile).splitlines()[0])
                self.assertEqual(self.updates[-1].active, ())
                self.assertEqual(
                    self.lines[-3:],
                    [
                        asking_again(self.venue, "buy", status, 2, 2),
                        asking_again(self.venue, "buy", status, 5, 3),
                        recorded(self.venue, "buy", status, found or self.no_order),
                    ],
                )
        # The same UTC day is still open: no manual closure stop, and a session can quote again.
        self.now += 60
        market = trading.CLIENTS[self.venue](self.entry, Event(), self.profile).preflight()
        live_limits.check_saved_stop(self.profile, market, venue=self.venue)
        self.assertIn(self.plan.mode, trading.preview(self.plan, market, self.profile))
        self.now += 60
        self.exchange.fault = None
        self.assertEqual(self.run_pair(self.stop.set), "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        self.assertEqual(self.exchange.count("cancel"), 2)
        self.assertIsNone(pending(self.profile))

    def test_a_refused_ask_still_cancels_the_resting_bid(self):
        self.refuse("sell", (400, {}, self.error_body(30005)))
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), refused(self.venue, "sell", 400, ", exchange code 30005"))
        self.assertEqual(self.exchange.count("create"), 2)
        self.assertEqual(self.exchange.count("cancel", "buy"), 1)
        self.assertEqual(self.exchange.count("lookup", "sell"), 3)
        self.assertEqual(self.exchange.count("cancel"), 1)
        self.assertEqual((self.exchange.live(), self.waits()), ([], list(self.pair_waits)))
        self.assertIsNone(pending(self.profile))
        self.assertIn("/  Rejected HTTP 400  /", self.journal("sell"))
        self.assertNotIn("Rejected", self.journal("buy"))
        self.assertIn("filled 0 FIRO", self.journal("buy"))

    def test_a_refused_ask_after_the_bid_traded_names_the_sell_order_and_the_totals(self):
        def traded(kind, side):
            if (kind, side) == ("create", "sell"):
                # One FIRO of the resting bid trades while the ask is on its way.
                self.exchange.fill("buy", 1)
                return 400, {}, self.error_body(30005)
            return None

        self.exchange.fault = traded
        self.settle_on_the_fake_clock()
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(
            str(outcome),
            refused(self.venue, "sell", 400, ", exchange code 30005")
            + " This session bought 1 FIRO and sold 0 FIRO.",
        )
        self.assertEqual((self.exchange.live(), self.waits()), ([], list(self.pair_waits)))
        self.assertIsNone(pending(self.profile))
        self.assertIn("/  Rejected HTTP 400  /", self.journal("sell"))
        self.assertIn("/  filled 1 FIRO  /", self.journal("buy"))
        self.assertEqual(history(self.profile).count("1 fill, average"), 1)
        self.assertEqual(self.exchange.count("fills", "buy"), 1)

    def test_a_refusal_in_a_later_cycle_carries_what_the_session_traded_before(self):
        self.plan = replace(self.plan, minutes=4, max_age=60)

        def later(kind, side):
            if (kind, side) == ("create", "buy") and self.exchange.count("create", "buy") == 2:
                return 400, {}, self.error_body(30004)
            return self.account_reply(kind)

        self.exchange.fault = later
        self.settle_on_the_fake_clock()
        # One FIRO of the first bid trades. The next status check ends that cycle.
        outcome = self.run_pair(lambda: self.bought(1))
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(
            str(outcome),
            refused(self.venue, "buy", 400, ", exchange code 30004")
            + " This session bought 1 FIRO and sold 0 FIRO.",
        )
        self.assertEqual(self.exchange.count("create"), 3)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(history(self.profile).count("Rejected HTTP 400"), 1)

    def stored(self, side):
        """The exchange stores the order and the client still reads HTTP 400."""
        self.refuse(side, Stored((400, {}, self.error_body(30099))))
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), existed(self.venue, side, 400, ", exchange code 30099"))
        # Cleanup found it by its exact ID, cancelled it and verified the closure.
        self.assertEqual(self.exchange.count("cancel", side), 1)
        self.assertEqual((self.exchange.live(), self.pauses), ([], []))
        self.assertTrue(all(not order["open"] for order in self.exchange.orders.values()))
        self.assertIsNone(pending(self.profile))
        self.assertNotIn("Rejected", history(self.profile))
        self.assertRegex(self.journal(side), r"/  (CANCELED|Cancelled)  /  filled 0 FIRO  /")
        self.assertFalse(any("Recorded as rejected" in line for line in self.lines))

    def test_a_bid_the_exchange_stored_and_answered_with_400_is_found_and_closed(self):
        self.stored("buy")
        self.assertEqual(len(self.exchange.orders), 1)
        self.assertEqual(self.exchange.count("cancel"), 1)

    def test_an_ask_the_exchange_stored_and_answered_with_400_is_found_and_closed(self):
        self.stored("sell")
        self.assertEqual(len(self.exchange.orders), 2)
        self.assertEqual(self.exchange.count("cancel"), 2)

    def test_a_stored_order_that_the_first_lookup_does_not_show_yet_is_found_and_closed(self):
        # The exchange stores the bid, answers the create with 400 and, for a moment, the
        # lookup as if it held no such order. One refused lookup must not be believed.
        lag = iter([(self.no_order, {}, {})])
        self.refuse(
            "buy", Stored((400, {}, self.error_body(30099))), lookup=lambda kind, side: next(lag, None)
        )
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), existed(self.venue, "buy", 400, ", exchange code 30099"))
        self.assertEqual(self.waits(), [2])
        self.assertEqual(self.exchange.count("cancel", "buy"), 1)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertNotIn("Rejected", history(self.profile))
        self.assertFalse(any("Recorded as rejected" in line for line in self.lines))

    def test_one_refused_lookup_alone_never_closes_a_refused_order(self):
        # The exchange refuses the first lookup and cannot answer any later one.
        answers = iter([(self.no_order, {}, {})])
        self.refuse(
            "buy",
            (400, {}, self.error_body(30004)),
            lookup=lambda kind, side: next(answers, (500, {}, {})),
        )
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        note = answered(self.venue, "buy", 400, ", exchange code 30004")
        failure = f" Reason: {self.venue} read refused (HTTP 500)."
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + failure + note)
        self.assertEqual(self.exchange.count("lookup", "buy"), 9)
        self.assertEqual(len(outstanding(self.profile)), 1)
        self.assertNotIn("Rejected", history(self.profile))
        self.assertFalse(any("Recorded as rejected" in line for line in self.lines))

    def test_a_refusal_is_confirmed_by_later_attempts_once_its_lookup_is_answered(self):
        # The first lookup times out and the second meets a server error. Neither says
        # anything about the order. The next three are answered.
        unanswered = iter([TimeoutError("timed out"), (503, {}, {})])
        self.refuse(
            "buy", (400, {}, self.error_body(30004)), lookup=lambda kind, side: next(unanswered, None)
        )
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        self.assertEqual(str(outcome), refused(self.venue, "buy", 400, ", exchange code 30004"))
        self.assertEqual(self.waits(), [2, 5, 10, 20])
        self.assertEqual(
            self.lines[-5:],
            [
                *(
                    asking_again(self.venue, "buy", 400, wait, n)
                    for n, wait in enumerate((2, 5, 10, 20), 2)
                ),
                recorded(self.venue, "buy", 400, self.no_order),
            ],
        )
        self.assertEqual(self.exchange.count("lookup", "buy"), 5)
        self.assertEqual((self.exchange.count("create"), self.exchange.count("cancel")), (1, 0))
        self.assertIsNone(pending(self.profile))
        self.assertIn("/  Rejected HTTP 400  /", history(self.profile))
        self.assertEqual((self.updates[-1].active, self.updates[-1].cancel_unsent), ((), ()))

    def test_a_refusal_whose_lookup_is_never_answered_stays_unresolved_and_keeps_its_reason(self):
        self.refuse("buy", (403, {}, self.error_body(700007)), lookup=(500, {}, {}))
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        note = answered(self.venue, "buy", 403, ", exchange code 700007", KEY_HINT)
        failure = f" Reason: {self.venue} read refused (HTTP 500)."
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + failure + note)
        self.assertEqual(self.waits(), WAITS)
        self.assertEqual(self.exchange.count("lookup", "buy"), 9)
        self.assertEqual((self.exchange.count("create"), self.exchange.count("cancel")), (1, 0))
        (ticket,) = outstanding(self.profile)
        self.assertEqual(pending(self.profile), ticket)
        self.assertIn("/  Unknown  /  fill unknown  /", history(self.profile))
        self.assertNotIn("Rejected", history(self.profile))
        self.assertFalse(any("Recorded as rejected" in line for line in self.lines))
        # Cancel pending knows nothing of the refusal. A refused lookup alone closes nothing.
        self.exchange.fault = None
        self.now += 60
        with self.assertRaises(TradingError) as caught:
            resolve(self.profile, self.entry, self.venue, cancel=True)
        unknown = f" Reason: {self.venue} read refused (HTTP {self.no_order})."
        self.assertEqual(str(caught.exception), OPEN_WARNING + UNSENT + unknown)
        self.assertEqual(outstanding(self.profile), (ticket,))

    def test_a_client_error_before_the_lookup_never_confirms_a_refusal(self):
        for early in self.before_lookup:
            with self.subTest(early=early), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.now += 4000
                self.pauses.clear()
                self.exchange.requests.clear()
                answered_create = []

                def early_refusal(kind, side, early=early, answered_create=answered_create):
                    if (kind, side) == ("create", "buy"):
                        answered_create.append(kind)
                        return 400, {}, self.error_body(30004)
                    if answered_create and kind == early:
                        return 403, {}, self.error_body(700002)
                    return None

                self.exchange.fault = early_refusal
                outcome = self.run_pair(None)
                self.assertIsInstance(outcome, TradingError)
                note = answered(self.venue, "buy", 400, ", exchange code 30004")
                failure = f" Reason: {self.venue} read refused (HTTP 403)."
                self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + failure + note)
                self.assertEqual(self.waits(), WAITS)
                # Nine passes stopped at that request. The exact lookup never went out.
                self.assertEqual(self.exchange.requests[-1], (early, None))
                self.assertEqual(self.exchange.count("lookup"), 0)
                self.assertEqual(len(outstanding(self.profile)), 1)
                self.assertNotIn("Rejected", history(self.profile))

    def test_a_refused_ask_keeps_its_reason_when_the_bid_cannot_be_confirmed_closed(self):
        refused_ask = []

        def stuck_bid(kind, side):
            if (kind, side) == ("create", "sell"):
                refused_ask.append(kind)
                return 403, {}, self.error_body(700007)
            # From then on the exchange cannot answer for the resting bid.
            if refused_ask and (kind, side) == ("lookup", "buy"):
                return 500, {}, {}
            return None

        self.exchange.fault = stuck_bid
        outcome = self.run_pair(None)
        self.assertIsInstance(outcome, TradingError)
        note = answered(self.venue, "sell", 403, ", exchange code 700007", KEY_HINT)
        failure = f" Reason: {self.venue} read refused (HTTP 500)."
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + failure + note)
        # Eight waits inside the window. The second lookup of the ask is one more request, so
        # NonKYC's local budget can ask for a short pause in place of one step.
        self.assertEqual(len(self.waits()), len(WAITS))
        self.assertLessEqual(sum(self.waits()), sum(WAITS))
        # The refused ask was confirmed on the third pass and is not asked about again.
        self.assertEqual(self.exchange.count("lookup", "sell"), 3)
        self.assertIn("/  Rejected HTTP 403  /", self.journal("sell"))
        self.assertEqual([ticket.side for ticket in outstanding(self.profile)], ["buy"])
        self.assertEqual(self.exchange.live(), ["buy"])
        retries = [line for line in self.lines if line.startswith("Could not confirm")]
        paused = [line for line in self.lines if "asked for a pause" in line]
        self.assertEqual(len(retries) + len(paused), 8)
        self.assertTrue(all("of the buy order." in line for line in retries))
        # Only the bid was ever waited for. The ask needed no cancellation.
        self.assertEqual(
            retries[0], "Could not confirm cancellation of the buy order. Retrying in 2 s (attempt 2)."
        )

    def test_an_unclear_reply_to_a_create_stays_possibly_live(self):
        rate_limit = (429, {}, self.error_body(30004))
        for reply in (
            (408, {}, self.error_body(30004)),
            (409, {}, self.error_body(30004)),
            (425, {}, {}),
            rate_limit,
            (500, {}, self.error_body(30004)),
            (503, {}, {}),
            (200, {}, self.error_body(30004)),
            OSError("connection reset"),
        ):
            with self.subTest(reply=reply), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.now += 4000  # Past any pause the previous reply started.
                self.pauses.clear()
                self.exchange.requests.clear()
                self.refuse("buy", reply)
                outcome = self.run_pair(None)
                self.assertIsInstance(outcome, TradingError)
                # No refusal is remembered, so even a refused lookup closes nothing. The
                # warning names that lookup as the reason and says nothing about the create.
                unknown = f" Reason: {self.venue} read refused (HTTP {self.no_order})."
                self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + unknown)
                (ticket,) = outstanding(self.profile)
                self.assertEqual(pending(self.profile), ticket)
                self.assertIn("/  Unknown  /  fill unknown  /", history(self.profile))
                self.assertNotIn("Rejected", history(self.profile))
                # The create went out once. Cleanup then only looked for it by client ID.
                self.assertEqual(self.exchange.count("create"), 1)
                self.assertGreaterEqual(self.exchange.count("lookup", "buy"), 1)
                self.assertEqual(self.exchange.count("cancel"), 0)
                # A rate limit is waited out first. Then the usual steps fill the window.
                limited = [self.reported_pause(60) + 1, 5, 10, 20, 30, 30]
                self.assertEqual(self.waits(), limited if reply == rate_limit else WAITS)

    def test_a_create_whose_reply_is_lost_is_found_and_cancelled_not_rejected(self):
        lost = iter([LOST])  # Only the reply to the first bid goes missing.
        self.exchange.fault = lambda kind, side: (
            next(lost, None) if (kind, side) == ("create", "buy") else None
        )
        outcome = self.run_pair(None)
        # A lost reply ends the quote cycle, not the session. Cleanup found the bid by its
        # ID and cancelled it. Only then did the session pause and place another pair.
        self.assertEqual(outcome, "Session ended. Bought 0 FIRO, sold 0 FIRO.")
        first = self.exchange.requests.index(("cancel", "buy"))
        paused = [line for line in self.lines if line.startswith("Paused.")]
        self.assertEqual(len(paused), 1)
        creates = [request for request in self.exchange.requests if request[0] == "create"]
        self.assertEqual(creates, [("create", "buy"), ("create", "buy"), ("create", "sell")])
        self.assertEqual(self.exchange.requests[:first].count(("create", "buy")), 1)
        self.assertEqual(len(self.exchange.orders), 3)  # No client ID was used twice.
        self.assertEqual(self.exchange.count("cancel", "buy"), 2)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertNotIn("Rejected", history(self.profile))

    def test_a_hostile_refusal_body_gives_no_code_and_no_crash(self):
        for body in (
            b"x" * 5000,
            json.dumps(self.error_body(30004)).encode() + b" " * 5000,
            b"[" * 3000,
            b"\xff\xfe\x00",
            b'{"code": 1, "code": 2}',
            b'{"code": NaN}',
            TimeoutError("the socket died while the body was read"),
        ):
            with self.subTest(body=body):
                self.now += 60
                self.refuse("buy", (400, {}, body))
                outcome = self.run_pair(None)
                self.assertEqual(str(outcome), refused(self.venue, "buy", 400))
                self.assertIsNone(pending(self.profile))

    def test_the_flags_belong_to_one_request_and_the_next_one_clears_them(self):
        client = trading.CLIENTS[self.venue](self.entry, Event(), self.profile)
        self.assertEqual((client.post_refused, client.post_refused_code), (None, None))
        self.assertIsNone(client.lookup_refused)
        market = client.preflight()
        bid = self.plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)[0]
        reserve(self.profile, bid, self.entry.key, server_ms=market.server_ms)
        self.refuse("buy", (403, {}, self.error_body(700003)))
        with self.assertRaises(ReadError) as caught:
            client.submit(bid)
        self.assertEqual(caught.exception.status, 403)
        self.assertNotIn("700003", str(caught.exception))
        self.assertEqual(
            (client.post_attempted, client.post_refused, client.post_refused_code), (True, 403, 700003)
        )
        # A refused create says nothing about a lookup.
        self.assertIsNone(client.lookup_refused)
        self.now += 60
        client.preflight()
        self.assertEqual(
            (client.post_attempted, client.post_refused, client.post_refused_code), (False, None, None)
        )
        # A lookup that is refused the same way says nothing about a create.
        body = self.error_body(30004)
        self.exchange.fault = lambda kind, side: (400, {}, body) if kind == "lookup" else None
        with self.assertRaises(ReadError) as caught:
            client.query(bid)
        self.assertEqual(caught.exception.status, 400)
        self.assertEqual((client.post_refused, client.post_refused_code), (None, None))
        self.assertEqual(client.lookup_refused, 400)
        # The next lookup starts clean, whatever becomes of it.
        self.now += 60
        self.exchange.fault = lambda kind, side: OSError("reset") if kind == "lookup" else None
        with self.assertRaises(ReadError):
            client.query(bid)
        self.assertIsNone(client.lookup_refused)

    def tour(self, refuse=None):
        """Send every request this client can send, one operation at a time, on a fresh journal."""
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.exchange.orders.clear()
        self.exchange.requests.clear()
        self.exchange.fault = lambda kind, side: (400, {}, {}) if kind == refuse else None
        client = trading.CLIENTS[self.venue](self.entry, Event(), self.profile)
        state = {}

        def place():
            market = client.preflight()
            state["bid"] = self.plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)[0]
            reserve(self.profile, state["bid"], self.entry.key, server_ms=market.server_ms)
            client.submit(state["bid"])
            self.exchange.fill("buy", 1)

        def look():
            state["report"] = client.query(state["bid"])

        steps = (
            place,
            look,
            lambda: client.fills(state["bid"], state["report"]),
            lambda: client.cancel(state["bid"]),
            client.server_ms,
            client.prices,
            client.check_key,
            *self.more_requests(client),
        )
        try:
            for step in steps:
                self.now += 60  # Each operation gets a fresh request budget.
                step()
        except (TradingError, ReadError):
            pass  # The refused request ended the tour.
        return client

    def test_only_the_exact_order_lookup_can_report_a_refused_lookup(self):
        client = self.tour()
        self.assertEqual({kind for kind, _ in self.exchange.requests}, self.routes)
        # Every lookup of the tour was answered with the order.
        self.assertIs(client.lookup_refused, False)
        for kind in sorted(self.routes):
            with self.subTest(kind=kind):
                client = self.tour(refuse=kind)
                self.assertGreaterEqual(self.exchange.count(kind), 1)
                if kind == "lookup":
                    self.assertEqual(client.lookup_refused, 400)
                else:
                    # No other refused request can say that the exchange holds no such order.
                    self.assertTrue(client.lookup_refused is None or client.lookup_refused is False)


class NonKycRefusalTests(NonKycDesk, RefusalScenarios, unittest.TestCase):
    no_order = 404  # What this fake exchange answers a lookup of an order it does not hold.
    # With a second order to cancel, the third lookup meets NonKYC's local budget of requests
    # per ten seconds. It is sent after the short pause that budget asks for.
    pair_waits = (2, 5, 4)
    before_lookup = ("time",)
    routes = frozenset(
        ("time", "info", "orderbook", "orders", "triggers", "balances", "tradingfees")
        + ("create", "lookup", "fills", "cancel")
    )

    account = None

    @staticmethod
    def error_body(code):
        return {"error": {"code": code, "message": "Insufficient funds"}}

    @staticmethod
    def more_requests(client):
        return ()

    def bought(self, qty):
        """Part of the resting bid trades, and the account shows it from then on."""
        self.exchange.fill("buy", qty)
        trade = next(iter(self.exchange.orders.values()))["trades"][-1]
        firo, usdt = (dict(row) for row in BALANCES)
        firo["available"] = str(D(firo["available"]) + qty)
        usdt["available"] = str(D(usdt["available"]) - D(trade["totalWithFee"]))
        self.account = [firo, usdt]

    def account_reply(self, kind):
        return (200, {}, self.account) if self.account and kind == "balances" else None


class MexcRefusalTests(MexcDesk, RefusalScenarios, unittest.TestCase):
    no_order = 400
    pair_waits = (2, 5)
    before_lookup = ("time", "apiKeyInfo")
    routes = frozenset(
        ("time", "apiKeyInfo", "defaultSymbols", "exchangeInfo", "selfSymbols", "account")
        + ("tradeFee", "orders", "ticker/price", "depth", "create", "lookup", "fills", "cancel")
        + ("userDataStream", "order/test")
    )

    @staticmethod
    def error_body(code):
        return {"code": code, "msg": "Insufficient position"}

    def more_requests(self, client):
        """The private stream key, and the test order with the price band that needs a ticker."""
        self.exchange.data["exchangeInfo"]["symbols"][0]["filters"] = [
            {
                "filterType": "PERCENT_PRICE_BY_SIDE",
                "bidMultiplierUp": "0.5",
                "askMultiplierDown": "0.5",
            }
        ]
        self.exchange.data.update(
            {
                "ticker/price": {"symbol": "FIROUSDT", "price": "0.55"},
                "userDataStream": {"listenKey": "L" * 32},
                "order/test": {},
            }
        )

        def test_order():
            market = client.preflight()
            client.test_order(self.plan.quotes(market, {"buy": D(0), "sell": D(0)}, 0)[0])

        return (lambda: client.listen_key("POST"), test_order)

    def bought(self, qty):
        """Part of the resting bid trades, and the account shows it from then on."""
        self.exchange.fill("buy", qty)
        trade = next(iter(self.exchange.orders.values()))["trades"][-1]
        firo, usdt = self.exchange.data["account"]["balances"]
        firo["free"] = str(D(firo["free"]) + qty)
        usdt["free"] = str(D(usdt["free"]) - D(trade["quoteQty"]))

    @staticmethod
    def account_reply(kind):
        return None  # This fake exchange reads its account from the data changed above.

    def test_a_400_on_the_lookup_after_an_accepted_create_is_not_a_refusal(self):
        def lagging(kind, side):
            if (kind, side) == ("lookup", "buy"):
                self.exchange.fault = None
                return 400, {}, {"code": -2013, "msg": "Order does not exist."}
            return None

        self.exchange.fault = lagging
        outcome = self.run_pair(None)
        # The order exists. Cleanup finds it by client ID and cancels it, as before.
        self.assertIsInstance(outcome, MexcError)
        self.assertEqual(str(outcome), "MEXC read refused (HTTP 400).")
        self.assertEqual(self.exchange.count("create"), 1)
        self.assertEqual(self.exchange.count("cancel", "buy"), 1)
        self.assertEqual((self.exchange.live(), self.pauses), ([], []))
        self.assertIsNone(pending(self.profile))
        self.assertNotIn("Rejected", history(self.profile))


class RefusalTransportTests(unittest.TestCase):
    """reads._request alone decides what counts as a refusal, from the HTTP status only."""

    def connection(self, status, body=b"{}"):
        connection = MagicMock()
        response = connection.getresponse.return_value.__enter__.return_value
        response.status, response.length = status, 0
        response.getheader.return_value = ""
        response.read.side_effect = body if isinstance(body, Exception) else lambda _limit: body
        self.defer = Mock()
        self.response = response
        return connection

    def post(self, status, body=b"{}", *, submission=True, client=None):
        client = client or Mock(
            post_attempted=False,
            post_refused=None,
            post_refused_code=None,
            lookup_refused=None,
            cancel_refused=None,
        )
        client.send_time.return_value = 1
        connection = self.connection(status, body)
        with self.assertRaises(ReadError) as caught:
            reads.order_json(
                lambda remaining: connection,
                "/api/v3/order?signed" if submission else "/api/v3/order?orderId=1",
                {},
                error=MexcError,
                defer_reads=self.defer,
                account_time=None,
                method="POST" if submission else "DELETE",
                submission=client if submission else None,
                cancellation=None if submission else client,
            )
        return client, caught.exception

    def look(self, connection):
        """Read the way the exact order lookup does and return the client with the outcome."""
        client = Mock(lookup_refused=None, lookup_read=False, post_attempted=False, post_refused=None)
        client.cancel_attempted = False
        try:
            outcome = reads.read_json(
                lambda remaining: connection,
                "/api/v3/order?origClientOrderId=FD1",
                {},
                error=MexcError,
                defer_reads=self.defer,
                account_time=None,
                lookup=client,
            )
        except ReadError as exc:
            outcome = exc
        return client, outcome

    def test_exactly_the_documented_client_errors_mark_a_create_refused(self):
        self.assertEqual(reads.REFUSED_CREATE_STATUSES, REFUSED)
        self.assertEqual(execution.REFUSED_CREATE_STATUSES, REFUSED)
        for status in (*range(100, 200), *range(201, 600)):
            with self.subTest(status=status):
                client, error = self.post(status, b'{"code": 30004}')
                self.assertTrue(client.post_attempted)
                self.assertEqual(error.status, status)
                self.assertEqual(client.post_refused, status if status in REFUSED else None)
                self.assertEqual(client.post_refused_code, 30004 if status in REFUSED else None)
                # The body of any other reply is still never read.
                self.assertEqual(self.response.read.call_count, int(status in REFUSED))
                self.assertEqual(self.defer.called, status in (418, 429))
                # A create never says anything about a lookup.
                self.assertIsNone(client.lookup_refused)

    def test_only_a_create_can_be_marked_and_the_error_text_stays_fixed(self):
        client, error = self.post(400, b'{"code": 30004, "msg": "secret detail"}', submission=False)
        self.assertEqual((client.post_refused, client.post_refused_code), (None, None))
        self.assertIsNone(client.lookup_refused)
        self.assertTrue(client.cancel_attempted)
        self.response.read.assert_not_called()
        client, error = self.post(400, b'{"code": 30004, "msg": "secret detail"}')
        self.assertEqual(str(error), "MEXC read refused (HTTP 400).")

    def test_exactly_the_documented_client_errors_mark_a_lookup_refused(self):
        for status in (*range(100, 200), *range(201, 600)):
            with self.subTest(status=status):
                client, error = self.look(self.connection(status, b'{"code": -2013}'))
                self.assertIsInstance(error, ReadError)
                self.assertEqual(error.status, status)
                self.assertEqual(client.lookup_refused, status if status in REFUSED else None)
                self.assertIs(client.lookup_read, False)
                # Nothing else changes for that request. Its body is never read.
                self.response.read.assert_not_called()
                self.assertEqual(self.defer.called, status in (418, 429))
                self.assertEqual(
                    (client.post_attempted, client.post_refused, client.cancel_attempted),
                    (False, None, False),
                )

    def test_an_answered_lookup_is_a_sighting_and_an_unanswered_one_says_nothing(self):
        client, row = self.look(self.connection(200, b'{"orderId": "7"}'))
        self.assertEqual(row, {"orderId": "7"})
        self.assertIs(client.lookup_refused, False)
        self.assertIs(client.lookup_read, True)
        # An error inside a 200 reply is unreadable, not a refusal. It errs toward a sighting.
        client, error = self.look(self.connection(200, b'{"error": {"code": 20002}}'))
        self.assertEqual(str(error), READ_FAILED)
        self.assertIs(client.lookup_refused, False)
        # It did arrive whole, though, so it is the exchange's answer to this lookup.
        self.assertIs(client.lookup_read, True)
        for stage in ("request", "getresponse"):
            with self.subTest(stage=stage):
                connection = self.connection(404)
                getattr(connection, stage).side_effect = TimeoutError("timed out")
                client, error = self.look(connection)
                self.assertEqual((str(error), client.lookup_refused), (READ_FAILED, None))
                self.assertIs(client.lookup_read, False)

    def test_only_a_whole_json_reply_counts_as_read(self):
        for body, whole in (
            (b"[]", True),
            (b"7", True),
            (b"null", True),
            (b"", False),
            (b'{"orderId": "7"', False),
            (b"<html>busy</html>", False),
            (b'{"a": 1, "a": 2}', False),
            (b'{"price": NaN}', False),
            (b"\xff\xfe", False),
            (ConnectionResetError("reset"), False),
        ):
            with self.subTest(body=body):
                client, outcome = self.look(self.connection(200, body))
                self.assertIs(client.lookup_read, whole)
                self.assertIs(client.lookup_refused, False)
        # A reply longer than its limit, or one with bytes left unread, is not whole either.
        connection = self.connection(200, b"[]")
        self.response.length = 1
        client, outcome = self.look(connection)
        self.assertEqual((str(outcome), client.lookup_read), (READ_FAILED, False))
        # Only the exact order lookup is marked. Any other read leaves the client alone.
        reads.read_json(
            lambda remaining: self.connection(200, b"[]"),
            "/api/v3/time",
            {},
            error=MexcError,
            defer_reads=self.defer,
            account_time=None,
        )

    def test_a_refused_cancellation_keeps_its_status_until_the_next_cancellation(self):
        for status in (400, 401, 403, 404, 500, 502, 503):
            with self.subTest(status=status):
                client, error = self.post(status, submission=False)
                self.assertEqual((client.cancel_attempted, client.cancel_refused), (True, status))
                self.assertEqual(str(error), f"MEXC read refused (HTTP {status}).")
                # A cancellation says nothing about a create or a lookup.
                self.assertEqual((client.post_refused, client.lookup_refused), (None, None))
                self.response.read.assert_not_called()
        # A cooldown reaches the caller as an error of its own and is not kept as a refusal.
        for status in (418, 429):
            with self.subTest(cooldown=status):
                client.cancel_refused = 403
                _, error = self.post(status, submission=False, client=client)
                self.assertEqual((error.status, client.cancel_refused), (status, None))
        # Neither is the status of an earlier cancellation once the next one is accepted.
        client.cancel_refused = 403
        accepted = self.connection(200, b'{"orderId": "7"}')
        row = reads.order_json(
            lambda remaining: accepted,
            "/api/v3/order?orderId=1",
            {},
            error=MexcError,
            defer_reads=self.defer,
            account_time=None,
            method="DELETE",
            cancellation=client,
        )
        self.assertEqual((row, client.cancel_refused), ({"orderId": "7"}, None))
        # A create and a lookup never touch the mark of a cancellation.
        client.cancel_refused = 403
        self.post(400, client=client)
        self.look(self.connection(404))
        self.assertEqual(client.cancel_refused, 403)
        # A cancellation that could not be sent leaves the client as it was.
        unsent = self.connection(200)
        unsent.connect.side_effect = TimeoutError("timed out")
        with self.assertRaises(ReadError):
            reads.order_json(
                lambda remaining: unsent,
                "/api/v3/order?orderId=1",
                {},
                error=MexcError,
                defer_reads=self.defer,
                account_time=None,
                method="DELETE",
                cancellation=client,
            )
        self.assertEqual(client.cancel_refused, 403)

    def test_the_code_is_a_small_plain_integer_from_either_known_place(self):
        for body, code in (
            (b'{"code": 30004, "msg": "x"}', 30004),
            (b'{"error": {"code": 20001, "message": "x"}}', 20001),
            (b'{"code": "30004", "error": {"code": -7}}', -7),
            (b'{"code": 0}', 0),
            (b'{"code": -999999999}', -999999999),
            (b'{"code": 1000000000}', None),
            (b'{"code": true}', None),
            (b'{"code": 30004.0}', None),
            (b'{"code": "30004"}', None),
            (b'{"code": null, "error": "30004"}', None),
            (b'{"error": {"code": [30004]}}', None),
            (b'{"data": {"code": 30004}}', None),
            (b"[30004]", None),
            (b"30004", None),
            (b"", None),
            (b"<html>30004</html>", None),
            (b'{"code": 30004', None),
            (b'{"code": 1, "code": 2}', None),
            (b'{"code": Infinity}', None),
            (b"\xff\xfe", None),
            (b"[" * 4000, None),
            (b'{"code": 30004}' + b" " * 4081, None),
            (b'{"code": 30004}' + b" " * 4080, 30004),
            (b'{"code": ' + b"9" * 4000 + b"}", None),
            (TimeoutError("lost"), None),
            (RecursionError(), None),
            (MexcError("MEXC order operation canceled."), None),
        ):
            with self.subTest(body=body):
                client, error = self.post(400, body)
                self.assertEqual((client.post_refused, client.post_refused_code), (400, code))
                self.assertEqual(str(error), "MEXC read refused (HTTP 400).")
                self.response.read.assert_called_once_with(4096)


class RefusalJournalTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.key = "test-key"

    def ticket(self, venue="MEXC", side="buy"):
        ticket = Ticket(venue, side, D(".54"), D(10), execution.new_id())
        reserve(self.profile, ticket, self.key)
        return ticket

    def test_refusal_closes_only_an_unacknowledged_mexc_or_nonkyc_reservation(self):
        for venue in ("MEXC", "NonKYC"):
            for status in sorted(REFUSED):
                ticket = self.ticket(venue)
                mark_refused(self.profile, ticket, status)
                self.assertFalse(outstanding(self.profile))
                self.assertIn(f"/  Rejected HTTP {status}  /  filled 0 FIRO", history(self.profile))
        with self.assertRaisesRegex(TradingError, "Cannot confirm unused reservation"):
            mark_refused(self.profile, ticket, 400)  # Already closed.

    def test_refusal_cannot_close_other_venues_statuses_or_known_orders(self):
        ticket = self.ticket("Biconomy")
        with self.assertRaisesRegex(TradingError, "Unconfirmed order rejection"):
            mark_refused(self.profile, ticket, 400)
        execution.mark_unsent(self.profile, ticket)
        ticket = self.ticket()
        for status in (200, 408, 409, 425, 429, 500, 503, 0, -400, "400", 400.0, True, None):
            with (
                self.subTest(status=status),
                self.assertRaisesRegex(TradingError, "Unconfirmed order rejection"),
            ):
                mark_refused(self.profile, ticket, status)
        self.assertEqual(outstanding(self.profile), (ticket,))
        # An exchange ID or a fill means the order existed. Only a lookup can close it.
        record_identity(self.profile, ticket, "78")
        with self.assertRaisesRegex(TradingError, "Cannot confirm unused reservation"):
            mark_refused(self.profile, ticket, 400)
        reconcile(self.profile, ticket, Report("78", D(1), False, "PARTIALLY_FILLED"))
        with self.assertRaisesRegex(TradingError, "Cannot confirm unused reservation"):
            mark_refused(self.profile, ticket, 400)
        self.assertEqual(outstanding(self.profile), (ticket,))
        self.assertNotIn("Rejected", history(self.profile))


class RefusalSessionTests(unittest.TestCase):
    """The session's own guards, with a scripted client in place of an exchange."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("test-key", "test-secret")
        self.pause = self.enterContext(patch.object(trading, "_pause"))
        self.lines, self.updates = [], []
        # The exchange answers the create with HTTP 400, and the lookup of that order as well.
        self.client = Mock(
            post_attempted=True, post_refused=400, post_refused_code=30004, lookup_refused=400
        )
        self.client.preflight.return_value = BOOK
        self.client.prices.return_value = price_book()
        self.client.fills.side_effect = fills
        self.client.submit.side_effect = ReadError("Refused.", status=400)
        self.client.cancel.side_effect = ReadError("No such order.", status=400)
        clients = dict.fromkeys(("MEXC", "NonKYC", "Biconomy"), Mock(return_value=self.client))
        self.enterContext(patch.dict(trading.CLIENTS, clients, clear=True))

    def run_plan(self, venue="MEXC", plan=MANUAL):
        session = Session(
            self.profile,
            self.entry,
            replace(plan, venue=venue),
            Event(),
            self.lines.append,
            on_update=self.updates.append,
        )
        with self.assertRaises((TradingError, ReadError)) as caught:
            session.run()
        return str(caught.exception)

    def test_a_confirmed_refusal_is_reported_with_its_code_only_when_that_is_a_plain_number(self):
        for venue in ("MEXC", "NonKYC"):
            message = self.run_plan(venue)
            self.assertEqual(message, refused(venue, "buy", 400, ", exchange code 30004"))
            self.assertIsNone(pending(self.profile))
        # Three lookups each, with the first two waits of the schedule between them.
        self.assertEqual(self.client.cancel.call_count, 6)
        for code in (True, "30004", 30004.0, Mock()):
            self.client.post_refused_code = code
            self.assertEqual(self.run_plan(), refused("MEXC", "buy", 400))
        self.assertIsNone(pending(self.profile))
        self.assertEqual(history(self.profile).count("/  Rejected HTTP 400  /"), 6)
        self.assertEqual([c.args[0] for c in self.pause.call_args_list], [2, 5] * 6)

    def test_only_a_plain_status_on_the_lookup_confirms_the_refusal(self):
        for found in (None, True, "400", 400.0, Mock()):
            with self.subTest(found=found), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.cancel.reset_mock()
                self.client.lookup_refused = found
                note = answered("MEXC", "buy", 400, ", exchange code 30004")
                self.assertEqual(self.run_plan(), OPEN_WARNING + NO_ORDER + note)
                self.assertEqual(self.client.cancel.call_count, 9)
                self.assertEqual(len(outstanding(self.profile)), 1)
                self.assertIn("/  Unknown  /", history(self.profile))

    def test_a_sighting_of_the_order_ends_the_question_for_good(self):
        note = answered("MEXC", "buy", 400, ", exchange code 30004")
        for sighting in (
            # The lookup was answered with the order, and the attempt failed afterwards.
            {"lookup_refused": False},
            # A cancellation went out, which only happens for an order the lookup showed.
            {"lookup_refused": 400, "cancel_attempted": True},
        ):
            with self.subTest(sighting=sighting), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                attempts = []

                def cancel(ticket, sighting=sighting, attempts=attempts):
                    attempts.append(ticket)
                    # From the second attempt on the exchange denies the order every time.
                    seen = sighting if len(attempts) == 1 else {"lookup_refused": 400}
                    self.client.cancel_attempted = seen.get("cancel_attempted", False)
                    self.client.lookup_refused = seen["lookup_refused"]
                    raise ReadError("No such order.", status=400)

                self.client.cancel.side_effect = cancel
                with patch.object(trading, "mark_refused") as marked:
                    message = self.run_plan()
                marked.assert_not_called()
                self.assertTrue(message.startswith(OPEN_WARNING))
                self.assertTrue(message.endswith(NO_ORDER + note))
                self.assertEqual(len(attempts), 9)
                self.assertEqual(len(outstanding(self.profile)), 1)
                self.assertNotIn("Rejected", history(self.profile))

    def test_a_report_for_the_order_ends_the_question_even_if_a_later_lookup_is_refused(self):
        attempts = []

        def cancel(ticket):
            attempts.append(ticket)
            if len(attempts) == 1:
                # The exchange shows the order open. Its cancellation is not confirmed yet.
                self.client.cancel_attempted, self.client.lookup_refused = True, False
                return report(ticket)
            self.client.cancel_attempted, self.client.lookup_refused = False, 400
            raise ReadError("No such order.", status=400)

        self.client.cancel.side_effect = cancel
        with patch.object(trading, "mark_refused") as marked:
            message = self.run_plan()
        marked.assert_not_called()
        self.assertTrue(message.startswith(OPEN_WARNING))
        self.assertEqual(len(attempts), 9)
        self.assertEqual(len(outstanding(self.profile)), 1)
        self.assertNotIn("Rejected", history(self.profile))

    def test_refused_lookups_count_only_on_separate_attempts_without_a_wait_between_none(self):
        attempts = []

        def cancel(ticket):
            attempts.append(ticket)
            # One refused lookup, then the exchange stops answering lookups altogether.
            self.client.lookup_refused = 400 if len(attempts) == 1 else None
            raise ReadError("No such order.", status=400 if len(attempts) == 1 else 0)

        self.client.cancel.side_effect = cancel
        with patch.object(trading, "mark_refused") as marked:
            message = self.run_plan()
        marked.assert_not_called()
        self.assertTrue(message.startswith(OPEN_WARNING))
        self.assertEqual(len(attempts), 9)
        self.assertEqual([c.args[0] for c in self.pause.call_args_list], WAITS)
        self.assertEqual(len(outstanding(self.profile)), 1)

    def test_an_exchange_id_in_the_journal_ends_the_question_too(self):
        attempts = []

        def cancel(ticket):
            attempts.append(ticket)
            if len(attempts) == 1:
                # An earlier look at the exchange left the order's ID in the journal.
                record_identity(self.profile, ticket, "78")
            self.client.cancel_attempted, self.client.lookup_refused = False, 400
            raise ReadError("No such order.", status=400)

        self.client.cancel.side_effect = cancel
        with patch.object(trading, "mark_refused") as marked:
            message = self.run_plan()
        marked.assert_not_called()
        self.assertTrue(message.startswith(OPEN_WARNING))
        self.assertEqual(len(attempts), 9)
        self.assertEqual(len(outstanding(self.profile)), 1)

    def test_a_first_refused_lookup_on_the_last_attempt_still_names_the_unsent_side(self):
        attempts = []

        def cancel(ticket):
            attempts.append(ticket)
            self.client.cancel_attempted = False
            # Eight attempts get no answer. The ninth is the first refused lookup.
            self.client.lookup_refused = 400 if len(attempts) == 9 else None
            raise ReadError("No answer.", status=400 if len(attempts) == 9 else 0)

        self.client.cancel.side_effect = cancel
        message = self.run_plan()
        note = answered("MEXC", "buy", 400, ", exchange code 30004")
        self.assertEqual(message, OPEN_WARNING + UNSENT + note)
        self.assertEqual(len(attempts), 9)
        self.assertEqual(self.updates[-1].cancel_unsent, ("buy",))
        self.assertEqual(len(outstanding(self.profile)), 1)

    def test_anything_else_keeps_the_ticket_possibly_live(self):
        for change in (
            {"post_refused": None},
            {"post_refused": True},
            {"post_refused": "400"},
            {"post_refused": 400.0},
            {"post_refused": 409},
            {"post_refused": 500},
            {"post_refused": Mock()},
            {"venue": "Biconomy"},
        ):
            with self.subTest(change=change), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.cancel.reset_mock()
                self.client.post_refused = change.get("post_refused", 400)
                with patch.object(trading, "mark_refused") as marked:
                    message = self.run_plan(change.get("venue", "MEXC"))
                # No refusal is remembered, so the refused lookup closes nothing.
                self.assertEqual(message, OPEN_WARNING + NO_ORDER)
                marked.assert_not_called()
                self.assertEqual(len(outstanding(self.profile)), 1)
                self.assertIn("/  Unknown  /", history(self.profile))
                # Biconomy cannot look up an order it never acknowledged, so it is not retried.
                self.assertEqual(self.client.cancel.call_count, 1 if "venue" in change else 9)

    def test_a_journal_that_cannot_record_the_refusal_keeps_the_ticket_possibly_live(self):
        failure = TradingError("Cannot verify the real order journal.")
        with patch.object(trading, "mark_refused", side_effect=failure) as marked:
            message = self.run_plan()
        note = answered("MEXC", "buy", 400, ", exchange code 30004")
        self.assertEqual(message, OPEN_WARNING + NO_ORDER + note)
        # Every pass asked the exchange again, and from the third refused lookup on the journal.
        self.assertEqual((self.client.cancel.call_count, marked.call_count), (9, 7))
        self.assertEqual(len(outstanding(self.profile)), 1)
        self.assertIn("/  Unknown  /", history(self.profile))
        self.assertFalse(any("Recorded as rejected" in line for line in self.lines))

    def test_a_biconomy_create_never_reaches_the_refusal_record(self):
        with patch.object(trading, "mark_refused") as marked:
            self.assertEqual(self.run_plan("Biconomy"), OPEN_WARNING + NO_ORDER)
        marked.assert_not_called()
        self.assertEqual(len(outstanding(self.profile)), 1)

    def test_an_unsent_order_is_never_recorded_as_refused(self):
        self.client.post_attempted = False
        self.assertEqual(self.run_plan(), "Refused.")
        self.assertIn("/  Not sent  /", history(self.profile))
        self.client.cancel.assert_not_called()
        self.assertIsNone(pending(self.profile))

    def test_the_refusal_texts_never_repeat_the_transport_error_text(self):
        self.client.submit.side_effect = ReadError("exchange said: insufficient 0xdeadbeef", status=400)
        self.client.cancel.side_effect = ReadError("exchange said: unknown 0xfeedface", status=404)
        self.client.lookup_refused = 404
        self.assertEqual(self.run_plan(), refused("MEXC", "buy", 400, ", exchange code 30004"))
        # The activity lines carry the two statuses and nothing else from the exchange.
        self.assertEqual(
            self.lines,
            [
                asking_again("MEXC", "buy", 400, 2, 2),
                asking_again("MEXC", "buy", 400, 5, 3),
                recorded("MEXC", "buy", 400, 404),
            ],
        )

    def test_an_order_found_on_the_exchange_overrides_the_remembered_refusal(self):
        for ours, filled, totals in (
            (True, 0, ""),
            # Closed by somebody else before any request of ours. The refusal text still wins.
            (False, 0, ""),
            (True, 2, " This session bought 2 FIRO and sold 0 FIRO."),
        ):
            with self.subTest(ours=ours, filled=filled), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                self.client.cancel_attempted = ours
                self.client.cancel.side_effect = lambda t, filled=filled: report(
                    t, filled, terminal=True
                )
                with patch.object(trading, "mark_refused") as marked:
                    message = self.run_plan()
                found = existed("MEXC", "buy", 400, ", exchange code 30004")
                self.assertEqual(message, found + totals)
                marked.assert_not_called()
                self.assertIsNone(pending(self.profile))
                self.assertIn("/  Cancelled  /", history(self.profile))
                self.assertNotIn("Rejected", history(self.profile))

    def test_a_confirmed_refusal_is_no_failure_for_the_rest_of_the_cleanup(self):
        attempts = []

        def submit(ticket):
            if ticket.side == "sell":
                raise ReadError("Refused.", status=400)
            return report(ticket)

        def cancel(ticket):
            attempts.append(ticket.side)
            if ticket.side == "sell":
                # The lookup of the refused ask is refused as well, with a pause attached.
                self.client.lookup_refused = 404
                raise ReadError("No such order.", status=404, retry_after=60)
            if attempts.count("buy") == 1:
                # The exchange refuses the first lookup of the resting bid. That is no refusal
                # of the bid, which it acknowledged.
                self.client.lookup_refused = 400
                raise ReadError("No such order.", status=400)
            self.client.lookup_refused = None
            return report(ticket, terminal=True)

        self.client.submit.side_effect = submit
        self.client.cancel.side_effect = cancel
        with patch.object(trading, "mark_refused", wraps=trading.mark_refused) as marked:
            message = self.run_plan(plan=RANGE)
        self.assertEqual(message, refused("MEXC", "sell", 400, ", exchange code 30004"))
        _, ask = (c.args[0] for c in self.client.submit.call_args_list)
        marked.assert_called_once_with(self.profile, ask, 400)
        # The ask left the working set on the third pass, after the usual steps and not after
        # the pause that came with its refused lookups. The bid was closed on the second.
        self.assertEqual(attempts, ["buy", "sell", "buy", "sell", "sell"])
        self.assertEqual([c.args[0] for c in self.pause.call_args_list], [2, 5])
        self.assertIn(
            "Could not confirm cancellation of the buy order. Retrying in 2 s (attempt 2).", self.lines
        )
        self.assertFalse(any("sell" in update.cancel_unsent for update in self.updates))
        self.assertIsNone(pending(self.profile))
        self.assertEqual(history(self.profile).count("Rejected HTTP 400"), 1)
