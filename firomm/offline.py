"""Process-wide backstop. No public endpoints are enabled in this release."""

import sys


def _deny(event, args):
    if event.startswith("socket.") and event not in ("socket.gethostname",):
        raise PermissionError("Network disabled in the offline paper desk")


def enforce():
    sys.addaudithook(_deny)
