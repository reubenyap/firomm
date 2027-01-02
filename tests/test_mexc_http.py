"""Only mock reads. Never consult an installed profile or a live host."""

import hmac
import json
import os
import socket
import ssl
import unittest
from collections import deque
from decimal import Decimal as D
from io import BufferedReader, RawIOBase
from threading import Event, current_thread
from unittest.mock import Mock, patch
from urllib.parse import parse_qs

from firomm import mexc_http as api
from firomm.mexc_http import _Connection
from firomm.mexc_trade import Client
from firomm.model import EPOCH
from firomm.offline import client_tls, mexc_network, mexc_socket
from firomm.reads import _LIMIT, mexc_stream_request, order_json
from firomm.vault import Entry


def sample():
    return Entry(os.urandom(24).hex(), os.urandom(32).hex())


def fixtures(entry):
    return [
        {"serverTime": EPOCH},
        {
            "accessKey": entry.key,
            "permissions": "SPOT_DEAL_READ,SPOT_ACCOUNT_READ",
            "status": "VALID",
            "remainingValidity": -999,
        },
        {
            "accountType": "SPOT",
            "balances": [
                {"asset": "FIRO", "free": "44.25", "locked": "2"},
                {"asset": "OTHER", "free": "88", "locked": "0"},
            ],
        },
        {"code": 0, "data": {"makerCommission": 0, "takerCommission": 0.0005}},
        [
            {
                "symbol": "FIROUSDT",
                "side": "BUY",
                "price": "0.55",
                "origQty": "12",
                "executedQty": "2",
                "time": EPOCH,
            }
        ],
        [
            {
                "symbol": "FIROUSDT",
                "isBuyer": False,
                "price": "0.58",
                "qty": "2",
                "commission": "0.00058",
                "commissionAsset": "USDT",
                "time": EPOCH,
            }
        ],
    ]


def response_bytes(value):
    body = json.dumps(value).encode()
    return f"HTTP/1.1 200 OK\r\nContent-Length: {len(body)}\r\n\r\n".encode() + body


