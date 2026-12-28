"""Session performance against synthetic fills and a disposable journal."""

import unittest
from dataclasses import replace
from decimal import Decimal as D
from decimal import localcontext
from pathlib import Path
from tempfile import TemporaryDirectory

from firomm.execution import (
    Fill,
    OrderFilter,
    Report,
    Ticket,
    new_id,
    order_records,
    reconcile,
    reserve,
)
from firomm.model import EPOCH
from firomm.trade_performance import SessionPerformance, performance
from tests.test_trading import BOOK

START = replace(BOOK, bid=D(".50"), total_firo=D(110))
BID = D(".55")
BUY = Fill("a", EPOCH, D(".50"), D(2), D(1), D(".004"), "FIRO", True)
SECOND = Fill("b", EPOCH, D(".54"), D(2), D("1.08"), D(".002"), "USDT", False)
SELL = Fill("c", EPOCH, D(".58"), D(2), D("1.16"), D(".001"), "USDT", True)


class PerformanceTests(unittest.TestCase):
    def records(self):
        profile = Path(self.enterContext(TemporaryDirectory()))
        for side, fills in (("buy", (BUY, SECOND)), ("sell", (SELL,))):
            ticket = Ticket("MEXC", side, D(".56"), D(6), new_id())
            reserve(profile, ticket, "key")
            report = Report(side, sum(f.qty for f in fills), True, "Canceled")
            reconcile(profile, ticket, report, fills=fills)
        return tuple(order_records(profile, OrderFilter()))

    def test_live_and_receipt_match_only_the_overlap_and_use_actual_prices(self):
        records = self.records()
        session = SessionPerformance()
        with localcontext(prec=2):
            session.add([("buy", BUY), ("buy", SECOND)])
            partial = session.snapshot()
            session.add([("sell", SELL)])
            result = session.snapshot(start=START, bid=BID)
            self.assertEqual(result, performance(iter(records), start=START, bid=BID))
        self.assertEqual((partial.sold, partial.sell_vwap, partial.net), (0, None, None))
        self.assertEqual((result.bought, result.sold, result.matched), (4, 2, 2))
        self.assertEqual((result.makers, result.takers), (2, 1))
        self.assertEqual((result.buy_vwap, result.sell_vwap), (D(".52"), D(".58")))
        self.assertEqual(result.volume, D("3.24"))
        self.assertEqual(result.fees, (("FIRO", D(".004")), ("USDT", D(".003"))))
        # Half the buy fees at their own fill prices, plus the full sale fee.
        self.assertEqual((result.gross, result.net), (D(".12"), D(".117")))
        self.assertEqual((result.firo_change, result.usdt_change), (D("1.996"), D("-.923")))
        self.assertEqual(result.vs_hold, D(".1748"))
        self.assertEqual(result.equity_change, D("5.6748"))  # Includes locked FIRO.

    def test_unmatched_sell_has_cash_proceeds_but_no_matched_profit(self):
        session = SessionPerformance()
        session.add([("sell", SELL)])
        result = session.snapshot(start=START, bid=BID)
        self.assertEqual(
            (result.matched, result.buy_vwap, result.gross, result.net), (0, None, None, None)
        )
        self.assertEqual((result.firo_change, result.usdt_change), (-2, D("1.159")))
        self.assertEqual(result.vs_hold, D(".059"))

    def test_fees_can_turn_a_positive_spread_into_a_loss(self):
        session = SessionPerformance()
        sell = replace(SELL, qty=D(4), price=BID, quote=D("2.2"), fee=D(".004"))
        buy = replace(BUY, price=D(".549"), quote=D("1.098"), fee_asset="USDT", fee=D(".003"))
        session.add([("sell", sell), ("buy", buy)])
        result = session.snapshot()
        self.assertEqual((result.gross, result.net), (D(".002"), D("-.003")))

    def test_incomplete_session_is_not_a_zero_or_partial_receipt(self):
        sell, buy = self.records()
        for changed in (
            replace(sell.order, terminal=False),
            replace(sell.order, filled=None),
            replace(sell.order, gross=None),
            replace(sell.order, venue="NonKYC"),
        ):
            self.assertIsNone(performance([buy, replace(sell, order=changed)]))
        self.assertIsNone(performance([buy, replace(sell, fills=())]))
        canceled = replace(sell.order, filled=D(0), gross=D(0), fees=())
        self.assertEqual(performance([replace(sell, order=canceled, fills=())]), performance([]))
        empty = performance([], start=START, bid=BID)
        self.assertEqual((empty.net, empty.vs_hold, empty.equity_change), (None, 0, D("5.5")))

    def test_unknown_fee_currency_and_unpriced_third_token(self):
        session = SessionPerformance()
        session.add([("buy", replace(BUY, fee_asset="MX")), ("sell", SELL)])
        result = session.snapshot(start=START, bid=BID)
        self.assertEqual(result.fees, (("MX", D(".004")), ("USDT", D(".001"))))
        self.assertEqual((result.gross, result.firo_change), (D(".16"), 0))
        self.assertEqual((result.net, result.equity_change, result.vs_hold), (None, None, None))
        session.add([("buy", replace(SECOND, fee_asset="UNKNOWN"))])
        self.assertIsNone(session.snapshot())

    def test_no_estimated_marks_from_free_balances_or_invalid_prices(self):
        session = SessionPerformance()
        session.add([("buy", BUY)])
        for start, bid in (
            (START, None),
            (START, D("NaN")),
            (None, BID),
            (replace(START, total_firo=None), BID),
            (replace(START, total_usdt=D(0)), BID),
        ):
            result = session.snapshot(start=start, bid=bid)
            self.assertEqual((result.equity_change, result.vs_hold), (None, None))
