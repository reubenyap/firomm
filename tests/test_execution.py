"""Local order limits, crash persistence and dispatch boundaries. No exchange access."""

import os
import sqlite3
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

from firomm.execution import (
    Report,
    Ticket,
    TradingError,
    history,
    new_id,
    outside_book,
    outstanding,
    pending,
    reconcile,
    reserve,
    validate_ticket,
    verify_closed,
)
from firomm.mexc_http import MexcError
from firomm.model import Book
from firomm.reads import order_json
from firomm.trading import preview
from tests.test_trading import BOOK, MANUAL, RANGE, fills


class PolicyTests(unittest.TestCase):
    def setUp(self):
        self.filled = dict.fromkeys(("buy", "sell"), D(0))

    def test_explicit_valid_limits_required(self):
        for bad in ("0", "-1", "NaN", "Infinity", "1e-25", "1e18"):
            for key in ("total", "clip", "fee_pct", "lower", "width", "participation"):
                with self.subTest(bad=bad, key=key), self.assertRaises(TradingError):
                    replace(RANGE, **{key: D(bad)})
        for invalid in (
            {"venue": "Biconomy"},
            {"mode": "Observe"},
            {"minutes": 0},
            {"minutes": 1441},
            {"fee_pct": D(2)},
            {"participation": D(11)},
            {"width": D(20)},
            {"lower": RANGE.upper},
            {"clip": D(7)},
        ):
            with self.subTest(invalid=invalid), self.assertRaises(TradingError):
                replace(RANGE, **invalid)

    def test_preview_and_gate_enforce_live_rules_and_coverage(self):
        for plan, book in (
            (MANUAL, replace(BOOK, fee=D(".003"))),
            (MANUAL, replace(BOOK, usdt=D("2.8"))),
            (RANGE, replace(BOOK, firo=D(5))),
            (RANGE, replace(BOOK, usdt=D("3.60"))),
            (RANGE, replace(BOOK, ask_qty=D("0.3"))),
            (replace(RANGE, clip=D("3.001")), BOOK),
            (replace(MANUAL, limit=D(".50001")), BOOK),
            (replace(MANUAL, total=D("0.01")), BOOK),
            (replace(RANGE, lower=D(".5498")), BOOK),
            (replace(RANGE, upper=D(".53")), BOOK),
        ):
            with self.subTest(plan=plan, book=book), self.assertRaises(TradingError):
                preview(plan, book)
        self.assertIn("2.8056", preview(MANUAL, BOOK))
        for plan in (MANUAL, RANGE):
            for ticket in plan.quotes(BOOK, self.filled, 0):
                for field, value in (("price", D(".55551")), ("qty", D(".101"))):
                    with self.assertRaises(TradingError):
                        validate_ticket(replace(ticket, **{field: value}), BOOK)
        (ticket,) = MANUAL.quotes(BOOK, self.filled, 0)
        with self.assertRaises(TradingError):
            validate_ticket(replace(ticket, maker=True), BOOK)

    def test_paced_price_and_depth_limits_and_dust(self):
        schedule = replace(RANGE, mode="Buyback", limit=D(".5300"))
        self.assertIn("Waiting", preview(schedule, BOOK))
        for mode, price, side in (("Buyback", ".53", "buy"), ("Liquidation", ".59", "sell")):
            for venue in ("MEXC", "NonKYC"):
                plan = replace(schedule, mode=mode, limit=D(price), venue=venue)
                book = replace(BOOK, bid_qty=D("29.17"), ask_qty=D("29.17"))
                (t,) = plan.quotes(book, self.filled, 90)
                self.assertEqual(
                    (t.side, t.price, t.qty, t.maker), (side, D(price), D("2.91"), venue == "MEXC")
                )
                self.assertFalse(plan.quotes(book, {"buy": D(5), "sell": D(5)}, 90))
        buy, sell = RANGE.quotes(BOOK, self.filled, 0)
        self.assertEqual((buy.price, sell.price), (D(".5445"), D(".5555")))
        self.assertEqual((buy.qty, sell.qty), (4, 4))
        with self.assertRaises(TradingError):
            RANGE.check_order(sell, replace(BOOK, bid=D(".56"), ask=D(".57")))

    def test_own_quotes_cannot_mask_a_range_break(self):
        bid, ask = quotes = RANGE.quotes(BOOK, self.filled, 0)
        book = Book(
            RANGE.venue,
            ((bid.price, bid.qty), (D(".4"), D(3))),
            ((ask.price, ask.qty), (D(".56"), D(3))),
            1,
        )
        self.assertEqual(book.mid, D(".55"))
        self.assertLess(outside_book(book, quotes).mid, RANGE.lower)
        shared = replace(book, bids=((bid.price, bid.qty + 1),))
        self.assertEqual(outside_book(shared, quotes).bids, ((bid.price, 1),))
        with self.assertRaisesRegex(TradingError, "external prices"):
            outside_book(replace(book, bids=book.bids[:1]), quotes)

    def test_shared_level_must_fit_range_with_or_without_our_remaining_size(self):
        bid, ask = RANGE.quotes(BOOK, self.filled, 0)
        book = Book(
            RANGE.venue,
            ((bid.price, bid.qty), (D(".50"), D(10))),
            ((ask.price, ask.qty), (D(".60"), D(10))),
            1,
        )
        # A partial fill can leave an unknown amount of external size at our price.
        # Both raw and fully stripped midpoints are .55, yet either side alone
        # can move the true midpoint outside .54 to .56.
        self.assertEqual(book.mid, outside_book(book, (bid, ask)).mid)
        for bounds in ((D(".54"), D(".60")), (D(".50"), D(".56"))):
            with self.assertRaisesRegex(TradingError, "Range"):
                outside_book(book, (bid, ask), bounds)
        self.assertEqual(outside_book(book, (bid, ask), (RANGE.lower, RANGE.upper)).mid, D(".55"))

    def test_non_order_routes_fail_before_connect(self):
        op = Mock()
        for path, method in (
            ("/api/v3/openOrders", "DELETE"),
            ("/api/v3/order/test", "POST"),
            ("/api/v2/createorder", "POST"),
            ("/api/v3/order", "PUT"),
        ):
            with self.assertRaises(MexcError):
                order_json(
                    op, path, {}, method=method, error=MexcError, defer_reads=None, account_time=None
                )
        op.assert_not_called()


class RecoveryTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.key = os.urandom(24).hex()
        self.bid = Ticket("MEXC", "buy", D(".54"), D(10), new_id(), True)
        self.ask = Ticket("MEXC", "sell", D(".56"), D(10), new_id(), True)
        self.report = Report("venue1", D("1.5"), False, "PARTIALLY_FILLED")

    def test_persist_then_only_increasing_matching_reports(self):
        self.assertIsNone(pending(self.profile))
        reserve(self.profile, self.bid, self.key)
        self.assertIn("Unknown", history(self.profile))
        self.assertEqual(pending(self.profile), self.bid)
        with self.assertRaises(TradingError):
            outstanding(self.profile, "other")
        with self.assertRaises(TradingError):
            reserve(self.profile, self.ask, self.key, self.bid)
        reconcile(self.profile, self.bid, self.report)
        for invalid in (
            {"filled": D(0)},
            {"filled": D("NaN")},
            {"order_id": "other"},
            {"filled": D(11)},
            {"terminal": "false"},
            {"status": "<b>"},
        ):
            with self.assertRaises(TradingError):
                reconcile(self.profile, self.bid, replace(self.report, **invalid))
        self.assertEqual(pending(self.profile), self.bid)
        for bad in (replace(self.ask, price=self.bid.price), replace(self.bid, client_id=new_id())):
            with self.assertRaises(TradingError):
                reserve(self.profile, bad, self.key, self.bid)
        reserve(self.profile, self.ask, self.key, self.bid)
        self.assertEqual(outstanding(self.profile, self.key), (self.bid, self.ask))
        with self.assertRaises(TradingError):
            reserve(self.profile, replace(self.ask, client_id=new_id()), self.key, self.bid)
        for t, oid in ((self.bid, "venue1"), (self.ask, "venue2")):
            result = Report(oid, D("2.2"), True, "CANCELED")
            reconcile(self.profile, t, result, fills=fills(t, result))
        self.assertIsNone(pending(self.profile))
        self.assertEqual(history(self.profile).count("filled 2.2"), 2)
        with self.assertRaises(TradingError):
            reserve(self.profile, self.ask, self.key)
        path = self.profile / "real-orders.sqlite"
        self.assertNotIn(self.key.encode(), path.read_bytes())
        if os.name == "posix":
            self.assertEqual(path.stat().st_mode & 0o077, 0)

    def test_missing_quote_after_more_fills_keeps_strict_lower_bound(self):
        reserve(self.profile, self.bid, self.key)
        reconcile(self.profile, self.bid, replace(self.report, quote=D(".81")))
        larger = replace(self.report, filled=D(2))
        for _ in range(2):
            reconcile(self.profile, self.bid, larger)
        for quote in (D(".80"), D(".81")):
            with self.subTest(quote=quote), self.assertRaisesRegex(TradingError, "increase"):
                reconcile(self.profile, self.bid, replace(larger, quote=quote))

        final = replace(larger, terminal=True, status="CANCELED")
        reconcile(self.profile, self.bid, final)
        (fill,) = fills(self.bid, final)
        cheaper = replace(fill, price=D(".40"), quote=D(".80"))
        with self.assertRaisesRegex(TradingError, "increase"):
            reconcile(self.profile, self.bid, final, fills=(cheaper,))
        self.assertEqual(pending(self.profile), self.bid)
        self.assertNotIn("gross", history(self.profile))
        reconcile(self.profile, self.bid, final, fills=(fill,))
        self.assertIsNone(pending(self.profile))

    def test_trade_snapshot_supplies_missing_order_quote(self):
        reserve(self.profile, self.bid, self.key)
        trades = fills(self.bid, self.report)
        reconcile(self.profile, self.bid, self.report, fills=trades)
        with self.assertRaisesRegex(TradingError, "quote totals"):
            reconcile(self.profile, self.bid, replace(self.report, quote=D(".80")))
        reconcile(self.profile, self.bid, replace(self.report, quote=D(".81")))

    def test_missing_first_leg_and_corrupt_terminal_flags_block_new_reservations(self):
        with self.assertRaises(TradingError):
            reserve(self.profile, self.ask, self.key, self.bid)
        reserve(self.profile, self.bid, self.key)
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db:
            for flag in (None, 2):
                with db:
                    db.execute("UPDATE orders SET terminal=?", (flag,))
                with self.assertRaises(TradingError):
                    outstanding(self.profile)
                with self.assertRaises(TradingError):
                    reserve(self.profile, self.ask, self.key)
                with self.assertRaises(TradingError):
                    reconcile(self.profile, self.bid, self.report)

    def test_manual_closure_and_corrupt_profile_fail_closed(self):
        reserve(self.profile, self.bid, self.key)
        confirmation = "CLOSED " + self.bid.client_id
        for key, phrase in ((self.key, "CLOSED"), ("wrong", confirmation)):
            with self.assertRaises(TradingError):
                verify_closed(self.profile, key, self.bid, phrase)
        self.assertEqual(pending(self.profile), self.bid)
        with self.assertRaisesRegex(TradingError, "server time"):
            verify_closed(self.profile, self.key, self.bid, confirmation)
        self.assertEqual(pending(self.profile), self.bid)
        verify_closed(self.profile, self.key, self.bid, confirmation, server_ms=BOOK.server_ms)
        self.assertIsNone(pending(self.profile))
        self.assertIn("Operator verified closed", history(self.profile))
        (self.profile / "real-orders.sqlite").write_bytes(b"damaged")
        with self.assertRaises(TradingError):
            pending(self.profile)
        with patch("firomm.execution._connect", side_effect=OSError("private path")):
            with self.assertRaisesRegex(TradingError, "journal") as ctx:
                reserve(self.profile, self.bid, self.key)
            self.assertNotIn("private path", str(ctx.exception))
