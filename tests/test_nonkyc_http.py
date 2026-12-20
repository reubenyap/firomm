"""NonKYC REST v2 examples with synthetic balances and ephemeral signing keys."""

import hmac
import json
import os
import unittest
from collections import deque
from decimal import Decimal as D
from io import BytesIO
from threading import Event
from unittest.mock import patch

from firomm import nonkyc_http as api
from firomm.model import EPOCH
from firomm.reads import _LIMIT
from firomm.vault import Entry


def fixtures():
    return [
        {"serverTime": EPOCH},
        [{"asset": "FIRO", "available": "12.1", "held": "2", "pending": "0.7", "assetid": "id"}],
        {"makerFee": "0.15", "takerFee": "0.2"},
        [
            {
                "id": "private-order-id",
                "symbol": "FIRO/USDT",
                "side": "BUY",
                "isActive": True,
                "status": "Partly Filled",
                "price": "0.55",
                "quantity": "12",
                "executedQuantity": "2",
                "timestamp": EPOCH - 10,
            }
        ],
        [
            {
                "id": "private-fill-id",
                "market": {"symbol": "FIRO/USDT"},
                "orderid": "private-order-id",
                "side": "Sell",
                "price": "0.6",
                "quantity": "2",
                "fee": "0.0024",
                "alternateFeeAsset": None,
                "alternateFee": None,
                "timestamp": EPOCH - 3,
            }
        ],
    ]


