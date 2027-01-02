"""The suite's own safety net: no real network, and no silent failure in a borrowed fixture."""

import socket
import unittest

import tests
from tests import borrow


class OfflineHookTests(unittest.TestCase):
    def setUp(self):
        # Refusals made on purpose here must not fail a later test's guard check.
        self.addCleanup(tests.refused.clear)
        self.assertEqual(tests.refused, [])

    def test_public_targets_are_refused_and_recorded(self):
        probe = socket.socket()
        self.addCleanup(probe.close)
        attempts = (
            ("socket.getaddrinfo", ("api.mexc.com", 443, 0, 1, 0), "api.mexc.com"),
            ("socket.getaddrinfo", (b"api.nonkyc.io", 443, 0, 1, 0), "api.nonkyc.io"),
            ("socket.gethostbyname", ("example.invalid",), "example.invalid"),
            ("socket.gethostbyaddr", ("192.0.2.1",), "192.0.2.1"),
            ("socket.connect", (probe, ("192.0.2.1", 443)), "192.0.2.1"),
            ("socket.connect", (probe, ("2001:db8::1", 443, 0, 0)), "2001:db8::1"),
            ("socket.sendto", (probe, ("192.0.2.1", 53)), "192.0.2.1"),
            ("socket.sendmsg", (probe, ("192.0.2.1", 53)), "192.0.2.1"),
            ("socket.getnameinfo", (("192.0.2.1", 53),), "192.0.2.1"),
            # An address that names no host is not a local one.
            ("socket.connect", (probe, ()), ""),
        )
        for event, args, host in attempts:
            with self.subTest(event=event, host=host), self.assertRaises(PermissionError):
                tests._offline(event, args)
        self.assertEqual(
            [(event, host) for event, host, _ in tests.refused], [(a[0], a[2]) for a in attempts]
        )
        self.assertTrue(all(isinstance(thread, str) and thread for _, _, thread in tests.refused))

    def test_the_real_socket_calls_reach_the_hook(self):
        # Reserved documentation names and addresses. Nothing leaves this computer either way.
        with self.assertRaises(PermissionError):
            socket.getaddrinfo("example.invalid", 443)
        with socket.socket() as probe, self.assertRaises(PermissionError):
            probe.connect(("192.0.2.1", 443))
        self.assertEqual(
            [event for event, _, _ in tests.refused], ["socket.getaddrinfo", "socket.connect"]
        )

    def test_this_computer_and_local_sockets_stay_reachable(self):
        probe = socket.socket()
        self.addCleanup(probe.close)
        for event, args in (
            ("socket.getaddrinfo", ("localhost", 0, 0, 0, 0)),
            ("socket.getaddrinfo", (None, 0, 0, 0, 0)),
            ("socket.getaddrinfo", ("127.0.0.1", 80, 0, 0, 0)),
            ("socket.getaddrinfo", ("::1", 80, 0, 0, 0)),
            # Windows builds a socket pair with a loopback connection.
            ("socket.connect", (probe, ("127.0.0.1", 49152))),
            ("socket.connect", (probe, ("::1", 49152, 0, 0))),
            ("socket.connect", (probe, "/tmp/local.sock")),
            ("socket.sendmsg", (probe, None)),
            ("socket.getnameinfo", (("127.0.0.1", 80),)),
            ("socket.bind", (probe, ("0.0.0.0", 0))),
            ("open", ("file", "r", 0)),
        ):
            with self.subTest(event=event, args=args[-1]):
                self.assertIsNone(tests._offline(event, args))
        left, right = socket.socketpair()
        left.close()
        right.close()
        self.assertEqual(tests.refused, [])


class Fixture(unittest.TestCase):
    """Stands in for a shared fixture whose own cleanup check fails. It holds no test itself."""

    broken = True

    def setUp(self):
        self.addCleanup(self.check)

    def check(self):
        self.assertFalse(self.broken, "The fixture's own check failed.")


class BorrowTests(unittest.TestCase):
    def outcome(self, broken):
        class Borrower(unittest.TestCase):
            def runTest(self):
                borrow(self, Fixture).broken = broken

        result = unittest.TestResult()
        Borrower().run(result)
        return result

    def test_a_failed_cleanup_of_a_borrowed_fixture_fails_the_borrowing_test(self):
        result = self.outcome(broken=True)
        self.assertFalse(result.wasSuccessful())
        self.assertIn("A cleanup of the borrowed fixture failed.", result.failures[0][1])

    def test_a_clean_borrowed_fixture_leaves_the_test_passing(self):
        self.assertTrue(self.outcome(broken=False).wasSuccessful())

    def test_without_the_helper_the_same_failure_is_dropped(self):
        # This is why the helper exists: a case that no runner runs has nowhere to report to.
        harness = Fixture()
        harness.setUp()
        self.assertFalse(harness.doCleanups())
