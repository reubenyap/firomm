"""Private wakes and stream lifecycle with fake transports and no account data."""

import json
import unittest
from threading import Event
from unittest.mock import Mock, call, patch

from websockets.exceptions import InvalidStatus
from websockets.sync.client import connect

from firomm import mexc_private as private
from firomm.mexc_http import MexcError
from firomm.mexc_wire import EXECUTIONS, MAX_FRAME, ORDERS, decode, order_changed
from firomm.vault import Entry


def frame(channel, body, *, symbol="FIROUSDT"):
    # Independent wire fixture. All length prefixes and sendTime fit in one byte.
    return (
        b"\x0a"
        + bytes([len(channel)])
        + channel.encode()
        + b"\x1a"
        + bytes([len(symbol)])
        + symbol.encode()
        + b"\x30\x01"
        + body
    )


def order(status):
    return b"\x82\x13\x05\x0a\x01x\x78" + bytes([status])


DEAL = b"\x92\x13\x06\x3a\x01y\x4a\x01x"


def ack(msg):
    return json.dumps({"id": 0, "code": 0, "msg": msg})


class WireTests(unittest.TestCase):
    def test_private_topics_are_distinct_from_public_and_only_wake_on_changes(self):
        self.assertEqual(ORDERS, "spot@private.orders.v3.api.pb")
        self.assertEqual(EXECUTIONS, "spot@private.deals.v3.api.pb")
        self.assertFalse(order_changed(frame(ORDERS, order(1))))
        # MEXC's order example has only clientId (tag 2), not id.
        self.assertTrue(order_changed(frame(ORDERS, b"\x82\x13\x05\x12\x01x\x78\x04")))
        for status in range(2, 6):
            self.assertTrue(order_changed(frame(ORDERS, order(status))))
        self.assertTrue(order_changed(frame(EXECUTIONS, DEAL)))
        for channel, body in ((ORDERS, order(3)), (EXECUTIONS, DEAL)):
            self.assertFalse(order_changed(frame(channel, body, symbol="BTCUSDT")))
            with self.assertRaises(ValueError):
                decode(frame(channel, body))

    def test_wrong_or_invalid_payloads_cannot_wake_a_session(self):
        for raw in (
            b"",
            b"\xff",
            b"x" * (MAX_FRAME + 1),
            frame(ORDERS, DEAL),
            frame(EXECUTIONS, order(2)),
            frame(ORDERS, order(6)),
            frame(ORDERS, order(4) + DEAL),
            frame(EXECUTIONS, DEAL, symbol=""),
            frame(ORDERS, b""),
            frame("other", order(2)),
            frame(EXECUTIONS, b"\x92\x13\x03\x3a\x01y"),
        ):
            with self.assertRaises(ValueError):
                order_changed(raw)


