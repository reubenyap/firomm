"""Use a fake Biconomy V3 server. Never make requests to an exchange."""

import hmac
import json
import os
import unittest
from dataclasses import replace
from decimal import Decimal as D
from pathlib import Path
from tempfile import TemporaryDirectory
from threading import Event
from unittest.mock import patch

from firomm import biconomy_trade as trade
from firomm import live_limits, trading
from firomm.biconomy_trade import BiconomyError
from firomm.execution import (
    DAY_MS,
    BookRejected,
    Fill,
    MissingOrders,
    Report,
    Ticket,
    TradingError,
    confirm_fee,
    history,
    last_report,
    mark_unsent,
    outstanding,
    pending_fee,
    reconcile,
    recovery_rows,
    reserve,
)
from firomm.model import EPOCH, Rules
from firomm.vault import Entry
from firomm.venues import FIXTURES
from tests.test_trading import RANGE

BUY = Ticket("Biconomy", "buy", D("0.55"), D(3), "FD" + "a" * 24)
SELL = Ticket("Biconomy", "sell", D("0.56"), D(3), "FD" + "b" * 24)
CLOCK = {"serverTime": EPOCH}
SYMBOL = dict(
    FIXTURES["Biconomy"]["symbols"]["data"][0],
    baseAsset="FIRO",
    quoteAsset="USDT",
    pricePrecision=4,
    limitTakerFee="0.003",
)
DEPTH = FIXTURES["Biconomy"]["depth"]["data"]
BALANCES = [
    {"coin": "USDT", "available": "15", "freeze": "1"},
    {"coin": "FIRO", "available": "9", "freeze": "0.05"},
]
NEW = {
    "symbol": "FIRO_USDT",
    "side": "BUY",
    "type": "LIMIT",
    "id": 32730,
    "price": "0.5500",
    "amount": "3",
    "left": "3",
    "filledAmount": "0",
    "filledTotal": "0",
    "fee": "0",
    "status": "NEW",
    "createTime": EPOCH,
    "updateTime": EPOCH,
}
PARTIAL = dict(
    NEW,
    status="PARTIALLY_FILLED",
    left="2",
    filledAmount="1",
    filledTotal="0.54",
    fee="0.00054",
    updateTime=EPOCH + 1,
)
CANCELED = dict(PARTIAL, status="CANCELLED")
HISTORY = {k: v for k, v in CANCELED.items() if k not in ("left", "updateTime")}
HISTORY["finishTime"] = EPOCH + 2
TRADE = {
    "id": 25503,
    "role": "TAKER",
    "price": "0.54",
    "amount": "1",
    "total": "0.54",
    "fee": "0.00054",
    "orderId": 32730,
    "time": EPOCH + 1,
}
OPEN = Report("32730", D(0), False, "NEW", D(0), D(0))
FILLED_ONE = Report("32730", D(1), False, "PARTIALLY_FILLED", D("0.54"), D("0.00054"))
CLOSED = replace(FILLED_ONE, terminal=True, status="CANCELLED")


