"""A replacement API key is accepted for an unresolved order once it has found that order."""

import hashlib
import os
import sqlite3
import time
import unittest
from collections import deque
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import ANY, Mock, patch

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")
from PySide6.QtWidgets import QMessageBox

from firomm import mexc_http, mexc_trade, nonkyc_http, nonkyc_trade, trading
from firomm.execution import (
    DAY_MS,
    Fill,
    Report,
    Ticket,
    TradingError,
    bound,
    foreign,
    history,
    new_id,
    outstanding,
    pending,
    rebind,
    rebind_all,
    reconcile,
    record_identity,
    reserve,
    verify_closed,
)
from firomm.model import EPOCH, TRADING_VENUES
from firomm.reads import ReadError
from firomm.trading import CANCEL_PAUSED, OPEN_WARNING, resolve
from firomm.vault import Entry, Vault, VaultError, trading_slot
from tests import borrow
from tests import test_cancel_retry as desks
from tests import test_trade_dialog as dialogs
from tests import test_trading_keys as editors
from tests.test_vault import sample

ORIGINAL = "Use the original trading key to reconcile pending orders."
BOUND = (
    "Use the key this order is tied to, "
    "or let a key of the same account find it with Check status first."
)
UNFOUND = (
    " Use a key of the same {venue} account, or the key this order is tied to."
    " This key could not look the order up."
)
UNSENT = " No cancellation request was sent for the buy."
REFUSED_KEY = (
    " If {venue} no longer accepts this key, save a new key of the same {venue} account"
    " under Set up API keys."
)
NO_TRADING = " Check that this API key has trading permission on {venue}."
NOTICE = (
    " An order is unresolved under another key. Use Check status in Real trading: "
    "this key is accepted once it finds that order. It must belong to the same exchange account."
)
# The key editor's answer when a key that is to replace the saved one misses an order.
MISSED = (
    "This key has not found the unresolved order on {venue}, or {venue} described it in a way "
    "FiroMM cannot read. Use a key of the same {venue} account. If the order is already closed, "
    "resolve it in Real trading with the saved key first. Nothing was saved."
)
TAKEN_OVER = " The unresolved order is now handled with this key."
VAULT_FAILED = "Local vault update failed. Check the file and available disk space."
PRICES = {"buy": D("0.54"), "sell": D("0.56")}


def fingerprint(key):
    return hashlib.sha256(key.encode()).hexdigest()


def row(profile, ticket):
    """The whole journal row of a ticket, as the file holds it."""
    with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db:
        db.row_factory = sqlite3.Row
        found = db.execute("SELECT * FROM orders WHERE client_id=?", (ticket.client_id,)).fetchone()
        return dict(found)


def resting(profile, ticket, key, order_id, first=None):
    """An open order the exchange has acknowledged. A sell may follow the buy of its pair."""
    reserve(profile, ticket, key, first)
    reconcile(profile, ticket, Report(order_id, D(0), False, "NEW"))


def closure(profile, key, ticket, *, phrase=None, server_ms=EPOCH):
    verify_closed(
        profile,
        key,
        ticket,
        phrase or "CLOSED " + ticket.client_id,
        server_ms=server_ms,
        sampled_at=time.monotonic(),
    )


class Accounts:
    """Gives a fake exchange of tests/test_cancel_retry.py one account and its API keys.

    Every order it holds belongs to that account. A signed order request with any other key
    is answered as the exchange answers for an order it does not know. That is how a key of
    another account is modelled here. A key of the same account is answered normally.
    """

    def __init__(self, *args):
        super().__init__(*args)
        self.account = set()  # API keys of the account that owns the orders.
        self.revoked = set()  # Keys the exchange no longer accepts for anything.
        self.keys = []  # The key that signed each entry of `requests`. None for a public one.
        self._key = None

    def _request(self, method, path, body=None, headers=None):
        self._key = (headers or {}).get(self.KEY_HEADER)
        sent = len(self.requests)
        try:
            super()._request(method, path, body, headers)
        finally:
            self.keys += [self._key] * (len(self.requests) - sent)

    def _answer(self, kind, method, path, body):
        if self._key in self.revoked:
            return 401, {}
        if kind in ("lookup", "fills", "cancel") and self._key not in self.account:
            return self.no_such_order(kind)
        return super()._answer(kind, method, path, body)

    def accept(self, ticket, **extra):
        """Hold an order as if its create had arrived, whether or not the reply got back."""
        self.sides[ticket.client_id] = ticket.side
        price, qty = format(ticket.price, "f"), format(ticket.qty, "f")
        return self._place(ticket.client_id, ticket.side, price, qty, **extra)

    def shown(self, ticket):
        """The reply to a lookup of this order."""
        return self._row(self.orders[ticket.client_id])


class MexcAccounts(Accounts, desks.MexcExchange):
    KEY_HEADER = "X-MEXC-APIKEY"

    def _answer(self, kind, method, path, body):
        if kind == "apiKeyInfo" and self._key not in self.revoked:
            # Every key is a valid trading key of some account.
            return 200, dict(self.data[kind], accessKey=self._key)
        return super()._answer(kind, method, path, body)

    def no_such_order(self, kind):
        """The replies of the fake MEXC for an order it does not hold."""
        if kind == "fills":
            return 200, []
        if kind == "cancel":
            return 400, {"code": -2011, "msg": "Unknown order sent."}
        return 400, {"code": -2013, "msg": "Order does not exist."}

    def accept(self, ticket):
        return super().accept(ticket, type="LIMIT")


class NonKycAccounts(Accounts, desks.NonKycExchange):
    KEY_HEADER = "X-API-KEY"

    def no_such_order(self, kind):
        """The replies of the fake NonKYC for an order it does not hold."""
        if kind == "cancel":
            return 400, {"error": {"code": 20003, "message": "Order is not active"}}
        return 404, {"error": {"code": 20002, "message": "Order not found"}}


class KeyDesk:
    """A desk of tests/test_cancel_retry.py with a second key that placed nothing."""

    def setUp(self):
        super().setUp()
        self.exchange.account.add(self.entry.key)
        self.replacement = Entry("r" * 32, "t" * 32)
        self.sent = 0

    def same_account(self):
        """The replacement key belongs to the account that holds the orders."""
        self.exchange.account.add(self.replacement.key)

    def attempt(self, entry, *, cancel):
        """Check status or Cancel pending with this key, a minute later. Return the refusal."""
        self.now += 60
        self.sent = len(self.exchange.requests)
        try:
            resolve(self.profile, entry, self.venue, cancel=cancel)
        except TradingError as exc:
            return str(exc)
        return ""

    def log(self):
        """Every request of the last attempt, as (kind, side)."""
        return self.exchange.requests[self.sent :]

    def lookup(self, side="buy"):
        """The requests of one order lookup. The proof of a key is exactly these."""
        return [*self.opening, ("lookup", side)]

    def lost(self, side="buy", *, placed=True):
        """An order whose acknowledgement never arrived. The exchange may hold it anyway."""
        ticket = Ticket(self.venue, side, PRICES[side], D(3), new_id())
        reserve(self.profile, ticket, self.entry.key)
        if placed:
            self.exchange.accept(ticket)
        return ticket

    def acknowledged(self):
        """An open order that the original key has looked up, so the journal holds its ID."""
        ticket = self.lost()
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        self.assertEqual(row(self.profile, ticket)["order_id"], "ex1")
        return ticket

    def awaiting(self):
        """A filled order that the exchange reported closed before its trades could be read."""
        ticket = self.acknowledged()
        self.exchange.fill("buy", 3)
        self.exchange.fault = lambda kind, side: OSError("down") if kind == "fills" else None
        refusal = f"Unresolved {self.venue} fills. Check trades and retry Check status."
        self.assertEqual(self.attempt(self.entry, cancel=False), refusal)
        self.exchange.fault = None
        self.assertEqual(row(self.profile, ticket)["status"], "Awaiting fills")
        return ticket

    def stranded(self):
        """Both quotes of a real session, left live and unresolved by a link that never came back."""
        outcome = self.run_pair(self.outage())
        self.assertIsInstance(outcome, TradingError)
        self.exchange.fault = None
        tickets = outstanding(self.profile, self.entry.key)
        self.assertEqual([t.side for t in tickets], ["buy", "sell"])
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        return tickets

    def refused(self, status):
        return f" Reason: {self.venue} read refused (HTTP {status})."


class MexcKeys(KeyDesk, desks.MexcDesk):
    opening = (("time", None), ("apiKeyInfo", None))  # Each signed operation starts with these.
    not_found = 400  # The status of MEXC's reply for an order it does not know.
    order_id = "orderId"

    def open_exchange(self):
        with patch.object(desks, "MexcExchange", MexcAccounts):
            return super().open_exchange()

    def contradiction(self, ticket):
        """A lookup reply that a client with a journal would record as a disputed fill."""
        shown = self.exchange.shown(ticket)
        del shown["executedQty"]
        return shown, " Reason: Inconsistent MEXC quote total."


class NonKycKeys(KeyDesk, desks.NonKycDesk):
    opening = (("time", None),)
    not_found = 404
    order_id = "id"

    def open_exchange(self):
        with patch.object(desks, "NonKycExchange", NonKycAccounts):
            return super().open_exchange()

    def contradiction(self, ticket):
        shown = self.exchange.shown(ticket)
        del shown["executedQuantity"]
        return shown, " Reason: NonKYC returned unexpected order or market data."


