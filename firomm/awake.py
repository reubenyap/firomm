"""Ask the system not to idle-sleep while real orders are managed. Best effort only.

Closing the lid, a forced sleep or a power loss still suspends the computer.
"""

import sys
from contextlib import suppress

_IOKIT = "/System/Library/Frameworks/IOKit.framework/IOKit"
_CORE_FOUNDATION = "/System/Library/Frameworks/CoreFoundation.framework/CoreFoundation"
_UTF8 = 0x08000100  # kCFStringEncodingUTF8
_ASSERTION_ON = 255  # kIOPMAssertionLevelOn
_ES_CONTINUOUS = 0x80000000
_ES_SYSTEM_REQUIRED = 0x00000001


class _Hold:
    """Call to withdraw the request. Calling again does nothing."""

    def __init__(self, release=None):
        self._release = release
        # False when the system was not asked or refused.
        self.active = release is not None

    def __call__(self):
        release, self._release = self._release, None
        self.active = False
        if release is not None:
            # A failed release must never mask the result of the session it covered.
            with suppress(Exception):
                release()


def _mac():
    import ctypes

    # Fixed system paths. Nothing is searched for by name.
    iokit = ctypes.CDLL(_IOKIT)
    core = ctypes.CDLL(_CORE_FOUNDATION)
    text = core.CFStringCreateWithCString
    text.restype = ctypes.c_void_p
    text.argtypes = (ctypes.c_void_p, ctypes.c_char_p, ctypes.c_uint32)
    core.CFRelease.restype = None
    core.CFRelease.argtypes = (ctypes.c_void_p,)
    create = iokit.IOPMAssertionCreateWithName
    create.restype = ctypes.c_int32
    create.argtypes = (
        ctypes.c_void_p,
        ctypes.c_uint32,
        ctypes.c_void_p,
        ctypes.POINTER(ctypes.c_uint32),
    )
    release = iokit.IOPMAssertionRelease
    release.restype = ctypes.c_int32
    release.argtypes = (ctypes.c_uint32,)
    kind = text(None, b"PreventUserIdleSystemSleep", _UTF8)
    reason = text(None, b"FiroMM real trading session", _UTF8)
    try:
        assertion = ctypes.c_uint32(0)
        if not kind or not reason or create(kind, _ASSERTION_ON, reason, ctypes.byref(assertion)):
            return None
    finally:
        for name in (kind, reason):
            if name:
                core.CFRelease(name)
    number = assertion.value
    return lambda: release(number)


def _windows():
    import ctypes

    state = ctypes.windll.kernel32.SetThreadExecutionState
    # Zero means the request failed. Otherwise the previous state comes back.
    if not state(_ES_CONTINUOUS | _ES_SYSTEM_REQUIRED):
        return None
    return lambda: state(_ES_CONTINUOUS)


def hold():
    """Ask the system to stay awake and return a callable that withdraws the request.

    Never raises. Where there is no support, or after any failure, the result does
    nothing and its ``active`` attribute is False. Windows ties the request to the
    calling thread, so withdraw it on the thread that called hold().
    """
    request = {"darwin": _mac, "win32": _windows}.get(sys.platform)
    release = None
    if request:
        # Staying awake is a courtesy. It is never a reason to stop a session.
        with suppress(Exception):
            release = request()
    return _Hold(release)