class ReadTests(unittest.TestCase):
    def setUp(self):
        self.entry = Entry(os.urandom(24).hex(), os.urandom(32).hex())
        self.enterContext(patch.object(api, "_recent", deque()))
        self.enterContext(patch.object(api, "_last_nonce", 0))
        self.enterContext(patch.object(api, "_retry_at", 0))
        self.enterContext(patch.object(api, "client_tls"))
        self.client = self.enterContext(patch.object(api, "_Connection")).return_value
        self.response = self.client.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0
        self.data = fixtures()
        self.response.read.side_effect = lambda *_: json.dumps(self.data.pop(0)).encode()

    def test_sign_exact_url_on_fixed_private_gets_only(self):
        with patch.object(api.time, "monotonic", return_value=10):
            result = api.read_account(self.entry, Event())
        self.assertEqual(result.at, EPOCH)
        self.assertEqual(
            result.balances, (("FIRO", D("12.1"), D(2), D("0.7")), ("USDT", None, None, None))
        )
        self.assertEqual((result.maker, result.taker), (D(".0015"), D(".002")))
        self.assertEqual(result.orders, ((EPOCH - 10, "BUY", D(".55"), D(12), D(2)),))
        self.assertEqual(result.fills, ((EPOCH - 3, "SELL", D(".6"), D(2), D(".0024"), "USDT"),))
        for value in (self.entry.key, self.entry.secret, "private-order-id", "private-fill-id"):
            self.assertFalse(value in str(vars(result)))
        self.assertEqual(
            [call.args for call in self.client.request.call_args_list],
            [
                ("GET", "/api/v2/time"),
                ("GET", "/api/v2/balances?tickerlist=FIRO%2CUSDT"),
                ("GET", "/api/v2/tradingfees"),
                (
                    "GET",
                    "/api/v2/account/orders?market=FIRO%2FUSDT&status=active&type=standard&limit=3000",
                ),
                ("GET", "/api/v2/account/trades?market=FIRO%2FUSDT&type=spot&limit=50"),
            ],
        )
        for i, call in enumerate(self.client.request.call_args_list):
            self.assertFalse(self.entry.secret in str(call))
            headers = call.kwargs["headers"]
            if not i:
                self.assertFalse(any(header.startswith("X-API-") for header in headers))
                continue
            self.assertTrue(headers["X-API-KEY"] == self.entry.key)
            nonce = headers["X-API-NONCE"]
            self.assertEqual(nonce, str(EPOCH + i - 1))
            message = self.entry.key + "https://api.nonkyc.io" + call.args[1] + nonce
            digest = hmac.digest(self.entry.secret.encode(), message.encode(), "sha256").hex()
            self.assertTrue(hmac.compare_digest(digest, headers["X-API-SIGN"]))

    def test_key_check_only_reads_signed_balances_even_if_empty(self):
        self.data[1] = []
        self.assertIsNone(api.check_key(self.entry, Event()))
        self.assertEqual(
            [call.args for call in self.client.request.call_args_list],
            [("GET", "/api/v2/time"), ("GET", "/api/v2/balances?tickerlist=FIRO%2CUSDT")],
        )
        self.assertIn("X-API-SIGN", self.client.request.call_args.kwargs["headers"])

    def test_key_check_rejects_invalid_balances_without_echoing_response(self):
        balance = self.data[1][0]
        for reply in ({"message": self.entry.secret}, [dict(balance, available="-1")], [balance] * 2):
            self.data = [fixtures()[0], reply]
            with self.assertRaises(api.NonKycError) as raised:
                api.check_key(self.entry, Event())
            self.assertFalse(self.entry.secret in str(raised.exception))

    def test_allowlist_cannot_be_crossed_or_extended_with_query_text(self):
        self.assertEqual(set(api._PUBLIC), {"time", "market", "depth"})
        self.assertEqual(set(api._PRIVATE), {"balances", "fees", "orders", "trades"})
        for name in (*api._PRIVATE, "createorder", "cancelorder", "createwithdrawal", "time?x=1", []):
            with self.subTest(name=name), self.assertRaises(api.NonKycError):
                api.public_get(name)
        for name in (*api._PUBLIC, "createorder", "cancelorder", "createwithdrawal", "../balances"):
            with self.subTest(name=name), self.assertRaises(api.NonKycError):
                api._get(name, entry=self.entry, timestamp=EPOCH)
        self.client.request.assert_not_called()
        self.data = [{"minQuote": 0.15}, {}]
        self.assertEqual(api.public_get("market")["minQuote"], D(".15"))
        api.public_get("depth")
        self.assertEqual(
            [call.args for call in self.client.request.call_args_list],
            [
                ("GET", "/api/v2/market/info?symbol=FIRO%2FUSDT"),
                ("GET", "/api/v2/market/orderbook?symbol=FIRO%2FUSDT&limit=100"),
            ],
        )
        for call in self.client.request.call_args_list:
            self.assertFalse(any(header.startswith("X-API-") for header in call.kwargs["headers"]))

    def test_reject_wrong_symbol_pool_inactive_orders_and_malformed_values(self):
        for index, update in (
            (0, {"serverTime": True}),
            (1, {"asset": "BTC"}),
            (1, {"available": "-1"}),
            (1, {"pending": "Infinity"}),
            (2, {"makerFee": 100}),
            (2, {"takerFee": "NaN"}),
            (3, {"symbol": "BTC/USDT"}),
            (3, {"isActive": 1}),
            (3, {"status": "Cancelled"}),
            (3, {"triggerPrice": "0.55"}),
            (3, {"executedQuantity": "12"}),
            (3, {"price": "N/A"}),
            (4, {"market": {"symbol": "FIRO/BTC"}}),
            (4, {"pool": {"symbol": "FIRO/USDT"}}),
            (4, {"side": "Unknown"}),
            (4, {"alternateFee": "1"}),
            (4, {"alternateFeeAsset": "id"}),
            (4, {"timestamp": "invalid"}),
        ):
            with self.subTest(index=index, update=update), self.assertRaises(api.NonKycError):
                api._recent.clear()
                self.data = fixtures()
                section = self.data[index]
                (section[0] if isinstance(section, list) else section).update(update)
                api.read_account(self.entry, Event())
        for index, count in ((1, 2), (3, 3001), (4, 51)):
            with self.subTest(count=count), self.assertRaises(api.NonKycError):
                api._recent.clear()
                self.data = fixtures()
                self.data[index] *= count
                api.read_account(self.entry, Event())

    def test_alternate_fees_and_self_trades_do_not_imply_quote_currency_or_one_side(self):
        self.data[4][0].update(side="Buy&Sell", alternateFeeAsset="asset-id", alternateFee="0.125")
        result = api.read_account(self.entry, Event())
        self.assertEqual(result.fills[0][1], "BUY&SELL")
        self.assertEqual(result.fills[0][4:], (D(".125"), "Alternate"))
        self.assertNotIn("asset-id", str(vars(result)))

    def test_cancel_during_header_read_keeps_the_service_cooldown(self):
        for status in (418, 429, 503):
            with self.subTest(status=status):
                api._retry_at = 0
                cancelled = Event()
                self.response.status = status
                self.response.getheader.return_value = "120"

                def headers(cancelled=cancelled):
                    cancelled.set()
                    return self.response

                self.client.getresponse.return_value.__enter__.side_effect = headers
                with self.assertRaises(api.NonKycError):
                    api.read_account(self.entry, cancelled)
                with self.assertRaises(api.NonKycError) as retry:
                    api._budget()
                self.assertGreaterEqual(retry.exception.retry_after, 119)
                self.response.read.assert_not_called()

    def test_service_retry_instruction_defers_all_requests(self):
        self.response.status = 503
        self.response.getheader.return_value = "7200"
        with self.assertRaises(api.NonKycError) as caught:
            api.public_get("depth")
        self.assertEqual(caught.exception.retry_after, 7200)
        with self.assertRaises(api.NonKycError):
            api.read_account(self.entry, Event())
        self.client.request.assert_called_once()

    def test_rate_limit_shared_and_errors_redacted(self):
        self.response.status = 429
        self.response.getheader.return_value = "97"
        with self.assertRaises(api.NonKycError) as caught:
            api.public_get("depth")
        self.assertEqual(caught.exception.retry_after, 97)
        self.response.status = 200
        with self.assertRaises(api.NonKycError):
            api.read_account(self.entry, Event())
        self.assertEqual(self.client.request.call_count, 1)
        self.response.read.assert_not_called()
        api._retry_at = 0
        for body in (
            b'{"serverTime": 1, "serverTime": 2}',
            b'{"serverTime": 1, "extra": NaN}',
            b"x" * (_LIMIT + 1),
            json.dumps({"error": {"message": self.entry.secret}}).encode(),
            OSError(self.entry.key),
        ):
            self.response.read.side_effect = [body]
            with self.assertRaises(api.NonKycError) as caught:
                api.read_account(self.entry, Event())
            self.assertFalse(self.entry.key in str(caught.exception))
            self.assertFalse(self.entry.secret in str(caught.exception))

    def test_date_rate_limit_and_local_budget_block_dispatch(self):
        self.response.status = 429
        self.response.getheader.return_value = "Thu, 01 Jan 1970 00:03:00 GMT"
        with (
            patch.object(api.time, "time", return_value=0),
            self.assertRaises(api.NonKycError) as caught,
        ):
            api.public_get("depth")
        self.assertGreaterEqual(caught.exception.retry_after, 180)
        api._retry_at = 0
        api._recent.clear()
        with patch.object(api.time, "monotonic", return_value=10) as clock:
            for _ in range(17):
                api._budget()
            clock.return_value = 10.1
            for deadline, delay in ((0, 10), (12, 10), (30, 20)):
                api._retry_at = deadline
                with self.assertRaises(api.NonKycError) as caught:
                    api.public_get("time")
                self.assertEqual(caught.exception.status, 429)
                self.assertEqual(caught.exception.retry_after, delay)
            clock.return_value = 30
            api._budget()
        self.client.request.assert_called_once()

    def test_reserved_cancel_capacity_still_obeys_total_and_server_limits(self):
        with patch.object(api.time, "monotonic", return_value=10) as clock:
            for _ in range(17):
                api._budget()
            with self.assertRaises(api.NonKycError):
                api.public_get("time")
            api.defer_reads(1)
            with self.assertRaises(api.NonKycError):
                api._budget(cancellation=True)
            clock.return_value = 11
            for _ in range(8):
                api._budget(cancellation=True)
            with self.assertRaises(api.NonKycError):
                api._budget(cancellation=True)
            clock.return_value = 20
            api._budget()
        self.client.request.assert_not_called()

    def test_read_delay_is_only_for_ordinary_capacity_and_never_spends_a_slot(self):
        with patch.object(api.time, "monotonic", return_value=10) as clock:
            for count in (0, -1, True, 18):
                with self.assertRaises(api.NonKycError):
                    api.read_delay(count)
            for _ in range(7):  # A preview followed by a range cycle.
                api._budget()
            clock.return_value = 12
            self.assertEqual(api.read_delay(16), 8)
            self.assertEqual(api.read_delay(8), 0)
            for _ in range(10):
                api._budget()
            for _ in range(8):
                api._budget(cancellation=True)
            self.assertEqual(api.read_delay(2), 10)
            self.assertEqual(len(api._recent), 25)
            clock.return_value = 20
            self.assertEqual(api.read_delay(1), 2)
            clock.return_value = 22
            self.assertEqual(api.read_delay(17), 0)
            api.defer_reads(60)
            with self.assertRaises(api.NonKycError) as caught:
                api.read_delay(1)
            self.assertEqual(caught.exception.retry_after, 60)

    def test_regressing_server_clock_does_not_send_a_stale_signature(self):
        api._last_nonce = EPOCH + 6000
        with self.assertRaisesRegex(api.NonKycError, "backwards"):
            api.read_account(self.entry, Event())
        self.client.request.assert_called_once()
        self.assertEqual(self.client.request.call_args.args, ("GET", "/api/v2/time"))

    def test_cancel_timeout_and_invalid_key_do_not_send_private_request(self):
        cancelled = Event()
        cancelled.set()
        with self.assertRaises(api.NonKycError):
            api.read_account(self.entry, cancelled)
        with self.assertRaises(api.NonKycError):
            api.read_account(Entry("invalid key", self.entry.secret), Event())
        with self.assertRaises(api.NonKycError):
            api.check_key(self.entry, cancelled)
        with self.assertRaises(api.NonKycError):
            api.check_key(Entry(self.entry.key), Event())
        self.client.request.assert_not_called()
        with patch.object(api.time, "monotonic", return_value=0) as clock:

            def late_read(*args):
                clock.return_value = 5.1
                return b"{}"

            self.response.read.side_effect = late_read
            with self.assertRaisesRegex(api.NonKycError, "timed out"):
                api.read_account(self.entry, Event())
        self.client.request.assert_called_once()
        self.client.close.assert_called_once()