class KeyScenarios:
    """Each scenario runs on both venues through the real client, transport and journal."""

    def test_the_key_check_finds_an_order_without_touching_the_journal(self):
        ticket = self.acknowledged()
        before = row(self.profile, ticket)
        # A key of another account authenticates, and is told that it has not found the order.
        with patch.object(trading.CLIENTS[self.venue], "check_key"):
            self.sent = len(self.exchange.requests)
            missed = trading.check_key(
                self.venue, self.replacement, Event(), trading=True, find=(ticket,)
            )
            self.assertEqual(missed, {ticket.client_id: None})
            self.assertEqual(self.log(), self.lookup())
            self.same_account()
            self.sent = len(self.exchange.requests)
            found = trading.check_key(
                self.venue, self.replacement, Event(), trading=True, find=(ticket,)
            )
        self.assertEqual(found, {ticket.client_id: "ex1"})
        # Exactly one lookup, signed by the new key. Nothing was cancelled or placed.
        self.assertEqual(self.log(), self.lookup())
        self.assertEqual(set(self.exchange.keys[self.sent :]) - {None}, {self.replacement.key})
        self.assertEqual(self.exchange.live(), ["buy"])
        # The lookup alone binds nothing. The key editor does that when it saves the key.
        self.assertEqual(row(self.profile, ticket), before)

    def test_a_cancelled_key_check_looks_no_order_up(self):
        ticket = self.acknowledged()
        self.same_account()
        # The editor was locked or closed while the key was being checked.
        cancelled = Event()
        cancelled.set()
        with patch.object(trading.CLIENTS[self.venue], "check_key"):
            self.sent = len(self.exchange.requests)
            # No answer is no verdict on the key: the check fails and reports no miss.
            with self.assertRaises(ReadError):
                trading.check_key(self.venue, self.replacement, cancelled, trading=True, find=(ticket,))
        self.assertEqual(self.log(), [])

    def test_a_lookup_without_an_answer_fails_the_key_check_instead_of_blaming_the_key(self):
        ticket = self.acknowledged()
        self.same_account()
        before = row(self.profile, ticket)
        with patch.object(trading.CLIENTS[self.venue], "check_key"):
            for fault in (TimeoutError("timed out"), (500, {}, {}), (503, {}, {})):
                with self.subTest(fault=fault):
                    self.exchange.fault = lambda kind, side, fault=fault: (
                        fault if kind == "lookup" else None
                    )
                    self.now += 60
                    with self.assertRaises(ReadError):
                        trading.check_key(
                            self.venue, self.replacement, Event(), trading=True, find=(ticket,)
                        )
            # An answer that is not the order is a miss, whatever client error carries it.
            for status in (400, 404):
                with self.subTest(status=status):
                    self.exchange.fault = lambda kind, side, status=status: (
                        (status, {}, {}) if kind == "lookup" else None
                    )
                    self.now += 60
                    found = trading.check_key(
                        self.venue, self.replacement, Event(), trading=True, find=(ticket,)
                    )
                    self.assertEqual(found, {ticket.client_id: None})
        self.exchange.fault = None
        self.assertEqual(row(self.profile, ticket), before)

    def test_a_reply_lost_after_its_status_line_fails_the_key_check(self):
        ticket = self.acknowledged()
        self.same_account()
        before = row(self.profile, ticket)
        with patch.object(trading.CLIENTS[self.venue], "check_key"):
            # The exchange handled the lookup. Its reply never arrives, is cut or is no JSON.
            for fault in (
                desks.LOST,
                (200, {}, ConnectionResetError("reset")),
                (200, {}, b"<html>busy</html>"),
            ):
                with self.subTest(fault=fault):
                    self.exchange.fault = lambda kind, side, fault=fault: (
                        fault if kind == "lookup" else None
                    )
                    self.now += 60
                    with self.assertRaises(ReadError):
                        trading.check_key(
                            self.venue, self.replacement, Event(), trading=True, find=(ticket,)
                        )
        self.exchange.fault = None
        self.assertEqual(row(self.profile, ticket), before)

    def test_a_whole_reply_that_is_not_the_order_is_a_miss(self):
        ticket = self.acknowledged()
        self.same_account()
        before = row(self.profile, ticket)
        shown = self.exchange.shown(ticket)
        with patch.object(trading.CLIENTS[self.venue], "check_key"):
            # The reply arrived whole. It is the exchange's own answer, and it is not the
            # order, so the key has not found it. Checking again would end the same way.
            for reply in (dict(shown, price="0.55"), {}, [], {"error": {"code": 20002}}):
                with self.subTest(reply=reply):
                    self.exchange.fault = lambda kind, side, reply=reply: (
                        (200, {}, reply) if kind == "lookup" else None
                    )
                    self.now += 60
                    found = trading.check_key(
                        self.venue, self.replacement, Event(), trading=True, find=(ticket,)
                    )
                    self.assertEqual(found, {ticket.client_id: None})
        self.exchange.fault = None
        self.assertEqual(row(self.profile, ticket), before)

    def test_each_lookup_of_one_client_starts_without_the_marks_of_the_last(self):
        ticket = self.acknowledged()
        self.same_account()
        client = trading._seeker(self.replacement, ticket)
        marks = []
        for fault in (
            (200, {}, {"error": {"code": 20002}}),
            desks.LOST,
            (404, {}, {}),
            TimeoutError("timed out"),
        ):
            self.exchange.fault = lambda kind, side, fault=fault: fault if kind == "lookup" else None
            self.now += 60
            with self.assertRaises(ReadError):
                client.query(ticket)
            marks.append((client.lookup_refused, client.lookup_read, trading._answered(client)))
        self.exchange.fault = None
        # A whole reply, a lost one, a refusal, no reply at all. Nothing carries over.
        self.assertEqual(
            marks,
            [(False, True, True), (False, False, False), (404, False, True), (None, False, False)],
        )

    def test_a_refused_public_read_is_not_blamed_on_the_key(self):
        self.acknowledged()
        hint = (
            f" If {self.venue} no longer accepts this key, save a new key of the same "
            f"{self.venue} account under Set up API keys."
        )
        # The clock read carries no key. A block of this computer or address answers it.
        self.exchange.fault = lambda kind, side: (403, {}, {}) if kind == "time" else None
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING + self.refused(403))
        # The same status to a signed request does name the key.
        self.exchange.fault = lambda kind, side: (403, {}, {}) if kind == "lookup" else None
        self.assertEqual(
            self.attempt(self.entry, cancel=False), OPEN_WARNING + self.refused(403) + hint
        )
        self.exchange.fault = None

    def test_a_refused_key_is_named_before_a_closed_order_is_settled_by_hand(self):
        self.awaiting()
        refusal = f"Unresolved {self.venue} fills. Check trades and retry Check status."
        # The exchange no longer accepts the key, so the trades of the closed order cannot
        # be read. A new key of the same account can read them, and the answer says so.
        self.exchange.revoked.add(self.entry.key)
        self.assertEqual(
            self.attempt(self.entry, cancel=False),
            refusal + f" If {self.venue} no longer accepts this key, save a new key of the same "
            f"{self.venue} account under Set up API keys.",
        )
        # Any other failure to read the trades gives the plain answer.
        self.exchange.revoked.clear()
        self.exchange.fault = lambda kind, side: OSError("down") if kind == "fills" else None
        self.assertEqual(self.attempt(self.entry, cancel=False), refusal)
        self.exchange.fault = None
        # A key of the same account reads the trades and settles the order with them.
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=False), "")
        self.assertIsNone(pending(self.profile))

    def test_a_refused_cancellation_is_named_while_the_order_stays_open(self):
        ticket = self.acknowledged()
        sent = [*self.lookup(), ("cancel", "buy"), ("lookup", "buy")]
        # Both clients answer a failed cancellation with one more lookup and raise nothing.
        # While that lookup shows the order open, the warning gives the refusal as its reason.
        for status, advice in ((401, NO_TRADING), (403, NO_TRADING), (400, ""), (500, "")):
            with self.subTest(status=status):
                self.exchange.fault = lambda kind, side, status=status: (
                    (status, {}, {}) if kind == "cancel" else None
                )
                message = self.attempt(self.entry, cancel=True)
                reason = f" Reason: {self.venue} cancellation refused (HTTP {status})."
                # The lookup just before it was answered, so the exchange accepts the key.
                # After 401 or 403 the key most likely may read and not trade.
                self.assertEqual(message, OPEN_WARNING + reason + advice.format(venue=self.venue))
                self.assertEqual(self.log(), sent)
                self.assertEqual(self.exchange.live(), ["buy"])
                self.assertEqual(pending(self.profile), ticket)
        # A cancellation without an answer is not named. The lookup after it shows the order
        # open, and the warning gives no reason.
        self.exchange.fault = lambda kind, side: TimeoutError("timed out") if kind == "cancel" else None
        self.assertEqual(self.attempt(self.entry, cancel=True), OPEN_WARNING)
        self.assertEqual(self.exchange.live(), ["buy"])
        # Check status sends no cancellation, so it has none to name.
        self.exchange.fault = lambda kind, side: (403, {}, {}) if kind == "cancel" else None
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        self.exchange.fault = None
        self.assertEqual(self.attempt(self.entry, cancel=True), "")
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_refused_cancellation_is_not_named_next_to_a_failure_without_a_text(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        self.exchange.fault = lambda kind, side: (403, {}, {}) if kind == "cancel" else None
        saving = trading.reconcile

        def journal_breaks_for_the_sell(profile, ticket, report, **more):
            if ticket.side == "sell":
                raise RuntimeError("unexpected")
            return saving(profile, ticket, report, **more)

        # Something else failed in this run, and it has no fixed text to show. The refused
        # cancellation is then not put forward as the reason, as before it was named at all.
        with patch.object(trading, "reconcile", journal_breaks_for_the_sell):
            self.assertEqual(self.attempt(self.entry, cancel=True), OPEN_WARNING)
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.exchange.fault = None

    def test_the_first_of_two_refused_cancellations_is_named(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        for statuses, advice in (
            ({"buy": 403, "sell": 400}, NO_TRADING),
            ({"buy": 400, "sell": 403}, ""),
        ):
            with self.subTest(statuses=statuses):
                self.exchange.fault = lambda kind, side, statuses=statuses: (
                    (statuses[side], {}, {}) if kind == "cancel" else None
                )
                reason = f" Reason: {self.venue} cancellation refused (HTTP {statuses['buy']})."
                self.assertEqual(
                    self.attempt(self.entry, cancel=True),
                    OPEN_WARNING + reason + advice.format(venue=self.venue),
                )
                self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.exchange.fault = None

    def test_a_refused_cancellation_of_an_order_that_closes_anyway_is_not_named(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)

        def fault(kind, side):
            if kind != "cancel":
                return None
            if side == "sell":
                return TimeoutError("timed out")
            # The exchange cancels the buy and still answers with an error.
            self.exchange.close("buy")
            return 500, {}, {}

        self.exchange.fault = fault
        # The lookup after its cancellation shows the buy closed, so its refusal explains
        # nothing. The sell is still open, and its cancellation got no answer to name.
        self.assertEqual(self.attempt(self.entry, cancel=True), OPEN_WARNING)
        self.assertEqual(self.exchange.live(), ["sell"])
        self.assertEqual(pending(self.profile), sell)
        self.exchange.fault = None
        self.assertEqual(self.attempt(self.entry, cancel=True), "")
        self.assertEqual(self.exchange.count("cancel", "buy"), 1)
        self.assertIsNone(pending(self.profile))

    def test_a_refused_cancellation_does_not_displace_an_earlier_reason(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        # The lookup of the buy gets no answer, and the cancellation of the sell is refused.
        self.exchange.fault = lambda kind, side: (
            TimeoutError("timed out")
            if (kind, side) == ("lookup", "buy")
            else (403, {}, {})
            if kind == "cancel"
            else None
        )
        failed = f" Reason: {self.venue} read failed. Check the connection and response format."
        # The warning keeps the first reason, and with it no advice about the second.
        self.assertEqual(self.attempt(self.entry, cancel=True), OPEN_WARNING + UNSENT + failed)
        self.assertEqual(self.exchange.count("cancel", "sell"), 1)
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.exchange.fault = None

    def test_a_refused_cancellation_next_to_an_order_this_key_does_not_find(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        # The sell is tied to another key, and the exchange does not show it to this one.
        rebind(self.profile, sell, "third-key", "ex2")
        self.exchange.fault = lambda kind, side: (
            (self.not_found, {}, {})
            if (kind, side) == ("lookup", "sell")
            else (403, {}, {})
            if kind == "cancel"
            else None
        )
        message = self.attempt(self.entry, cancel=True)
        # The lookup of the sell failed, and that outranks the refused cancellation of the
        # buy. Reason and advice both belong to the sell, as before the refusal was named.
        self.assertEqual(
            message,
            OPEN_WARNING
            + " No cancellation request was sent for the sell."
            + self.refused(self.not_found)
            + UNFOUND.format(venue=self.venue),
        )
        self.assertEqual(self.exchange.count("cancel"), 1)
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.exchange.fault = None

    def test_a_pause_after_a_refused_cancellation_is_named_in_its_place(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        # The cancellation of the buy is refused. Then the exchange asks for a pause.
        self.exchange.fault = lambda kind, side: (
            (403, {}, {})
            if (kind, side) == ("cancel", "buy")
            else (429, {"Retry-After": "600"}, {})
            if (kind, side) == ("lookup", "sell")
            else None
        )
        message = self.attempt(self.entry, cancel=True)
        note = f" {self.venue} is refusing requests for about 10 more min. {CANCEL_PAUSED}"
        # Until the pause ends Cancel pending cannot work. The recovery page looks for this
        # marker and then stops pointing to Cancel pending.
        self.assertEqual(
            message, OPEN_WARNING + " No cancellation request was sent for the sell." + note
        )
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.exchange.fault = None

    def test_one_refused_trade_read_among_two_closed_orders_still_names_the_key(self):
        buy = self.acknowledged()
        sell = Ticket(self.venue, "sell", PRICES["sell"], D(3), new_id())
        reserve(self.profile, sell, self.entry.key, buy)
        self.exchange.accept(sell)
        self.assertEqual(self.attempt(self.entry, cancel=False), OPEN_WARNING)
        for side in ("buy", "sell"):
            self.exchange.fill(side, 3)
        self.exchange.fault = lambda kind, side: OSError("down") if kind == "fills" else None
        refusal = f"Unresolved {self.venue} fills. Check trades and retry Check status."
        self.assertEqual(self.attempt(self.entry, cancel=False), refusal)
        # The exchange refuses the key for the first order's trades. The second read fails
        # for another reason. One refusal is enough to say that a new key can help.
        self.exchange.fault = lambda kind, side: (
            ((403, {}, {}) if side == "buy" else OSError("down")) if kind == "fills" else None
        )
        self.assertEqual(
            self.attempt(self.entry, cancel=False),
            refusal + f" If {self.venue} no longer accepts this key, save a new key of the same "
            f"{self.venue} account under Set up API keys.",
        )
        self.exchange.fault = None

    def test_only_an_unsigned_read_is_marked_as_saying_nothing_about_the_key(self):
        reader = {"MEXC": mexc_http, "NonKYC": nonkyc_http}[self.venue]
        signed = {"MEXC": "apiKeyInfo", "NonKYC": "balances"}[self.venue]
        # The account reader sends its signed reads through the same helper as the clock read.
        for kind, carries_key in (("time", False), (signed, True)):
            with self.subTest(kind=kind):
                self.exchange.fault = lambda k, side, kind=kind: (403, {}, {}) if k == kind else None
                self.now += 60
                with self.assertRaises(ReadError) as refused:
                    reader.check_key(self.entry, Event())
                self.assertEqual(refused.exception.status, 403)
                self.assertIs(refused.exception.signed, carries_key)
                self.assertIs(trading._key_refused(refused.exception), carries_key)
        self.exchange.fault = None

    def test_cancel_pending_accepts_a_key_of_the_same_account_and_closes_the_order(self):
        ticket = self.acknowledged()
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        # One lookup proves the key. The cancellation then runs exactly as it always did.
        cancellation = [*self.lookup(), ("cancel", "buy"), ("lookup", "buy")]
        self.assertEqual(self.log(), self.lookup() + cancellation)
        self.assertEqual({*self.exchange.keys[self.sent :]} - {None}, {self.replacement.key})
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        closed = row(self.profile, ticket)
        self.assertEqual((closed["terminal"], closed["filled"]), (1, "0"))
        self.assertEqual(closed["key_hash"], fingerprint(self.replacement.key))

    def test_check_status_binds_the_order_to_the_new_key_and_the_old_key_is_then_refused(self):
        ticket = self.acknowledged()
        self.assertEqual(foreign(self.profile, self.replacement.key), (ticket.client_id,))
        self.same_account()
        # The order is still open, so it stays unresolved. No reason and no key sentence.
        self.assertEqual(self.attempt(self.replacement, cancel=False), OPEN_WARNING)
        self.assertEqual(self.log(), self.lookup() + self.lookup())
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(row(self.profile, ticket)["key_hash"], fingerprint(self.replacement.key))
        self.assertEqual(foreign(self.profile, self.replacement.key), ())
        self.assertEqual(outstanding(self.profile, self.replacement.key), (ticket,))
        # A bound key is not proven again. The next check is the single lookup it always was.
        self.assertEqual(self.attempt(self.replacement, cancel=False), OPEN_WARNING)
        self.assertEqual(self.log(), self.lookup())
        # From here on the journal treats the key that placed the order as the other one.
        self.assertEqual(foreign(self.profile, self.entry.key), (ticket.client_id,))
        with self.assertRaises(TradingError) as refused:
            outstanding(self.profile, self.entry.key)
        self.assertEqual(str(refused.exception), ORIGINAL)
        with self.assertRaises(TradingError) as refused:
            closure(self.profile, self.entry.key, ticket, server_ms=self.exchange.server_ms())
        self.assertEqual(str(refused.exception), BOUND)
        self.assertEqual(pending(self.profile), ticket)
        # Somebody cancels the order on the exchange. Check status now resolves it as usual.
        self.exchange.close("buy")
        self.assertEqual(self.attempt(self.replacement, cancel=False), "")
        self.assertEqual(self.log(), self.lookup())
        self.assertIsNone(pending(self.profile))

    def test_the_first_key_must_find_the_order_again_once_another_key_is_bound(self):
        ticket = self.acknowledged()
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=False), OPEN_WARNING)
        # The exchange has revoked the first key. Its lookup is refused and the binding stays.
        self.exchange.revoked.add(self.entry.key)
        message = self.attempt(self.entry, cancel=True)
        # MEXC refuses a revoked key at the key information read, before any lookup. On
        # NonKYC the lookup is the first signed request, so there the lookup is refused.
        advice = REFUSED_KEY if self.venue == "MEXC" else UNFOUND
        self.assertEqual(
            message, OPEN_WARNING + UNSENT + self.refused(401) + advice.format(venue=self.venue)
        )
        self.assertEqual(row(self.profile, ticket)["key_hash"], fingerprint(self.replacement.key))
        self.assertEqual(self.exchange.live(), ["buy"])
        # A first key that still works is accepted like any other key of the account.
        self.exchange.revoked.clear()
        self.assertEqual(self.attempt(self.entry, cancel=True), "")
        self.assertEqual(
            self.log(), [*self.lookup(), *self.lookup(), ("cancel", "buy"), ("lookup", "buy")]
        )
        self.assertEqual(row(self.profile, ticket)["key_hash"], fingerprint(self.entry.key))
        self.assertIsNone(pending(self.profile))

    def test_an_order_awaiting_fills_is_bound_and_settled_from_the_saved_report(self):
        ticket = self.awaiting()
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=False), "")
        # The proof, then the trades. The saved final report needs no second lookup.
        self.assertEqual(self.log(), [*self.lookup(), *self.opening, ("fills", "buy")])
        self.assertIsNone(pending(self.profile))
        settled = row(self.profile, ticket)
        self.assertEqual((settled["terminal"], settled["filled"]), (1, "3"))
        self.assertEqual(settled["key_hash"], fingerprint(self.replacement.key))
        self.assertIn("1 fill, average 0.54, 1.62 USDT gross", history(self.profile))

    def test_a_key_of_another_account_binds_nothing_and_sends_only_its_lookup(self):
        ticket = self.acknowledged()
        before = row(self.profile, ticket)
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                message = self.attempt(self.replacement, cancel=cancel)
                unsent = UNSENT if cancel else ""
                reason = self.refused(self.not_found)
                self.assertEqual(
                    message, OPEN_WARNING + unsent + reason + UNFOUND.format(venue=self.venue)
                )
                # The lookup is all that reaches the exchange. Nothing else is attempted.
                self.assertEqual(self.log(), self.lookup())
                self.assertEqual(self.exchange.keys[-1], self.replacement.key)
                self.assertEqual(row(self.profile, ticket), before)
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.exchange.count("create"), 0)
        self.assertEqual(self.exchange.live(), ["buy"])
        # The key that placed the order still works afterwards.
        self.assertEqual(self.attempt(self.entry, cancel=True), "")
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_a_lookup_that_fails_binds_nothing_even_for_a_key_of_the_same_account(self):
        ticket = self.acknowledged()
        before = row(self.profile, ticket)
        self.same_account()
        failed = f" Reason: {self.venue} read failed. Check the connection and response format."
        # The key is named only when the exchange answered its lookup without the order:
        # with a refusal, or with a whole reply that is not the order. A server error, a
        # timeout or a lost reply says nothing about the key, so only the reason is given.
        for fault, reason, answered in (
            ((400, {}, {"code": -2013}), self.refused(400), True),
            ((404, {}, {"error": {"code": 20002}}), self.refused(404), True),
            ((200, {}, {"error": {"code": 20002}}), failed, True),
            ((500, {}, {}), self.refused(500), False),
            ((503, {}, {}), self.refused(503), False),
            (TimeoutError("timed out"), failed, False),
            (desks.LOST, failed, False),
            ((200, {}, b"<html>busy</html>"), failed, False),
        ):
            for cancel in (False, True):
                with self.subTest(fault=fault, cancel=cancel):
                    self.exchange.fault = lambda kind, side, fault=fault: (
                        fault if kind == "lookup" else None
                    )
                    message = self.attempt(self.replacement, cancel=cancel)
                    unsent = UNSENT if cancel else ""
                    named = UNFOUND.format(venue=self.venue) if answered else ""
                    self.assertEqual(message, OPEN_WARNING + unsent + reason + named)
                    self.assertEqual(self.log(), self.lookup())
                    self.assertEqual(row(self.profile, ticket), before)
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.exchange.live(), ["buy"])
        # Once the lookup returns the order, the same key is accepted.
        self.exchange.fault = None
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        self.assertIsNone(pending(self.profile))

    def test_a_pause_is_named_without_the_key_sentence_and_keeps_both_page_markers(self):
        ticket = self.acknowledged()
        before = row(self.profile, ticket)
        self.same_account()
        self.exchange.fault = lambda kind, side: (
            (429, {"Retry-After": "600"}, {}) if kind == "lookup" else None
        )
        message = self.attempt(self.replacement, cancel=True)
        note = f" {self.venue} is refusing requests for about 10 more min. {CANCEL_PAUSED}"
        # During a pause nothing works with any key. The note ends with what to do, and the
        # status strip has room for nothing after it.
        self.assertEqual(message, OPEN_WARNING + UNSENT + note)
        # The recovery page looks for exactly these two markers.
        self.assertTrue(message.startswith(OPEN_WARNING))
        self.assertIn(CANCEL_PAUSED, message)
        self.assertEqual(self.log(), self.lookup())
        self.assertEqual(row(self.profile, ticket), before)

    def test_a_lookup_that_returns_another_exchange_id_binds_nothing(self):
        ticket = self.acknowledged()
        before = row(self.profile, ticket)
        self.same_account()
        other = dict(self.exchange.shown(ticket), **{self.order_id: "ex999"})
        self.exchange.fault = lambda kind, side: (200, {}, other) if kind == "lookup" else None
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                message = self.attempt(self.replacement, cancel=cancel)
                # The key found an order, so it is not told to look on another account.
                unsent = UNSENT if cancel else ""
                reason = " Reason: Order changed. Check the exchange."
                self.assertEqual(message, OPEN_WARNING + unsent + reason)
                self.assertEqual(self.log(), self.lookup())
                self.assertEqual(row(self.profile, ticket), before)
        self.assertEqual(self.exchange.count("cancel"), 0)
        self.assertEqual(self.exchange.live(), ["buy"])

    def test_an_order_that_was_never_acknowledged_is_bound_once_the_lookup_finds_it(self):
        ticket = self.lost()
        self.assertEqual(row(self.profile, ticket)["order_id"], "")
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        self.assertEqual(
            self.log(), [*self.lookup(), *self.lookup(), ("cancel", "buy"), ("lookup", "buy")]
        )
        closed = row(self.profile, ticket)
        self.assertEqual((closed["terminal"], closed["order_id"]), (1, "ex1"))
        self.assertEqual(closed["key_hash"], fingerprint(self.replacement.key))
        self.assertEqual(self.exchange.live(), [])

    def test_an_order_that_never_reached_the_exchange_is_not_bound_and_can_be_closed_by_hand(self):
        ticket = self.lost(placed=False)
        before = row(self.profile, ticket)
        self.same_account()
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                message = self.attempt(self.replacement, cancel=cancel)
                unsent = UNSENT if cancel else ""
                reason = self.refused(self.not_found)
                self.assertEqual(
                    message, OPEN_WARNING + unsent + reason + UNFOUND.format(venue=self.venue)
                )
                self.assertEqual(self.log(), self.lookup(None))
                self.assertEqual(row(self.profile, ticket), before)
        # No key can ever find this order. Any saved key may close it by hand.
        closure(self.profile, self.replacement.key, ticket, server_ms=self.exchange.server_ms())
        self.assertIsNone(pending(self.profile))
        closed = row(self.profile, ticket)
        self.assertEqual((closed["status"], closed["terminal"]), ("Operator verified closed", 1))
        self.assertEqual(closed["key_hash"], before["key_hash"])

    def test_two_orders_are_each_proven_on_their_own(self):
        buy, sell = self.stranded()
        self.same_account()
        # The bid's lookup is answered as for an order the exchange does not know.
        self.exchange.fault = lambda kind, side: (
            (self.not_found, {}, {}) if (kind, side) == ("lookup", "buy") else None
        )
        message = self.attempt(self.replacement, cancel=True)
        reason = self.refused(self.not_found)
        self.assertEqual(message, OPEN_WARNING + UNSENT + reason + UNFOUND.format(venue=self.venue))
        # The bid got its one lookup. The ask was proven, cancelled and verified closed.
        self.assertEqual([r for r in self.log() if r[1] == "buy"], [("lookup", "buy")])
        self.assertEqual(
            [r for r in self.log() if r[1] == "sell"],
            [("lookup", "sell"), ("lookup", "sell"), ("cancel", "sell"), ("lookup", "sell")],
        )
        self.assertEqual(self.exchange.live(), ["buy"])
        self.assertEqual(outstanding(self.profile), (buy,))
        self.assertEqual(row(self.profile, buy)["key_hash"], fingerprint(self.entry.key))
        self.assertEqual(row(self.profile, sell)["key_hash"], fingerprint(self.replacement.key))
        self.assertEqual(row(self.profile, sell)["terminal"], 1)
        # The bid follows as soon as the key finds it.
        self.exchange.fault = None
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        self.assertEqual(
            self.log(), [*self.lookup(), *self.lookup(), ("cancel", "buy"), ("lookup", "buy")]
        )
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(self.exchange.count("create"), 2)

    def test_a_revoked_key_strands_both_quotes_until_a_key_of_the_same_account_cancels_them(self):
        self.stranded()
        # The exchange no longer accepts the key that placed the orders.
        self.exchange.revoked.add(self.entry.key)
        message = self.attempt(self.entry, cancel=True)
        unsent = " No cancellation request was sent for the buy or sell."
        # The key is the one the orders are tied to, so the page says what can replace it.
        hint = (
            f" If {self.venue} no longer accepts this key, save a new key of the same "
            f"{self.venue} account under Set up API keys."
        )
        self.assertEqual(message, OPEN_WARNING + unsent + self.refused(401) + hint)
        self.assertEqual(self.exchange.live(), ["buy", "sell"])
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(self.exchange.count("cancel"), 2)
        self.assertEqual(self.exchange.count("create"), 2)

    def test_a_fill_made_while_no_key_worked_is_settled_by_the_new_key(self):
        buy, sell = self.stranded()
        # The whole bid trades before anybody returns with a working key.
        self.exchange.fill("buy", self.plan.clip)
        self.same_account()
        self.assertEqual(self.attempt(self.replacement, cancel=True), "")
        self.assertEqual(self.exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        # The filled bid needed no cancellation, only its trades. The ask was cancelled.
        self.assertEqual(self.exchange.count("cancel", "buy"), 0)
        self.assertEqual(self.exchange.count("fills", "buy"), 1)
        self.assertEqual(self.exchange.count("cancel", "sell"), 1)
        self.assertEqual(history(self.profile).count("1 fill, average"), 1)
        for ticket, filled in ((buy, self.plan.clip), (sell, 0)):
            settled = row(self.profile, ticket)
            self.assertEqual((settled["terminal"], D(settled["filled"])), (1, filled))
            self.assertEqual(settled["key_hash"], fingerprint(self.replacement.key))

    def test_a_failed_proof_leaves_an_order_awaiting_fills_exactly_as_it_was(self):
        ticket = self.awaiting()
        before = row(self.profile, ticket)
        self.same_account()
        # A client with a journal would record this reply as a disputed fill and the order
        # would no longer be waiting for its trades. The proof must not write anything.
        shown, reason = self.contradiction(ticket)
        self.exchange.fault = lambda kind, side: (200, {}, shown) if kind == "lookup" else None
        message = self.attempt(self.replacement, cancel=False)
        self.assertEqual(message, OPEN_WARNING + reason + UNFOUND.format(venue=self.venue))
        self.assertEqual(self.log(), self.lookup())
        self.assertEqual(row(self.profile, ticket), before)
        # A key of another account changes nothing either.
        self.exchange.fault = None
        self.exchange.account.discard(self.replacement.key)
        message = self.attempt(self.replacement, cancel=False)
        reason = self.refused(self.not_found)
        self.assertEqual(message, OPEN_WARNING + reason + UNFOUND.format(venue=self.venue))
        self.assertEqual(self.log(), self.lookup())
        self.assertEqual(row(self.profile, ticket), before)
        # The key that placed the order still settles it from the saved report.
        self.assertEqual(self.attempt(self.entry, cancel=False), "")
        self.assertEqual(self.log(), [*self.opening, ("fills", "buy")])
        self.assertIsNone(pending(self.profile))


class MexcReplacementTests(MexcKeys, KeyScenarios, unittest.TestCase):
    def test_the_public_ticker_read_of_the_price_band_is_not_blamed_on_the_key(self):
        symbol = self.exchange.data["exchangeInfo"]["symbols"][0]
        symbol["filters"] = [
            {
                "filterType": "PERCENT_PRICE_BY_SIDE",
                "bidMultiplierUp": "0.5",
                "askMultiplierDown": "0.5",
            }
        ]
        self.exchange.data["ticker/price"] = {"symbol": "FIROUSDT", "price": "0.55"}
        client = trading.CLIENTS["MEXC"](self.entry, Event(), self.profile)
        self.now += 60
        self.assertIsNotNone(client.preflight())
        self.assertEqual(self.exchange.count("ticker/price"), 1)
        # The band needs the last price, which MEXC serves without a key.
        self.exchange.fault = lambda kind, side: (403, {}, {}) if kind == "ticker/price" else None
        self.now += 60
        with self.assertRaises(ReadError) as refused:
            client.preflight()
        self.exchange.fault = None
        self.assertEqual(refused.exception.status, 403)
        self.assertIs(refused.exception.signed, False)
        self.assertIs(trading._key_refused(refused.exception), False)


class NonKycReplacementTests(NonKycKeys, KeyScenarios, unittest.TestCase):
    pass


class AnsweredTests(unittest.TestCase):
    def test_only_the_marks_the_transport_sets_count_as_an_answer(self):
        for refused, read, answered in (
            (None, False, False),
            (False, False, False),
            (404, False, True),
            (False, True, True),
            (None, True, True),
            # Anything but the transport's own True says nothing.
            (None, 1, False),
            (None, "yes", False),
            (None, Mock(), False),
        ):
            with self.subTest(refused=refused, read=read):
                client = Mock(lookup_refused=refused, lookup_read=read)
                self.assertIs(trading._answered(client), answered)
        self.assertIs(trading._answered(object()), False)


class RebindAllTests(unittest.TestCase):
    """Several orders change their key together, or none does."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.buy = Ticket("MEXC", "buy", PRICES["buy"], D(3), new_id())
        self.sell = Ticket("MEXC", "sell", PRICES["sell"], D(3), new_id())
        resting(self.profile, self.buy, "old-key", "ex1")
        resting(self.profile, self.sell, "old-key", "ex2", self.buy)

    def hashes(self):
        return [row(self.profile, ticket)["key_hash"] for ticket in (self.buy, self.sell)]

    def test_one_refused_order_keeps_every_order_with_its_key(self):
        for pairs in (
            ((self.buy, "ex1"), (self.sell, "ex9")),
            ((self.buy, "ex1"), (self.sell, "")),
            ((self.buy, "ex1"), (replace(self.sell, qty=D(4)), "ex2")),
            ((self.buy, "ex1"), (replace(self.sell, venue="Biconomy"), "ex2")),
        ):
            with self.subTest(pairs=pairs), self.assertRaises(TradingError):
                rebind_all(self.profile, "new-key", pairs)
            self.assertEqual(self.hashes(), [fingerprint("old-key")] * 2)
        rebind_all(self.profile, "new-key", ((self.buy, "ex1"), (self.sell, "ex2")))
        self.assertEqual(self.hashes(), [fingerprint("new-key")] * 2)
        # Nothing to bind is not an error, and changes nothing.
        rebind_all(self.profile, "third-key", ())
        self.assertEqual(self.hashes(), [fingerprint("new-key")] * 2)

    def test_each_key_holds_only_the_acknowledged_orders_bound_to_it(self):
        self.assertEqual(bound(self.profile, "old-key"), (self.buy, self.sell))
        self.assertEqual(bound(self.profile, "new-key"), ())
        rebind(self.profile, self.sell, "new-key", "ex2")
        # The key editor hands over exactly these: the saved key's, never another key's.
        self.assertEqual(bound(self.profile, "old-key"), (self.buy,))
        self.assertEqual(bound(self.profile, "new-key"), (self.sell,))
        self.assertEqual(bound(self.profile, "third-key"), ())


class RebindTests(unittest.TestCase):
    """The journal binds an unresolved order to another key and changes nothing else."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.ticket = Ticket("MEXC", "buy", D(".54"), D(10), new_id())
        reserve(self.profile, self.ticket, "old-key")

    def assert_refused(self, message, ticket, key, order_id):
        before = row(self.profile, self.ticket)
        with self.assertRaises(TradingError) as refused:
            rebind(self.profile, ticket, key, order_id)
        self.assertEqual(str(refused.exception), message)
        self.assertEqual(row(self.profile, self.ticket), before)

    def test_only_the_key_fingerprint_changes(self):
        partial = Report("venue1", D(2), False, "PARTIALLY_FILLED", D("1.08"))
        for state, prepare in (
            ("never acknowledged", lambda: None),
            ("acknowledged", lambda: record_identity(self.profile, self.ticket, "venue1")),
            ("partly filled", lambda: reconcile(self.profile, self.ticket, partial)),
            (
                "awaiting fills",
                lambda: reconcile(
                    self.profile, self.ticket, replace(partial, terminal=True, status="CANCELED")
                ),
            ),
        ):
            with self.subTest(state=state):
                self.setUp()
                prepare()
                before = row(self.profile, self.ticket)
                self.assertEqual(foreign(self.profile, "new-key"), (self.ticket.client_id,))
                rebind(self.profile, self.ticket, "new-key", "venue1")
                after = row(self.profile, self.ticket)
                self.assertEqual(before.pop("key_hash"), fingerprint("old-key"))
                self.assertEqual(after.pop("key_hash"), fingerprint("new-key"))
                # Not even the exchange ID of the lookup is written for an unacknowledged order.
                self.assertEqual(after, before)
                self.assertEqual(foreign(self.profile, "new-key"), ())
                self.assertEqual(foreign(self.profile, "old-key"), (self.ticket.client_id,))
                self.assertEqual(outstanding(self.profile, "new-key"), (self.ticket,))

    def test_a_different_ticket_a_bad_order_id_or_key_and_biconomy_are_refused(self):
        changed = "Order changed. Check the exchange."
        for other in (
            replace(self.ticket, qty=D(9)),
            replace(self.ticket, price=D(".55")),
            replace(self.ticket, side="sell"),
            replace(self.ticket, maker=True),
            replace(self.ticket, client_id=new_id()),
        ):
            with self.subTest(other=other):
                self.assert_refused(changed, other, "new-key", "venue1")
        invalid = "Invalid exchange order identity."
        for order_id in ("", "two words", "ex/1", "x" * 129, None, 7):
            with self.subTest(order_id=order_id):
                self.assert_refused(invalid, self.ticket, "new-key", order_id)
        for key in ("", None, 7):
            with self.subTest(key=key):
                self.assert_refused(invalid, self.ticket, key, "venue1")
        # Biconomy has no lookup by our ID that could prove a key.
        biconomy = Ticket("Biconomy", "buy", D(".54"), D(10), self.ticket.client_id)
        self.assert_refused(invalid, biconomy, "new-key", "venue1")
        self.assertEqual(foreign(self.profile, "old-key"), ())

    def test_another_exchange_id_than_the_journal_holds_is_refused(self):
        record_identity(self.profile, self.ticket, "venue1")
        self.assert_refused("Order changed. Check the exchange.", self.ticket, "new-key", "venue2")
        rebind(self.profile, self.ticket, "new-key", "venue1")

    def test_the_exchange_id_of_another_ticket_is_refused(self):
        reconcile(self.profile, self.ticket, Report("shared", D(0), True, "CANCELED"))
        later = Ticket("MEXC", "buy", D(".54"), D(10), new_id())
        reserve(self.profile, later, "old-key")
        with self.assertRaises(TradingError) as refused:
            rebind(self.profile, later, "new-key", "shared")
        self.assertEqual(
            str(refused.exception), "Exchange order ID already belongs to a different ticket."
        )
        self.assertEqual(row(self.profile, later)["key_hash"], fingerprint("old-key"))

    def test_a_closed_row_is_refused(self):
        reconcile(self.profile, self.ticket, Report("venue1", D(0), True, "CANCELED"))
        self.assertEqual(row(self.profile, self.ticket)["terminal"], 1)
        self.assert_refused("Order changed. Check the exchange.", self.ticket, "new-key", "venue1")
        self.assertEqual(foreign(self.profile, "new-key"), ())

    def test_a_missing_or_damaged_journal_is_refused(self):
        empty = Path(self.enterContext(TemporaryDirectory()))
        self.assertEqual(foreign(empty, "new-key"), ())
        with self.assertRaisesRegex(TradingError, "Missing real order journal."):
            rebind(empty, self.ticket, "new-key", "venue1")
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db, db:
            db.execute("UPDATE orders SET terminal=2")
        with self.assertRaisesRegex(TradingError, "Invalid real order state"):
            foreign(self.profile, "new-key")
        with self.assertRaisesRegex(TradingError, "Order changed"):
            rebind(self.profile, self.ticket, "new-key", "venue1")
        (self.profile / "real-orders.sqlite").write_bytes(b"damaged")
        for call in (
            lambda: foreign(self.profile, "new-key"),
            lambda: rebind(self.profile, self.ticket, "new-key", "venue1"),
        ):
            with self.assertRaisesRegex(TradingError, "Cannot verify the real order journal"):
                call()


class ManualClosureTests(unittest.TestCase):
    """CLOSED with another key: only for an order that no exchange ever acknowledged."""

    def order(self, venue):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        ticket = Ticket(venue, "buy", D(".55"), D(2), new_id())
        reserve(self.profile, ticket, "key-that-expired")
        return ticket

    def days(self, venue):
        """The stopped days of an exchange, or nothing when none was ever written."""
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db:
            table = venue.lower() + "_days"
            if not db.execute("SELECT 1 FROM sqlite_master WHERE name=?", (table,)).fetchone():
                return []
            return db.execute(f"SELECT day, stopped FROM {table}").fetchall()

    def test_any_key_closes_an_order_that_was_never_acknowledged(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                ticket = self.order(venue)
                # The phrase and the exchange clock are required exactly as before.
                with self.assertRaisesRegex(TradingError, "enter CLOSED followed by the client ID"):
                    closure(self.profile, "another-key", ticket, phrase="CLOSED")
                with self.assertRaisesRegex(TradingError, "server time"):
                    verify_closed(self.profile, "another-key", ticket, "CLOSED " + ticket.client_id)
                self.assertEqual(pending(self.profile), ticket)
                self.assertEqual(self.days(venue), [])
                closure(self.profile, "another-key", ticket)
                self.assertIsNone(pending(self.profile))
                closed = row(self.profile, ticket)
                day = EPOCH // DAY_MS
                self.assertEqual(
                    (closed["status"], closed["terminal"], closed["closed_day"]),
                    ("Operator verified closed", 1, day),
                )
                self.assertEqual(closed["key_hash"], fingerprint("key-that-expired"))
                # That exchange is stopped until midnight UTC, as after any manual closure.
                self.assertEqual(self.days(venue), [(day, 2)])

    def test_an_acknowledged_order_stays_with_the_key_it_is_bound_to(self):
        for venue in ("MEXC", "NonKYC"):
            with self.subTest(venue=venue):
                ticket = self.order(venue)
                record_identity(self.profile, ticket, "77")
                with self.assertRaises(TradingError) as refused:
                    closure(self.profile, "another-key", ticket)
                self.assertEqual(str(refused.exception), BOUND)
                self.assertEqual(pending(self.profile), ticket)
                self.assertEqual(self.days(venue), [])
                # A lookup binds the order to the other key. From then on that key may
                # close it and the first one may not.
                rebind(self.profile, ticket, "another-key", "77")
                with self.assertRaises(TradingError) as refused:
                    closure(self.profile, "key-that-expired", ticket)
                self.assertEqual(str(refused.exception), BOUND)
                self.assertEqual(pending(self.profile), ticket)
                closure(self.profile, "another-key", ticket)
                self.assertIsNone(pending(self.profile))

    def test_a_known_biconomy_order_is_refused_with_either_key_as_before(self):
        ticket = self.order("Biconomy")
        record_identity(self.profile, ticket, "77")
        for key in ("key-that-expired", "another-key"):
            with self.subTest(key=key), self.assertRaises(TradingError) as refused:
                closure(self.profile, key, ticket)
            self.assertEqual(str(refused.exception), "Look up the known Biconomy order before closing.")
        self.assertEqual(pending(self.profile), ticket)
        self.assertEqual(self.days("Biconomy"), [])


class RefusedUpFrontTests(unittest.TestCase):
    """Cases in which another key is turned away before any client exists."""

    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry("another-key", "secret")
        self.factory = Mock()
        clients = dict.fromkeys(TRADING_VENUES, self.factory)
        self.enterContext(patch.dict(trading.CLIENTS, clients))

    def order(self, venue):
        ticket = Ticket(venue, "buy", D(".55"), D(2), new_id())
        reserve(self.profile, ticket, "key-that-expired")
        reconcile(self.profile, ticket, Report("77", D(0), False, "Open"))
        return ticket, row(self.profile, ticket)

    def refusal(self, venue, *, cancel):
        with self.assertRaises(TradingError) as refused:
            resolve(self.profile, self.entry, venue, cancel=cancel)
        # Nothing is sent and nothing is bound.
        self.factory.assert_not_called()
        return str(refused.exception)

    def test_biconomy_refuses_another_key_for_check_status_and_cancel_pending_as_before(self):
        ticket, before = self.order("Biconomy")
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.assertEqual(self.refusal("Biconomy", cancel=cancel), ORIGINAL)
        self.assertEqual(row(self.profile, ticket), before)

    def test_an_order_of_another_exchange_is_neither_looked_up_nor_bound(self):
        ticket, before = self.order("NonKYC")
        mismatch = "No matching unresolved orders in this profile."
        for cancel in (False, True):
            with self.subTest(cancel=cancel):
                self.assertEqual(self.refusal("MEXC", cancel=cancel), mismatch)
                # Biconomy still asks for the key first, whatever exchange holds the order.
                self.assertEqual(self.refusal("Biconomy", cancel=cancel), ORIGINAL)
        self.assertEqual(row(self.profile, ticket), before)

    def test_the_mexc_capacity_check_comes_before_any_lookup_with_another_key(self):
        ticket, before = self.order("MEXC")
        with patch.object(trading, "can_poll_orders", return_value=False):
            self.assertEqual(
                self.refusal("MEXC", cancel=False),
                "MEXC status check paused to leave capacity for cancellation. Retry later.",
            )
        self.assertEqual(row(self.profile, ticket), before)


class KeyEditorTests(unittest.TestCase):
    """The key editor saves a key that did not place the unresolved order, and says so."""

    def acknowledged(self, venue, sides=("buy",)):
        """An editor with a saved key that placed orders the exchange has acknowledged."""
        keys = borrow(self, editors.TradingKeyTests)
        old = Entry(sample(), sample())
        keys.vault.save(trading_slot(venue), old)
        orders = []
        for number, side in enumerate(sides, 1):
            order = Ticket(venue, side, PRICES[side], D(3), new_id())
            resting(keys.profile, order, old.key, f"ex{number}", *orders)
            orders.append(order)
        return keys, keys.editor(trading_slot(venue), "REAL"), old, orders

    def replace_with(self, keys, dialog, new, found):
        """Check and save another key. The key check reports these lookups."""
        keys.check.reset_mock()
        keys.check.return_value = found
        self.enter(dialog, new)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: dialog.pages.isEnabled() or not dialog.vault.unlocked)

    def check_takeover(self, venue, scope):
        keys, dialog, old, (order,) = self.acknowledged(venue)
        new = Entry(sample(), sample())
        # The new key authenticates, and the exchange does not show it the order.
        self.replace_with(keys, dialog, new, {order.client_id: None})
        keys.check.assert_called_once_with(venue, new, ANY, trading=True, find=(order,))
        self.assertEqual(dialog.status.text(), MISSED.format(venue=venue))
        # The saved key is the one the order is bound to, so the typed phrases still work.
        self.assertEqual(self.stored(keys, venue), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))
        # A lookup that returns another exchange ID than the journal holds hands nothing over.
        self.reopen(keys, dialog)
        self.replace_with(keys, dialog, new, {order.client_id: "ex9"})
        self.assertEqual(dialog.status.text(), "Order changed. Check the exchange.")
        self.assertEqual(self.stored(keys, venue), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))
        # Once the new key finds the order, it takes the order over and is saved.
        self.reopen(keys, dialog)
        self.replace_with(keys, dialog, new, {order.client_id: "ex1"})
        keys.check.assert_called_once_with(venue, new, ANY, trading=True, find=(order,))
        self.assertEqual(
            dialog.status.text(), f"{scope} verified. Saved encrypted. Vault locked." + TAKEN_OVER
        )
        self.assertEqual(self.stored(keys, venue), new)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(new.key))
        self.assertEqual(foreign(keys.profile, new.key), ())
        # The key the order is now bound to is checked again without any lookup.
        self.reopen(keys, dialog)
        keys.check.reset_mock()
        self.confirm_permissions(dialog)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        keys.check.assert_called_once_with(venue, new, ANY, trading=True)
        self.assertEqual(dialog.status.text(), f"{scope} verified. Saved key unchanged. Vault locked.")

    def test_a_lookup_without_an_answer_saves_nothing_and_does_not_blame_the_key(self):
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        new = Entry(sample(), sample())
        for failure, status in (
            (
                ReadError("MEXC read timed out."),
                (
                    "Could not verify with MEXC. Check the key, secret, permissions, "
                    "IP restrictions and connection. Nothing was saved."
                ),
            ),
            (
                ReadError("MEXC rate limit.", status=429, retry_after=30),
                "MEXC rate limit reached. Wait before retrying. Nothing was saved.",
            ),
        ):
            with self.subTest(failure=failure):
                keys.check.reset_mock()
                keys.check.side_effect = failure
                self.enter(dialog, new)
                dialog.authorize.setChecked(True)
                dialog.save.click()
                keys.wait(dialog.pages.isEnabled)
                keys.check.assert_called_once_with("MEXC", new, ANY, trading=True, find=(order,))
                self.assertEqual(dialog.status.text(), status)
                self.assertEqual(self.stored(keys, "MEXC"), old)
                self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))
            self.reopen(keys, dialog)

    def test_a_mexc_key_replaces_the_key_of_an_acknowledged_order_only_after_finding_it(self):
        self.check_takeover("MEXC", "Key and permissions")

    def test_a_nonkyc_key_replaces_the_key_of_an_acknowledged_order_only_after_finding_it(self):
        self.check_takeover("NonKYC", "Read access")

    def test_a_key_that_misses_one_of_two_orders_takes_over_neither(self):
        keys, dialog, old, (buy, sell) = self.acknowledged("MEXC", ("buy", "sell"))
        new = Entry(sample(), sample())
        bound_to_old = [fingerprint(old.key)] * 2

        def hashes():
            return [row(keys.profile, order)["key_hash"] for order in (buy, sell)]

        self.replace_with(keys, dialog, new, {buy.client_id: "ex1", sell.client_id: None})
        keys.check.assert_called_once_with("MEXC", new, ANY, trading=True, find=(buy, sell))
        self.assertEqual(dialog.status.text(), MISSED.format(venue="MEXC"))
        self.assertEqual(hashes(), bound_to_old)
        # The second order comes back under another exchange ID. The first one stays as well.
        self.reopen(keys, dialog)
        self.replace_with(keys, dialog, new, {buy.client_id: "ex1", sell.client_id: "ex9"})
        self.assertEqual(dialog.status.text(), "Order changed. Check the exchange.")
        self.assertEqual(hashes(), bound_to_old)
        self.assertEqual(self.stored(keys, "MEXC"), old)
        # A check that did not look every order up cannot hand any over.
        self.reopen(keys, dialog)
        self.replace_with(keys, dialog, new, {buy.client_id: "ex1"})
        self.assertEqual(dialog.status.text(), MISSED.format(venue="MEXC"))
        self.assertEqual(hashes(), bound_to_old)
        self.reopen(keys, dialog)
        self.replace_with(keys, dialog, new, {buy.client_id: "ex1", sell.client_id: "ex2"})
        self.assertEqual(
            dialog.status.text(),
            "Key and permissions verified. Saved encrypted. Vault locked." + TAKEN_OVER,
        )
        self.assertEqual(hashes(), [fingerprint(new.key)] * 2)
        self.assertEqual(self.stored(keys, "MEXC"), new)

    def test_an_order_that_changes_during_the_key_check_is_not_handed_over(self):
        keys, dialog, old, (order,) = self.acknowledged("NonKYC")
        new = Entry(sample(), sample())
        other = replace(order, side="sell", price=PRICES["sell"], client_id=new_id())

        def check(*args, **options):
            # A second order is acknowledged while the first one is being looked up.
            resting(keys.profile, other, old.key, "ex2", order)
            return {order.client_id: "ex1"}

        keys.check.side_effect = check
        self.enter(dialog, new)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(dialog.pages.isEnabled)
        self.assertEqual(dialog.status.text(), "Unresolved orders changed. Check the key again.")
        self.assertEqual(self.stored(keys, "NonKYC"), old)
        for ticket in (order, other):
            self.assertEqual(row(keys.profile, ticket)["key_hash"], fingerprint(old.key))

    def test_a_key_that_missed_the_order_leaves_the_typed_closure_to_the_saved_key(self):
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        new = Entry(sample(), sample())
        self.replace_with(keys, dialog, new, {order.client_id: None})
        self.assertEqual(self.stored(keys, "MEXC"), old)
        # The order is gone from the exchange, so no key will find it again. The key that
        # placed it is still saved, expired or not, and closes the ticket by hand.
        with self.assertRaisesRegex(TradingError, BOUND):
            closure(keys.profile, new.key, order)
        closure(keys.profile, old.key, order)
        self.assertIsNone(pending(keys.profile))

    def check_failed_save(self, venue):
        keys, dialog, old, (order,) = self.acknowledged(venue)
        new = Entry(sample(), sample())
        for failure, status in (
            (
                OSError(28, "No space left on device"),
                "Local vault update failed. Check the file and available disk space.",
            ),
            (
                VaultError("Vault changed on disk. Unlock it again."),
                "Vault changed on disk. Unlock it again.",
            ),
        ):
            with self.subTest(failure=failure):
                # The new key finds the order, and then the vault cannot be written.
                with patch.object(Vault, "save", side_effect=failure):
                    self.replace_with(keys, dialog, new, {order.client_id: "ex1"})
                self.assertEqual(dialog.status.text(), status)
                # Nothing was saved, so the order stays with the key that is saved. A key
                # that is in no vault must not be the only one that can close the ticket.
                self.assertEqual(self.stored(keys, venue), old)
                self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))
                self.assertEqual(foreign(keys.profile, old.key), ())
            self.reopen(keys, dialog)
        # The saved key still closes the ticket by hand, as before the attempt.
        closure(keys.profile, old.key, order)
        self.assertIsNone(pending(keys.profile))

    def test_a_saved_key_that_is_not_the_bound_one_is_replaced_without_a_lookup(self):
        keys, dialog, _, (order,) = self.acknowledged("MEXC")
        # Real trading has bound the order to a third key, which is in no vault.
        rebind(keys.profile, order, "third-key", "ex1")
        new = Entry(sample(), sample())
        self.replace_with(keys, dialog, new, None)
        # Only the saved key's own orders are handed over at a save. This one is neither
        # looked up nor bound, and the editor says that it is still another key's.
        keys.check.assert_called_once_with("MEXC", new, ANY, trading=True)
        self.assertEqual(
            dialog.status.text(),
            "Key and permissions verified. Saved encrypted. Vault locked." + NOTICE,
        )
        self.assertEqual(self.stored(keys, "MEXC"), new)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint("third-key"))

    def test_a_corrected_secret_needs_no_lookup_while_another_key_holds_an_order(self):
        keys, dialog, old, (buy, sell) = self.acknowledged("MEXC", ("buy", "sell"))
        rebind(keys.profile, sell, "third-key", "ex2")
        corrected = Entry(old.key, sample())
        self.replace_with(keys, dialog, corrected, None)
        # The key itself stays, so its own order needs no proof and nothing moves.
        keys.check.assert_called_once_with("MEXC", corrected, ANY, trading=True)
        self.assertEqual(
            dialog.status.text(),
            "Key and permissions verified. Saved encrypted. Vault locked." + NOTICE,
        )
        self.assertEqual(self.stored(keys, "MEXC"), corrected)
        self.assertEqual(
            [row(keys.profile, order)["key_hash"] for order in (buy, sell)],
            [fingerprint(old.key), fingerprint("third-key")],
        )

    def test_a_failed_vault_save_hands_back_every_order_that_was_handed_over(self):
        keys, dialog, old, (buy, sell) = self.acknowledged("MEXC", ("buy", "sell"))
        new = Entry(sample(), sample())
        with patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")):
            self.replace_with(keys, dialog, new, {buy.client_id: "ex1", sell.client_id: "ex2"})
        self.assertEqual(dialog.status.text(), VAULT_FAILED)
        self.assertEqual(self.stored(keys, "MEXC"), old)
        self.assertEqual(
            [row(keys.profile, order)["key_hash"] for order in (buy, sell)],
            [fingerprint(old.key)] * 2,
        )

    def test_a_vault_save_that_raises_a_value_error_leaves_the_order_with_the_saved_key(self):
        keys, dialog, old, (order,) = self.acknowledged("NonKYC")
        new = Entry(sample(), sample())
        with patch.object(Vault, "save", side_effect=ValueError("not a local path")):
            self.replace_with(keys, dialog, new, {order.client_id: "ex1"})
        self.assertEqual(dialog.status.text(), VAULT_FAILED)
        self.assertEqual(self.stored(keys, "NonKYC"), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))

    def test_a_failed_first_save_without_any_order_reports_only_the_vault(self):
        # No entry is saved for the exchange, and the profile has no order journal.
        keys = borrow(self, editors.TradingKeyTests)
        dialog = keys.editor(trading_slot("MEXC"), "REAL")
        new = Entry(sample(), sample())
        with patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")):
            self.replace_with(keys, dialog, new, None)
        self.assertEqual(dialog.status.text(), VAULT_FAILED)
        self.assertFalse((keys.profile / "real-orders.sqlite").exists())

    def test_a_hand_back_that_fails_too_names_the_key_that_has_to_be_saved(self):
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        new = Entry(sample(), sample())
        moves = []

        def journal_fails_at_the_hand_back(profile, key, found):
            moves.append(key)
            if len(moves) == 2:
                raise TradingError(
                    "Cannot verify the real order journal. Check open orders on the exchange."
                )
            return rebind_all(profile, key, found)

        with (
            patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")),
            patch("firomm.key_dialog.rebind_all", journal_fails_at_the_hand_back),
        ):
            self.replace_with(keys, dialog, new, {order.client_id: "ex1"})
        self.assertEqual(moves, [new.key, old.key])
        # Neither write could be undone: the vault holds the old key, the order is with the new.
        self.assertEqual(self.stored(keys, "MEXC"), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(new.key))
        self.assertEqual(
            dialog.status.text(),
            "Nothing was saved, and the unresolved order is now tied to the key you entered. "
            "Check and save this same key again.",
        )
        # The fields still hold that key. Saving it again needs no lookup and ends the mismatch.
        self.assertTrue(dialog.vault.unlocked)
        self.replace_with(keys, dialog, new, None)
        keys.check.assert_called_once_with("MEXC", new, ANY, trading=True)
        self.assertEqual(
            dialog.status.text(), "Key and permissions verified. Saved encrypted. Vault locked."
        )
        self.assertEqual(self.stored(keys, "MEXC"), new)

    def test_a_repair_that_fails_again_still_names_the_key_that_has_to_be_saved(self):
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        new = Entry(sample(), sample())
        moves = []

        def journal_fails_at_the_hand_back(profile, key, found):
            moves.append(key)
            if len(moves) == 2:
                raise TradingError(
                    "Cannot verify the real order journal. Check open orders on the exchange."
                )
            return rebind_all(profile, key, found)

        stranded = (
            "Nothing was saved, and the unresolved order is now tied to the key you entered. "
            "Check and save this same key again."
        )
        with patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")):
            with patch("firomm.key_dialog.rebind_all", journal_fails_at_the_hand_back):
                self.replace_with(keys, dialog, new, {order.client_id: "ex1"})
            self.assertEqual(dialog.status.text(), stranded)
            # The disk is still full when the same key is saved again. The order is still
            # with the entered key, so the instruction and the typed key must both stay.
            self.replace_with(keys, dialog, new, None)
            self.assertEqual(dialog.status.text(), stranded)
            self.assertTrue(dialog.vault.unlocked)
            self.assertEqual((dialog.key.text(), dialog.secret.text()), (new.key, new.secret))
        self.assertEqual(self.stored(keys, "MEXC"), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(new.key))
        # Once the vault can be written, the same click ends the mismatch.
        self.replace_with(keys, dialog, new, None)
        self.assertEqual(self.stored(keys, "MEXC"), new)

    def test_the_repair_instruction_stays_out_of_the_read_only_entry(self):
        keys = borrow(self, editors.TradingKeyTests)
        old, new, reader = (Entry(sample(), sample()) for _ in range(3))
        keys.vault.save(trading_slot("NonKYC"), old)
        keys.vault.save("NonKYC", reader)
        # An earlier double failure left the acknowledged order with the new key.
        order = Ticket("NonKYC", "buy", PRICES["buy"], D(3), new_id())
        resting(keys.profile, order, new.key, "ex1")
        dialog = keys.editor("NonKYC", "REAL")
        # That key is typed into the read-only entry by mistake, and the vault cannot be written.
        with patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")):
            self.replace_with(keys, dialog, new, None)
        keys.check.assert_called_once_with("NonKYC", new, ANY, trading=False)
        # Saving the key here would repair nothing. The trading entry refuses a key that the
        # read-only entry holds, so the sentence would lead away from the repair.
        self.assertEqual(dialog.status.text(), VAULT_FAILED)
        self.assertFalse(dialog.vault.unlocked)
        self.assertEqual(self.stored(keys, "NonKYC"), old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(new.key))

    def failed_save(self, keys, dialog, entry):
        """Save while the vault cannot be written. Only the vault failure may be reported."""
        with patch.object(Vault, "save", side_effect=OSError(28, "No space left on device")):
            self.replace_with(keys, dialog, entry, None)
        self.assertEqual(dialog.status.text(), VAULT_FAILED)
        self.assertFalse(dialog.vault.unlocked)

    def test_a_failed_save_of_a_corrected_secret_reports_only_the_vault(self):
        # The vault holds the same key with another secret. The order stays with its key.
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        self.failed_save(keys, dialog, Entry(old.key, sample()))
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))

    def test_a_failed_save_of_a_key_no_order_is_tied_to_reports_only_the_vault(self):
        # Another key is saved, and the order is tied to a third one.
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        rebind(keys.profile, order, "third-key", "ex1")
        self.failed_save(keys, dialog, Entry(sample(), sample()))
        self.assertEqual(self.stored(keys, "MEXC"), old)

    def test_a_failed_first_save_of_the_key_an_order_is_tied_to_reports_only_the_vault(self):
        # No key is saved for the exchange. The acknowledged order is tied to the entered key.
        keys, dialog, old, order = self.editor("MEXC", saved=False)
        reconcile(keys.profile, order, Report("ex1", D(0), False, "NEW"))
        self.failed_save(keys, dialog, old)
        self.assertEqual(row(keys.profile, order)["key_hash"], fingerprint(old.key))

    def test_a_failed_save_with_an_unreadable_journal_reports_only_the_vault(self):
        keys, dialog, old, (order,) = self.acknowledged("MEXC")
        new = Entry(sample(), sample())
        rebind(keys.profile, order, new.key, "ex1")
        unreadable = TradingError(
            "Cannot verify the real order journal. Check open orders on the exchange."
        )
        # The journal fails when the editor asks whose the orders are.
        with patch("firomm.key_dialog.bound", side_effect=unreadable) as asked:
            self.failed_save(keys, dialog, new)
        asked.assert_called_once_with(keys.profile, new.key)
        self.assertEqual(self.stored(keys, "MEXC"), old)

    def test_a_failed_vault_save_leaves_a_mexc_order_with_the_key_the_vault_holds(self):
        self.check_failed_save("MEXC")

    def test_a_failed_vault_save_leaves_a_nonkyc_order_with_the_key_the_vault_holds(self):
        self.check_failed_save("NonKYC")

    def editor(self, venue, *, saved=True):
        keys = borrow(self, editors.TradingKeyTests)
        old = Entry(sample(), sample())
        if saved:
            keys.vault.save(trading_slot(venue), old)
        order = Ticket(venue, "buy", D("0.5"), D(3), new_id())
        reserve(keys.profile, order, old.key)
        return keys, keys.editor(trading_slot(venue), "REAL"), old, order

    def enter(self, dialog, entry):
        dialog.key.setText(entry.key)
        dialog.secret.setText(entry.secret)
        self.confirm_permissions(dialog)

    def confirm_permissions(self, dialog):
        # NonKYC and Biconomy cannot report a key's permissions. The operator ticks a box.
        if dialog.permission.isVisible():
            dialog.permission.setChecked(True)

    def reopen(self, keys, dialog):
        dialog.phrase.setText(keys.phrase)
        dialog.unlock.click()
        self.assertTrue(dialog.vault.unlocked)

    def stored(self, keys, venue):
        keys.vault.unlock(keys.phrase)
        try:
            return keys.vault.get(trading_slot(venue))
        finally:
            keys.vault.lock()

    def check_replacement(self, venue, scope):
        keys, dialog, old, order = self.editor(venue)
        new = Entry(sample(), sample())
        self.enter(dialog, new)
        dialog.save.click()
        self.assertEqual(dialog.status.text(), "Confirm replacement or deletion first.")
        keys.check.assert_not_called()
        self.assertEqual(self.stored(keys, venue), old)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        keys.check.assert_called_once_with(venue, new, ANY, trading=True)
        self.assertEqual(
            dialog.status.text(), f"{scope} verified. Saved encrypted. Vault locked." + NOTICE
        )
        self.assertEqual(self.stored(keys, venue), new)
        # Saving binds nothing. Only a lookup in Real trading can do that.
        self.assertEqual(foreign(keys.profile, new.key), (order.client_id,))
        self.assertEqual(foreign(keys.profile, old.key), ())
        # Checking the saved key again repeats the notice.
        self.reopen(keys, dialog)
        self.assertEqual(dialog.save.text(), "Check saved key")
        self.confirm_permissions(dialog)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(), f"{scope} verified. Saved key unchanged. Vault locked." + NOTICE
        )
        # The entry of an exchange with an unresolved order still cannot be deleted.
        self.reopen(keys, dialog)
        saved = keys.vault.path.read_bytes()
        dialog.authorize.setChecked(True)
        dialog.remove.click()
        self.assertEqual(
            dialog.status.text(), "Resolve the order in Real trading before changing this key."
        )
        self.assertEqual(keys.vault.path.read_bytes(), saved)
        self.assertEqual(self.stored(keys, venue), new)

    def test_a_mexc_replacement_needs_the_usual_confirmation_and_deletion_stays_refused(self):
        self.check_replacement("MEXC", "Key and permissions")

    def test_a_nonkyc_replacement_needs_the_usual_confirmation_and_deletion_stays_refused(self):
        self.check_replacement("NonKYC", "Read access")

    def test_the_key_the_order_is_bound_to_is_saved_without_the_notice(self):
        keys, dialog, old, order = self.editor("MEXC")
        corrected = Entry(old.key, sample())
        self.enter(dialog, corrected)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(), "Key and permissions verified. Saved encrypted. Vault locked."
        )
        self.assertEqual(self.stored(keys, "MEXC"), corrected)
        # Once Real trading has bound the order to another key, that key is the quiet one.
        new = Entry(sample(), sample())
        rebind(keys.profile, order, new.key, "ex1")
        self.reopen(keys, dialog)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(),
            "Key and permissions verified. Saved key unchanged. Vault locked." + NOTICE,
        )
        self.reopen(keys, dialog)
        self.enter(dialog, new)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(), "Key and permissions verified. Saved encrypted. Vault locked."
        )

    def test_a_missing_entry_is_restored_with_another_key_and_the_notice(self):
        keys, dialog, _, _ = self.editor("NonKYC", saved=False)
        self.assertFalse(dialog.authorize.isVisible())
        new = Entry(sample(), sample())
        self.enter(dialog, new)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(), "Read access verified. Saved encrypted. Vault locked." + NOTICE
        )
        self.assertEqual(self.stored(keys, "NonKYC"), new)

    def test_biconomy_is_told_that_no_other_key_can_check_its_orders(self):
        keys, dialog, _, _ = self.editor("Biconomy")
        new = Entry(sample(), sample())
        self.enter(dialog, new)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(),
            "Read access verified. Saved encrypted. Vault locked. "
            "An order is unresolved under another key. Biconomy orders can only be checked or "
            "cancelled with the key that placed them. With this key, Verify manually in Real "
            "trading can only close an order that Biconomy never acknowledged.",
        )
        self.assertEqual(self.stored(keys, "Biconomy"), new)
        self.reopen(keys, dialog)
        dialog.authorize.setChecked(True)
        dialog.remove.click()
        self.assertEqual(
            dialog.status.text(), "Resolve the order in Real trading before changing this key."
        )
        self.assertEqual(self.stored(keys, "Biconomy"), new)

    def test_biconomy_keeps_the_key_of_an_order_it_acknowledged(self):
        keys, dialog, old, order = self.editor("Biconomy")
        record_identity(keys.profile, order, "ex1")
        # No other key can check or cancel a known Biconomy order. Replacing the saved key
        # could lose the only one that can, so the editor refuses as it always did.
        self.enter(dialog, Entry(sample(), sample()))
        dialog.authorize.setChecked(True)
        dialog.save.click()
        self.assertEqual(dialog.status.text(), ORIGINAL)
        keys.check.assert_not_called()
        self.assertEqual(self.stored(keys, "Biconomy"), old)
        # The secret of that key can still be corrected.
        corrected = Entry(old.key, sample())
        self.enter(dialog, corrected)
        dialog.authorize.setChecked(True)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(dialog.status.text(), "Read access verified. Saved encrypted. Vault locked.")
        self.assertEqual(self.stored(keys, "Biconomy"), corrected)

    def test_an_order_on_another_exchange_adds_no_notice(self):
        keys, dialog, _, _ = self.editor("MEXC")
        dialog.venue.setCurrentIndex(dialog.venue.findData("NonKYC trading"))
        new = Entry(sample(), sample())
        self.enter(dialog, new)
        dialog.save.click()
        keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(dialog.status.text(), "Read access verified. Saved encrypted. Vault locked.")

    def test_the_notice_and_the_save_follow_the_journal_as_it_is_after_the_key_check(self):
        # The editor looks at the journal before the key check and again after it.
        keys, dialog, old, order = self.editor("MEXC")
        new = Entry(sample(), sample())
        unavailable = TradingError("Order history unavailable.")
        with patch("firomm.key_dialog.foreign", side_effect=[(order.client_id,), unavailable]):
            self.enter(dialog, new)
            dialog.authorize.setChecked(True)
            dialog.save.click()
            keys.wait(dialog.pages.isEnabled)
        # A journal that cannot be read after the check stops the save. Nothing was written.
        self.assertEqual(dialog.status.text(), "Order history unavailable.")
        keys.check.assert_called_once()
        self.assertEqual(self.stored(keys, "MEXC"), old)
        # An order that was resolved during the check leaves no notice.
        self.reopen(keys, dialog)
        with patch("firomm.key_dialog.foreign", side_effect=[(order.client_id,), ()]):
            self.enter(dialog, new)
            dialog.authorize.setChecked(True)
            dialog.save.click()
            keys.wait(lambda: not dialog.vault.unlocked)
        self.assertEqual(
            dialog.status.text(), "Key and permissions verified. Saved encrypted. Vault locked."
        )
        self.assertEqual(self.stored(keys, "MEXC"), new)


