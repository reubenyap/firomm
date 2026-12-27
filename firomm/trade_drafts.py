"""Remember the real-order form between visits. No credentials, and nothing here is trusted.

Every value is display text for the form. Preview parses and checks it again before any
exchange request, so a damaged or edited file can only change what the operator is shown.
"""

import json
import os
import re
from contextlib import suppress
from pathlib import Path

from .execution import TradingError
from .model import TRADING_VENUES
from .trade_form import LIMITS, field_names
from .venues import local_path

NAME = "real-drafts.json"
_MAX_FILE = 64 * 1024
_NUMBER = re.compile(r"(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)")


def _fields(mode):
    try:
        return field_names(mode) if isinstance(mode, str) else ()
    except TradingError:
        return ()


def _texts(raw, names):
    if not isinstance(raw, dict):
        return {}
    return {
        name: text
        for name in names
        if isinstance(text := raw.get(name), str) and len(text) <= 28 and _NUMBER.fullmatch(text)
    }


def blank():
    return {"mode": "", "modes": {}, "limits": {}}


def clean(raw) -> dict:
    """Copy only known exchanges, strategies and fields that hold plain numbers."""
    drafts = {}
    if not isinstance(raw, dict):
        return drafts
    for venue in TRADING_VENUES:
        item = raw.get(venue)
        if not isinstance(item, dict):
            continue
        draft = blank()
        if _fields(item.get("mode")):
            draft["mode"] = item["mode"]
        modes = item.get("modes")
        for mode in modes if isinstance(modes, dict) else ():
            if names := _fields(mode):
                draft["modes"][mode] = _texts(modes[mode], names)
        draft["limits"] = _texts(item.get("limits"), LIMITS)
        drafts[venue] = draft
    return drafts


def load(profile) -> dict:
    """Return the saved drafts by exchange, or nothing if the file is absent or unusable."""
    try:
        with local_path(Path(profile) / NAME).open("rb") as file:
            content = file.read(_MAX_FILE + 1)
        raw = json.loads(content) if len(content) <= _MAX_FILE else None
    except (OSError, ValueError, RecursionError):
        return {}
    if not isinstance(raw, dict) or raw.get("version") != 1:
        return {}
    return clean(raw.get("exchanges"))


def save(profile, drafts) -> bool:
    """Replace the file in one step. A failure only costs the reminder, so trading carries on."""
    staged = None
    try:
        path = local_path(Path(profile) / NAME)
        data = json.dumps(
            {"version": 1, "exchanges": clean(drafts)}, separators=(",", ":"), sort_keys=True
        ).encode("utf-8")
        candidate = path.with_name(f".firomm-drafts-{os.urandom(8).hex()}.tmp")
        # Exclusive and owner-only on POSIX, like the other files in a profile.
        flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | getattr(os, "O_BINARY", 0)
        with os.fdopen(os.open(candidate, flags, 0o600), "wb") as file:
            staged = candidate
            file.write(data)
            file.flush()
            os.fsync(file.fileno())
        os.replace(staged, path)
        staged = None
        return True
    except (OSError, ValueError):
        return False
    finally:
        if staged is not None:
            with suppress(OSError):
                staged.unlink()
