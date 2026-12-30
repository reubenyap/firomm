"""Durable recovery evidence must not become settled accounting prematurely."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm.execution import (
    Fill,
    Report,
    Ticket,
    TradeBatch,
    TradingError,
    dashboard_records,
    history,
    last_report,
    new_id,
    outstanding,
    reconcile,
    reserve,
)
from firomm.live_limits import assess
from firomm.model import EPOCH
from tests.test_trading import BOOK, LIMITS


class TradeEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.key = "local-evidence-test-key"
        self.a = Fill("trade-a", EPOCH, D("0.54"), D(1), D("0.54"), D("0.00108"), "USDT", True)
        self.b = replace(self.a, trade_id="trade-b")
        self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))

    def order(self, venue="NonKYC", *, profile=None):
        profile = self.profile if profile is None else profile
        ticket = Ticket(venue, "buy", D("0.55"), D(3), new_id())
        reserve(profile, ticket, self.key, server_ms=EPOCH)
        report = Report("exchange-order", D(1), True, "Cancelled", D("0.54"))
        reconcile(profile, ticket, report)
        return ticket, report

    @staticmethod
    def parse(row):
        if not isinstance(row, Fill):
            raise TypeError("Malformed synthetic trade")
        return row

    def collect(self, ticket, rows, *, profile=None):
        batch = TradeBatch(self.profile if profile is None else profile, ticket)
        batch.collect(list(rows), self.parse, limit=1000, server_ms=EPOCH)
        return batch

    def reject(self, batch, report):
        try:
            result = batch.verified(report)
        except TradingError:
            result = None
        self.assertIsNone(result)

    def settle(self, ticket, fills, *, profile=None):
        profile = self.profile if profile is None else profile
        report = Report(
            "exchange-order",
            sum((fill.qty for fill in fills), D(0)),
            True,
            "Cancelled",
            sum((fill.quote for fill in fills), D(0)),
        )
        prior = last_report(profile, ticket)
        if prior.filled != report.filled:
            # The greater bound is durable even though its first observation
            # contradicts the previously cached final order summary.
            with self.assertRaises(TradingError):
                reconcile(profile, ticket, report)
            self.assertEqual(last_report(profile, ticket).filled, report.filled)
        batch = self.collect(ticket, fills, profile=profile)
        verified = batch.verified(report)
        self.assertIsNotNone(verified)
        reconcile(profile, ticket, report, fills=verified)
        self.assertFalse(outstanding(profile))

    def test_valid_prefix_survives_a_later_callback_exception(self):
        ticket, report = self.order()
        batch = TradeBatch(self.profile, ticket)

        def interrupted(row):
            if row is self.a:
                return row
            raise RuntimeError("Synthetic later-page failure")

        with self.assertRaisesRegex(RuntimeError, "later-page"):
            batch.collect([self.a, object()], interrupted, limit=1000, server_ms=EPOCH)

        # Recovery may recreate every in-memory object after the failure.
        self.reject(self.collect(ticket, [self.b]), report)
        with self.assertRaises(TradingError):
            reconcile(self.profile, ticket, report, fills=(self.b,))
        self.assertEqual(outstanding(self.profile), (ticket,))
        self.settle(ticket, (self.a, self.b))
        self.assertIn("2 fills", history(self.profile))

    def test_direct_reconcile_cannot_bypass_previously_observed_trade_ids(self):
        ticket, report = self.order()
        self.reject(self.collect(ticket, [self.a, {}]), report)
        with self.assertRaises(TradingError):
            reconcile(self.profile, ticket, report, fills=(self.b,))
        self.assertEqual(outstanding(self.profile), (ticket,))
        self.assertEqual(last_report(self.profile, ticket).filled, 1)
        self.settle(ticket, (self.a, self.b))

    def test_pending_evidence_does_not_enter_settled_balances_or_receipts(self):
        exposure = assess(self.profile, LIMITS, BOOK, (), BOOK.fee, venue="NonKYC", commit=True)
        ticket, report = self.order()
        self.reject(self.collect(ticket, [self.a, {}]), report)
        unchanged = exposure.after_fills(self.profile)
        self.assertEqual((unchanged.firo, unchanged.usdt, unchanged.used), (D(100), D(100), D(0)))
        (record,) = dashboard_records(self.profile, "NonKYC")
        self.assertEqual(record.fills, ())
        self.assertNotIn("1 fill,", history(self.profile))

        self.settle(ticket, (self.a,))
        settled = exposure.after_fills(self.profile)
        self.assertEqual(settled.firo, D(101))
        self.assertEqual(settled.usdt, D("99.45892"))
        self.assertEqual(settled.used, D("0.55"))
        self.assertIn("1 fill,", history(self.profile))

    def test_existing_journal_migrates_and_evidence_survives_reopen(self):
        ticket, report = self.order()
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db:
            self.assertIsNone(
                db.execute("SELECT name FROM sqlite_master WHERE name='trade_evidence'").fetchone()
            )
        self.reject(self.collect(ticket, [self.a, {}]), report)

        reopened = Path(self.enterContext(TemporaryDirectory()))
        with (
            closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as source,
            closing(sqlite3.connect(reopened / "real-orders.sqlite")) as target,
        ):
            source.backup(target)
        self.reject(self.collect(ticket, [self.b], profile=reopened), report)
        with self.assertRaises(TradingError):
            reconcile(reopened, ticket, report, fills=(self.b,))
        self.assertEqual(outstanding(reopened), (ticket,))
        self.settle(ticket, (self.a, self.b), profile=reopened)
        self.assertIn("2 fills", history(reopened))
        self.assertEqual(outstanding(self.profile), (ticket,))

    def test_trade_id_cannot_move_to_another_order_in_the_same_venue(self):
        buy = Ticket("NonKYC", "buy", D("0.55"), D(3), new_id())
        reserve(self.profile, buy, self.key, server_ms=EPOCH)
        reconcile(self.profile, buy, Report("exchange-order", D(0), False, "Open"))
        sell = Ticket("NonKYC", "sell", D("0.60"), D(3), new_id())
        reserve(self.profile, sell, self.key, buy, server_ms=EPOCH)
        buy_report = Report("exchange-order", D(1), True, "Cancelled", D("0.54"))
        sell_report = Report("sell-order", D(1), True, "Cancelled", D("0.61"))
        reconcile(self.profile, buy, buy_report)
        reconcile(self.profile, sell, sell_report)
        self.reject(self.collect(buy, [self.a, {}]), buy_report)
        reused = replace(self.a, price=D("0.61"), quote=D("0.61"))
        try:
            result = self.collect(sell, [reused]).verified(sell_report)
        except TradingError:
            result = None
        self.assertIsNone(result)
        with self.assertRaises(TradingError):
            reconcile(self.profile, sell, sell_report, fills=(reused,))
        self.assertEqual(set(outstanding(self.profile)), {buy, sell})

    def test_identical_trade_ids_remain_valid_in_different_venues(self):
        for venue in ("NonKYC", "MEXC"):
            with self.subTest(venue=venue):
                ticket, _ = self.order(venue)
                self.settle(ticket, (self.a,))
                (record,) = dashboard_records(self.profile, venue)
                self.assertEqual(tuple(fill.trade_id for fill in record.fills), ("trade-a",))

    def test_failed_settlement_rolls_back_consuming_pending_evidence(self):
        ticket = Ticket("Biconomy", "buy", D("0.55"), D(3), new_id())
        reserve(self.profile, ticket, self.key, server_ms=EPOCH)
        report = Report("exchange-order", D(1), True, "Cancelled", D("0.54"), self.a.fee)
        reconcile(self.profile, ticket, report)
        self.reject(self.collect(ticket, [self.a, {}]), report)

        # The complete trade tuple passes evidence matching, but the later
        # cumulative-fee check must roll back both settled fills and evidence removal.
        with self.assertRaises(TradingError):
            reconcile(self.profile, ticket, replace(report, fee=D("0.002")), fills=(self.a,))
        self.assertEqual(last_report(self.profile, ticket).fee, self.a.fee)
        (record,) = dashboard_records(self.profile, "Biconomy")
        self.assertEqual(record.fills, ())
        with self.assertRaises(TradingError):
            reconcile(self.profile, ticket, report, fills=(self.b,))

        verified = self.collect(ticket, [self.a]).verified(report)
        self.assertIsNotNone(verified)
        reconcile(self.profile, ticket, report, fills=verified)
        self.assertFalse(outstanding(self.profile))