class LegacyEntryTests(unittest.TestCase):
    """The read-only legacy entry is deleted whatever state the order journal is in."""

    def editor(self):
        keys = borrow(self, editors.TradingKeyTests)
        keys.vault.save("Biconomy", Entry(sample(), sample()))
        keys.vault.save("MEXC", Entry(sample(), sample()))
        return keys

    def delete(self, keys):
        dialog = keys.editor("Biconomy trading", "REAL")
        # The old read-only entry is listed once the vault is open.
        dialog.venue.setCurrentIndex(dialog.venue.findData("Biconomy"))
        self.assertEqual(dialog.venue.currentData(), "Biconomy")
        self.assertTrue(dialog.remove.isVisible())
        dialog.authorize.setChecked(True)
        dialog.remove.click()
        keys.vault.unlock(keys.phrase)
        try:
            return dialog.status.text(), keys.vault.get("Biconomy")
        finally:
            keys.vault.lock()

    def test_the_legacy_entry_is_deleted_although_the_journal_cannot_be_read(self):
        keys = self.editor()
        (keys.profile / "real-orders.sqlite").write_bytes(b"damaged")
        text, left = self.delete(keys)
        self.assertEqual(text, "Biconomy entry removed locally.")
        self.assertIsNone(left)

    def test_the_legacy_entry_is_deleted_although_a_journal_row_is_invalid(self):
        keys = self.editor()
        reserve(keys.profile, Ticket("MEXC", "buy", D("0.5"), D(3), new_id()), sample())
        with closing(sqlite3.connect(keys.profile / "real-orders.sqlite")) as db, db:
            db.execute("UPDATE orders SET terminal=2")
        text, left = self.delete(keys)
        self.assertEqual(text, "Biconomy entry removed locally.")
        self.assertIsNone(left)


