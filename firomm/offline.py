"""Default-deny Python sockets. Only the two MEXC readers can open connections."""

import ipaddress
import socket
import ssl
import sys
import time
from contextlib import contextmanager
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread, local

_access = local()
_HOSTS = ("api.mexc.com", "wbs-api.mexc.com")
# The public feed and the one-shot account reader can resolve concurrently.
# A stuck OS resolver keeps its slot until it actually returns.
_resolvers = BoundedSemaphore(2)


@contextmanager
def mexc_network():
    """Keep the exception local to the reader thread, including during TLS setup."""
    previous = getattr(_access, "enabled", False)
    _access.enabled = True
    try:
        yield
    finally:
        _access.enabled = previous


def mexc_tls():
    # Explicit context avoids exporting session keys via SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def _resolve(host, result):
    # The system resolver has no socket timeout. Give it only a hostname,
    # never a request or credentials, and let the caller abandon a late answer.
    with mexc_network():
        _access.resolving = host
        try:
            addresses = socket.getaddrinfo(host, 443, type=socket.SOCK_STREAM)
        except OSError:
            addresses = []
        finally:
            _access.resolving = None
            _resolvers.release()
    result.put(addresses)


def mexc_socket(host: str, timeout: float, *, remaining=None):
    if host not in _HOSTS or not getattr(_access, "enabled", False):
        raise PermissionError("Network access is disabled for this operation.")
    deadline = time.monotonic() + timeout

    def left():
        seconds = deadline - time.monotonic()
        if remaining:
            seconds = min(seconds, remaining())
        if seconds <= 0:
            raise TimeoutError
        return seconds

    result = Queue()
    left()
    if not _resolvers.acquire(blocking=False):
        raise TimeoutError("MEXC name resolution is still pending.")
    try:
        Thread(target=_resolve, args=(host, result), daemon=True).start()
    except RuntimeError:
        _resolvers.release()
        raise
    while True:
        try:
            addresses = result.get(timeout=min(0.2, left()))
            break
        except Empty:
            continue
    for family, kind, proto, _, address in addresses[:4]:
        ip = ipaddress.ip_address(address[0])
        if not ip.is_global or ip.is_multicast or address[1] != 443:
            continue
        timeout = left()
        sock = socket.socket(family, kind, proto)
        try:
            sock.settimeout(timeout)
            _access.target = address
            sock.connect(address)
            return sock
        except OSError:
            sock.close()
        finally:
            _access.target = None
    raise OSError("No reachable public MEXC address.")


def _deny(event, args):
    if not event.startswith("socket.") or event == "socket.gethostname":
        return
    if getattr(_access, "enabled", False):
        if (
            event == "socket.__new__"
            and args[1] in (socket.AF_INET, socket.AF_INET6)
            and args[2] == socket.SOCK_STREAM
        ):
            return
        if (
            event == "socket.getaddrinfo"
            and args[0] in _HOSTS
            and args[1] == 443
            and args[0] == getattr(_access, "resolving", None)
        ):
            return
        if event == "socket.connect" and args[1] == getattr(_access, "target", None):
            return
    raise PermissionError("Network disabled for this operation")


def enforce():
    sys.addaudithook(_deny)