class BiconomyTradeTests(unittest.TestCase):
    def setUp(self):
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.entry = Entry(os.urandom(24).hex(), os.urandom(32).hex())
        self.stop = Event()
        self.client = trade.Client(self.entry, self.stop, self.profile)
        self.enterContext(patch.object(trade, "_recent", {}))
        self.enterContext(patch.object(trade, "_retry_at", 0))
        self.clock = self.enterContext(patch.object(trade.time, "monotonic", return_value=100.0))
        self.conn = self.enterContext(patch.object(trade, "_open")).return_value
        self.response = self.conn.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0

    def replies(self, *rows):
        self.clock.return_value += 2
        self.conn.request.reset_mock()
        self.response.read.side_effect = [
            row
            if isinstance(row, Exception)
            else json.dumps(
                {
                    "code": row if type(row) is int else 0,
                    "message": self.entry.secret if type(row) is int else "Success",
                    "data": None if type(row) is int else row,
                }
            ).encode()
            for row in rows
        ]

    def writes(self):
        return [call for call in self.conn.request.call_args_list if call.args[0] != "GET"]

    def assert_signatures(self):
        for call in self.conn.request.call_args_list:
            headers = call.kwargs["headers"]
            self.assertNotIn(self.entry.secret, str(call))
            route, _, query = call.args[1].partition("?")
            if route in ("/api/v3/time", "/api/v3/symbols", "/api/v3/depth"):
                self.assertNotIn("X-API-KEY", headers)
                self.assertNotIn("X-API-SIGN", headers)
                continue
            self.assertEqual(headers["X-API-KEY"], self.entry.key)
            self.assertEqual(headers["X-API-TIMESTAMP"], str(CLOCK["serverTime"]))
            body = call.kwargs.get("body") or "&".join(sorted(query.split("&"))).encode()
            payload = (body + b"&" if body else b"") + f"timestamp={CLOCK['serverTime']}".encode()
            self.assertEqual(
                headers["X-API-SIGN"], hmac.digest(self.entry.secret.encode(), payload, "sha256").hex()
            )

    def ready(self, *extra, orders=None, clock=CLOCK, symbols=None, depth=DEPTH, balances=BALANCES):
        self.replies(clock, symbols or [SYMBOL], balances, orders or [], depth, *extra)

    def prior(self, report=OPEN):
        reserve(self.profile, BUY, self.entry.key)
        reconcile(self.profile, BUY, report)

    def test_clock_and_prices_are_public_and_cannot_authorize_orders(self):
        self.replies(CLOCK, [SYMBOL], DEPTH)
        public = trade.Client(None, self.stop)
        self.assertEqual(public.server_ms(), CLOCK["serverTime"])
        book = public.prices()
        self.assertEqual(book.at, int(self.clock.return_value * 1000))
        self.assertEqual((book.bids[0][0], book.asks[0][0]), (D("0.5499"), D("0.5501")))
        self.assertNotIn("X-API", str(self.conn.request.call_args_list))
        with self.assertRaises(BiconomyError):
            public.submit(BUY)
        self.assertFalse(self.writes())

    def test_key_check_only_reads_assets_even_during_recovery(self):
        with self.assertRaises(BiconomyError):
            trade.Client(None, self.stop).check_key()
        self.conn.request.assert_not_called()
        self.ready()
        self.client.preflight()
        self.prior()
        for rows in ([], BALANCES[:1]):
            self.replies(CLOCK, rows)
            self.assertIsNone(self.client.check_key())
            with self.assertRaises(BiconomyError):
                self.client.validate(BUY)
            self.assertEqual(
                [call.args for call in self.conn.request.call_args_list],
                [("GET", "/api/v3/time"), ("GET", "/api/v3/account/assets")],
            )
            self.assert_signatures()
        self.stop.set()
        with self.assertRaises(BiconomyError):
            self.client.check_key()
        self.assertEqual(self.conn.request.call_count, 2)

    def test_key_check_rejects_invalid_or_refused_asset_reads(self):
        for reply in (401, {}, [{}], [dict(BALANCES[0], available="-1")], BALANCES * 2):
            self.replies(CLOCK, reply)
            with self.assertRaises(BiconomyError) as raised:
                self.client.check_key()
            self.assertFalse(self.entry.secret in str(raised.exception))
            self.assertFalse(self.writes())

    def test_single_use_limit_preflight_locks_and_signature(self):
        self.ready(NEW, NEW)
        market = self.client.preflight()
        self.assertEqual(market.rules, Rules(D("0.0001"), D("0.0001"), D(1), D(1)))
        self.assertEqual((market.firo, market.usdt, market.fee), (D(9), D(15), D("0.003")))
        self.assertEqual((market.total_firo, market.total_usdt), (D("9.05"), D(16)))
        self.assertEqual(market.server_ms, CLOCK["serverTime"])
        self.assertEqual((market.bid_qty, market.ask_qty), (D(120), D(120)))
        self.assertEqual(market.depth.asks[1], (D(".5504"), D(160)))
        self.assertEqual(market.depth.valid_until, int(self.clock.return_value * 1000) + 2000)
        self.assertFalse(self.writes())
        reserve(self.profile, BUY, self.entry.key)
        self.assertEqual(self.client.submit(BUY), OPEN)
        self.assertTrue(self.client.post_attempted)
        self.assertEqual(last_report(self.profile, BUY), OPEN)
        with self.assertRaises(BiconomyError):
            self.client.submit(BUY)
        (call,) = self.writes()
        self.assertEqual(call.args, ("POST", "/api/v3/trade/order"))
        self.assertEqual(
            json.loads(call.kwargs["body"]),
            {"symbol": "FIRO_USDT", "side": "BUY", "type": "LIMIT", "amount": "3", "price": "0.55"},
        )
        self.assertEqual(
            self.conn.request.call_args.args,
            ("GET", "/api/v3/trade/openOrder/detail?orderId=32730&symbol=FIRO_USDT"),
        )
        self.assert_signatures()

    def test_reject_inconsistent_metadata_balances_and_depth(self):
        for change in (
            {"symbols": [SYMBOL, SYMBOL]},
            {"symbols": [dict(SYMBOL, status=True)]},
            {"symbols": [dict(SYMBOL, tickSize="0.00001")]},
            {"symbols": [dict(SYMBOL, quantityPrecision=-1)]},
            {"symbols": [dict(SYMBOL, minQuantityBase="-1")]},
            {"symbols": [dict(SYMBOL, limitMakerFee="-1")]},
            {"symbols": [dict(SYMBOL, baseAsset="BTC")]},
            {"orders": [NEW]},
            {"depth": dict(DEPTH, asks=DEPTH["bids"])},
            {"depth": dict(DEPTH, asks=[])},
            {"depth": dict(DEPTH, symbol="BTC_USDT")},
            {"balances": BALANCES[:1]},
            {"balances": BALANCES * 2},
            {"balances": [BALANCES[0], dict(BALANCES[1], freeze="-1")]},
            {"clock": {"serverTime": True}},
        ):
            with self.subTest(change=change):
                self.ready(**change)
                with self.assertRaises(BiconomyError):
                    self.client.preflight()
                with self.assertRaises(BiconomyError):
                    self.client.submit(BUY)
                self.assertFalse(self.writes())

    def test_send_guard_rechecks_stop_freshness_day_and_cooldown_after_tls(self):
        for index, mode in enumerate(("stop", "age", "day", "cooldown")):
            with self.subTest(mode=mode):

                def after_tls(mode=mode):
                    if mode == "stop":
                        self.stop.set()
                    elif mode == "cooldown":
                        trade._defer(1)
                    else:
                        self.clock.return_value += 2 if mode == "age" else 0.2

                self.ready(clock={"serverTime": EPOCH + DAY_MS - 100})
                self.client.preflight()
                ticket = replace(BUY, client_id=f"FD{index:024x}")
                reserve(self.profile, ticket, self.entry.key)
                self.conn.connect.side_effect = after_tls
                with self.assertRaises(BiconomyError):
                    self.client.submit(ticket)
                self.assertFalse(self.client.post_attempted)
                self.assertFalse(self.writes())
                mark_unsent(self.profile, ticket)
                self.stop.clear()

    def test_stop_after_post_preserves_the_only_remote_identifier(self):
        self.ready(NEW)
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        self.conn.request.side_effect = lambda *args, **kwargs: self.stop.set()
        with self.assertRaisesRegex(BiconomyError, "stopped"):
            self.client.submit(BUY)
        self.assertTrue(self.client.post_attempted)
        self.assertEqual(last_report(self.profile, BUY), OPEN)
        self.assertEqual(len(self.writes()), 1)

    def test_reject_unjournaled_orders_and_conflicting_range_ask(self):
        self.ready()
        self.client.preflight()
        with self.assertRaises(TradingError):
            self.client.submit(BUY)
        self.assertFalse(self.writes())
        self.prior()
        self.ready(orders=[NEW])
        self.client.preflight(allow=BUY)
        for ticket in (BUY, replace(SELL, client_id=BUY.client_id), replace(SELL, price=BUY.price)):
            with self.assertRaises(BiconomyError):
                self.client.validate(ticket)
        self.client.validate(SELL)
        self.assertFalse(self.writes())

    def test_range_checks_preserve_fills_and_account_totals(self):
        self.prior()
        self.ready(orders=[NEW])
        with self.assertRaises(BookRejected) as error:
            self.client.preflight(allow=BUY, bounds=(D("0.6"), D("0.7")))
        self.assertEqual(error.exception.totals, (D("9.05"), D(16)))
        self.ready(orders=[dict(NEW, id=9), PARTIAL])
        with self.assertRaises(BiconomyError):
            self.client.preflight(allow=BUY)
        self.assertEqual(last_report(self.profile, BUY), FILLED_ONE)
        self.assertFalse(self.writes())

    def test_pair_maintenance_accepts_only_two_exact_unfilled_orders_and_never_rearms(self):
        self.prior()
        reserve(self.profile, SELL, self.entry.key, BUY)
        reconcile(self.profile, SELL, replace(OPEN, order_id="32731"))
        sell = dict(NEW, id=32731, side="SELL", price="0.56")
        self.ready(orders=[sell, NEW])
        self.client.preflight(resting=(BUY, SELL))
        with self.assertRaises(BiconomyError):
            self.client.submit(SELL)
        self.ready(orders=[NEW])
        with self.assertRaises(MissingOrders) as missing:
            self.client.preflight(resting=(BUY, SELL))
        self.assertEqual(missing.exception.tickets, (SELL,))
        with self.assertRaises(BiconomyError):
            self.client.submit(SELL)
        for orders in ([None], [NEW, NEW], [NEW, dict(sell, id=7)], [dict(sell, amount="999")]):
            self.ready(orders=orders)
            with self.subTest(orders=orders), self.assertRaises(BiconomyError):
                self.client.preflight(resting=(BUY, SELL))
            self.assertFalse(self.writes())
        self.ready(orders=[PARTIAL, sell])
        with self.assertRaises(trade.PartialFill):
            self.client.preflight(resting=(BUY, SELL))
        self.assertEqual(last_report(self.profile, BUY), FILLED_ONE)

    def test_bad_totals_on_the_bid_do_not_hide_an_ask_execution(self):
        self.prior()
        reserve(self.profile, SELL, self.entry.key, BUY)
        reconcile(self.profile, SELL, replace(OPEN, order_id="32731"))
        sell = dict(PARTIAL, id=32731, side="SELL", price="0.56", filledTotal="0.56")
        self.ready(orders=[dict(PARTIAL, filledTotal="0.90"), sell])
        with self.assertRaisesRegex(BiconomyError, "open orders changed"):
            self.client.preflight(resting=(BUY, SELL))
        self.assertEqual(last_report(self.profile, BUY).filled, 1)
        self.assertEqual(last_report(self.profile, SELL).filled, 1)
        self.assertFalse(self.writes())

    def test_acknowledged_order_can_be_recovered_when_status_read_fails(self):
        self.ready(dict(PARTIAL, fee="0"), TimeoutError())
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        with self.assertRaises(BiconomyError):
            self.client.submit(BUY)
        self.assertTrue(self.client.post_attempted)
        self.assertEqual(last_report(self.profile, BUY), replace(FILLED_ONE, fee=D(0)))
        self.replies(CLOCK, 400103, dict(HISTORY, fee="0"))
        fresh = trade.Client(self.entry, self.stop, self.profile)
        self.assertEqual(fresh.query(BUY), replace(CLOSED, fee=D(0)))
        self.assertEqual(
            self.conn.request.call_args.args, ("GET", "/api/v3/trade/historyOrder/detail?orderId=32730")
        )
        self.assert_signatures()
        self.assertFalse(self.writes())

    def test_fee_from_valid_page_is_retained_if_later_page_is_unavailable(self):
        self.prior(replace(CLOSED, fee=D(0)))
        first = [
            dict(TRADE, id=1000 + i, amount=".009", total=".00486", fee=".00000486") for i in range(100)
        ]
        self.replies(CLOCK, dict(HISTORY, fee="0"), first, TimeoutError())
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(last_report(self.profile, BUY).fee, D(".000486"))
        self.assertIsNone(pending_fee(self.profile, BUY))

    def test_new_trade_between_open_detail_and_trade_page_requires_fresh_lookup(self):
        partial = replace(FILLED_ONE, fee=D(0))
        self.prior(partial)
        trade_row = dict(TRADE, fee="0")
        later = dict(trade_row, id=25504, time=EPOCH + 2)
        self.replies(CLOCK, dict(PARTIAL, fee="0"), [trade_row, later])
        with self.assertRaises(BiconomyError):
            self.client.fills(BUY, partial)
        self.assertEqual(last_report(self.profile, BUY).filled, 2)
        self.replies(CLOCK, 400103, dict(HISTORY, fee="0"))
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        self.assertEqual(last_report(self.profile, BUY).filled, 2)

    def test_duplicate_trade_or_missing_quantity_cannot_erase_observed_fee(self):
        missing = dict(HISTORY)
        del missing["filledAmount"]
        unpaid = dict(HISTORY, fee="0")
        for reply in (
            (CLOCK, unpaid, [TRADE, TRADE]),
            (CLOCK, unpaid, [dict(TRADE, fee="0"), TRADE]),
            (CLOCK, unpaid, [TRADE, dict(TRADE, fee="0")]),
            (CLOCK, unpaid, [{}, TRADE]),
            (CLOCK, unpaid, [dict(TRADE, id=25504, orderId=32731), TRADE]),
            (CLOCK, unpaid, [TRADE] * 101),
            (CLOCK, missing),
        ):
            with self.subTest(sample=reply[-1][:2] if len(reply) == 3 else "missing"):
                self.profile = Path(self.enterContext(TemporaryDirectory()))
                self.prior(replace(CLOSED, fee=D(0)))
                self.replies(*reply)
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(last_report(self.profile, BUY).fee, D(TRADE["fee"]))
                self.replies(CLOCK, unpaid, [dict(TRADE, fee="0")])
                with self.assertRaisesRegex(TradingError, "Unresolved"):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(outstanding(self.profile), (BUY,))

    def test_positive_trade_fee_survives_a_later_zero_fee_retry(self):
        self.prior(replace(CLOSED, fee=D(0)))
        unpaid = dict(HISTORY, fee="0")
        self.replies(CLOCK, unpaid, [TRADE])
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(last_report(self.profile, BUY).fee, D(TRADE["fee"]))
        self.replies(CLOCK, unpaid, [dict(TRADE, fee="0")])
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(outstanding(self.profile), (BUY,))
        self.replies(CLOCK, HISTORY, [TRADE])
        with self.assertRaisesRegex(TradingError, "fee currency"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(pending_fee(self.profile, BUY), D(TRADE["fee"]))

    def test_smaller_history_can_raise_fee_floor_without_lowering_quantity(self):
        self.prior(replace(CLOSED, filled=D(3), quote=D("1.62"), fee=D(0)))
        full = dict(HISTORY, status="FILLED", filledAmount="3", filledTotal="1.62", fee="0")
        trade_row = dict(TRADE, amount="3", total="1.62", fee="0")
        for replies in ((CLOCK, HISTORY), (CLOCK, full, [trade_row])):
            self.replies(*replies)
            with self.assertRaisesRegex(TradingError, "Unresolved"):
                trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
            saved = last_report(self.profile, BUY)
            self.assertEqual((saved.filled, saved.quote), (3, D("1.62")))
        self.replies(CLOCK, dict(full, fee="0.00162"), [dict(trade_row, fee="0.00162")])
        with self.assertRaisesRegex(TradingError, "fee currency"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(pending_fee(self.profile, BUY), D("0.00162"))

    def test_biconomy_incomplete_open_history_retires_closed_status(self):
        self.prior(CLOSED)
        current = dict(HISTORY, status="PARTIALLY_FILLED")
        del current["filledAmount"]
        self.replies(CLOCK, dict(current, id=32731))
        with self.assertRaises(TradingError):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertTrue(last_report(self.profile, BUY).terminal)
        self.assertFalse(self.writes())

        self.replies(CLOCK, current)
        with self.assertRaises(TradingError):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertFalse(self.writes())
        saved = last_report(self.profile, BUY)
        self.assertFalse(saved.terminal)
        self.assertEqual((saved.filled, saved.quote, saved.fee), (D(1), D(".54"), D(".00054")))
        (row,) = recovery_rows(self.profile, "Biconomy")
        self.assertTrue(row.possibly_live)

        self.replies(CLOCK, dict(PARTIAL, id=32731))
        with self.assertRaises(TradingError):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        self.assertFalse(self.writes())
        self.replies(CLOCK, PARTIAL, CANCELED, HISTORY, CLOCK, HISTORY, [TRADE])
        with self.assertRaisesRegex(TradingError, "fee currency"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        detail = self.conn.request.call_args_list[1]
        self.assertEqual(
            detail.args, ("GET", "/api/v3/trade/openOrder/detail?orderId=32730&symbol=FIRO_USDT")
        )
        (cancel,) = self.writes()
        self.assertEqual(cancel.args, ("POST", "/api/v3/trade/cancelOrder"))
        self.assertEqual(json.loads(cancel.kwargs["body"]), {"symbol": "FIRO_USDT", "orderId": 32730})

    def test_open_history_keeps_fill_bounds_despite_bad_or_regressing_amounts(self):
        for current in (
            dict(HISTORY, status="PARTIALLY_FILLED", filledAmount="invalid", fee="0.0006"),
            dict(HISTORY, status="PARTIALLY_FILLED", filledAmount="0", filledTotal="0", fee="0"),
            dict(HISTORY, status="PARTIALLY_FILLED", filledAmount="0.5", filledTotal="0.27", fee="0"),
            dict(HISTORY, status="NEW", filledAmount=None, filledTotal=None, fee=None),
        ):
            with self.subTest(current=current), TemporaryDirectory() as tmp:
                self.profile = Path(tmp)
                self.prior(CLOSED)
                self.replies(CLOCK, current)
                with self.assertRaises(TradingError):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
                self.assertFalse(self.writes())
                saved = last_report(self.profile, BUY)
                self.assertFalse(saved.terminal)
                self.assertEqual((saved.filled, saved.quote), (CLOSED.filled, CLOSED.quote))
                self.assertEqual(saved.fee, max(CLOSED.fee, D(current["fee"] or 0)))

    def test_open_history_with_no_fee_restores_cancel_without_reducing_fill(self):
        self.prior()
        final = dict(HISTORY, fee="0")
        reopened = dict(final, status="PARTIALLY_FILLED", filledTotal="0.53")
        self.replies(CLOCK, 400103, final, CLOCK, reopened)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertFalse(last_report(self.profile, BUY).terminal)
        self.replies(
            CLOCK,
            dict(PARTIAL, fee="0"),
            dict(CANCELED, fee="0"),
            final,
            CLOCK,
            final,
            [dict(TRADE, fee="0")],
        )
        trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        (cancel,) = self.writes()
        self.assertIn("cancelOrder", cancel.args[1])
        self.assertFalse(outstanding(self.profile))

    def test_trades_above_order_total_block_a_later_smaller_snapshot(self):
        self.prior(replace(CLOSED, fee=D(0)))
        small = dict(HISTORY, fee="0")
        single = dict(TRADE, fee="0")
        for trades in ([single, dict(single, id=25504, amount="2", total="1.08")], [single]):
            self.replies(CLOCK, small, trades)
            with self.assertRaisesRegex(TradingError, "Unresolved"):
                trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
            self.assertEqual(last_report(self.profile, BUY).filled, 3)

    def test_duplicate_before_a_later_trade_preserves_quantity_without_settling(self):
        self.prior(replace(CLOSED, fee=D(0)))
        single = dict(TRADE, fee="0")
        second = dict(single, id=25504)
        small = dict(HISTORY, fee="0")
        complete = dict(small, filledAmount="2", filledTotal="1.08")
        for detail, trades in (
            (small, [single, single, second]),
            (small, [single]),
            (complete, [{}, single, second]),
        ):
            self.replies(CLOCK, detail, trades)
            with self.assertRaisesRegex(TradingError, "Unresolved"):
                trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
            saved = last_report(self.profile, BUY)
            self.assertEqual((saved.filled, saved.quote), (2, D("1.08")))
            self.assertNotIn("USDT gross", history(self.profile))
        self.replies(CLOCK, complete, [single, second])
        trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertFalse(outstanding(self.profile))
        self.assertIn("1.08 USDT gross", history(self.profile))

    def test_positive_fee_on_open_ack_goes_directly_to_cleanup(self):
        self.ready(PARTIAL)
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        self.assertEqual(self.client.submit(BUY), FILLED_ONE)
        self.assertEqual(last_report(self.profile, BUY), FILLED_ONE)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/api/v3/trade/order"))

    def test_only_definitive_create_refusals_are_order_rejections(self):
        for code in (400004, 400005, 400100, 400101, 400108, 400109, 400110, 400111, 400112):
            with self.subTest(code=code), TemporaryDirectory() as tmp:
                client = trade.Client(self.entry, self.stop, Path(tmp))
                self.ready(code)
                client.preflight()
                reserve(Path(tmp), BUY, self.entry.key)
                with self.assertRaises(trade.OrderRejected) as err:
                    client.submit(BUY)
                self.assertEqual(err.exception.code, code)
                self.assertNotIn(self.entry.secret, str(err.exception))
                self.assertEqual(len(self.writes()), 1)

    def test_ambiguous_or_malformed_create_reply_cannot_release_reservation(self):
        refusal = {"code": 400112, "message": "Out of range", "data": None}
        for reply in (
            dict(refusal, code=500),
            dict(refusal, code=429),
            dict(refusal, code=400103),
            dict(refusal, code="400112"),
            dict(refusal, message="Success"),
            dict(refusal, data=NEW),
            dict(refusal, id=32730),
            {"code": 400112},
        ):
            with self.subTest(reply=reply), TemporaryDirectory() as tmp:
                client = trade.Client(self.entry, self.stop, Path(tmp))
                self.ready()
                client.preflight()
                reserve(Path(tmp), BUY, self.entry.key)
                self.response.read.side_effect = [json.dumps(reply).encode()]
                with self.assertRaises(BiconomyError) as err:
                    client.submit(BUY)
                self.assertNotIsInstance(err.exception, trade.OrderRejected)
                self.assertIsNone(last_report(Path(tmp), BUY))
                self.assertTrue(client.post_attempted)

    def test_business_error_after_ack_cannot_reject_the_submission(self):
        self.ready(NEW, 400100)
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        with self.assertRaises(BiconomyError) as err:
            self.client.submit(BUY)
        self.assertNotIsInstance(err.exception, trade.OrderRejected)
        self.assertEqual(last_report(self.profile, BUY), OPEN)

    def test_lost_ack_never_guesses_id_or_posts_symbol_cancel(self):
        self.ready(TimeoutError())
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        with self.assertRaises(BiconomyError):
            self.client.submit(BUY)
        self.assertTrue(self.client.post_attempted)
        self.assertIsNone(last_report(self.profile, BUY))
        self.replies()
        for operation in (self.client.query, self.client.cancel):
            with self.assertRaisesRegex(TradingError, "No Biconomy order ID"):
                operation(BUY)
        with self.assertRaisesRegex(TradingError, "No cancellation request was sent for the buy"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
        self.conn.request.assert_not_called()
        self.assertEqual(outstanding(self.profile), (BUY,))
        self.ready()
        with self.assertRaisesRegex(TradingError, "outstanding"):
            self.client.preflight()
        self.assertFalse(self.writes())

    def test_stale_ack_with_identical_order_terms_is_not_assigned(self):
        self.ready(dict(NEW, createTime=EPOCH - 10_000))
        self.client.preflight()
        reserve(self.profile, BUY, self.entry.key)
        with self.assertRaises(BiconomyError):
            self.client.submit(BUY)
        self.assertIsNone(last_report(self.profile, BUY))
        self.assertEqual(len(self.writes()), 1)

    def test_cancellation_window_covers_clock_sample_latency_only_during_cleanup(self):
        self.prior()
        self.replies(CLOCK, NEW)
        self.client.query(BUY)
        self.assertNotIn("X-API-RECV-WINDOW", self.conn.request.call_args.kwargs["headers"])
        self.replies(CLOCK, NEW, CANCELED, HISTORY)
        responses = self.response.read.side_effect

        def delayed_read(*args):
            if self.conn.request.call_count == 1:
                self.advance(0.8)
            return next(responses)

        self.response.read.side_effect = delayed_read
        self.client.cancel(BUY)
        clock, detail, cancel, final = self.conn.request.call_args_list
        self.assertNotIn("X-API-RECV-WINDOW", clock.kwargs["headers"])
        for call in (detail, cancel, final):
            self.assertEqual(call.kwargs["headers"]["X-API-RECV-WINDOW"], "6000")
        self.assert_signatures()

    def test_exact_cancel_preserves_racing_fills_and_requires_history(self):
        self.prior()
        self.replies(CLOCK, NEW, CANCELED, TimeoutError())
        with self.assertRaises(BiconomyError):
            self.client.cancel(BUY)
        self.assertEqual(last_report(self.profile, BUY).filled, D(1))
        (call,) = self.writes()
        self.assertEqual(call.args, ("POST", "/api/v3/trade/cancelOrder"))
        self.assertEqual(json.loads(call.kwargs["body"]), {"symbol": "FIRO_USDT", "orderId": 32730})
        self.assert_signatures()
        self.replies(CLOCK, PARTIAL, TimeoutError(), HISTORY)
        self.assertEqual(self.client.cancel(BUY), CLOSED)
        self.assertEqual(len(self.writes()), 1)

    def test_cannot_cancel_wrong_id_key_side_or_market(self):
        self.prior()
        for change in (
            {"id": True},
            {"id": 0},
            {"id": "32730"},
            {"id": 2**63},
            {"id": 32731},
            {"side": "SELL"},
            {"symbol": "BTC_USDT"},
            {"price": "0.5"},
            {"type": "MARKET"},
        ):
            self.replies(CLOCK, dict(NEW, **change))
            with self.subTest(change=change), self.assertRaises(BiconomyError):
                self.client.cancel(BUY)
            self.assertFalse(self.writes())
        self.replies()
        with self.assertRaises(TradingError):
            trade.Client(Entry("different", self.entry.secret), self.stop, self.profile).cancel(BUY)
        self.conn.request.assert_not_called()

    def test_malformed_cancel_ack_uses_original_id_for_read_only_confirmation(self):
        for ack in (None, {}, PARTIAL, dict(CANCELED, id=32731), dict(CANCELED, filledTotal="invalid")):
            with self.subTest(ack=ack), TemporaryDirectory() as tmp:
                client = trade.Client(self.entry, self.stop, Path(tmp))
                reserve(Path(tmp), BUY, self.entry.key)
                reconcile(Path(tmp), BUY, OPEN)
                self.replies(CLOCK, PARTIAL, ack, HISTORY)
                self.assertEqual(client.cancel(BUY), CLOSED)
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(
                    self.conn.request.call_args.args,
                    ("GET", "/api/v3/trade/historyOrder/detail?orderId=32730"),
                )

    def test_malformed_cancel_ack_cannot_hide_a_fill_or_bypass_cooldown(self):
        self.prior()
        self.replies(CLOCK, NEW, dict(CANCELED, filledTotal="invalid"), dict(HISTORY, id=32731))
        with self.assertRaises(BiconomyError):
            self.client.cancel(BUY)
        self.assertEqual(len(self.writes()), 1)
        report = last_report(self.profile, BUY)
        self.assertEqual((report.filled, report.fee), (D(1), FILLED_ONE.fee))
        self.replies(CLOCK, PARTIAL, 429, HISTORY)
        with self.assertRaises(BiconomyError) as err:
            self.client.cancel(BUY)
        self.assertEqual(err.exception.retry_after, 1)
        self.assertEqual(self.conn.request.call_args.args, ("POST", "/api/v3/trade/cancelOrder"))
        self.assertEqual(outstanding(self.profile), (BUY,))

    def test_unquantified_create_fill_needs_matching_history_trades_and_fee(self):
        missing = dict(NEW, filledTotal="0.54")
        del missing["filledAmount"]
        zero = dict(HISTORY, filledAmount="0", filledTotal="0", fee="0")
        for ack in (
            missing,
            dict(NEW, status="FILLED"),
            dict(NEW, filledAmount="4", status="PARTIALLY_FILLED"),
            dict(NEW, filledAmount="4", fee="0.00054"),
        ):
            with self.subTest(ack=ack), TemporaryDirectory() as td:
                profile = Path(td)
                client = trade.Client(self.entry, self.stop, profile)
                self.ready(ack)
                client.preflight()
                reserve(profile, BUY, self.entry.key)
                with self.assertRaises(BiconomyError):
                    client.submit(BUY)
                self.replies(CLOCK, 400103, zero)
                with self.assertRaises(TradingError):
                    trading.resolve(profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(last_report(profile, BUY).status, "Disputed fill")
                self.replies(CLOCK, 400103, HISTORY, CLOCK, HISTORY, [TRADE])
                with self.assertRaisesRegex(TradingError, "fee currency"):
                    trading.resolve(profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(pending_fee(profile, BUY), D(TRADE["fee"]))
                confirm_fee(profile, self.entry.key, BUY, "USDT")
                self.assertFalse(outstanding(profile))

    def test_bad_cancel_ack_preserves_independent_gross_and_fee_before_stale_history(self):
        zero = dict(HISTORY, filledAmount="0", filledTotal="0", fee="0")
        for ack, lower in (
            (dict(NEW, fee="0.00054"), dict(HISTORY, fee="0")),
            (dict(NEW, filledAmount="4", filledTotal="0.54"), dict(HISTORY, filledTotal="0.53")),
        ):
            with self.subTest(ack=ack), TemporaryDirectory() as td:
                self.profile = Path(td)
                self.prior()
                self.replies(CLOCK, NEW, ack, zero)
                with self.assertRaises(TradingError):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=True)
                self.assertEqual(len(self.writes()), 1)
                self.assertEqual(last_report(self.profile, BUY).status, "Disputed fill")
                self.replies(CLOCK, 400103, lower)
                with self.assertRaises(TradingError):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(last_report(self.profile, BUY).status, "Disputed fill")
                self.replies(CLOCK, 400103, HISTORY, CLOCK, HISTORY, [TRADE])
                with self.assertRaisesRegex(TradingError, "fee currency"):
                    trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
                self.assertEqual(pending_fee(self.profile, BUY), D(TRADE["fee"]))

    def test_invalid_quote_does_not_discard_known_execution(self):
        self.prior()
        self.replies(CLOCK, dict(PARTIAL, filledTotal="0"))
        with self.assertRaises(BiconomyError):
            self.client.query(BUY)
        self.assertEqual(last_report(self.profile, BUY).filled, D(1))
        self.assertEqual(last_report(self.profile, BUY).fee, FILLED_ONE.fee)

    def test_invalid_fee_does_not_discard_known_gross(self):
        self.prior()
        self.replies(CLOCK, dict(PARTIAL, fee="invalid"))
        with self.assertRaises(BiconomyError):
            self.client.query(BUY)
        self.assertEqual(last_report(self.profile, BUY).quote, FILLED_ONE.quote)

    def test_changed_fee_on_open_order_is_preserved_before_refusing_the_query(self):
        self.prior(replace(FILLED_ONE, fee=D(0)))
        self.replies(CLOCK, PARTIAL)
        with self.assertRaises(TradingError):
            self.client.query(BUY)
        self.assertEqual(last_report(self.profile, BUY).fee, FILLED_ONE.fee)

    def test_recovery_remembers_first_reported_fee_before_reading_trade_pages(self):
        old = replace(CLOSED, fee=None)
        self.prior(old)
        self.replies(CLOCK, HISTORY, TimeoutError())
        with self.assertRaises(BiconomyError):
            self.client.fills(BUY, old)
        self.assertEqual(last_report(self.profile, BUY).fee, CLOSED.fee)
        self.replies(CLOCK, dict(HISTORY, fee="0"), [dict(TRADE, fee="0")])
        with self.assertRaises(TradingError):
            self.client.fills(BUY, last_report(self.profile, BUY))
        self.assertEqual(last_report(self.profile, BUY).fee, CLOSED.fee)

    def test_cancel_still_retires_exact_order_on_bad_totals_without_clearing_hold(self):
        self.prior()
        self.replies(CLOCK, dict(PARTIAL, filledTotal="0.90"), CANCELED)
        with self.assertRaises(BiconomyError):
            self.client.cancel(BUY)
        self.assertEqual(len(self.writes()), 1)
        self.assertEqual(last_report(self.profile, BUY).filled, D(1))
        self.replies(CLOCK, 400103, dict(HISTORY, filledAmount="0", filledTotal="0", fee="0"))
        with self.assertRaises(BiconomyError):
            self.client.query(BUY)
        self.assertEqual(last_report(self.profile, BUY).filled, D(1))

    def test_future_finish_and_trade_dates_cannot_confirm_a_fill(self):
        self.prior(CLOSED)
        tomorrow = EPOCH + 86_400_000
        self.replies(CLOCK, dict(HISTORY, finishTime=tomorrow), [dict(TRADE, time=tomorrow)])
        with self.assertRaises(BiconomyError):
            self.client.fills(BUY, CLOSED)
        self.assertEqual(outstanding(self.profile), (BUY,))
        self.replies(CLOCK, HISTORY, [TRADE])
        self.assertEqual(self.client.fills(BUY, CLOSED)[0].time_ms, EPOCH + 1)

    def test_per_order_totals_and_unknown_fees(self):
        self.prior(CLOSED)
        self.replies(CLOCK, HISTORY, [TRADE])
        self.assertEqual(
            self.client.fills(BUY, CLOSED),
            (Fill("25503", EPOCH + 1, D("0.54"), D(1), D("0.54"), D("0.00054"), "UNKNOWN", False),),
        )
        self.assertEqual(
            self.conn.request.call_args.args,
            ("GET", "/api/v3/trade/orderTrades?orderId=32730&page=1&pageSize=100"),
        )
        self.assert_signatures()
        self.assertFalse(self.writes())

    def test_paginated_history_uses_the_same_order_id_and_rejects_duplicates_across_pages(self):
        self.prior(CLOSED)
        first = [dict(TRADE, id=1000 + i, amount="0.009", total="0.00486", fee="0") for i in range(100)]
        last = dict(TRADE, amount="0.1", total="0.054")
        self.replies(CLOCK, HISTORY, first, [last])
        fills = self.client.fills(BUY, CLOSED)
        self.assertEqual(len(fills), 101)
        self.assertEqual(fills[0].fee_asset, "NONE")
        self.assertEqual(
            self.conn.request.call_args.args,
            ("GET", "/api/v3/trade/orderTrades?orderId=32730&page=2&pageSize=100"),
        )
        self.replies(CLOCK, HISTORY, first, [dict(last, id=1000)])
        with self.assertRaises(TradingError):
            self.client.fills(BUY, CLOSED)
        self.assertEqual(
            last_report(self.profile, BUY),
            Report("32730", D("1.091"), True, "Closed", D("0.58914"), D("0.00108")),
        )
        self.assertEqual(outstanding(self.profile), (BUY,))
        self.assertIsNone(pending_fee(self.profile, BUY))
        self.assertNotIn("USDT gross", history(self.profile))
        self.assertFalse(self.writes())

    def test_bad_row_on_first_page_cannot_hide_later_fees(self):
        self.prior(replace(CLOSED, fee=D(0)))
        first = [dict(TRADE, id=1000 + i, amount="0.01", total="0.0054", fee="0") for i in range(99)]
        last = dict(TRADE, amount="0.01", total="0.0054", fee="0.0000054")
        self.replies(CLOCK, dict(HISTORY, fee="0"), [{}, *first], [first[-1], last])
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        saved = last_report(self.profile, BUY)
        self.assertEqual((saved.filled, saved.fee), (1, D("0.0000054")))
        self.assertIsNone(pending_fee(self.profile, BUY))
        self.assertIn("page=2&pageSize=100", self.conn.request.call_args.args[1])
        self.assertFalse(self.writes())

    def test_exactly_one_thousand_trades_can_settle(self):
        self.prior(CLOSED)
        pages = [
            [
                dict(TRADE, id=1000 + page * 100 + i, amount="0.001", total="0.00054", fee="0.00000054")
                for i in range(100)
            ]
            for page in range(10)
        ]
        self.replies(CLOCK, HISTORY, *pages)
        self.assertEqual(len(self.client.fills(BUY, CLOSED)), 1000)

    def run_order(self, mode="Limit buy"):
        limits = live_limits.Limits(D(0), D(20), D(6), D(2))
        if mode == "Buyback":
            plan = trading.Plan(
                "Biconomy", mode, D(9), 1, D(".4"), BUY.price, D(3), D(10), limits=limits
            )
        elif mode == "Range":
            plan = replace(RANGE, venue="Biconomy", fee_pct=D(".4"), clip=D(3), limits=limits)
        else:
            plan = trading.Plan("Biconomy", mode, D(3), 1, D(".4"), BUY.price, limits=limits)
        with patch("time.sleep", side_effect=self.advance):
            trading.Session(self.profile, self.entry, plan, self.stop, lambda _: None).run()

    def advance(self, seconds):
        self.clock.return_value += seconds

    def test_full_bid_disappearing_before_ask_replans_on_captured_book(self):
        book = json.loads(Path(__file__).with_name("market_snapshots.json").read_text())["biconomy"]
        depth = book["depth"]["data"]
        plan = replace(RANGE, venue="Biconomy", total=D(20), clip=D(10), fixed_size=True)
        replies = []
        for n in range(2):
            cash, base = BALANCES
            balances = [
                dict(cash, available=str(50 - D("5.3") * n)),
                dict(base, available=str(50 + 10 * n)),
            ]
            check = (CLOCK, book["symbols"]["data"], balances, [])
            new = dict(NEW, id=32730 + n, price="0.53", amount="10", left="10")
            filled = dict(
                HISTORY,
                id=new["id"],
                price="0.53",
                amount="10",
                filledAmount="10",
                filledTotal="5.3",
                status="FILLED",
                fee="0",
            )
            fill = dict(
                TRADE,
                id=25503 + n,
                orderId=new["id"],
                price="0.53",
                amount="10",
                total="5.3",
                role="MAKER",
                fee="0",
            )
            # The second open list omits our bid. Only exact ID history and trades explain why.
            replies.extend((*check, depth, new, new, *check, CLOCK, 400103, filled))
            replies.extend((CLOCK, filled, [fill], depth))
        self.replies(*replies)
        session = trading.Session(self.profile, self.entry, plan, self.stop, lambda _: None)
        with (
            patch("time.sleep", side_effect=self.advance),
            patch.object(self.stop, "wait", side_effect=self.advance),
        ):
            session.run()
        self.assertEqual(session.filled, {"buy": 20, "sell": 0})
        self.assertEqual([json.loads(c.kwargs["body"])["side"] for c in self.writes()], ["BUY", "BUY"])
        self.assertFalse(outstanding(self.profile))

    def test_disappearing_bid_still_requires_a_full_fill_and_verified_fee(self):
        new = dict(NEW, price="0.5445")
        check = (CLOCK, [SYMBOL], BALANCES, [])
        canceled = dict(HISTORY, price="0.5445", filledAmount="0", filledTotal="0", fee="0")
        self.ready(new, new, *check, CLOCK, 400103, canceled)
        with self.assertRaisesRegex(TradingError, "without a verified full fill"):
            self.run_order("Range")
        self.assertFalse(outstanding(self.profile))
        self.assertEqual(len(self.writes()), 1)

        filled = dict(canceled, status="FILLED", filledAmount="3", filledTotal="1.62", fee="0.00162")
        row = dict(TRADE, amount="3", total="1.62", fee=filled["fee"])
        self.profile = Path(self.enterContext(TemporaryDirectory()))
        self.ready(new, new, *check, CLOCK, 400103, filled, CLOCK, filled, [row])
        with self.assertRaisesRegex(TradingError, "fee currency"):
            self.run_order("Range")
        (ticket,) = outstanding(self.profile)
        self.assertEqual(pending_fee(self.profile, ticket), D(filled["fee"]))
        self.assertEqual(len(self.writes()), 1)

    def test_fee_on_placement_retires_remainder_before_wait_or_trades(self):
        for mode, price in (("Limit buy", "0.55"), ("Buyback", "0.5499"), ("Range", "0.5445")):
            with self.subTest(mode=mode):
                opened, final = dict(PARTIAL, price=price), dict(HISTORY, price=price)
                self.ready(
                    opened, CLOCK, opened, dict(CANCELED, price=price), final, CLOCK, final, [TRADE]
                )
                with patch.object(self.stop, "wait", return_value=True) as wait:
                    with self.assertRaisesRegex(TradingError, "fee currency"):
                        self.run_order(mode)
                    wait.assert_not_called()
                self.assertEqual(
                    [c.args[1].split("/")[-1] for c in self.writes()], ["order", "cancelOrder"]
                )
                (ticket,) = outstanding(self.profile)
                self.assertEqual(pending_fee(self.profile, ticket), D(TRADE["fee"]))
                confirm_fee(self.profile, self.entry.key, ticket, "USDT")
                self.profile = Path(self.enterContext(TemporaryDirectory()))

    def test_fee_first_seen_on_poll_cancels_before_throttled_trade_read(self):
        self.ready(NEW, NEW, CLOCK, PARTIAL, CLOCK, PARTIAL, CANCELED, HISTORY, CLOCK, HISTORY, 429)
        with patch.object(self.stop, "wait", side_effect=self.advance) as wait:
            with self.assertRaisesRegex(TradingError, "Unresolved Biconomy fills"):
                self.run_order()
            wait.assert_called_once()
        self.assertEqual([c.args[1].split("/")[-1] for c in self.writes()], ["order", "cancelOrder"])
        self.assertIn("orderTrades", self.conn.request.call_args.args[1])
        (ticket,) = outstanding(self.profile)
        self.assertTrue(last_report(self.profile, ticket).terminal)
        self.assertIsNone(pending_fee(self.profile, ticket))

    def test_zero_fee_retry_cannot_clear_buyback_after_positive_ack(self):
        ack = dict(
            NEW,
            price="0.5499",
            status="FILLED",
            filledAmount="3",
            filledTotal="1.62",
            left="0",
            fee="0.00162",
        )
        final = dict(ack, finishTime=EPOCH + 5)
        row = dict(TRADE, amount="3", total="1.62", fee=ack["fee"])
        stale = (CLOCK, dict(final, fee="0"), [dict(row, fee="0")])
        self.ready(ack, final, *stale)
        with patch.object(self.stop, "wait", return_value=True) as wait:
            with self.assertRaisesRegex(TradingError, "Unresolved Biconomy fills"):
                self.run_order("Buyback")
            wait.assert_not_called()
        self.assertEqual(len(self.writes()), 1)
        (ticket,) = outstanding(self.profile)
        self.replies(*stale)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(last_report(self.profile, ticket).fee, D(ack["fee"]))
        self.replies(CLOCK, final, [row])
        with self.assertRaisesRegex(TradingError, "fee currency"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(pending_fee(self.profile, ticket), D(ack["fee"]))
        self.assertFalse(self.writes())

    def test_larger_final_fill_survives_retry_and_consumes_limit_value(self):
        self.prior()
        small = dict(HISTORY, fee="0")
        full = dict(small, status="FILLED", filledAmount="3", filledTotal="1.62")
        self.replies(CLOCK, 400103, small, CLOCK, full)
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertEqual(last_report(self.profile, BUY).filled, 3)
        self.replies(CLOCK, small, [dict(TRADE, fee="0")])
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        with self.assertRaisesRegex(TradingError, "Resolve open"):
            self.run_order()
        self.assertFalse(self.writes())
        self.replies(CLOCK, full, [dict(TRADE, fee="0", amount="3", total="1.62")])
        trading.resolve(self.profile, self.entry, "Biconomy", cancel=False)
        self.assertFalse(outstanding(self.profile))
        self.ready()
        market = self.client.preflight()
        limits = live_limits.Limits(D(0), D(20), D(2), D(2))
        position = live_limits.assess(self.profile, limits, market, (), market.fee, venue="Biconomy")
        self.assertEqual(position.used, D("1.65"))

    def test_only_known_placement_refusals_release_reservation(self):
        for code in (400112, 400100):
            self.ready(code)
            with self.assertRaises(trade.OrderRejected):
                self.run_order()
            self.assertIn(f"Rejected {code}", history(self.profile))
            self.assertFalse(outstanding(self.profile))
            self.assertEqual(len(self.writes()), 1)
        self.ready(TimeoutError())
        with self.assertRaisesRegex(TradingError, "Unresolved"):
            self.run_order()
        self.assertEqual(len(outstanding(self.profile)), 1)
        self.assertEqual(len(self.writes()), 1)

    def test_session_holds_until_fee_verified_then_checks_actual_balances_and_turnover(self):
        limits = live_limits.Limits(D(0), D(20), D(4), D(2))
        plan = trading.Plan("Biconomy", "Limit buy", D(3), 1, D("0.4"), BUY.price, limits=limits)
        filled = dict(
            NEW, status="FILLED", filledAmount="3", filledTotal="1.62", left="0", fee="0.00162"
        )
        final = dict(filled, finishTime=EPOCH + 5)
        row = dict(TRADE, amount="3", total="1.62", fee="0.00162")
        self.ready(filled, final, CLOCK, final, [row])
        session = trading.Session(self.profile, self.entry, plan, self.stop, lambda _: None)
        with self.assertRaisesRegex(TradingError, "fee currency"):
            session.run()
        self.assertEqual(len(self.writes()), 1)
        (ticket,) = outstanding(self.profile)
        self.assertEqual(pending_fee(self.profile, ticket), D("0.00162"))
        confirm_fee(self.profile, self.entry.key, ticket, "USDT")
        self.assertFalse(outstanding(self.profile))
        self.ready()
        market = self.client.preflight()
        with self.assertRaisesRegex(TradingError, "balances differ"):
            live_limits.assess(self.profile, limits, market, (), market.fee, venue="Biconomy")
        adjusted = replace(
            market, firo=D(12), total_firo=D("12.05"), usdt=D("13.37838"), total_usdt=D("14.37838")
        )
        position = live_limits.assess(self.profile, limits, adjusted, (), market.fee, venue="Biconomy")
        self.assertEqual(position.used, D("1.65"))  # limit value, not the more favorable execution

    def test_fee_quantity_id_and_price_mismatches_block_settlement(self):
        self.prior(FILLED_ONE)
        for rows in (
            [],
            [TRADE, TRADE],
            [dict(TRADE, id=0)],
            [dict(TRADE, orderId=4)],
            [dict(TRADE, price="0.59", total="0.59")],
            [dict(TRADE, fee="0")],
            [dict(TRADE, role="OTHER")],
            [dict(TRADE, amount="0.5", total="0.27")],
            [dict(TRADE, side="SELL")],
            [dict(TRADE, time=EPOCH - 1)],
        ):
            self.replies(CLOCK, PARTIAL, rows)
            with self.subTest(rows=rows), self.assertRaises(BiconomyError):
                self.client.fills(BUY, FILLED_ONE)
            self.assertFalse(self.writes())

    def test_ordinary_polls_leave_clock_slots_for_both_cancellations(self):
        for _ in range(3):
            trade._budget("time", False)
        with self.assertRaises(BiconomyError):
            trade._budget("time", False)
        for _ in range(2):
            trade._budget("time", True)
        with self.assertRaises(BiconomyError):
            trade._budget("time", True)

    def test_error_envelope_is_sanitized_and_429_blocks_next_request(self):
        self.replies(429)
        with self.assertRaises(BiconomyError) as err:
            self.client.preflight()
        self.assertNotIn(self.entry.secret, str(err.exception))
        self.assertEqual(err.exception.retry_after, 1)
        with self.assertRaises(BiconomyError):
            self.client.server_ms()
        self.conn.request.assert_called_once()