class TransportTests(unittest.TestCase):
    def setUp(self):
        self.entry = sample()
        self.enterContext(patch.object(api, "_recent", deque()))
        self.enterContext(patch.object(api, "_retry_at", 0))
        self.enterContext(patch.object(api, "client_tls"))
        self.client = self.enterContext(patch.object(api, "_Connection")).return_value
        self.response = self.client.getresponse.return_value.__enter__.return_value
        self.response.status = 200
        self.response.length = 0
        self.data = fixtures(self.entry)
        self.response.read.side_effect = lambda *_: json.dumps(self.data.pop(0)).encode()

    def wire(self):
        """Exercise real HTTP request/response framing above an in-memory TLS socket."""
        self.enterContext(patch.object(api, "_Connection", _Connection))
        self.enterContext(patch.object(api, "mexc_socket"))
        sock = Mock(spec=api._ReadSocket)

        class Stream(RawIOBase):
            def readable(self):
                return True

            def readinto(self, buffer):
                return api._ReadSocket.recv_into(sock, buffer)

        api.client_tls.return_value.wrap_socket.return_value = sock
        sock.makefile.side_effect = lambda *_: BufferedReader(Stream())
        sock.sendall.side_effect = lambda data: api._ReadSocket.sendall(sock, data)
        send = self.enterContext(patch.object(ssl.SSLSocket, "sendall"))
        read = self.enterContext(patch.object(ssl.SSLSocket, "recv_into"))
        return sock, send, read

    def test_only_signed_reads_and_no_secrets_in_results(self):
        result = api.read_account(self.entry, Event())
        self.assertEqual(result.balances, (("FIRO", D("44.25"), D(2)), ("USDT", None, None)))
        self.assertEqual(result.orders[0][4], 2)
        self.assertEqual(result.fills[0][1], "SELL")
        self.assertEqual(result.taker, D("0.0005"))
        for field in (self.entry.key, self.entry.secret, "OTHER"):
            self.assertFalse(field in str(vars(result)))
        routes = []
        for call in self.client.request.call_args_list:
            method, path = call.args
            self.assertEqual(method, "GET")
            endpoint, _, query = path.partition("?")
            routes.append(endpoint)
            headers = call.kwargs["headers"]
            self.assertFalse(self.entry.secret in str(call))
            if endpoint.endswith("/time"):
                self.assertNotIn("X-MEXC-APIKEY", headers)
                continue
            self.assertTrue(headers["X-MEXC-APIKEY"] == self.entry.key)
            unsigned, signature = query.rsplit("&signature=", 1)
            self.assertTrue(
                hmac.compare_digest(
                    signature,
                    hmac.digest(self.entry.secret.encode(), unsigned.encode(), "sha256").hex(),
                )
            )
            params = parse_qs(unsigned)
            self.assertEqual(params["recvWindow"], ["5000"])
            self.assertGreaterEqual(int(params["timestamp"][0]), EPOCH)
            if endpoint.endswith("apiKeyInfo"):
                self.assertTrue(params["accessKey"] == [self.entry.key])
            elif not endpoint.endswith("/account"):
                self.assertEqual(params["symbol"], ["FIROUSDT"])
        self.assertEqual(
            routes,
            [
                "/api/v3/" + name
                for name in ("time", "apiKeyInfo", "account", "tradeFee", "openOrders", "myTrades")
            ],
        )

    def test_check_key_only_reads_signed_key_info(self):
        self.assertIsNone(api.check_key(self.entry, Event()))
        first, second = self.client.request.call_args_list
        self.assertEqual(first.args, ("GET", "/api/v3/time"))
        self.assertEqual(second.args[0], "GET")
        self.assertEqual(second.args[1].partition("?")[0], "/api/v3/apiKeyInfo")
        self.assertTrue(second.kwargs["headers"]["X-MEXC-APIKEY"] == self.entry.key)
        self.assertTrue("&signature=" in second.args[1])

    def test_write_scope_and_unrecognized_key_info_block_later_calls(self):
        for changes in (
            {"permissions": "SPOT_ACCOUNT_READ,SPOT_DEAL_READ,SPOT_DEAL_WRITE"},
            {"permissions": "SPOT_ACCOUNT_READ,SPOT_DEAL_READ,SPOT_WITHDRAW_WRITE"},
            {"permissions": ""},
            {"status": "FROZEN"},
            {"remainingValidity": 0},
            {"remainingValidity": "0"},
            {"remainingValidity": -1},
            {"remainingValidity": None},
            {"accessKey": sample().key},
            {"apikey": sample().key},
        ):
            for operation in (api.read_account, api.check_key):
                self.data = fixtures(self.entry)
                self.data[1].update(changes)
                self.client.reset_mock()
                with self.assertRaises(api.MexcError):
                    operation(self.entry, Event())
                self.assertEqual(self.client.request.call_count, 2)

    def stream_reply(self, value, **changes):
        clock, info = fixtures(self.entry)[:2]
        info["permissions"] += ",SPOT_DEAL_WRITE"
        info.update(changes)
        self.data = [clock, info, value]

    def test_private_stream_signed_lifecycle_uses_only_its_key(self):
        owner = Client(self.entry, Event())
        key = os.urandom(32).hex()
        for method in ("POST", "PUT", "DELETE"):
            self.stream_reply({"listenKey": key})
            original = None if method == "POST" else key
            self.assertEqual(owner.listen_key(method, original), key)
            self.assertFalse(owner.post_attempted)
            clock, info, stream = self.client.request.call_args_list
            self.assertEqual(clock.args, ("GET", "/api/v3/time"))
            self.assertTrue(info.args[0] == "GET" and info.args[1].startswith("/api/v3/apiKeyInfo?"))
            self.assertEqual(stream.args[0], method)
            path, query = stream.args[1].split("?")
            self.assertEqual(path, "/api/v3/userDataStream")
            self.assertNotIn("body", stream.kwargs)
            self.assertNotIn(self.entry.secret, str(stream))
            self.assertEqual(stream.kwargs["headers"]["X-MEXC-APIKEY"], self.entry.key)
            message, signature = query.split("&signature=")
            self.assertEqual(
                signature, hmac.digest(self.entry.secret.encode(), message.encode(), "sha256").hex()
            )
            params = parse_qs(message)
            self.assertGreaterEqual(int(params.pop("timestamp")[0]), EPOCH)
            self.assertEqual(params.pop("recvWindow"), ["5000"])
            self.assertEqual(params, {"listenKey": [key]} if original else {})
            self.client.reset_mock()
        self.assertEqual(sum(weight for _, weight in api._recent), 9)
        with self.assertRaises(api.MexcError):
            owner.listen_key("DELETE", key)
        self.client.request.assert_not_called()

    def test_private_stream_rechecks_authority_and_only_manages_issued_key(self):
        owner = Client(self.entry, Event())
        key = os.urandom(32).hex()
        other = os.urandom(32).hex()
        self.stream_reply({"listenKey": key})
        owner.listen_key("POST")
        self.client.reset_mock()
        for method, value in (
            ("GET", None),
            ("POST", None),
            ("POST", key),
            ("PUT", None),
            ("PUT", other),
            ("DELETE", None),
            ("DELETE", other),
            ("DELETE", key + "&all=true"),
        ):
            with self.assertRaises(api.MexcError):
                owner.listen_key(method, value)
        with self.assertRaises(api.MexcError):
            Client(self.entry, Event()).listen_key("DELETE", key)
        self.client.request.assert_not_called()
        for method in ("POST", "PUT", "DELETE"):
            for changes in (
                {"permissions": "SPOT_ACCOUNT_READ,SPOT_DEAL_READ"},
                {"permissions": "SPOT_ACCOUNT_READ,SPOT_DEAL_READ,SPOT_DEAL_WRITE,SPOT_WITHDRAW_WRITE"},
                {"accessKey": sample().key},
                {"remainingValidity": 0},
            ):
                self.client.reset_mock()
                self.stream_reply({"listenKey": key}, **changes)
                with self.assertRaises(api.MexcError):
                    if method == "POST":
                        Client(self.entry, Event()).listen_key("POST")
                    else:
                        owner.listen_key(method, key)
                self.assertEqual(
                    [call.args[0] for call in self.client.request.call_args_list], ["GET", "GET"]
                )

    def test_private_stream_does_not_trust_unexpected_or_changed_keys(self):
        owner = Client(self.entry, Event())
        key = os.urandom(32).hex()
        for value in (
            None,
            [key],
            "x",
            key + "?",
            key + "\n",
            self.entry.key,
            self.entry.secret,
            key * 5,
        ):
            self.stream_reply({"listenKey": value})
            with self.assertRaises(api.MexcError) as raised:
                owner.listen_key("POST")
            for part in (self.entry.key, self.entry.secret, key):
                self.assertNotIn(part, str(raised.exception))
        self.stream_reply({"listenKey": key, "code": 400})
        with self.assertRaises(api.MexcError):
            owner.listen_key("POST")
        self.stream_reply({"listenKey": key})
        owner.listen_key("POST")
        for method in ("PUT", "DELETE"):
            self.stream_reply({"listenKey": os.urandom(32).hex()})
            with self.assertRaises(api.MexcError):
                owner.listen_key(method, key)
        self.stream_reply({"listenKey": key})
        owner.listen_key("DELETE", key)

    def test_stream_and_order_routes_are_disjoint(self):
        for method in ("POST", "PUT", "DELETE"):
            with self.assertRaises(api.MexcError):
                order_json(
                    api._open,
                    "/api/v3/userDataStream",
                    {},
                    error=api.MexcError,
                    account_time=None,
                    defer_reads=None,
                    method=method,
                )
        with self.assertRaises(api.MexcError):
            mexc_stream_request(
                api._open, "GET", "", {}, error=api.MexcError, account_time=None, defer_reads=None
            )
        self.client.request.assert_not_called()

    def test_stream_timeout_sanitizes_private_url_and_never_retries(self):
        owner = Client(self.entry, Event())
        key = os.urandom(32).hex()
        self.stream_reply({"listenKey": key})
        owner.listen_key("POST")
        self.client.reset_mock()

        def timeout(method, path, **kwargs):
            if method == "PUT":
                raise TimeoutError(path)

        self.client.request.side_effect = timeout
        self.stream_reply({"listenKey": key})
        with self.assertRaises(api.MexcError) as raised:
            owner.listen_key("PUT", key)
        self.assertNotIn(key, str(raised.exception))
        self.assertNotIn("signature", str(raised.exception))
        self.assertEqual(
            [call.args[0] for call in self.client.request.call_args_list], ["GET", "GET", "PUT"]
        )
        self.stream_reply({"listenKey": key})
        owner.listen_key("DELETE", key)

    def test_hint_poll_budget_reserves_cancel_history_and_stream_maintenance(self):
        with patch.object(api, "time") as clock:
            clock.monotonic.return_value = 10
            for count in (True, 0, 3):
                self.assertFalse(api.can_poll_orders(count))
            api._recent.extend(((0, 52), (1, 148)))
            self.assertTrue(api.can_poll_orders(2))
            self.assertEqual(list(api._recent), [(0, 52), (1, 148)])
            api._budget(1)
            self.assertFalse(api.can_poll_orders(2))
            self.assertTrue(api.can_poll_orders(1))
            api._budget(25)
            self.assertTrue(api.can_poll_orders(1))
            api._budget(1)
            self.assertFalse(api.can_poll_orders(1))
            clock.monotonic.return_value = 11
            self.assertTrue(api.can_poll_orders(2))
            api.defer_reads(10)
            self.assertFalse(api.can_poll_orders(1))

    def test_depth_wait_releases_only_the_needed_weight_and_never_bypasses_cooldown(self):
        with patch.object(api, "time") as clock:
            clock.monotonic.return_value = 10
            api._recent.extend(((1, 1), (2, 2), (9, 197)))
            self.assertEqual(api.depth_delay(), 2)
            self.assertEqual(len(api._recent), 3)
            clock.monotonic.return_value = 12
            self.assertEqual(api.depth_delay(), 0)
            api._budget(3)
            api.defer_reads(60)
            with self.assertRaises(api.MexcError):
                api.depth_delay()

    def test_fixed_public_request_allowlist(self):
        self.assertEqual(set(api._PUBLIC), {"time", "depth", "exchangeInfo", "defaultSymbols"})
        self.assertEqual(
            set(api._PRIVATE), {"account", "apiKeyInfo", "tradeFee", "openOrders", "myTrades"}
        )
        for name in ("order", "openOrders", "account", "time?trade=1", "../withdraw", "userDataStream"):
            with self.assertRaises(api.MexcError):
                api.public_get(name)
        self.client.request.assert_not_called()
        api.public_get("depth")
        self.assertEqual(
            self.client.request.call_args.args, ("GET", "/api/v3/depth?symbol=FIROUSDT&limit=5000")
        )

    def test_account_check_cancel_and_bad_response(self):
        flag = Event()
        flag.set()
        with self.assertRaises(api.MexcError):
            api.read_account(self.entry, flag)
        with self.assertRaises(api.MexcError):
            api.check_key(self.entry, flag)
        with self.assertRaises(api.MexcError):
            api.check_key(Entry(self.entry.key), Event())
        self.client.request.assert_not_called()
        self.data[-1][0]["symbol"] = "OTHER"
        with self.assertRaisesRegex(api.MexcError, "Unrecognized"):
            api.read_account(self.entry, Event())

    def test_reject_conflicting_fee_pair_and_extra_fills(self):
        account, fee, orders, fills = self.data[2:]
        fee["data"]["takerCommission"] = D(".0005")
        for response in (fee, fee["data"]):
            for symbol in (None, "", "OTHERUSDT"):
                response["symbol"] = symbol
                with self.subTest(symbol=symbol), self.assertRaises(ValueError):
                    api._parse(account, fee, orders, fills, EPOCH)
            response["symbol"] = "FIROUSDT"
        self.assertEqual(len(api._parse(account, fee, orders, fills * 50, EPOCH).fills), 50)
        with self.assertRaises(ValueError):
            api._parse(account, fee, orders, fills * 51, EPOCH)

    def test_reject_invalid_balance_assets_but_allow_unreported_assets(self):
        account, fee, orders, fills = self.data[2:]
        for asset in (None, 0, " ", []):
            account["balances"][0]["asset"] = asset
            with self.subTest(asset=asset), self.assertRaises(ValueError):
                api._parse(account, fee, orders, fills, EPOCH)
        account["balances"].pop(0)
        self.assertEqual(
            api.read_account(self.entry, Event()).balances,
            (("FIRO", None, None), ("USDT", None, None)),
        )

    def test_last_request_has_only_remaining_time_and_late_results_are_discarded(self):
        with patch.object(api, "time") as clock, patch.object(api, "_Connection") as connection:
            clock.monotonic.return_value = 0
            connection.return_value = self.client

            def delayed(*_):
                clock.monotonic.return_value = (24 / 5) * (7 - len(self.data))
                return json.dumps(self.data.pop(0)).encode()

            self.response.read.side_effect = delayed
            with self.assertRaisesRegex(api.MexcError, "timed out"):
                api.read_account(self.entry, Event())
            self.assertEqual(connection.call_args.kwargs["timeout"], 1)
            self.assertEqual(self.client.request.call_count, 6)

    def test_trickling_body_cannot_extend_account_deadline(self):
        sock, send, read = self.wire()
        clock = self.enterContext(patch.object(api, "time"))
        clock.monotonic.return_value = 0
        parts = [response_bytes(data) for data in self.data[:-1]]
        parts.append(b"HTTP/1.1 200 OK\r\nContent-Length: 100\r\n\r\n")

        def drip(buffer):
            # Five fast-enough responses consume 24 s. Then the server
            # dribbles one byte every 125 ms, never triggering idle timeout.
            if read.call_count <= 5:
                clock.monotonic.return_value = 24 * read.call_count / 5
            else:
                if read.call_count == 6:
                    sock.close.reset_mock()
                clock.monotonic.return_value += 0.125
            chunk = parts.pop(0) if parts else b" "
            buffer[: len(chunk)] = chunk
            return len(chunk)

        read.side_effect = drip
        with self.assertRaisesRegex(api.MexcError, "timed out"):
            api.read_account(self.entry, Event())
        self.assertEqual(clock.monotonic.return_value, 25)
        self.assertEqual(send.call_count, 6)
        self.assertTrue(sock.close.called)

    def test_cancel_during_tls_prevents_signed_dispatch(self):
        sock, send, read = self.wire()
        cancelled = Event()

        def time_response(buffer):
            chunk = response_bytes(self.data[0])
            buffer[: len(chunk)] = chunk
            return len(chunk)

        def handshake(*args, **kwargs):
            if send.called:
                cancelled.set()
            return sock

        read.side_effect = time_response
        api.client_tls.return_value.wrap_socket.side_effect = handshake
        with self.assertRaisesRegex(api.MexcError, "canceled"):
            api.read_account(self.entry, cancelled)
        self.assertEqual(send.call_count, 1)
        self.assertNotIn(b"X-MEXC-APIKEY", send.call_args.args[0])

    def test_cancel_during_stalled_headers_stops_the_reader(self):
        _, send, read = self.wire()
        cancelled = Event()

        def stall(buffer):
            cancelled.set()
            raise TimeoutError

        read.side_effect = stall
        with self.assertRaisesRegex(api.MexcError, "canceled"):
            api.read_account(self.entry, cancelled)
        self.assertEqual((send.call_count, read.call_count), (1, 1))

    def test_resolver_cannot_outlive_reader_budget_and_start_a_connection(self):
        release, started = Event(), Event()
        resolvers = []

        def slow_resolver(*args, **kwargs):
            resolvers.append(current_thread())
            if len(resolvers) == 2:
                started.set()
            release.wait(5)
            return [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]

        with (
            mexc_network(),
            patch("socket.getaddrinfo", side_effect=slow_resolver),
            patch("socket.socket") as create,
        ):
            try:
                for _ in range(2):
                    with self.assertRaises(TimeoutError):
                        mexc_socket("api.mexc.com", 0.05)
                self.assertTrue(started.wait(1))
                with self.assertRaisesRegex(TimeoutError, "still pending"):
                    mexc_socket("api.mexc.com", 0.05)
            finally:
                release.set()
                for resolver in resolvers:
                    resolver.join(1)
                    self.assertFalse(resolver.is_alive())
            self.assertEqual(len(resolvers), 2)
            create.assert_not_called()

    def test_no_redirect_or_error_echo_and_shared_throttling(self):
        self.response.status = 302
        with self.assertRaisesRegex(api.MexcError, "302"):
            api.public_get("depth")
        self.assertEqual(self.client.request.call_count, 1)
        self.response.read.assert_not_called()
        self.response.status = 429
        self.response.getheader.return_value = "25"
        with self.assertRaises(api.MexcError) as raised:
            api.public_get("time")
        self.assertEqual(raised.exception.retry_after, 25)
        with self.assertRaises(api.MexcError):
            api.read_account(self.entry, Event())
        self.assertEqual(self.client.request.call_count, 2)

    def test_retry_after_seconds_and_dates_cannot_disable_reads_indefinitely(self):
        for status, value in (
            (429, "999999999"),
            (418, "  1000000000 "),
            (429, "9" * 5000),
            (503, "Fri, 31 Dec 9999 23:59:59 GMT"),
        ):
            with self.subTest(status=status), patch.object(api, "_retry_at", 0):
                self.response.status = status
                self.response.getheader.return_value = value
                with patch("time.monotonic", return_value=100):
                    with self.assertRaises(api.MexcError) as raised:
                        api.public_get("time")
                    self.assertEqual(raised.exception.retry_after, 86400)
                    self.assertEqual(api._retry_at, 86500)
                with patch("time.monotonic", return_value=86500):
                    api._budget(1)

    def test_invalid_payloads_and_errors_are_redacted(self):
        for fault in (OSError(self.entry.secret), b'{"code":0,"code":1}', b"x" * (_LIMIT + 1)):
            self.response.read.side_effect = [fault]
            with self.assertRaises(api.MexcError) as raised:
                api.public_get("time")
            self.assertFalse(self.entry.secret in str(raised.exception))
            self.assertFalse(self.entry.key in str(raised.exception))

    def test_translated_destinations_must_also_be_public(self):
        with (
            mexc_network(),
            patch("socket.getaddrinfo") as resolve,
            patch("socket.socket") as create,
        ):
            for host in (
                "64:ff9b::127.0.0.1",
                "64:ff9b::192.168.1.1",
                "64:ff9b::169.254.1.1",
                "64:ff9b::224.0.0.1",
                "64:ff9b:1::1",
                "::ffff:224.0.0.1",
                "::ffff:10.0.0.1",
                "fec0::1",
                "::7f00:1",
            ):
                resolve.return_value = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", (host, 443, 0, 0))]
                with self.subTest(host=host), self.assertRaises(OSError):
                    mexc_socket("api.mexc.com", 5)
            create.assert_not_called()
            for host in ("64:ff9b::1.1.1.1", "2606:4700:4700::1111"):
                address = (host, 443, 0, 0)
                resolve.return_value = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", address)]
                with mexc_socket("api.mexc.com", 5):
                    create.return_value.connect.assert_called_with(address)

    def test_a_dead_first_address_leaves_time_for_the_next(self):
        dead, live = ("2606:4700:4700::1111", 443, 0, 0), ("1.1.1.1", 443)
        answers = [
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", dead),
            # Neither a wrong port nor a scoped address is tried or counted as the last one.
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.0.0.1", 80)),
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2606:4700:4700::1001", 443, 0, 7)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", live),
        ]
        with (
            mexc_network(),
            patch("socket.getaddrinfo", return_value=answers),
            patch("socket.socket") as create,
        ):
            sock = create.return_value
            sock.connect.side_effect = [TimeoutError, None]
            with mexc_socket("api.mexc.com", 60):
                self.assertEqual([c.args[0] for c in sock.connect.call_args_list], [dead, live])
            first, last, kept = (c.args[0] for c in sock.settimeout.call_args_list)
        self.assertTrue(29 < first <= 30)
        # The last usable address may use all that is left, and the caller gets a socket with that much.
        self.assertGreater(last, 30)
        self.assertEqual(kept, last)

    def test_address_families_alternate_before_four_are_kept(self):
        dead = [(f"2606:4700:4700::{n}", 443, 0, 0) for n in range(1, 6)]
        live = ("1.1.1.1", 443)
        answers = [(socket.AF_INET6, socket.SOCK_STREAM, 6, "", address) for address in dead]
        answers.append((socket.AF_INET, socket.SOCK_STREAM, 6, "", live))
        with (
            mexc_network(),
            patch("socket.getaddrinfo", return_value=answers),
            patch("socket.socket") as create,
        ):
            sock = create.return_value
            sock.connect.side_effect = [TimeoutError, None]
            with mexc_socket("api.mexc.com", 60):
                self.assertEqual([c.args[0] for c in sock.connect.call_args_list], [dead[0], live])
            sock.connect.side_effect = TimeoutError
            with self.assertRaises(OSError), mexc_socket("api.mexc.com", 60):
                pass
            self.assertEqual(sock.connect.call_count, 2 + 4)

    def test_only_dns_bound_public_hosts_use_tls(self):
        self.assertTrue(client_tls().check_hostname)
        self.assertEqual(client_tls().verify_mode, ssl.CERT_REQUIRED)
        with patch("socket.getaddrinfo") as resolve, patch("socket.socket") as create:
            with self.assertRaises(PermissionError):
                mexc_socket("api.mexc.com", 5)
            with mexc_network():
                with self.assertRaises(PermissionError):
                    mexc_socket("other.invalid", 5)
                resolve.assert_not_called()
                resolve.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("127.0.0.1", 443))]
                with self.assertRaises(OSError):
                    mexc_socket("api.mexc.com", 5)
                create.assert_not_called()
                resolve.return_value = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
                with mexc_socket("api.mexc.com", 5):
                    create.return_value.connect.assert_called_once_with(("1.1.1.1", 443))
            with self.assertRaises(PermissionError):
                mexc_socket("api.mexc.com", 5)
