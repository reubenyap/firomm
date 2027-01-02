"""Default-deny Python sockets. Scope each opt-in reader to its own exchange."""

import ipaddress
import socket
import ssl
import sys
import time
from contextlib import contextmanager
from itertools import zip_longest
from queue import Empty, Queue
from threading import BoundedSemaphore, Thread, local

_access = local()
_MEXC = ("api.mexc.com", "wbs-api.mexc.com")
_BICONOMY = ("api.biconomy.com",)
_NONKYC = ("api.nonkyc.io", "ws.nonkyc.io")
_NAT64 = ipaddress.IPv6Network("64:ff9b::/96")
_LOCAL_TRANSLATION = ipaddress.IPv6Network("64:ff9b:1::/48")
# The public feed and the one-shot account reader can resolve concurrently.
# A stuck OS resolver keeps its slot until it actually returns.
_resolvers = BoundedSemaphore(2)


@contextmanager
def _network(hosts):
    """Keep the exception local to the reader thread, including during TLS setup."""
    previous = getattr(_access, "hosts", ())
    _access.hosts = hosts
    try:
        yield
    finally:
        _access.hosts = previous


def mexc_network():
    return _network(_MEXC)


def biconomy_network():
    return _network(_BICONOMY)


def nonkyc_network():
    return _network(_NONKYC)


def client_tls():
    # Explicit context avoids exporting session keys via SSLKEYLOGFILE.
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_CLIENT)
    context.load_default_certs()
    return context


def _resolve(host, result):
    # The system resolver has no socket timeout. Give it only a hostname,
    # never a request or credentials, and let the caller abandon a late answer.
    with _network((host,)):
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
    return _socket(_MEXC, host, timeout, remaining)


def biconomy_socket(host: str, timeout: float, *, remaining=None):
    return _socket(_BICONOMY, host, timeout, remaining)


def nonkyc_socket(host: str, timeout: float, *, remaining=None):
    return _socket(_NONKYC, host, timeout, remaining)


def _public_address(host):
    ip = ipaddress.ip_address(host)
    if isinstance(ip, ipaddress.IPv6Address):
        if ip.scope_id or ip in _LOCAL_TRANSLATION:
            return False
        if ip in _NAT64:
            ip = ipaddress.IPv4Address(ip.packed[-4:])
        elif ip.ipv4_mapped:
            ip = ip.ipv4_mapped
        elif ip.is_site_local or ip.is_reserved:
            return False
    return ip.is_global and not ip.is_multicast


def _socket(hosts, host, timeout, remaining):
    if host not in hosts or hosts != getattr(_access, "hosts", ()):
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
        raise TimeoutError("Exchange name resolution is still pending.")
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
    usable = [
        (family, kind, proto, address)
        for family, kind, proto, _, address in addresses
        if address[1] == 443 and not (len(address) == 4 and address[3]) and _public_address(address[0])
    ]
    # Alternate the families before keeping four, so a dead IPv6 or IPv4 route cannot fill the list.
    lead = [item for item in usable if item[0] == usable[0][0]]
    rest = [item for item in usable if item[0] != usable[0][0]]
    usable = [item for pair in zip_longest(lead, rest) for item in pair if item][:4]
    for tried, (family, kind, proto, address) in enumerate(usable, 1):
        timeout = left()
        _access.dialing = True
        try:
            sock = socket.socket(family, kind, proto)
        finally:
            _access.dialing = False
        try:
            # A dead route, often IPv6, may use half of the time left. The last address gets it all.
            sock.settimeout(timeout if tried == len(usable) else timeout / 2)
            _access.target = address
            sock.connect(address)
            sock.settimeout(timeout)
            return sock
        except OSError:
            sock.close()
        finally:
            _access.target = None
    raise OSError("No reachable public exchange address.")


def _deny(event, args):
    if not event.startswith("socket.") or event == "socket.gethostname":
        return
    if getattr(_access, "hosts", ()):
        if (
            event == "socket.__new__"
            and args[1] in (socket.AF_INET, socket.AF_INET6)
            and args[2] == socket.SOCK_STREAM
            # TLS wraps the connected descriptor in a second Python object.
            and (getattr(_access, "dialing", False) or isinstance(args[0], ssl.SSLSocket))
        ):
            return
        if (
            event == "socket.getaddrinfo"
            and args[0] in _access.hosts
            and args[1] == 443
            and args[0] == getattr(_access, "resolving", None)
        ):
            return
        if event == "socket.connect" and args[1] == getattr(_access, "target", None):
            return
    raise PermissionError("Network disabled for this operation")


def enforce():
    sys.addaudithook(_deny)
