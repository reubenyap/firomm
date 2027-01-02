"""Offline regression suite."""

import os
import sys
from ipaddress import ip_address
from pathlib import Path
from threading import current_thread

# Windows offscreen Qt loads fonts from a directory. Without system fonts it
# measures every character as a square, including spaces in the compact layouts.
if sys.platform == "win32" and os.environ.get("QT_QPA_PLATFORM", "offscreen") == "offscreen":
    os.environ.setdefault("QT_QPA_FONTDIR", str(Path(os.environ["WINDIR"]) / "Fonts"))


# Every real lookup or connection the hook below stopped: (event, host, thread name).
# The caller usually reports a refusal as an ordinary failed read, so it is also kept here.
refused = []


def _offline(event, args):
    """Refuse real name lookups and connections for the whole run, in every thread.

    A fake exchange lasts only as long as its test. A session thread that outlives the test
    would otherwise reach the real exchange with the key the fixture made up.
    """
    if event in ("socket.getaddrinfo", "socket.gethostbyname", "socket.gethostbyaddr"):
        host = args[0]
    elif event in ("socket.connect", "socket.sendto", "socket.sendmsg", "socket.getnameinfo"):
        # A Unix socket has a path here and a connected socket sends without an address.
        # Only an internet address names a host. An empty one names nothing local.
        address = args[-1]
        host = (*address, "")[0] if isinstance(address, tuple) else None
    else:
        return
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    try:
        # Windows builds its socket pairs over the loopback interface.
        local = host in (None, "localhost") or ip_address(host).is_loopback
    except ValueError:
        local = False
    if not local:
        refused.append((event, host, current_thread().name))
        raise PermissionError(f"The test suite is offline. Refused {event} for {host!r}.")


sys.addaudithook(_offline)


def borrow(test, case):
    """Set up another test case as a fixture for this test.

    A case that no runner is running drops the failures of its own cleanups. Report them here.
    """
    harness = case()
    test.addCleanup(
        lambda: test.assertTrue(harness.doCleanups(), "A cleanup of the borrowed fixture failed.")
    )
    harness.setUp()
    return harness


def delete_widgets():
    """Closed widgets stay alive until deleted, and leftovers slow every later Qt test."""
    # Imported here so the tests without a UI never load Qt.
    from PySide6.QtCore import QEvent
    from PySide6.QtWidgets import QApplication

    for widget in QApplication.topLevelWidgets():
        widget.deleteLater()
    QApplication.sendPostedEvents(None, QEvent.DeferredDelete)
