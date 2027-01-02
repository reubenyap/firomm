"""An order is cancelled by its identity, however the exchange words its type or its status."""

import unittest

from firomm.execution import TradingError, outstanding, pending
from firomm.trading import OPEN_WARNING, resolve
from tests.test_cancel_retry import WAITS, MexcDesk, NonKycDesk

UNSENT = " No cancellation request was sent for the buy."
OTHER_ID = "FD" + "9" * 24


class WordingScenarios:
    """One bid on an exchange that describes its orders in words the venue client does not know."""

    def open_exchange(self):
        exchange = super().open_exchange()
        plain = exchange._row
        self.wrong = {}  # One field of every lookup, replaced to describe somebody else's order.

        def row(order, *, lookup=False):
            shown = self.reword(plain(order, lookup=lookup))
            return dict(shown, **self.wrong) if lookup else shown

        exchange._row = row
        return exchange

    def ends_with_one_cancellation(self, lost):
        """A session whose first lookups get no answer still ends with nothing live."""
        failures = iter(range(lost))

        def flaky(kind, side):
            if kind == "lookup" and next(failures, None) is not None:
                return OSError("no route to host")
            return None

        self.exchange.fault = flaky
        outcome = self.run_pair(None)
        # The session still ends with the error that stopped it, now that nothing is live.
        self.assertEqual(str(outcome), self.error)
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual((self.exchange.count("create"), self.exchange.count("cancel")), (1, 1))
        self.assertEqual(self.waits(), WAITS[: lost + self.looks - 1])

    def test_cleanup_cancels_the_order_on_its_first_attempt(self):
        self.ends_with_one_cancellation(lost=0)

    def test_a_retry_cancels_the_order_when_the_first_attempt_could_not_look(self):
        self.ends_with_one_cancellation(lost=1)

    def test_an_order_that_the_reply_shows_closed_gets_no_cancellation(self):
        def closed_first(kind, side):
            # Somebody else cancels the bid just before cleanup looks at it.
            if kind == "lookup" and self.exchange.live():
                self.exchange.close("buy")

        self.exchange.fault = closed_first
        outcome = self.run_pair(None)
        self.assertEqual(str(outcome), self.error)
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.waits(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_reply_that_describes_another_order_cancels_nothing_until_it_matches_again(self):
        (field, value, reason), *others = self.strangers
        self.wrong = {field: value}
        # Cleanup refuses on every attempt, and the session ends with its bid still live.
        outcome = self.run_pair(None)
        self.assertEqual(str(outcome), OPEN_WARNING + UNSENT + f" Reason: {reason}")
        self.assertEqual(self.waits(), WAITS)
        # Cancel pending refuses every other difference in the same way.
        for field, value, reason in others:
            with self.subTest(field=field):
                self.now += 60
                self.wrong = {field: value}
                with self.assertRaises(TradingError) as caught:
                    resolve(self.profile, self.entry, self.venue, cancel=True)
                self.assertEqual(str(caught.exception), OPEN_WARNING + UNSENT + f" Reason: {reason}")
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.exchange.live(), ["buy"])
        self.assertEqual([ticket.side for ticket in outstanding(self.profile)], ["buy"])
        # Once the reply describes the bid again, Cancel pending cancels it.
        self.wrong = {}
        self.now += 60
        for _ in range(self.looks - 1):
            with self.assertRaises(TradingError):
                resolve(self.profile, self.entry, self.venue, cancel=True)
        resolve(self.profile, self.entry, self.venue, cancel=True)
        self.assertEqual((self.exchange.count("cancel"), self.exchange.live()), (1, []))
        self.assertIsNone(pending(self.profile))


class NonKycStatusTests(WordingScenarios, NonKycDesk, unittest.TestCase):
    """NonKYC lists and looks up an open order as "Open". Only its create reply says "New"."""

    # The cancellation goes out on the first look. Only the next look can show the closure.
    looks = 2
    # The second preflight does not recognise the bid in the list of open orders.
    # The open-orders list words FiroMM's own order in a way the client cannot read.
    error = "NonKYC lists a FiroMM order in a state FiroMM cannot read. Check the exchange."
    MISMATCH = "NonKYC order does not match the ticket."
    strangers = (
        ("id", "ex9", "NonKYC cancellation conflicts with the recorded order."),
        ("userProvidedId", OTHER_ID, MISMATCH),
        ("market", {"symbol": "BTC/USDT"}, MISMATCH),
        ("side", "sell", MISMATCH),
        ("price", "0.1", MISMATCH),
        ("quantity", "4", MISMATCH),
    )

    @staticmethod
    def reword(row):
        return dict(row, status="Open") if row["status"] == "Active" else row


class MexcTypeTests(WordingScenarios, MexcDesk, unittest.TestCase):
    """MEXC echoes the type LIMIT for a maker-only order, in its create reply and in lookups."""

    looks = 1
    # An order that is not maker-only is not what was confirmed, so the session still ends.
    error = "MEXC order does not match the submitted ticket."
    strangers = (
        # The ID of the create reply was saved before its type was refused.
        ("orderId", "ex9", "MEXC cancellation conflicts with the recorded order."),
        ("clientOrderId", OTHER_ID, "MEXC did not confirm the recorded client order ID."),
        ("symbol", "BTCUSDT", error),
        ("side", "SELL", error),
        ("price", "0.1", error),
        ("origQty", "4", error),
    )

    @staticmethod
    def reword(row):
        return dict(row, type="LIMIT")
