"""MEXC order and trade snapshots that disagree during recovery."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from firomm import trading
from firomm.execution import Report, TradingError, history, last_report, pending, reconcile, reserve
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
