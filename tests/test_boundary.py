"""Only opt-in exchange clients can use the network. Paper tests run offline."""

import ast
import subprocess
import sys
import unittest
from contextlib import closing
from dataclasses import replace
from decimal import Decimal
from itertools import islice
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic, sleep
from unittest.mock import Mock, patch

import firomm
from firomm.dashboard import snapshot
from firomm.engine import Engine
from firomm.model import Command, preset
from firomm.store import Store
from firomm.venues import demo, record
from firomm.worker import Worker


def disallowed_reference(node, filename=None):
    """Catch direct imports, aliases, attributes and simple literal lookups."""
    if isinstance(node, ast.alias):
        name = node.name.rsplit(".", 1)[-1]
    elif isinstance(node, ast.Name):
        name = node.id
        if name in {"exec", "eval"}:
            return True
    elif isinstance(node, ast.Attribute):
        name = node.attr
    elif isinstance(node, ast.Constant) and isinstance(node.value, str):
        name = node.value
    else:
        return False
    if name in {"mexc_order_test", "mexc_stream_request"}:
        return filename != "mexc_trade.py"
    if name == "listen_key":
        return filename != "mexc_private.py"
    return name in {"__import__", "import_module", "modules", "QProcess", "QDesktopServices"}


class BoundaryTests(unittest.TestCase):
    def test_transport_denied(self):
        code = """
from firomm.offline import biconomy_network, biconomy_socket, enforce, mexc_network, mexc_socket, nonkyc_network, nonkyc_socket
import socket
from unittest.mock import patch
from firomm.offline import client_tls
enforce()
for attempt in (socket.socket, lambda: socket.getaddrinfo('localhost', 443)):
    try:
        attempt()
    except PermissionError:
        continue
    raise AssertionError('socket operation escaped the policy')
for network, dial, host, other_dial, other_host in (
    (mexc_network, mexc_socket, "api.mexc.com", nonkyc_socket, "api.nonkyc.io"),
    (biconomy_network, biconomy_socket, "api.biconomy.com", nonkyc_socket, "api.nonkyc.io"),
    (nonkyc_network, nonkyc_socket, "api.nonkyc.io", mexc_socket, "api.mexc.com"),
):
  with network():
    for attempt in (lambda: socket.getaddrinfo('localhost', 443),
                    lambda: socket.getaddrinfo(host, 443),
                    lambda: dial('unapproved.invalid', 2),
                    lambda: dial(other_host, 2),
                    lambda: other_dial(other_host, 2),
                    lambda: dial(host + '.example.com', 2),
                    socket.socket,
                    lambda: socket.socket().connect(('127.0.0.1', 443))):
        try:
            attempt()
        except PermissionError:
            continue
        raise AssertionError('unapproved request during a read')
    answer = [(socket.AF_INET, socket.SOCK_STREAM, 6, "", ("1.1.1.1", 443))]
    with patch("socket.getaddrinfo", return_value=answer), patch.object(socket.socket, "connect"):
        with dial(host, 2) as raw:
            with client_tls().wrap_socket(raw, server_hostname=host, do_handshake_on_connect=False):
                pass
"""
        subprocess.run([sys.executable, "-c", code], check=True)

    def test_dynamic_import_and_qt_launch_tripwires(self):
        for source in (
            "__import__('socket')",
            "loader = importlib.import_module",
            "getattr(builtins, '__import__')",
            "sys.modules['socket']",
            "from sys import modules as loaded",
            "getattr(sys, 'modules')",
            "exec(source)",
            "from PySide6.QtCore import QProcess as Runner",
            "QtCore.QProcess.startDetached(command)",
            "from PySide6.QtGui import QDesktopServices",
            "getattr(QtGui, 'QDesktopServices').openUrl(url)",
        ):
            with self.subTest(source=source):
                self.assertTrue(any(map(disallowed_reference, ast.walk(ast.parse(source)))))

    def test_mexc_transport_helpers_belong_to_trading_only(self):
        for source in (
            "from .reads import mexc_order_test as check",
            "from . import reads; reads.mexc_order_test()",
            "getattr(reads, 'mexc_order_test')",
            "from .reads import mexc_stream_request as request",
            "reads.mexc_stream_request()",
            "getattr(reads, 'mexc_stream_request')",
        ):
            with self.subTest(source=source):
                tree = ast.parse(source)
                self.assertTrue(any(disallowed_reference(n, "engine.py") for n in ast.walk(tree)))
                self.assertFalse(any(disallowed_reference(n, "mexc_trade.py") for n in ast.walk(tree)))
        tree = ast.parse("client.listen_key('POST')")
        self.assertTrue(any(disallowed_reference(n, "trading.py") for n in ast.walk(tree)))
        self.assertFalse(any(disallowed_reference(n, "mexc_private.py") for n in ast.walk(tree)))

    def test_desktop_imports(self):
        # The execution engine has no transports or access to API credentials.
        permitted = {
            "sys",
            "os",
            "time",
            "argparse",
            "re",
            "math",
            "statistics",
            "pathlib",
            "sqlite3",
            "contextlib",
            "contextvars",
            "csv",
            "json",
            "hashlib",
            "dataclasses",
            "decimal",
            "datetime",
            "typing",
            "itertools",
            "functools",
            "collections",
            "threading",
            "queue",
            "firomm",
            "PySide6",
        }
        qt = {"PySide6.QtWidgets", "PySide6.QtCore", "PySide6.QtGui"}
        stream_imports = {
            ("market_data.py", "mexc_trade"): {"public_depth"},
            ("market_data.py", "nonkyc_trade"): {"public_depth"},
            ("market_data.py", "biconomy_trade"): {"public_depth"},
            ("key_dialog.py", "trading"): {"check_key"},
            ("trading.py", "nonkyc_http"): {"check_key", "read_delay"},
            ("trading.py", "mexc_http"): {"can_poll_orders", "check_key", "depth_delay", "setup_delay"},
            ("mexc_private.py", "mexc_trade"): {"Client"},
            ("mexc_private.py", "mexc_http"): {"defer_reads", "MexcError"},
            ("mexc_private.py", "mexc_feed"): {"_control"},
        }

        def check_module(name, path):
            if name in {
                "awake.py": {"ctypes"},
                "store.py": {"stat"},
                "venues.py": {"ctypes"},
                "theme.py": {"string", "PySide6.QtSvg"},
                "key_dialog.py": {"unicodedata"},
                "offline.py": {"ipaddress", "socket", "ssl"},
                "mexc_http.py": {"http.client", "hmac", "urllib.parse"},
                "biconomy_trade.py": {"hmac", "http.client"},
                "mexc_trade.py": {"hmac", "urllib.parse"},
                "reads.py": {"ssl", "http.client", "email.utils"},
                "nonkyc_http.py": {"http.client", "hmac"},
                "nonkyc_feed.py": {"websockets.sync.client", "websockets.exceptions"},
                "mexc_feed.py": {"websockets.sync.client", "websockets.exceptions"},
                "mexc_private.py": {"logging", "websockets.sync.client", "websockets.exceptions"},
                "mexc_wire.py": {
                    "google.protobuf.descriptor_pb2",
                    "google.protobuf.descriptor_pool",
                    "google.protobuf.message",
                    "google.protobuf.message_factory",
                },
            }.get(path.name, ()):
                return
            if path.name == "vault.py" and name in {
                "errno",
                "tempfile",
                "unicodedata",
                "cryptography.exceptions",
                "cryptography.hazmat.primitives.ciphers.aead",
                "cryptography.hazmat.primitives.kdf.argon2",
            }:
                return
            root = name.split(".")[0]
            self.assertIn(root, permitted, path)
            if root == "PySide6":
                self.assertIn(name, qt, path)

        for path in Path(firomm.__file__).parent.rglob("*.py"):
            tree = ast.parse(path.read_text(encoding="utf8"))
            for node in ast.walk(tree):
                self.assertFalse(
                    disallowed_reference(node, path.name), (path, getattr(node, "lineno", None))
                )
                if isinstance(node, (ast.Import, ast.ImportFrom)):
                    modules = {item.name.rsplit(".", 1)[-1] for item in node.names}
                    self.assertNotIn("*", modules, path)
                    if isinstance(node, ast.ImportFrom) and node.module:
                        modules.add(node.module.rsplit(".", 1)[-1])
                    if "vault" in modules:
                        self.assertIn(path.name, ("key_dialog.py", "mexc_dialog.py", "trade_dialog.py"))
                    if "key_dialog" in modules:
                        self.assertIn(path.name, ("ui.py", "mexc_dialog.py", "trade_dialog.py"))
                    if "trade_dialog" in modules:
                        self.assertEqual(path.name, "ui.py")
                    if "market_data" in modules or "read_depth" in modules:
                        self.assertEqual(path.name, "trade_market.py")
                    if "mexc_private" in modules:
                        self.assertEqual(path.name, "trading.py")
                    if {"order_json", "_request"} & modules:
                        self.assertIn(
                            path.name, ("mexc_trade.py", "nonkyc_trade.py", "biconomy_trade.py")
                        )
                    if isinstance(node, ast.ImportFrom) and (
                        allowed := stream_imports.get((path.name, node.module))
                    ):
                        self.assertEqual(node.level, 1)
                        self.assertLessEqual({item.name for item in node.names}, allowed)
                        continue
                    if "trading" in modules:
                        self.assertEqual(path.name, "trade_dialog.py")
                    for prefix in ("mexc", "nonkyc", "biconomy"):
                        trade = f"{prefix}_trade.py"
                        if f"{prefix}_trade" in modules:
                            self.assertEqual(path.name, "trading.py")
                        if f"{prefix}_http" in modules:
                            self.assertIn(path.name, (f"{prefix}_feed.py", "mexc_dialog.py", trade))
                        if f"{prefix}_feed" in modules:
                            self.assertIn(path.name, ("worker.py", trade))
                        if {f"{prefix}_network", f"{prefix}_socket"} & modules:
                            self.assertIn(path.name, (f"{prefix}_http.py", f"{prefix}_feed.py", trade))
                    if "read_account" in modules:
                        self.assertEqual(path.name, "mexc_dialog.py")
                    if "mexc_dialog" in modules:
                        self.assertEqual(path.name, "ui.py")
                if isinstance(node, ast.Import):
                    for item in node.names:
                        check_module(item.name, path)
                if isinstance(node, ast.ImportFrom) and node.level == 0:
                    check_module(node.module, path)
                    if node.module == "ctypes":
                        # A name taken from ctypes can be one of its submodules, such as util.
                        names = [item.name for item in node.names]
                        self.assertEqual((path.name, names), ("venues.py", ["windll"]))
                if isinstance(node, ast.Constant) and isinstance(node.value, str):
                    if (path.name, node.value) in {
                        ("mexc_feed.py", "wss://wbs-api.mexc.com/ws"),
                        ("mexc_private.py", "wss://wbs-api.mexc.com/ws"),
                        ("nonkyc_feed.py", "wss://ws.nonkyc.io"),
                        ("nonkyc_http.py", "https://api.nonkyc.io"),
                    }:
                        continue
                    self.assertFalse(
                        node.value.startswith(("https://", "http://", "ws://", "wss://")), path
                    )

    def test_recording_attaches_only_after_opening_books_flush(self):
        with TemporaryDirectory() as tmp:
            worker = Worker(Path(tmp))
            e = worker.engine = Engine(preset("Observe"))
            e.start()
            for operation in ("write", "flush"):
                with self.subTest(operation=operation), patch.object(Path, "open") as opened:
                    file = opened.return_value
                    getattr(file, operation).side_effect = OSError("disk full")
                    with self.assertRaisesRegex(OSError, "disk full"):
                        worker.recording(str(Path(tmp) / "market.jsonl"))
                    file.close.assert_called_once()
                    self.assertIsNone(e.tape.file)

    def test_recording_rejects_unusable_opening_books_and_eof(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "market.jsonl"
            worker = Worker(Path(tmp))
            e = worker.engine = Engine(preset("Observe"))
            e.start()
            e.advance(e.now + 90_000)  # NonKYC disconnected, MEXC still healthy
            self.assertEqual(e.status, "Running")
            with self.assertRaisesRegex(ValueError, "NonKYC"):
                worker.recording(str(path))
            e = worker.engine = Engine(replace(preset("Observe"), venue="NonKYC"))
            e.start()
            e.advance(e.now + 90_000)
            with self.assertRaisesRegex(ValueError, "healthy"):
                worker.recording(str(path))
            e = worker.engine = Engine(preset("Observe"), events=islice(demo(), 6))
            e.start()
            e.advance(e.now + 1000)
            with self.assertRaisesRegex(ValueError, "ended"):
                worker.recording(str(path))
            self.assertFalse(path.exists())

    def test_recording_failure_replaces_success_banner(self):
        with TemporaryDirectory() as tmp:
            clock = Mock(side_effect=[0, 1, 1])
            worker = Worker(Path(tmp), clock=clock, wall=Mock(side_effect=[0, 1, 1]))
            e = worker.engine = Engine(preset("Observe"))
            e.start()
            worker.recording(str(Path(tmp) / "market.jsonl"))
            e.tape.file.close()
            worker.send(Command("heartbeat"))
            worker.send(Command("close"))
            worker.loop()
            view = worker.poll()
            self.assertFalse(view.recording)
            self.assertIn("Recording stopped", view.message)
            self.assertNotIn("Recording normalized", view.message)

    def test_cleanup_releases_profile_after_recording_failure(self):
        with TemporaryDirectory() as tmp:
            worker = Worker(Path(tmp))

            def fail_on_close():
                worker.engine.tape.file = Mock()
                worker.engine.tape.file.close.side_effect = OSError("disk full")

            with patch.object(worker, "loop", side_effect=fail_on_close):
                worker.start()
                worker.close()
            self.assertIn("disk full", worker.poll().message)
            with closing(Store(Path(tmp))) as reopened:
                self.assertIsNone(reopened.read())

    def test_stale_preview_and_failed_start_preserve_engine(self):
        with TemporaryDirectory() as tmp, closing(Store(Path(tmp))) as store:
            worker = Worker(Path(tmp))
            worker.store = store
            original = worker.engine = Engine(preset("Observe"))
            path = Path(tmp) / "book.jsonl"
            events = list(islice(demo(), 6))
            record(path, events, permitted=True)
            c = replace(preset("Protected range"), replay=str(path))
            worker.handle(Command("preview", c, request_id=1))
            path.unlink()
            record(path, (replace(b, at=b.at + 1000) for b in events), permitted=True)
            worker.handle(Command("preview", c, request_id=2))
            with self.assertRaisesRegex(ValueError, "Preview"):
                worker.handle(Command("start", c, request_id=1))
            with (
                patch.object(store, "commit", side_effect=OSError("disk full")),
                self.assertRaisesRegex(OSError, "disk full"),
            ):
                worker.handle(Command("start", c, request_id=2))
            self.assertIs(worker.engine, original)
            self.assertEqual(worker.engine.status, "Ready")
            self.assertIsNone(store.read())

    def test_recording_failure_cannot_suppress_stop(self):
        for action in ("stop", "emergency"):
            with (
                self.subTest(action=action),
                TemporaryDirectory() as tmp,
                closing(Store(Path(tmp))) as store,
            ):
                worker = Worker(Path(tmp))
                e = worker.engine = Engine(preset("Protected range"), store)
                e.start()
                e.tape.file = Mock()
                e.tape.file.close.side_effect = OSError("disk full")
                with self.assertRaisesRegex(OSError, "disk full"):
                    worker.handle(Command(action))
                self.assertIsNone(e.tape.file)
                self.assertEqual(e.status, "Stopping")
                self.assertEqual(store.read()["control"], "Stopped")
                e.advance(e.now + 1000)
                self.assertEqual(e.status, "Stopped")

    def test_eligible_sell_and_missing_benchmark(self):
        c = replace(preset("Protected range"), basis=Decimal(".1"))
        e = Engine(c)
        e.account.benchmark_missing = Decimal(1)
        metrics = dict(snapshot(e).metrics)
        self.assertGreaterEqual(Decimal(metrics["Next eligible sell"]), c.lower)
        self.assertNotEqual(metrics["Equity (USDT)"], "Unpriced")
        self.assertEqual(metrics["vs holding"], "Unpriced")
        self.assertEqual(metrics["Return vs holding"], "Unpriced")
        e = Engine(replace(c, inventory=Decimal(".01")))
        self.assertEqual(dict(snapshot(e).metrics)["Next eligible sell"], "No eligible ask")

    def test_cross_recovery_matches_caution_notice(self):
        e = Engine(preset("Cross-venue lab"))
        e.caution = True
        view = snapshot(e)
        self.assertIn("Probes suspended", view.message)
        self.assertEqual(dict(view.metrics)["Recovery"], view.message)

    def test_unpriced_final_loss_can_only_be_acknowledged_after_stop_and_reconciliation(self):
        with TemporaryDirectory() as tmp:
            path = Path(tmp) / "loss.jsonl"
            first = list(islice(demo(), 3))
            crash = [
                replace(
                    book,
                    bids=tuple((p - Decimal(".10"), q) for p, q in book.bids),
                    asks=tuple((p - Decimal(".10"), q) for p, q in book.asks),
                    at=book.at + 1000,
                    seq=book.seq + 1,
                )
                for book in first
            ]
            outage = [
                replace(book, at=book.at + 100, seq=book.seq + 1, healthy=False, reason="gap")
                for book in crash
            ]
            record(path, first + crash + outage, permitted=True)
            worker = Worker(Path(tmp))
            worker.store = Mock()
            cfg = replace(preset("Protected range"), replay=str(path))
            e = worker.engine = Engine(cfg, worker.store)
            with closing(e.tape):
                e.start()
                e.advance(e.now + 1100)
                self.assertTrue(e.account.latch)
                self.assertTrue(e.account.stale)
                self.assertIsNone(e.tape.next)
                with self.assertRaisesRegex(ValueError, "reconcile"):
                    worker.handle(Command("review"))
                e.advance(e.now + 500)
                self.assertEqual(e.status, "Stopped")
                self.assertTrue(e.account.latch)
                fresh = preset("Observe")
                worker.handle(Command("preview", fresh))
                self.assertIsNone(worker.preview_digest)
                peak, opening = e.account.peak, e.account.opening
                basis = e.ledgers[cfg.venue].lots[0].cost
                loss = e.account.latch
                worker.handle(Command("review"))
                self.assertFalse(e.account.latch)
                self.assertEqual((e.account.peak, e.account.opening), (peak, opening))
                self.assertEqual(e.ledgers[cfg.venue].lots[0].cost, basis)
                self.assertTrue(
                    any(k == "loss acknowledgement" and loss in s for _, k, s in e.activity)
                )
                with self.assertRaises(ValueError):
                    worker.handle(Command("resume"))
                worker.handle(Command("preview", fresh))
                worker.handle(Command("start", fresh))
                self.assertEqual(worker.engine.session, e.session + 1)
                self.assertEqual(e.status, "Stopped")
                worker.engine.tape.close()

    def test_clock_jump_and_missing_heartbeat(self):
        with TemporaryDirectory() as tmp:
            clock = [0.0]
            worker = Worker(Path(tmp), clock=lambda: clock[0], wall=lambda: clock[0])
            worker.start()

            def wait(status, valid=False):
                limit = monotonic() + 3
                while monotonic() < limit:
                    view = worker.poll()
                    if view and view.status == status and view.valid == valid:
                        return view
                    sleep(0.01)
                self.fail(f"Expected {status}")

            try:
                wait("Ready")
                c = preset("Protected range")
                worker.send(Command("preview", c))
                wait("Ready", True)
                clock[0] = 10
                worker.send(Command("start", c))
                self.assertIn("interrupted", wait("Ready", True).message)
                for _ in range(6):
                    clock[0] += 1
                    worker.send(Command("heartbeat"))
                    worker.send(Command("preview", c))
                    wait("Ready", True)
                worker.send(Command("start", c))
                wait("Running")
                clock[0] = 30
                self.assertIn("interrupted", wait("Paused").message)
                clock[0] += 1
                worker.send(Command("heartbeat"))
                view = wait("Paused")
                self.assertNotIn("Reconciling", view.message)
                worker.send(Command("resume"))
                wait("Suspended")
                for _ in range(3):
                    clock[0] += 1
                    wait("Suspended")
                clock[0] += 1
                self.assertIn("interrupted", wait("Paused").message)
                worker.send(Command("resume"))
                self.assertIn("heartbeat", wait("Paused").message)
                worker.send(Command("emergency"))
                wait("Stopped")
            finally:
                worker.close()