class RecoveryPageTests(unittest.TestCase):
    """Real trading with a saved key that did not place the unresolved order."""

    KEY_LINE = (
        "Use a key of the same MEXC account, or the key this order is tied to. "
        "This key could not look the order up."
    )
    LIVE = "Unresolved buy on MEXC may still be live. "

    def setUp(self):
        self.desk = borrow(self, dialogs.TradeDialogTests)
        self.profile = self.desk.profile

    def order(self, venue="MEXC", report=None):
        """An order that a key no longer in the vault placed."""
        order = Ticket(venue, "buy", D(1), D(10), new_id())
        reserve(self.profile, order, "key-that-expired")
        if report is not None:
            reconcile(self.profile, order, report)
        return order

    def finish(self, d):
        self.desk.wait(lambda: d.control is None)
        return d.status.text()

    def test_check_status_accepts_the_saved_key_once_it_finds_the_order(self):
        order = self.order(report=Report("123", D(0), False, "NEW"))
        d = self.desk.dialog()
        self.assertEqual(d.stage.text(), "Recovery")
        factory = self.desk.clients["MEXC"]
        client = factory.return_value
        client.query.return_value = Report("123", D(0), True, "CANCELED")
        self.desk.unlock(d, d.query)
        self.assertEqual(self.finish(d), "All tracked orders are closed.")
        self.assertEqual(d.stage.text(), "Stopped")
        self.assertIsNone(pending(self.profile))
        entry = self.desk.entries["MEXC"]
        self.assertEqual(row(self.profile, order)["key_hash"], fingerprint(entry.key))
        # Two lookups: the proof on a client without a journal, then the usual status check.
        self.assertEqual([call.args[0] for call in factory.call_args_list], [entry, entry])
        self.assertEqual([call.args[2] for call in factory.call_args_list], [None, self.profile])
        self.assertEqual([call.args[0] for call in client.query.call_args_list], [order, order])
        client.cancel.assert_not_called()
        client.submit.assert_not_called()

    def test_a_key_that_does_not_find_the_order_is_named_and_sends_no_cancellation(self):
        order = self.order(report=Report("123", D(0), False, "NEW"))
        d = self.desk.dialog()
        client = self.desk.clients["MEXC"].return_value
        client.cancel_attempted = False
        client.server_ms.return_value = EPOCH
        client.query.side_effect = ReadError("MEXC read refused (HTTP 400).", status=400)
        self.desk.unlock(d, d.query)
        self.assertEqual(
            self.finish(d),
            self.LIVE + "Use Cancel pending or check the exchange directly.\n"
            "Reason: MEXC read refused (HTTP 400). " + self.KEY_LINE,
        )
        d.cancel.click()
        self.assertEqual(
            self.finish(d),
            self.LIVE + "Use Cancel pending or check the exchange directly.\n"
            "No cancellation request was sent for the buy. "
            "Reason: MEXC read refused (HTTP 400). " + self.KEY_LINE,
        )
        # While the exchange refuses requests, the first line stops naming Cancel pending.
        client.query.side_effect = ReadError("MEXC rate limit.", status=429, retry_after=3600)
        d.cancel.click()
        self.assertEqual(
            self.finish(d),
            self.LIVE + "Check the exchange directly.\n"
            "No cancellation request was sent for the buy. "
            "MEXC is refusing requests for about 60 more min. "
            "Cancel pending cannot work until then; cancel on the exchange website if you can.",
        )
        # The exchange acknowledged this order, so the unproven key cannot close it by hand.
        with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
            d.confirm.setText("CLOSED " + order.client_id)
            d.external.click()
            self.assertEqual(
                self.finish(d),
                self.LIVE + "Use Cancel pending or check the exchange directly.\n" + BOUND,
            )
        self.assertEqual(pending(self.profile), order)
        self.assertEqual(row(self.profile, order)["key_hash"], fingerprint("key-that-expired"))
        self.assertEqual(client.query.call_count, 3)
        client.cancel.assert_not_called()
        client.fills.assert_not_called()
        client.submit.assert_not_called()

    def test_an_order_that_was_never_acknowledged_is_closed_by_hand_with_the_saved_key(self):
        for venue in TRADING_VENUES:
            with self.subTest(venue=venue):
                order = self.order(venue)
                d = self.desk.dialog(venue)
                factory = self.desk.clients[venue]
                factory.return_value.server_ms.return_value = EPOCH
                with patch.object(QMessageBox, "warning", return_value=QMessageBox.Yes):
                    d.confirm.setText("CLOSED " + order.client_id)
                    self.desk.unlock(d, d.external)
                    self.assertIn(
                        f"Recorded external verification. {venue} orders are blocked until "
                        "midnight UTC.",
                        self.finish(d),
                    )
                self.assertIsNone(pending(self.profile))
                self.assertEqual(row(self.profile, order)["status"], "Operator verified closed")
                # Only the public clock was read. No signed request went out.
                self.assertEqual([call.args[0] for call in factory.call_args_list], [None])
                d.close()

    def test_a_closed_order_is_not_named_among_the_cancellations_that_were_not_sent(self):
        bid = Ticket("MEXC", "buy", D(1), D(10), new_id())
        ask = Ticket("MEXC", "sell", D(2), D(10), new_id())
        resting(self.profile, bid, "key-that-expired", "buy1")
        resting(self.profile, ask, "key-that-expired", "sell1", bid)
        reconcile(self.profile, bid, Report("buy1", D(2), True, "CANCELED", D(2)))
        d = self.desk.dialog()
        client = self.desk.clients["MEXC"].return_value
        client.query.side_effect = ReadError("MEXC read refused (HTTP 400).", status=400)
        self.desk.unlock(d, d.cancel)
        # The buy is closed and needs no cancellation. Only the sell was left without one.
        self.assertEqual(
            self.finish(d),
            "Unresolved sell on MEXC may still be live. "
            "Use Cancel pending or check the exchange directly.\n"
            "No cancellation request was sent for the sell. "
            "Reason: MEXC read refused (HTTP 400). " + self.KEY_LINE,
        )
        client.cancel.assert_not_called()
        self.assertEqual(client.query.call_count, 2)

    def test_a_refused_key_is_told_that_a_new_key_of_the_same_account_can_take_over(self):
        entry = self.desk.entries["MEXC"]
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        resting(self.profile, order, entry.key, "123")
        d = self.desk.dialog()
        client = self.desk.clients["MEXC"].return_value
        hint = (
            " If MEXC no longer accepts this key, save a new key of the same MEXC account "
            "under Set up API keys."
        )
        for status, expected in ((401, hint), (403, hint), (400, ""), (500, "")):
            with self.subTest(status=status):
                refusal = f"MEXC read refused (HTTP {status})."
                client.query.side_effect = ReadError(refusal, status=status)
                if d.held.unlocked:
                    d.query.click()
                else:
                    self.desk.unlock(d, d.query)
                self.assertEqual(
                    self.finish(d),
                    self.LIVE + "Use Cancel pending or check the exchange directly.\n"
                    f"Reason: {refusal}{expected}",
                )
        self.assertEqual(row(self.profile, order)["key_hash"], fingerprint(entry.key))

    def test_a_refused_cancellation_is_named_only_by_a_plain_http_status(self):
        # Biconomy's client raises when its history shows no closure, so it never returns
        # the open report that this scripted client returns.
        for venue in ("MEXC", "NonKYC"):
            entry = self.desk.entries[venue]
            order = Ticket(venue, "buy", D(1), D(10), new_id())
            resting(self.profile, order, entry.key, "123")
            d = self.desk.dialog(venue)
            client = self.desk.clients[venue].return_value
            # The venue client sent the cancellation and then found the order still open.
            client.cancel.return_value = Report("123", D(0), False, "NEW")
            client.cancel_attempted = True
            live = (
                f"Unresolved buy on {venue} may still be live. "
                "Use Cancel pending or check the exchange directly."
            )
            reason = f"\nReason: {venue} cancellation refused (HTTP {{}})."
            advice = f" Check that this API key has trading permission on {venue}."
            for mark, expected in (
                (403, live + reason.format(403) + advice),
                (401, live + reason.format(401) + advice),
                (400, live + reason.format(400)),
                (503, live + reason.format(503)),
                # Only a plain HTTP status from the transport counts.
                (None, live),
                (0, live),
                (True, live),
                ("403", live),
                (403.0, live),
                (Mock(), live),
            ):
                with self.subTest(venue=venue, mark=mark):
                    client.cancel_refused = mark
                    if d.held.unlocked:
                        d.cancel.click()
                    else:
                        self.desk.unlock(d, d.cancel)
                    self.assertEqual(self.finish(d), expected)
            self.assertEqual(pending(self.profile), order)
            d.close()
            reconcile(self.profile, order, Report("123", D(0), True, "CANCELED"))
            self.assertIsNone(pending(self.profile))

    def test_the_new_key_hint_is_left_out_where_it_would_be_false_or_in_the_way(self):
        hint = "save a new key"
        # Biconomy accepts no other key for an order it acknowledged.
        entry = self.desk.entries["Biconomy"]
        order = Ticket("Biconomy", "buy", D(1), D(10), new_id())
        resting(self.profile, order, entry.key, "123")
        d = self.desk.dialog("Biconomy")
        client = self.desk.clients["Biconomy"].return_value
        client.query.side_effect = ReadError("Biconomy read refused (HTTP 401).", status=401)
        self.desk.unlock(d, d.query)
        text = self.finish(d)
        self.assertIn("Reason: Biconomy read refused (HTTP 401).", text)
        self.assertNotIn(hint, text)
        d.close()
        reconcile(self.profile, order, Report("123", D(0), True, "CANCELLED"))
        self.assertIsNone(pending(self.profile))
        # While MEXC asks for a pause, its note ends with what to do and nothing follows it.
        entry = self.desk.entries["MEXC"]
        order = Ticket("MEXC", "buy", D(1), D(10), new_id())
        resting(self.profile, order, entry.key, "456")
        d = self.desk.dialog()
        client = self.desk.clients["MEXC"].return_value
        client.query.side_effect = ReadError("MEXC rate limit.", status=403, retry_after=600)
        self.desk.unlock(d, d.query)
        text = self.finish(d)
        self.assertTrue(text.endswith(CANCEL_PAUSED), text)
        self.assertNotIn(hint, text)

    def test_an_order_awaiting_fills_keeps_its_state_until_the_saved_key_finds_it(self):
        final = Report("123", D(2), True, "CANCELED", D(2))
        order = self.order(report=final)
        self.assertEqual(row(self.profile, order)["status"], "Awaiting fills")
        d = self.desk.dialog()
        client = self.desk.clients["MEXC"].return_value
        client.query.side_effect = ReadError("MEXC read refused (HTTP 400).", status=400)
        self.desk.unlock(d, d.query)
        # The order is closed, so the page speaks of its fills and not of a live order.
        self.assertEqual(
            self.finish(d),
            "Use Check status to reconcile the closed MEXC order's fills.\n"
            "Reason: MEXC read refused (HTTP 400). " + self.KEY_LINE,
        )
        self.assertFalse(d.cancel.isVisible())
        # A key that has not found the order is offered no manual exit.
        self.assertFalse(d.external.isVisible())
        self.assertFalse(d.confirm.isVisible())
        self.assertEqual(row(self.profile, order)["status"], "Awaiting fills")
        self.assertEqual(row(self.profile, order)["key_hash"], fingerprint("key-that-expired"))
        client.fills.assert_not_called()
        # Once the key finds the order, its trades are read against the saved final report.
        client.query.side_effect = None
        client.query.return_value = final
        client.fills.return_value = (Fill("567", EPOCH, D(1), D(2), D(2), D("0.002"), "USDT", False),)
        d.query.click()
        self.assertEqual(self.finish(d), "All tracked orders are closed.")
        self.assertIsNone(pending(self.profile))
        self.assertEqual(client.query.call_count, 2)
        client.fills.assert_called_once_with(order, replace(final, status="Closed"))
        self.assertIn("1 fill, average 1, 2 USDT gross, fees 0.002 USDT", d.log.toPlainText())
        client.cancel.assert_not_called()