class PrivateStreamTests(unittest.TestCase):
    def setUp(self):
        self.net = self.enterContext(patch("socket.socket", side_effect=AssertionError))
        self.dns = self.enterContext(patch("socket.getaddrinfo", side_effect=AssertionError))
        self.dial = self.enterContext(patch.object(private.offline, "mexc_socket"))
        self.tls = self.enterContext(patch.object(private.offline, "client_tls"))
        self.connect = self.enterContext(patch.object(private, "connect"))
        self.ws = self.connect.return_value
        self.factory = self.enterContext(patch.object(private, "Client"))
        self.client = self.factory.return_value
        self.key = "stream" * 8
        self.client.listen_key.return_value = self.key
        self.entry = Entry("example", "sample")
        self.stop = Event()
        self.messages = []
        self.stream = private.PrivateStream(self.entry, self.stop, self.messages.append)
        self.addCleanup(self.check)

    def check(self):
        self.stream.close()
        self.net.assert_not_called()
        self.dns.assert_not_called()
        self.assertNotIn(self.key, str(self.messages))
        self.assertNotIn(self.entry.key, str(self.messages))
        self.assertNotIn(self.entry.secret, str(self.messages))

    def test_connection_is_pinned_with_no_key_in_logs_or_cached_url(self):
        private._connect(self.dial.return_value, self.key, self.stop)
        (url,), options = self.connect.call_args
        self.assertEqual(url, "wss://wbs-api.mexc.com/ws")
        self.assertIs(options["sock"], self.dial.return_value)
        self.assertIs(options["ssl"], self.tls.return_value)
        self.assertEqual(options["server_hostname"], "wbs-api.mexc.com")
        self.assertIsNone(options["proxy"])
        self.assertIsNone(options["compression"])
        self.assertEqual(options["max_size"], MAX_FRAME)
        self.assertTrue(options["logger"].disabled)
        # Exercise the installed websockets factory signature and actual
        # protocol serializer, stopping just short of any real socket reads.
        with patch.object(private, "ClientConnection") as connection:
            connect(url, **options)
            tls = self.tls.return_value.wrap_socket
            tls.assert_called_once_with(self.dial.return_value, server_hostname="wbs-api.mexc.com")
            encrypted, protocol = connection.call_args.args
            self.assertIs(encrypted, tls.return_value)
            self.assertTrue(protocol.logger.disabled)
            self.assertEqual(protocol.connect().path, "/ws?listenKey=" + self.key)

    def test_shutdown_during_tls_does_not_attach_a_private_key(self):
        def wrap(socket, **options):
            self.stop.set()
            return socket

        self.tls.return_value.wrap_socket.side_effect = wrap
        with (
            patch.object(private, "connect", connect),
            patch.object(private, "ClientConnection") as connection,
            self.assertRaises(InterruptedError),
        ):
            private._connect(self.dial.return_value, self.key, self.stop)
        connection.assert_not_called()
        self.dial.return_value.close.assert_called_once()

    def test_worker_waits_for_both_channels_and_coalesces_repeated_fills(self):
        both = Event()
        events = iter([ack(ORDERS), ack(EXECUTIONS), frame(ORDERS, order(3)), frame(EXECUTIONS, DEAL)])

        def receive(timeout):
            event = next(events, None)
            if event is None:
                both.set()
                self.stream._closing.wait(timeout)
                raise TimeoutError
            return event

        self.ws.recv.side_effect = receive
        self.factory.assert_not_called()
        self.stream.start()
        self.assertTrue(both.wait(2))
        self.assertTrue(self.stream.online.is_set())
        self.assertTrue(self.stream.changed.is_set())
        self.stream.close()
        self.assertFalse(self.stream.online.is_set())
        self.assertFalse(self.stream._thread.is_alive())
        self.factory.assert_called_once_with(self.entry, self.stream)
        self.assertEqual(
            self.client.listen_key.call_args_list, [call("POST"), call("DELETE", self.key)]
        )
        self.dial.assert_called_once_with("wbs-api.mexc.com", timeout=3)
        self.ws.close.assert_called_once()
        self.dial.return_value.close.assert_called_once()
        self.assertEqual(
            [json.loads(c.args[0]) for c in self.ws.send.call_args_list],
            [{"method": "SUBSCRIPTION", "params": [name]} for name in (ORDERS, EXECUTIONS)],
        )

    def test_auth_failure_or_preexisting_stop_cannot_open_a_socket(self):
        self.stop.set()
        self.stream._run(self.entry)
        self.factory.assert_not_called()
        self.stop.clear()
        self.client.listen_key.side_effect = MexcError(self.key, status=401)
        self.stream._run(self.entry)
        self.client.listen_key.assert_called_once_with("POST")
        self.dial.assert_not_called()
        self.assertIn("REST", self.messages[-1])

    def test_denied_handshake_never_retries_or_exposes_response(self):
        response = Mock(status_code=429)
        response.headers.get_all.return_value = ["120"]
        self.connect.side_effect = InvalidStatus(response)
        with patch.object(private, "defer_reads") as defer:
            self.stream._run(self.entry)
            defer.assert_any_call(120)
        self.connect.assert_called_once()
        self.dial.return_value.close.assert_called_once()
        self.client.listen_key.assert_called_once_with("POST")
        self.assertTrue(self.stop.is_set())
        self.assertTrue(self.stream.throttled)
        self.assertEqual(self.messages, [private.THROTTLED])

    def test_private_control_throttle_stops_session_before_socket_cleanup(self):
        self.ws.recv.side_effect = [ack(ORDERS), ack(EXECUTIONS), json.dumps({"code": 418})]
        closed = []
        self.ws.close.side_effect = lambda: closed.append(self.stop.is_set())
        with patch("firomm.mexc_feed.defer_reads") as defer:
            self.stream._run(self.entry)
            defer.assert_called_once_with(60)
        self.assertEqual(closed, [True])
        self.assertTrue(self.stream.throttled)
        self.assertIn("Check MEXC directly", self.messages[-1])
        self.assertNotIn(private._FALLBACK, self.messages)
        self.client.listen_key.assert_called_once_with("POST")

    def test_throttled_listen_key_stops_session_without_promising_fallback(self):
        self.client.listen_key.side_effect = MexcError(self.key, status=429, retry_after=60)
        self.stream._run(self.entry)
        self.assertTrue(self.stop.is_set())
        self.assertTrue(self.stream.throttled)
        self.assertEqual(self.messages, [private.THROTTLED])
        self.dial.assert_not_called()

    def test_stop_during_recv_preserves_private_control_cooldown(self):
        def receive(timeout):
            self.stop.set()
            return json.dumps({"code": 429})

        self.ws.recv.side_effect = receive
        with patch("firomm.mexc_feed.defer_reads") as defer:
            self.stream.start()
            self.assertTrue(self.stop.wait(2))
            self.stream.close()
            defer.assert_called_once_with(60)
        self.assertTrue(self.stream.throttled)
        self.assertEqual(self.messages, [private.THROTTLED])
        self.client.listen_key.assert_called_once_with("POST")

    def test_cleanup_cooldown_also_interrupts_rest_fallback(self):
        self.connect.side_effect = RuntimeError(self.key)
        self.client.listen_key.side_effect = [self.key, MexcError(self.key, status=503, retry_after=60)]
        self.stream._run(self.entry)
        self.assertTrue(self.stop.is_set())
        self.assertEqual(self.messages[-1], private.THROTTLED)

    def test_unrelated_handshake_error_cannot_impose_a_rest_cooldown(self):
        response = Mock(status_code=503)
        response.headers.get_all.return_value = ["999999999"]
        self.connect.side_effect = InvalidStatus(response)
        with patch.object(private, "defer_reads") as defer:
            self.stream._run(self.entry)
            defer.assert_not_called()

    def test_disconnected_confirmed_stream_wakes_rest_to_cover_possible_gap(self):
        self.ws.recv.side_effect = [ack(ORDERS), ack(EXECUTIONS), ConnectionResetError(self.key)]
        with patch.object(self.stream._closing, "wait", return_value=True):
            self.stream._run(self.entry)
        self.assertTrue(self.stream.changed.is_set())
        self.assertFalse(self.stream.online.is_set())

    def test_rejected_or_malformed_subscription_stays_offline(self):
        for reply in (ack(ORDERS), ack(self.key), json.dumps({"code": 401, "msg": self.key}), b"\xff"):
            self.ws.recv.side_effect = [ack(ORDERS), reply]
            self.stream._run(self.entry)
            self.assertFalse(self.stream.changed.is_set())
            self.assertFalse(self.stream.online.is_set())
            self.assertEqual(self.messages, [private._FALLBACK])
            self.messages.clear()

    def test_transport_reconnect_reuses_one_key_and_closes_every_socket(self):
        self.ws.recv.side_effect = [ConnectionResetError(self.key), RuntimeError(self.key)]
        with patch.object(self.stream._closing, "wait", return_value=False) as wait:
            self.stream._run(self.entry)
            wait.assert_called_once_with(1)
        self.assertEqual(self.ws.close.call_count, 2)
        self.assertEqual(self.dial.return_value.close.call_count, 2)
        self.assertEqual(
            self.client.listen_key.call_args_list, [call("POST"), call("DELETE", self.key)]
        )
        self.assertFalse(self.stream.online.is_set())

    def test_heartbeat_and_renewal_are_bounded(self):
        with patch.object(private, "time") as clock:
            now = 0
            clock.monotonic.side_effect = lambda: now
            events = iter(
                [(1, ack(ORDERS)), (15, ack(EXECUTIONS)), (16, ack("PONG")), (1800, None), (1806, None)]
            )

            def receive(timeout):
                nonlocal now
                now, event = next(events)
                if not event:
                    raise TimeoutError
                return event

            self.ws.recv.side_effect = receive
            with patch.object(self.stream._closing, "wait", return_value=True) as wait:
                self.stream._run(self.entry)
                wait.assert_called_once_with(1)
            self.assertFalse(self.stream.online.is_set())
            self.assertEqual(self.ws.send.call_args_list.count(call('{"method":"PING"}')), 2)
            self.assertEqual(
                self.client.listen_key.call_args_list,
                [call("POST"), call("PUT", self.key), call("DELETE", self.key)],
            )

    def test_close_allows_time_for_authenticated_key_deletion(self):
        issued = Event()
        deleted = Event()

        def listen(method, key=None):
            if method == "POST":
                self.stop.set()
                issued.set()
                return self.key
            # Simulate a slow permission check before the signed DELETE.
            self.stream._finished.wait(2.1)
            if method == "DELETE" and key == self.key and not self.stream.is_set():
                deleted.set()

        self.client.listen_key.side_effect = listen
        self.stream.start()
        self.assertTrue(issued.wait(2))
        self.stream.close()
        self.assertTrue(deleted.is_set())

    def test_stop_before_auth_completes_skips_socket_and_defers_key_cleanup(self):
        issued = Event()

        def issue(method, key=None):
            self.stop.set()
            issued.set()
            return self.key

        self.client.listen_key.side_effect = issue
        self.stream.start()
        self.assertTrue(issued.wait(2))
        self.client.listen_key.assert_called_once_with("POST")
        self.stream.close()
        self.assertEqual(
            self.client.listen_key.call_args_list, [call("POST"), call("DELETE", self.key)]
        )
        self.dial.assert_not_called()
        self.assertFalse(self.messages)

    def test_a_stopped_stream_waits_without_a_limit_for_the_session_to_close_it(self):
        def issue(method, key=None):
            self.stop.set()
            return self.key

        self.client.listen_key.side_effect = issue
        with patch.object(self.stream._closing, "wait", return_value=True) as wait:
            self.stream._run(self.entry)
        # Order cleanup can retry for minutes. The key is deleted whenever that has ended.
        wait.assert_called_once_with()
        self.assertEqual(
            self.client.listen_key.call_args_list, [call("POST"), call("DELETE", self.key)]
        )
        self.dial.assert_not_called()
