"""Opt-in MEXC private notifications for a single real trading session."""

import json
import time
from contextlib import suppress
from logging import Logger
from threading import Event, Thread

from websockets.exceptions import ConnectionClosed, InvalidStatus
from websockets.sync.client import ClientConnection, connect

from . import offline
from .mexc_feed import _control
from .mexc_http import defer_reads
from .mexc_trade import Client
from .mexc_wire import EXECUTIONS, MAX_FRAME, ORDERS, order_changed
from .reads import _retry_after
from .refresh import close_stream

_HOST = "wbs-api.mexc.com"
_RENEW = 30 * 60
_FALLBACK = "MEXC private updates unavailable. Continuing with REST checks."


def _connect(sock, key, stop):
    # The websocket library normally logs the request target and frames at
    # debug level. Do not pass a key through the process-wide URL parse cache.
    logger = Logger("mexc-private")  # noqa: LOG001 - isolate from application logging configuration
    logger.disabled = True

    def private_connection(socket, protocol, **options):
        # The session can stop while TLS is being established.
        if stop.is_set():
            raise InterruptedError
        protocol.uri.query = "listenKey=" + key
        return ClientConnection(socket, protocol, **options)

    return connect(
        "wss://wbs-api.mexc.com/ws",
        sock=sock,
        ssl=offline.client_tls(),
        server_hostname=_HOST,
        proxy=None,
        compression=None,
        user_agent_header=None,
        open_timeout=3,
        close_timeout=1,
        ping_interval=None,
        max_size=MAX_FRAME,
        max_queue=16,
        logger=logger,
        create_connection=private_connection,
    )


class PrivateStream:
    """Wake REST reconciliation without holding account data in an event queue."""

    def __init__(self, entry, stop, notify):
        self.changed = Event()
        self.online = Event()
        self._stop = stop
        self._notify = notify
        self._closing = Event()
        self._finished = Event()
        self._cleanup = False
        self._thread = Thread(target=self._run, args=(entry,), name="mexc-private", daemon=True)

    def start(self):
        try:
            self._thread.start()
        except RuntimeError:
            self._notify(_FALLBACK)

    def is_set(self):
        # Cleanup uses the same key owner but can run after the operator stops.
        if self._cleanup:
            return self._finished.is_set()
        return self._closing.is_set() or self._stop.is_set()

    def close(self):
        self._closing.set()
        if self._thread.is_alive():
            # On the session worker, after order cleanup. Allow the pending
            # call and the clock, permission and DELETE requests to finish.
            self._thread.join(timeout=25)
        self._finished.set()
        self.online.clear()

    def _run(self, entry):
        key = None
        try:
            if self.is_set():
                return
            client = Client(entry, self)
            self._renew_at = time.monotonic() + _RENEW
            key = client.listen_key("POST")
            with offline.mexc_network():
                self._reconnect(client, key)
        except Exception:  # noqa: BLE001 - exceptions may include the private URL or payload
            if not self.is_set():
                self._notify(_FALLBACK)
        finally:
            self.online.clear()
            # On an emergency stop the session calls close() after order
            # cancellation. Keep its request budget available until then.
            if key and (not self._stop.is_set() or self._closing.wait(60)):
                self._cleanup = True
                if not self._finished.is_set():
                    with suppress(Exception):
                        client.listen_key("DELETE", key)

    def _reconnect(self, client, key):
        delay = 1
        while not self.is_set():
            sock = ws = None
            started = time.monotonic()
            try:
                try:
                    sock = offline.mexc_socket(_HOST, timeout=3)
                except OSError:
                    raise ConnectionError from None
                if self.is_set():
                    return
                ws = _connect(sock, key, self)
                ws.socket.settimeout(30)
                self._listen(ws, client, key)
                return
            except InvalidStatus as exc:
                if exc.response.status_code in (418, 429):
                    delays = exc.response.headers.get_all("Retry-After")
                    defer_reads(max((_retry_after(value) for value in delays), default=60))
                raise
            except ConnectionClosed as exc:
                # Never retry a policy or application-level refusal.
                if exc.rcvd and exc.rcvd.code not in (1000, 1001, 1011, 1012, 1013):
                    raise
            except (ConnectionError, TimeoutError):
                pass
            finally:
                if self.online.is_set():
                    if time.monotonic() - started >= 30:
                        delay = 1
                    self.online.clear()
                    if not self.is_set():
                        self.changed.set()  # Check for events missed during the gap.
                close_stream(ws, sock)
            if self.is_set():
                return
            if time.monotonic() >= self._renew_at:
                raise TimeoutError
            self._notify("MEXC private stream interrupted. Using REST while reconnecting.")
            if self._closing.wait(delay):
                return
            delay = min(60, delay * 2)

    def _listen(self, ws, client, key):
        pending = {ORDERS, EXECUTIONS}
        opened = time.monotonic()
        ping_at, pong_due = opened + 15, None
        for channel in (ORDERS, EXECUTIONS):
            if self.is_set():
                return
            ws.send(json.dumps({"method": "SUBSCRIPTION", "params": [channel]}))
        while not self.is_set():
            now = time.monotonic()
            if (pending and now >= opened + 5) or (pong_due is not None and now >= pong_due):
                raise TimeoutError
            if now >= self._renew_at:
                client.listen_key("PUT", key)
                self._renew_at = now + _RENEW
                continue
            if now >= ping_at:
                ws.send('{"method":"PING"}')
                ping_at, pong_due = now + 15, now + 5
            try:
                raw = ws.recv(timeout=0.2)
            except TimeoutError:
                continue
            if self.is_set():
                return
            if isinstance(raw, str):
                msg = _control(raw)
                if msg == "PONG" and pong_due is not None:
                    pong_due = None
                else:
                    pending.remove(msg)
                    if not pending:
                        self.online.set()
                        self._notify("MEXC private updates connected. REST verifies fills.")
            elif order_changed(raw):
                self.changed.set()
