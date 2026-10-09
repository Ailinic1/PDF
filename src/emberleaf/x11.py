"""The two X11 window-manager messages Qt does not send for us.

When a second launch hands its file to the running window, the launch itself still
belongs to whatever started it - Nemo, the menu, the panel - and two things are owed
to the desktop:

* **Bringing the window forward.** Window managers refuse focus requests that do not
  come from a recent user action, which is what stops windows stealing focus. The
  launcher records the time of the click that started us in ``DESKTOP_STARTUP_ID``
  (``..._TIME<timestamp>``); quoting that time in ``_NET_ACTIVE_WINDOW`` is the
  sanctioned way to say "the user asked for this", so the window comes forward rather
  than just flashing on the panel.
* **Finishing the startup notification.** The launcher started a busy cursor for the
  new process. Normally the first window to appear ends it; here no window appears,
  so it is ended explicitly with a ``remove`` message, or the cursor would spin on.

Both are sent through Xlib by ``ctypes``. Neither is essential, so everything here
quietly does nothing when there is no X display or no ``libX11``.
"""

from __future__ import annotations

import ctypes
import ctypes.util
import logging
import os
import re

log = logging.getLogger(__name__)

_CLIENT_MESSAGE = 33
_SUBSTRUCTURE_NOTIFY = 1 << 19
_SUBSTRUCTURE_REDIRECT = 1 << 20
_PROPERTY_CHANGE = 1 << 22
#: ``_NET_ACTIVE_WINDOW`` source indication: a normal application.
_SOURCE_APPLICATION = 1
#: A startup-notification message travels in pieces of this many bytes.
_CHUNK = 20


class _ClientMessageData(ctypes.Union):
    _fields_ = [
        ("b", ctypes.c_char * 20),
        ("s", ctypes.c_short * 10),
        ("l", ctypes.c_long * 5),
    ]


class _XClientMessageEvent(ctypes.Structure):
    _fields_ = [
        ("type", ctypes.c_int),
        ("serial", ctypes.c_ulong),
        ("send_event", ctypes.c_int),
        ("display", ctypes.c_void_p),
        ("window", ctypes.c_ulong),
        ("message_type", ctypes.c_ulong),
        ("format", ctypes.c_int),
        ("data", _ClientMessageData),
    ]


class _XEvent(ctypes.Union):
    # Xlib's XEvent is padded to 24 longs; XSendEvent copies the whole union.
    _fields_ = [("xclient", _XClientMessageEvent), ("pad", ctypes.c_long * 24)]


def _xlib():
    name = ctypes.util.find_library("X11") or "libX11.so.6"
    try:
        lib = ctypes.CDLL(name)
    except OSError:
        return None
    lib.XOpenDisplay.restype = ctypes.c_void_p
    lib.XOpenDisplay.argtypes = [ctypes.c_char_p]
    lib.XCloseDisplay.argtypes = [ctypes.c_void_p]
    lib.XDefaultRootWindow.restype = ctypes.c_ulong
    lib.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
    lib.XInternAtom.restype = ctypes.c_ulong
    lib.XInternAtom.argtypes = [ctypes.c_void_p, ctypes.c_char_p, ctypes.c_int]
    lib.XSendEvent.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_long,
        ctypes.POINTER(_XEvent),
    ]
    lib.XCreateSimpleWindow.restype = ctypes.c_ulong
    lib.XCreateSimpleWindow.argtypes = [
        ctypes.c_void_p,
        ctypes.c_ulong,
        ctypes.c_int,
        ctypes.c_int,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_uint,
        ctypes.c_ulong,
        ctypes.c_ulong,
    ]
    lib.XDestroyWindow.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
    lib.XFlush.argtypes = [ctypes.c_void_p]
    return lib


def startup_time(startup_id: str) -> int:
    """The user-action timestamp a launcher embeds in its startup id, or 0."""
    found = re.search(r"_TIME(\d+)", startup_id or "")
    return int(found.group(1)) & 0xFFFFFFFF if found else 0


def _quote(value: str) -> str:
    """Quote a startup-notification value the way libstartup-notification does."""
    if not re.search(r'[\s"\\]', value):
        return value
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'


def _client_message(window: int, message_type: int, fmt: int) -> _XEvent:
    event = _XEvent()
    event.xclient.type = _CLIENT_MESSAGE
    event.xclient.send_event = 1
    event.xclient.window = window
    event.xclient.message_type = message_type
    event.xclient.format = fmt
    return event


class _Display:
    """An Xlib connection of our own, closed again on exit."""

    def __init__(self):
        self.lib = _xlib() if os.environ.get("DISPLAY") else None
        self.dpy = self.lib.XOpenDisplay(None) if self.lib is not None else None

    def __enter__(self):
        return self if self.dpy else None

    def __exit__(self, *_exc):
        if self.dpy:
            self.lib.XFlush(self.dpy)
            self.lib.XCloseDisplay(self.dpy)
        return False

    def atom(self, name: str) -> int:
        return self.lib.XInternAtom(self.dpy, name.encode(), 0)


def activate_window(window_id: int, startup_id: str) -> bool:
    """Ask the window manager to raise and focus ``window_id`` for a user action.

    Only does anything when the startup id carries a timestamp: without one the
    request would be refused anyway, and Qt's own ``activateWindow`` is as good.
    """
    timestamp = startup_time(startup_id)
    if not timestamp or not window_id:
        return False
    try:
        with _Display() as display:
            if display is None:
                return False
            lib, dpy = display.lib, display.dpy
            root = lib.XDefaultRootWindow(dpy)
            event = _client_message(window_id, display.atom("_NET_ACTIVE_WINDOW"), 32)
            event.xclient.data.l[0] = _SOURCE_APPLICATION
            event.xclient.data.l[1] = timestamp
            event.xclient.data.l[2] = 0
            lib.XSendEvent(
                dpy,
                root,
                0,
                _SUBSTRUCTURE_REDIRECT | _SUBSTRUCTURE_NOTIFY,
                ctypes.byref(event),
            )
            return True
    except Exception as exc:  # pragma: no cover - best effort only
        log.debug("could not activate the window: %s", exc)
        return False


def startup_message(startup_id: str) -> bytes:
    """The ``remove`` message that ends a launch's busy cursor, NUL-terminated."""
    return f"remove: ID={_quote(startup_id)}".encode() + b"\0"


def complete_startup(startup_id: str) -> bool:
    """End the startup notification for a launch that opened no window of its own."""
    if not startup_id:
        return False
    try:
        with _Display() as display:
            if display is None:
                return False
            lib, dpy = display.lib, display.dpy
            root = lib.XDefaultRootWindow(dpy)
            # The spec has the message come from a window of the sender's own.
            sender = lib.XCreateSimpleWindow(dpy, root, -100, -100, 1, 1, 0, 0, 0)
            begin = display.atom("_NET_STARTUP_INFO_BEGIN")
            more = display.atom("_NET_STARTUP_INFO")
            payload = startup_message(startup_id)
            for offset in range(0, len(payload), _CHUNK):
                chunk = payload[offset : offset + _CHUNK].ljust(_CHUNK, b"\0")
                event = _client_message(sender, begin if offset == 0 else more, 8)
                ctypes.memmove(ctypes.addressof(event.xclient.data), chunk, _CHUNK)
                lib.XSendEvent(dpy, root, 0, _PROPERTY_CHANGE, ctypes.byref(event))
            lib.XFlush(dpy)
            lib.XDestroyWindow(dpy, sender)
            return True
    except Exception as exc:  # pragma: no cover - best effort only
        log.debug("could not complete the startup notification: %s", exc)
        return False