class FramingTests(unittest.TestCase):
    def test_tls_target_on_signed_redirect_and_truncated_body(self):
        self.enterContext(patch.object(api, "_recent", deque()))
        self.enterContext(patch.object(api, "_last_nonce", 0))
        self.enterContext(patch.object(api, "nonkyc_socket"))
        tls = self.enterContext(patch.object(api, "client_tls")).return_value
        sock = tls.wrap_socket.return_value
        body = json.dumps({"serverTime": EPOCH}).encode()
        sock.makefile.side_effect = [
            BytesIO(f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body),
            BytesIO(b"HTTP/1.1 302 Found\r\nLocation: https://other.invalid/\r\n\r\n"),
            BytesIO(b"HTTP/1.1 200 OK\r\nContent-Length: 8\r\n\r\n{}"),
        ]
        entry = Entry(os.urandom(24).hex(), os.urandom(32).hex())
        with self.assertRaisesRegex(api.NonKycError, "302"):
            api.read_account(entry, Event())
        self.assertEqual(sock.sendall.call_count, 2)
        self.assertNotIn(b"X-API-KEY", sock.sendall.call_args_list[0].args[0])
        self.assertTrue(b"X-API-KEY" in sock.sendall.call_args_list[1].args[0])
        with self.assertRaises(api.NonKycError):
            api.public_get("time")
        for call in api.nonkyc_socket.call_args_list:
            self.assertEqual(call.args[0], "api.nonkyc.io")
        for call in tls.wrap_socket.call_args_list:
            self.assertEqual(call.kwargs["server_hostname"], "api.nonkyc.io")
