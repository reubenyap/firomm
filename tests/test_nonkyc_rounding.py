"""NonKYC keeps eight decimals: its own rounded trade figures verify and are booked, nothing wider."""

import json
import os
import sqlite3
import unittest
from collections import deque
from contextlib import closing
from dataclasses import replace
from decimal import ROUND_DOWN, ROUND_HALF_UP, ROUND_UP
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from firomm import nonkyc_http as api
from firomm import nonkyc_trade as trade
from firomm import trading
from firomm.execution import (
    NONKYC_ROUNDING,
    Fill,
    Ledger,
    OrderFilter,
    Report,
    Ticket,
    TradeBatch,
    TradingError,
    _journal,
    dashboard_records,
    history,
    new_id,
    order_records,
    outstanding,
    pending,
    reconcile,
    reserve,
)
from firomm.live_limits import DAY_MS, _activity, assess
from firomm.model import EPOCH, TRADING_VENUES
from firomm.vault import Entry
from tests import borrow
from tests import test_mexc_trade as mexc
from tests.test_trading import BOOK, LIMITS, MANUAL

TIME = {"serverTime": EPOCH}
DAY = EPOCH // DAY_MS
EIGHT = D("0.00000001")
TAKER, MAKER = D("0.002"), D("0.0015")  # 0.2% and 0.15%, NonKYC's published rates.
ROUNDINGS = (ROUND_DOWN, ROUND_HALF_UP, ROUND_UP)
# A price with a fifth decimal times a quantity with a fourth has nine decimals.
BUY = ("buy", "0.54321", "1.2345")  # 0.670592745
SELL = ("sell", "0.56789", "2.3457")  # 1.332099573


def exchange_trade(ticket, number, price, qty, *, rounding, net_first, maker=False):
    """One trade as an exchange that keeps eight decimals reports it.

    It computes the gross and the fee exactly. Then it either rounds the exact total paid or
    received (net_first), or rounds the gross and the fee and adds or subtracts those.
    """
    buy = ticket.side == "buy"
    gross = D(price) * D(qty)
    fee = gross * (MAKER if maker else TAKER)
    shown_fee = fee.quantize(EIGHT, rounding=rounding)
    if net_first:
        total = (gross + fee if buy else gross - fee).quantize(EIGHT, rounding=rounding)
    else:
        shown_gross = gross.quantize(EIGHT, rounding=rounding)
        total = shown_gross + shown_fee if buy else shown_gross - shown_fee
    other = "sell" if buy else "buy"
    return {
        "id": f"trade-{number:02}",
        "side": ticket.side,
        "triggeredBy": other if maker else ticket.side,  # The side that took liquidity.
        "price": price,
        "quantity": qty,
        "fee": str(shown_fee),
        "totalWithFee": str(total),
        "alternateFeeAsset": None,
        "alternateFee": None,
        "createdAt": EPOCH,
    }


def booked(ticket, row):
    """The gross the exchange's own figures imply: what was paid or received, before the fee."""
    net, fee = D(row["totalWithFee"]), D(row["fee"])
    return net - fee if ticket.side == "buy" else net + fee


def implying(ticket, price, qty, gross):
    """A trade whose fee and total leave exactly this gross, however far from the product."""
    fee = (D(price) * D(qty) * TAKER).quantize(EIGHT, rounding=ROUND_DOWN)
    row = exchange_trade(ticket, 1, price, qty, rounding=ROUND_DOWN, net_first=True)
    total = gross + fee if ticket.side == "buy" else gross - fee
    return dict(row, fee=str(fee), totalWithFee=str(total))


