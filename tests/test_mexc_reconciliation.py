"""MEXC order and trade snapshots that disagree during recovery."""

import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm import trading
from firomm.execution import (
    Report,
    TradingError,
    dashboard_records,
    history,
    last_report,
    pending,
    reconcile,
    reserve,
)
from firomm.mexc_trade import Client
from firomm.model import EPOCH
from firomm.vault import Entry
from tests.test_mexc_trade import BUY, order, trade


class MexcReconciliationTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.ticket = replace(BUY, qty=D(5))
        self.entry = Entry("test-key", "test-secret")
        self.detail = order(
            self.ticket, status="PARTIALLY_CANCELED", executedQty="1", cumulativeQuoteQty="0.54"
        )
        self.first = trade(self.ticket, qty="1", quoteQty="0.54")
        self.second = dict(self.first, id="fill2")
        reserve(self.profile, self.ticket, self.entry.key)
        reconcile(
            self.profile, self.ticket, Report("MEXC123", D(1), True, "PARTIALLY_CANCELED", D(".54"))
        )
        self.enterContext(patch.object(trading, "can_poll_orders", return_value=True))
        self.enterContext(patch.object(Client, "_authorize", return_value=None))
        self.enterContext(patch.object(Client, "_timestamp", return_value=EPOCH))
        self.enterContext(patch.object(Client, "_signed", side_effect=self.read))

    def read(self, method, ticket=None, order_id=None):
        self.assertEqual(method, "GET")
        if order_id is not None:
            self.assertEqual(order_id, "MEXC123")
            return self.rows
        self.assertEqual(ticket, self.ticket)
        return self.detail

    def check_status(self, rows):
        self.rows = rows
        trading.resolve(self.profile, self.entry, "MEXC", cancel=False)

    def check_pending(self, rows):
        with self.assertRaises(TradingError):
            self.check_status(rows)
        self.assertEqual(pending(self.profile), self.ticket)

    def record_partial(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        reserve(self.profile, self.ticket, self.entry.key)
        self.detail.update(status="PARTIALLY_FILLED")
        self.check_pending([self.first])
        self.detail.update(status="PARTIALLY_CANCELED")
        (record,) = dashboard_records(self.profile, "MEXC")
        (partial,) = record.fills
        self.assertEqual(partial.fee, D(".001"))
        return partial

    def test_mexc_corrected_partial_commission_recovers(self):
        for stale in ("0", "0.0005"):
            with self.subTest(commission=stale):
                partial = self.record_partial()
                lower = dict(self.first, commission=stale)
                self.check_pending([lower])
                restarted = Path(self.enterContext(TemporaryDirectory()))
                with (
                    closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as source,
                    closing(sqlite3.connect(restarted / "real-orders.sqlite")) as target,
                ):
                    source.backup(target)
                self.profile = restarted
                self.check_pending([lower])
                self.check_pending([self.first, {}])
                self.check_status([self.first])
                self.assertIsNone(pending(self.profile))
                (record,) = dashboard_records(self.profile, "MEXC")
                self.assertEqual(record.fills, (partial,))
                self.assertEqual(record.order.fees, (("USDT", D(".001")),))

    def test_changed_execution_or_incompatible_commission_stays_blocked(self):
        for change in (
            {"commission": "0.002"},
            {"commission": "0.0005", "commissionAsset": "FIRO"},
            {"commission": "0", "price": "0.53", "quoteQty": "0.53"},
            {"commission": "0", "qty": "0.5", "quoteQty": "0.27"},
            {"commission": "0", "isMaker": True},
            {"commission": "0", "time": EPOCH - 1},
        ):
            with self.subTest(change=change):
                partial = self.record_partial()
                self.check_pending([dict(self.first, **change)])
                self.check_pending([self.first])
                (record,) = dashboard_records(self.profile, "MEXC")
                self.assertEqual(record.fills, (partial,))

    def test_later_shorter_history_cannot_erase_two_distinct_trades(self):
        both = [self.first, self.second]
        self.check_pending(both)
        self.check_pending([self.first])
        self.check_pending(both)
        self.detail.update(executedQty="2", cumulativeQuoteQty="1.08")
        self.check_status(both)
        self.assertIsNone(pending(self.profile))
        self.assertIn("1.08 USDT gross, fees 0.002 USDT", history(self.profile))

    def test_one_larger_execution_also_raises_the_known_quantity(self):
        self.check_pending([trade(self.ticket)])
        self.assertEqual(last_report(self.profile, self.ticket).filled, D(2))
        self.check_pending([self.first])

    def test_duplicate_or_invalid_trade_cannot_inflate_the_known_quantity(self):
        for bad in (self.first, dict(self.second, quoteQty="0.55")):
            with self.subTest(row=bad):
                self.check_pending([self.first, bad])
                self.assertEqual(last_report(self.profile, self.ticket).filled, D(1))
        self.check_status([self.first])
        self.assertIsNone(pending(self.profile))
