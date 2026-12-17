"""X11 input via XTEST (T3). ctypes against libX11/libXtst — no deps.

Wayland is out of scope by design (portal/libei adapter is a gated TODO,
docs/ROADMAP.md): a Wayland-only session is refused with guidance, never
silently downgraded. Kill switch: ConsentGate stop file — X11 has no
dependency-free global hotkey API, and a stop file is local (no network).

Coordinates: XTEST operates in root-window (whole X screen) space; the
display geometry from mss converts display-relative <-> screen coords.
MVP: single X screen; multi-monitor origins come from mss/RandR.
"""
from __future__ import annotations

import ctypes
import threading

from .base import DisplayGeometry, IoError

CURRENT_TIME = 0

# X11 button numbers (Xlib convention): 1 left, 2 middle, 3 right.
_X11_BUTTONS = {"left": 1, "middle": 2, "right": 3}


def _load_libs():
    try:
        x11 = ctypes.CDLL("libX11.so.6")
        xtst = ctypes.CDLL("libXtst.so.6")
    except OSError as exc:
        raise IoError(f"X11 libraries unavailable (need libX11 + libXtst): {exc}") from exc
    Display = ctypes.c_void_p
    x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
    x11.XOpenDisplay.restype = Display
    x11.XCloseDisplay.argtypes = [Display]
    x11.XCloseDisplay.restype = ctypes.c_int
    x11.XDefaultScreen.argtypes = [Display]
    x11.XDefaultScreen.restype = ctypes.c_int
    x11.XDefaultRootWindow.argtypes = [Display]
    x11.XDefaultRootWindow.restype = ctypes.c_ulong
    x11.XFlush.argtypes = [Display]
    x11.XFlush.restype = ctypes.c_int
    x11.XQueryPointer.argtypes = [
        Display, ctypes.c_ulong,
        ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
        ctypes.POINTER(ctypes.c_uint),
    ]
    x11.XQueryPointer.restype = ctypes.c_int
    xtst.XTestFakeMotionEvent.argtypes = [Display, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeMotionEvent.restype = ctypes.c_int
    xtst.XTestFakeButtonEvent.argtypes = [Display, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong]
    xtst.XTestFakeButtonEvent.restype = ctypes.c_int
    return x11, xtst


class X11Pointer:
    """PointerInput over XQueryPointer + XTestFake{Motion,Button}Event."""

    def __init__(self, geometry: DisplayGeometry, libs=None) -> None:
        self._geometry = geometry
        self._lock = threading.Lock()
        self._x11, self._xtst = libs if libs is not None else _load_libs()
        self._display = self._x11.XOpenDisplay(None)
        if not self._display:
            raise IoError("XOpenDisplay failed (DISPLAY not set?)")
        self._screen = self._x11.XDefaultScreen(self._display)
        self._root = self._x11.XDefaultRootWindow(self._display)

    def cursor_position(self, display_id: str) -> tuple[int, int]:
        with self._lock:
            root_ret = ctypes.c_ulong()
            child_ret = ctypes.c_ulong()
            root_x, root_y = ctypes.c_int(), ctypes.c_int()
            win_x, win_y = ctypes.c_int(), ctypes.c_int()
            mask = ctypes.c_uint()
            ok = self._x11.XQueryPointer(
                self._display, self._root,
                ctypes.byref(root_ret), ctypes.byref(child_ret),
                ctypes.byref(root_x), ctypes.byref(root_y),
                ctypes.byref(win_x), ctypes.byref(win_y),
                ctypes.byref(mask),
            )
        if not ok:
            raise IoError("XQueryPointer failed")
        ox, oy = self._geometry.origin(display_id)
        return root_x.value - ox, root_y.value - oy

    def move_to(self, display_id: str, x: int, y: int) -> None:
        sx, sy = self._geometry.to_screen(display_id, x, y)
        with self._lock:
            self._xtst.XTestFakeMotionEvent(self._display, self._screen, sx, sy, CURRENT_TIME)
            self._x11.XFlush(self._display)

    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None:
        xbtn = _X11_BUTTONS.get(button)
        if xbtn is None:
            raise IoError(f"unsupported button {button!r}")
        self.move_to(display_id, x, y)
        with self._lock:
            for press in (True, False):
                self._xtst.XTestFakeButtonEvent(self._display, xbtn, int(press), CURRENT_TIME)
                self._x11.XFlush(self._display)

    def close(self) -> None:
        with self._lock:
            if self._display:
                self._x11.XCloseDisplay(self._display)
                self._display = None