class RealClientPageTests(unittest.TestCase):
    """The recovery page, the real venue clients and the real journal on a fake exchange."""

    def setUp(self):
        self.desk = borrow(self, dialogs.TradeDialogTests)
        self.profile = self.desk.profile

    def mexc(self):
        """Put the real MEXC client back, on a fake exchange that runs on the real clock."""
        for name, value in (("_recent", deque()), ("_retry_at", 0)):
            self.enterContext(patch.object(mexc_http, name, value))
        self.enterContext(patch.object(mexc_http, "client_tls"))
        connection = self.enterContext(patch.object(mexc_http, "_Connection")).return_value
        self.enterContext(patch.dict(trading.CLIENTS, {"MEXC": mexc_trade.Client}))
        return MexcAccounts(connection, time.monotonic, self.desk.entries["MEXC"])

    def nonkyc(self):
        for name, value in (("_recent", deque()), ("_last_nonce", 0), ("_retry_at", 0)):
            self.enterContext(patch.object(nonkyc_http, name, value))
        connection = self.enterContext(patch.object(nonkyc_http, "_open")).return_value
        self.enterContext(patch.dict(trading.CLIENTS, {"NonKYC": nonkyc_trade.Client}))
        return NonKycAccounts(connection, time.monotonic)

    def check(self, venue, exchange, desk):
        saved = self.desk.entries[venue]
        ticket = Ticket(venue, "buy", PRICES["buy"], D(3), new_id())
        reserve(self.profile, ticket, "key-that-expired")
        exchange.accept(ticket)
        lookup = [*desk.opening, ("lookup", "buy")]
        d = self.desk.dialog(venue)
        # The saved key belongs to another account than the order.
        self.desk.unlock(d, d.cancel)
        self.desk.wait(lambda: d.control is None)
        self.assertEqual(
            d.status.text(),
            f"Unresolved buy on {venue} may still be live. "
            "Use Cancel pending or check the exchange directly.\n"
            "No cancellation request was sent for the buy. "
            f"Reason: {venue} read refused (HTTP {desk.not_found})." + UNFOUND.format(venue=venue),
        )
        self.assertEqual(exchange.requests, lookup)
        self.assertEqual(exchange.live(), ["buy"])
        self.assertEqual(row(self.profile, ticket)["key_hash"], fingerprint("key-that-expired"))
        # The saved key belongs to the account that holds the order.
        exchange.account.add(saved.key)
        d.cancel.click()
        self.desk.wait(lambda: d.control is None)
        self.assertEqual(d.status.text(), "All tracked orders are closed.")
        self.assertEqual(
            exchange.requests[len(lookup) :], [*lookup, *lookup, ("cancel", "buy"), ("lookup", "buy")]
        )
        self.assertEqual({*exchange.keys} - {None}, {saved.key})
        self.assertEqual(exchange.live(), [])
        self.assertIsNone(pending(self.profile))
        self.assertEqual(row(self.profile, ticket)["key_hash"], fingerprint(saved.key))

    def refused_cancellation(self, venue, exchange):
        """Cancel pending with a saved key that may read and not trade."""
        saved = self.desk.entries[venue]
        exchange.account.add(saved.key)
        ticket = Ticket(venue, "buy", PRICES["buy"], D(3), new_id())
        reserve(self.profile, ticket, saved.key)
        exchange.accept(ticket)
        exchange.fault = lambda kind, side: (403, {}, {}) if kind == "cancel" else None
        d = self.desk.dialog(venue)
        self.desk.unlock(d, d.cancel)
        self.desk.wait(lambda: d.control is None)
        advice = f"Check that this API key has trading permission on {venue}."
        self.assertEqual(
            d.status.text(),
            f"Unresolved buy on {venue} may still be live. "
            "Use Cancel pending or check the exchange directly.\n"
            f"Reason: {venue} cancellation refused (HTTP 403). " + advice,
        )
        # The status strip has room for the advice.
        self.assertTrue(d.operation_status.detail.text().endswith(advice))
        self.assertEqual(exchange.count("cancel"), 1)
        self.assertEqual(exchange.live(), ["buy"])
        self.assertEqual(pending(self.profile), ticket)
        # Once the key may trade, the same button closes the order.
        exchange.fault = None
        d.cancel.click()
        self.desk.wait(lambda: d.control is None)
        self.assertEqual(d.status.text(), "All tracked orders are closed.")
        self.assertEqual(exchange.live(), [])
        self.assertIsNone(pending(self.profile))

    def test_mexc_names_a_refused_cancellation_and_the_trading_permission(self):
        self.refused_cancellation("MEXC", self.mexc())

    def test_nonkyc_names_a_refused_cancellation_and_the_trading_permission(self):
        self.refused_cancellation("NonKYC", self.nonkyc())

    def test_mexc_refuses_a_key_of_another_account_and_cancels_with_one_of_the_same(self):
        self.check("MEXC", self.mexc(), MexcKeys)

    def test_nonkyc_refuses_a_key_of_another_account_and_cancels_with_one_of_the_same(self):
        self.check("NonKYC", self.nonkyc(), NonKycKeys)