def listed(ticket, trades, *, filled=None):
    """NonKYC's order with its trades. Closed, unless a smaller fill is given for an open one."""
    done = sum((D(t["quantity"]) for t in trades), D(0)) if filled is None else filled
    status = "Partly Filled" if filled is not None else "Filled" if done == ticket.qty else "Cancelled"
    return {
        "id": "exchange-id",
        "userProvidedId": ticket.client_id,
        "market": {"symbol": "FIRO/USDT", "id": "firo-market"},
        "side": ticket.side,
        "type": "limit",
        "price": str(ticket.price),
        "quantity": str(ticket.qty),
        "executedQuantity": str(done),
        "remainQuantity": str(ticket.qty - done),
        "status": status,
        "isActive": filled is not None,
        "trades": trades,
    }


class RoundingTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry(os.urandom(24).hex(), os.urandom(32).hex())
        for name, value in (("_recent", deque()), ("_last_nonce", 0), ("_retry_at", 0)):
            self.enterContext(patch.object(api, name, value))
        self.enterContext(patch.object(trade, "_ms", return_value=20_000))
        self.conn = self.enterContext(patch.object(api, "_open")).return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status, self.response.length = 200, 0
        self.enterContext(patch.object(trading, "_pause"))
        for name in ("socket", "getaddrinfo"):
            self.enterContext(patch("socket." + name, side_effect=AssertionError("no network")))

    def replies(self, *rows):
        api._recent.clear()
        self.conn.request.reset_mock()
        self.response.read.side_effect = [json.dumps(row).encode() for row in rows]

    def closed(self, side, price, qty, *, filled=None):
        """An order NonKYC reported closed, as the journal holds it before its trades are read."""
        ticket = Ticket("NonKYC", side, D(price), D(qty), new_id())
        reserve(self.profile, ticket, self.entry.key)
        filled = ticket.qty if filled is None else D(filled)
        status = "Filled" if filled == ticket.qty else "Cancelled"
        reconcile(self.profile, ticket, Report("exchange-id", filled, True, status))
        return ticket

    def check_status(self, ticket, rows):
        """Check status on the real client: one clock read and the order with its trades."""
        self.replies(TIME, listed(ticket, rows))
        trading.resolve(self.profile, self.entry, "NonKYC", cancel=False)
        self.assertEqual(
            [call.args for call in self.conn.request.call_args_list],
            [("GET", "/api/v2/time"), ("GET", "/api/v2/getorderwithtrades/" + ticket.client_id)],
        )

    def refused(self, ticket, rows):
        with self.assertRaisesRegex(TradingError, "Unresolved NonKYC fills"):
            self.check_status(ticket, rows)
        self.assertEqual(outstanding(self.profile), (ticket,))
        (record,) = dashboard_records(self.profile, "NonKYC")
        self.assertEqual((record.order.status, record.fills), ("Awaiting fills", ()))

    def stored(self):
        with closing(sqlite3.connect(self.profile / "real-orders.sqlite")) as db:
            return db.execute("SELECT trade_id, quote, fee FROM nonkyc_fills ORDER BY seq").fetchall()

    def activity(self):
        """The day's change in FIRO and USDT and its turnover, as the daily limits count them."""
        with _journal(self.profile) as db:
            return _activity(db, Ledger("NonKYC"), DAY, 0)

    def test_exact_figures_verify_and_are_stored_as_before(self):
        for side, price, qty, fee, total, gross in (
            ("buy", "0.54", "1", "0.00108", "0.54108", "0.54"),
            ("sell", "0.56", "3", "0.00336", "1.67664", "1.68"),
            # An exchange that reported all nine decimals would still match to the last digit.
            ("buy", "0.54321", "1.2345", "0.00134118549", "0.67193393049", "0.670592745"),
            ("sell", "0.56789", "2.3457", "0.002664199146", "1.329435373854", "1.332099573"),
        ):
            with self.subTest(side=side, price=price), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                ticket = self.closed(side, price, qty)
                row = exchange_trade(ticket, 1, price, qty, rounding=ROUND_DOWN, net_first=True)
                row.update(fee=fee, totalWithFee=total)
                self.check_status(ticket, [row])
                self.assertFalse(outstanding(self.profile))
                (record,) = dashboard_records(self.profile, "NonKYC")
                expected = Fill("trade-01", EPOCH, D(price), D(qty), D(gross), D(fee), "USDT", False)
                self.assertEqual(record.fills, (expected,))
                # The very text an exact trade was stored with before: price times quantity.
                self.assertEqual(self.stored(), [("trade-01", str(D(price) * D(qty)), fee)])

    def test_figures_rounded_to_eight_decimals_verify_and_the_exchanges_own_are_booked(self):
        for side, price, qty in (BUY, SELL):
            for rounding in ROUNDINGS:
                for net_first in (False, True):
                    for maker in (False, True):
                        with (
                            self.subTest(
                                side=side, rounding=rounding, net_first=net_first, maker=maker
                            ),
                            TemporaryDirectory() as folder,
                        ):
                            self.profile = Path(folder)
                            self.check_rounded(side, price, qty, rounding, net_first, maker)

    def check_rounded(self, side, price, qty, rounding, net_first, maker):
        buy = side == "buy"
        assess(self.profile, LIMITS, BOOK, (), TAKER, venue="NonKYC", commit=True)
        ticket = self.closed(side, price, qty)
        row = exchange_trade(ticket, 1, price, qty, rounding=rounding, net_first=net_first, maker=maker)
        product = D(price) * D(qty)
        net, fee, gross = D(row["totalWithFee"]), D(row["fee"]), booked(ticket, row)
        # The product really has a ninth decimal, so no eight-decimal figure can equal it.
        self.assertEqual(product.as_tuple().exponent, -9)
        self.assertNotEqual(gross, product)
        self.assertLess(abs(gross - product), NONKYC_ROUNDING)
        if not net_first:
            self.assertEqual(gross, product.quantize(EIGHT, rounding=rounding))

        self.check_status(ticket, [row])
        self.assertIsNone(pending(self.profile))
        (record,) = order_records(self.profile, OrderFilter("NonKYC"))
        expected = Fill("trade-01", EPOCH, D(price), D(qty), gross, fee, "USDT", maker)
        self.assertEqual(record.fills, (expected,))
        self.assertEqual((record.order.gross, record.order.fees), (gross, (("USDT", fee),)))
        self.assertEqual(self.stored(), [("trade-01", str(gross), str(fee))])

        # The day's cash change is what the exchange itself paid or received, to the last digit.
        sign = 1 if buy else -1
        self.assertEqual(self.activity(), (sign * D(qty), -sign * net, D(qty) * ticket.price))
        settled = replace(
            BOOK,
            total_firo=100 + sign * D(qty),
            firo=min(D(100), 100 + sign * D(qty)),
            total_usdt=100 - sign * net,
            usdt=min(D(100), 100 - sign * net),
        )
        exposure = assess(self.profile, LIMITS, settled, (), TAKER, venue="NonKYC")
        self.assertEqual((exposure.firo, exposure.usdt), (settled.total_firo, settled.total_usdt))
        # With price times quantity booked instead, the same balances would not reconcile.
        for off in (EIGHT, -EIGHT):
            shifted = replace(settled, total_usdt=settled.total_usdt + off, usdt=D(90))
            with self.assertRaisesRegex(TradingError, "balances differ from recorded fills"):
                assess(self.profile, LIMITS, shifted, (), TAKER, venue="NonKYC")

    def test_several_rounded_trades_of_one_order_add_up_to_the_exchanges_totals(self):
        for side, trades in (
            ("buy", (("0.54321", "0.6173", False), ("0.54317", "0.6172", True))),
            ("sell", (("0.56793", "1.1729", True), ("0.56789", "1.1728", False))),
        ):
            for rounding in ROUNDINGS:
                for net_first in (False, True):
                    with (
                        self.subTest(side=side, rounding=rounding, net_first=net_first),
                        TemporaryDirectory() as folder,
                    ):
                        self.profile = Path(folder)
                        limit = trades[0][0] if side == "buy" else trades[1][0]
                        qty = sum(D(q) for _, q, _ in trades)
                        ticket = self.closed(side, limit, str(qty))
                        rows = [
                            exchange_trade(
                                ticket, i, price, size, rounding=rounding, net_first=net_first, maker=m
                            )
                            for i, (price, size, m) in enumerate(trades, 1)
                        ]
                        self.check_status(ticket, rows)
                        self.assertIsNone(pending(self.profile))
                        (record,) = dashboard_records(self.profile, "NonKYC")
                        gross = sum(booked(ticket, row) for row in rows)
                        fees = sum(D(row["fee"]) for row in rows)
                        net = sum(D(row["totalWithFee"]) for row in rows)
                        self.assertEqual(
                            [f.quote for f in record.fills], [booked(ticket, r) for r in rows]
                        )
                        self.assertEqual([f.maker for f in record.fills], [m for _, _, m in trades])
                        self.assertEqual(
                            (record.order.gross, record.order.fees), (gross, (("USDT", fees),))
                        )
                        sign = 1 if side == "buy" else -1
                        base, cash, _ = self.activity()
                        self.assertEqual((base, cash), (sign * qty, -sign * net))
                        self.assertIn("2 fills, average ", history(self.profile))
                        self.assertIn(
                            f"{gross:f} USDT gross, fees {fees:f} USDT", history(self.profile)
                        )

    def test_difference_of_two_units_of_the_eighth_decimal_or_more_is_refused(self):
        for side, price, qty in (BUY, SELL):
            product = D(price) * D(qty)
            with self.subTest(side=side), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                ticket = self.closed(side, price, qty)
                for off in ("0.00000002", "0.000000020000001", "0.00000003", "0.000001", "0.01"):
                    for gross in (product + D(off), product - D(off)):
                        with self.subTest(off=off, gross=gross):
                            self.refused(ticket, [implying(ticket, price, qty, gross)])
                # The bound is strict: the order is still unresolved, and settles just inside it.
                inside = product + D("0.000000019999999")
                self.check_status(ticket, [implying(ticket, price, qty, inside)])
                self.assertIsNone(pending(self.profile))
                self.assertEqual(self.stored()[0][1], str(inside))
            for off in ("0.00000001", "-0.00000001", "0.000000019", "-0.000000019999999"):
                with self.subTest(side=side, inside=off), TemporaryDirectory() as folder:
                    self.profile = Path(folder)
                    ticket = self.closed(side, price, qty)
                    row = implying(ticket, price, qty, product + D(off))
                    self.check_status(ticket, [row])
                    self.assertIsNone(pending(self.profile))
                    self.assertEqual(self.stored(), [("trade-01", str(product + D(off)), row["fee"])])

    def test_bound_is_strict_in_the_client_and_again_in_the_journal(self):
        # Two checks stand behind each other. Each one alone refuses exactly two units.
        client = trade.Client(self.entry, Event())
        for side, price, qty in (BUY, SELL):
            product = D(price) * D(qty)
            ticket = Ticket("NonKYC", side, D(price), D(qty), new_id())
            report = Report("exchange-id", ticket.qty, True, "Filled")
            for off, accepted in (
                ("0.00000002", False),
                ("-0.00000002", False),
                ("0.000000019999999", True),
                ("-0.000000019999999", True),
                ("0", True),
            ):
                with self.subTest(side=side, off=off):
                    row = implying(ticket, price, qty, product + D(off))
                    fill = Fill(
                        "trade-01",
                        EPOCH,
                        D(price),
                        D(qty),
                        product + D(off),
                        D(row["fee"]),
                        "USDT",
                        False,
                    )
                    if accepted:
                        self.assertEqual(client._trade(ticket, report, row), fill)
                    else:
                        with self.assertRaises(ValueError):
                            client._trade(ticket, report, row)
                    batch = TradeBatch(None, ticket)
                    batch.collect([fill], lambda found: found, limit=10, server_ms=EPOCH)
                    self.assertEqual(batch.verified(report), (fill,) if accepted else None)

    def test_fee_and_total_that_disagree_by_more_than_rounding_are_refused(self):
        # The fee is taken as reported. Whatever it is, the gross it leaves must fit the product.
        side, price, qty = BUY
        product = D(price) * D(qty)
        ticket = self.closed(side, price, qty)
        shown = exchange_trade(ticket, 1, price, qty, rounding=ROUND_DOWN, net_first=False)
        self.assertEqual((shown["fee"], shown["totalWithFee"]), ("0.00134118", "0.67193392"))
        for change in (
            {"fee": "0.00134115"},  # Three units less fee in the same total.
            {"fee": "0.00134121"},
            {"fee": "0"},
            {"totalWithFee": str(product)},  # A total without the fee.
            {"totalWithFee": str(product - D(shown["fee"]))},  # The fee taken off a buy.
            {"totalWithFee": "0"},
            {"totalWithFee": "-0.67193392"},
            {"totalWithFee": None},
            {"fee": "NaN"},
            {"fee": None},
        ):
            with self.subTest(change=change):
                self.refused(ticket, [dict(shown, **change)])
        self.check_status(ticket, [shown])
        self.assertIsNone(pending(self.profile))

    def test_stored_fill_reads_back_and_imports_again_identically(self):
        for side, first, second in (
            ("buy", ("0.54321", "0.6173"), ("0.54317", "0.6172")),
            ("sell", ("0.56793", "1.1729"), ("0.56789", "1.1728")),
        ):
            with self.subTest(side=side), TemporaryDirectory() as folder:
                self.profile = Path(folder)
                limit = first[0] if side == "buy" else second[0]
                qty = D(first[1]) + D(second[1])
                ticket = Ticket("NonKYC", side, D(limit), qty, new_id())
                reserve(self.profile, ticket, self.entry.key)
                one = exchange_trade(ticket, 1, *first, rounding=ROUND_DOWN, net_first=True)
                two = exchange_trade(ticket, 2, *second, rounding=ROUND_UP, net_first=False)
                # The first trade settles while the order still rests, as in a session.
                resting = Report("exchange-id", D(first[1]), False, "Partly Filled")
                reconcile(self.profile, ticket, resting)
                client = trade.Client(self.entry, Event(), self.profile)
                for _ in range(2):  # Reading and importing it again changes nothing.
                    self.replies(TIME, listed(ticket, [one], filled=D(first[1])))
                    fills = client.fills(ticket, resting)
                    reconcile(self.profile, ticket, resting, fills=fills)
                    self.assertEqual(
                        self.stored(), [("trade-01", str(booked(ticket, one)), one["fee"])]
                    )
                # Both readers of the journal accept the stored figure and return the same fill.
                (record,) = order_records(self.profile, OrderFilter("NonKYC"))
                self.assertEqual(record.fills, fills)
                self.assertEqual(dashboard_records(self.profile, "NonKYC")[0].fills, fills)
                self.assertEqual(fills[0].quote, booked(ticket, one))
                # The order closes. Its full list repeats the stored trade and adds the second.
                reconcile(self.profile, ticket, Report("exchange-id", qty, True, "Filled"))
                self.check_status(ticket, [one, two])
                self.assertIsNone(pending(self.profile))
                self.assertEqual(
                    self.stored(),
                    [
                        ("trade-01", str(booked(ticket, one)), one["fee"]),
                        ("trade-02", str(booked(ticket, two)), two["fee"]),
                    ],
                )
                (record,) = order_records(self.profile, OrderFilter("NonKYC"))
                self.assertEqual(record.order.gross, booked(ticket, one) + booked(ticket, two))

    def test_recorded_trade_reported_with_another_rounding_later_is_refused(self):
        side, price, qty = BUY
        half = str(D(qty) / 3)  # 0.4115
        ticket = Ticket("NonKYC", side, D(price), D(qty), new_id())
        reserve(self.profile, ticket, self.entry.key)
        resting = Report("exchange-id", D(half), False, "Partly Filled")
        reconcile(self.profile, ticket, resting)
        one = exchange_trade(ticket, 1, price, half, rounding=ROUND_DOWN, net_first=False)
        self.replies(TIME, listed(ticket, [one], filled=D(half)))
        client = trade.Client(self.entry, Event(), self.profile)
        reconcile(self.profile, ticket, resting, fills=client.fills(ticket, resting))
        before = self.stored()
        # Inside the bound on its own, but not the figure this trade was booked with.
        changed = dict(one, totalWithFee=str(D(one["totalWithFee"]) + EIGHT))
        self.assertLess(abs(booked(ticket, changed) - D(price) * D(half)), NONKYC_ROUNDING)
        self.replies(TIME, listed(ticket, [changed], filled=D(half)))
        with self.assertRaisesRegex(api.NonKycError, "trades do not match"):
            client.fills(ticket, resting)
        self.assertEqual(self.stored(), before)
        self.assertEqual(outstanding(self.profile), (ticket,))

    def test_stored_figure_outside_the_bound_is_rejected_on_every_read(self):
        side, price, qty = BUY
        ticket = self.closed(side, price, qty)
        row = exchange_trade(ticket, 1, price, qty, rounding=ROUND_DOWN, net_first=False)
        self.check_status(ticket, [row])
        product = D(price) * D(qty)
        path = self.profile / "real-orders.sqlite"
        for quote, valid in (
            (product, True),
            (product + D("0.000000019"), True),
            (product - D("0.000000019"), True),
            (product + D("0.00000002"), False),
            (product - D("0.00000002"), False),
            (product + D("0.0001"), False),
        ):
            with self.subTest(quote=quote):
                with closing(sqlite3.connect(path)) as db, db:
                    db.execute("UPDATE nonkyc_fills SET quote=?", (str(quote),))
                    db.execute("UPDATE orders SET quote=?", (str(quote),))
                if valid:
                    (record,) = order_records(self.profile, OrderFilter("NonKYC"))
                    self.assertEqual(record.order.gross, quote)
                    self.assertNotIn("Inconsistent", history(self.profile))
                    self.activity()
                else:
                    with self.assertRaisesRegex(TradingError, "Invalid NonKYC execution"):
                        list(order_records(self.profile, OrderFilter("NonKYC")))
                    self.assertIn("Inconsistent fill history", history(self.profile))
                    with self.assertRaisesRegex(TradingError, "Invalid NonKYC execution"):
                        self.activity()

    def test_other_exchanges_stay_exact_to_the_last_digit(self):
        product = D("0.54321") * D("1.2345")
        for venue in TRADING_VENUES:
            for off in (EIGHT, -EIGHT, D("0.000000001"), D(0)):
                with self.subTest(venue=venue, off=off), TemporaryDirectory() as folder:
                    profile = Path(folder)
                    ticket = Ticket(venue, "buy", D("0.54321"), D("1.2345"), new_id())
                    reserve(profile, ticket, self.entry.key)
                    # Biconomy's order report carries a cumulative fee, here none.
                    fee = D(0) if venue == "Biconomy" else None
                    report = Report("ex1", ticket.qty, True, "Filled", None, fee)
                    reconcile(profile, ticket, report)
                    fill = Fill(
                        "t1", EPOCH, ticket.price, ticket.qty, product + off, D(0), "USDT", True
                    )
                    accepted = venue == "NonKYC" or not off
                    # The way every exchange client hands its trades to the journal.
                    batch = TradeBatch(profile, ticket)
                    batch.collect([fill], lambda row: row, limit=10, server_ms=EPOCH)
                    self.assertEqual(batch.verified(report), (fill,) if accepted else None)
                    if accepted:
                        reconcile(profile, ticket, report, fills=(fill,))
                        self.assertIsNone(pending(profile))
                        (record,) = order_records(profile, OrderFilter(venue))
                        self.assertEqual(record.fills, (fill,))
                        continue
                    with self.assertRaisesRegex(TradingError, f"Invalid {venue} execution"):
                        reconcile(profile, ticket, report, fills=(fill,))
                    self.assertEqual(pending(profile), ticket)
                    # A figure already in the journal is held to the same rule when it is read.
                    exact = replace(fill, quote=product)
                    reconcile(profile, ticket, report, fills=(exact,))
                    with closing(sqlite3.connect(profile / "real-orders.sqlite")) as db, db:
                        db.execute(f"UPDATE {venue.lower()}_fills SET quote=?", (str(product + off),))
                    with self.assertRaisesRegex(TradingError, f"Invalid {venue} execution"):
                        list(order_records(profile, OrderFilter(venue)))

    def test_mexc_client_still_refuses_a_total_that_is_off_by_one_unit(self):
        harness = borrow(self, mexc.TradingTests)
        report = Report("MEXC123", D(2), True, "PARTIALLY_CANCELED")
        for quote in ("1.08000001", "1.07999999"):
            with self.subTest(quote=quote):
                mexc.api._recent.clear()
                harness.data["myTrades"] = [mexc.trade(quoteQty=quote)]
                with self.assertRaises(mexc.MexcError):
                    harness.client.fills(mexc.BUY, report)
        mexc.api._recent.clear()
        harness.data["myTrades"] = [mexc.trade()]
        self.assertEqual(harness.client.fills(mexc.BUY, report)[0].quote, D("1.08"))

    def test_the_fee_ceiling_allows_for_the_rounding_of_a_recorded_trade(self):
        plan = replace(MANUAL, venue="NonKYC")  # A fee ceiling of 0.2%, NonKYC's taker rate.
        stop = "more than the confirmed fee ceiling"
        for side, price, qty in (BUY, SELL):
            for rounding in ROUNDINGS:
                for net_first in (False, True):
                    with (
                        self.subTest(side=side, rounding=rounding, net_first=net_first),
                        TemporaryDirectory() as folder,
                    ):
                        self.profile = Path(folder)
                        ticket = self.closed(side, price, qty)
                        row = exchange_trade(
                            ticket, 1, price, qty, rounding=rounding, net_first=net_first
                        )
                        self.check_status(ticket, [row])
                        fills = dashboard_records(self.profile, "NonKYC")[0].fills
                        # However NonKYC rounds its eight decimals, the recorded fee is
                        # within a ceiling that equals the fee rate.
                        plan.check_fees(fills)
                        # The same figures on another exchange are held to the exact ceiling.
                        exact = D(price) * D(qty) * TAKER
                        for venue in ("MEXC", "Biconomy"):
                            strict = replace(plan, venue=venue)
                            if fills[0].fee > exact:
                                with self.assertRaisesRegex(TradingError, stop):
                                    strict.check_fees(fills)
                            else:
                                strict.check_fees(fills)
        # A fee two units above the rounded-up fee is a higher fee, not rounding.
        side, price, qty = BUY
        with TemporaryDirectory() as folder:
            self.profile = Path(folder)
            ticket = self.closed(side, price, qty)
            row = exchange_trade(ticket, 1, price, qty, rounding=ROUND_UP, net_first=False)
            more = dict(
                row,
                fee=str(D(row["fee"]) + 2 * EIGHT),
                totalWithFee=str(D(row["totalWithFee"]) + 2 * EIGHT),
            )
            self.check_status(ticket, [more])
            fills = dashboard_records(self.profile, "NonKYC")[0].fills
            self.assertEqual(fills[0].fee, D(row["fee"]) + 2 * EIGHT)
            with self.assertRaisesRegex(TradingError, stop):
                plan.check_fees(fills)
