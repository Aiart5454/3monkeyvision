"""Windows input via Win32 SendInput (T2). ctypes only — no third-party deps.

Kill switch: global hotkey Ctrl+Alt+Esc (RegisterHotKey + message pump)
calls ConsentGate.stop() — local, network-independent. The hotkey pump
runs in its own daemon thread.

Coordinates: the process is marked per-monitor-v2 DPI aware, so mss
captures and SetCursorPos share the same physical pixel space.
"""
from __future__ import annotations

import ctypes
import sys
import threading
from ctypes import wintypes

from .base import DisplayGeometry, IoError

INPUT_MOUSE = 0
WM_HOTKEY = 0x0312
WM_QUIT = 0x0012
HK_ID = 0xB011
MOD_ALT = 0x0001
MOD_CONTROL = 0x0002
MOD_NOREPEAT = 0x4000
VK_ESCAPE = 0x1B

MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040

_BUTTON_FLAGS = {
    "left": (MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP),
    "right": (MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP),
    "middle": (MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP),
}

_user32_cache = None


class MOUSEINPUT(ctypes.Structure):
    _fields_ = [
        ("dx", wintypes.LONG),
        ("dy", wintypes.LONG),
        ("mouseData", wintypes.DWORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


class _INPUTUNION(ctypes.Union):
    _fields_ = [("mi", MOUSEINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


def _load_user32():
    """Lazy ctypes bindings with explicit argtypes (64-bit safe)."""
    global _user32_cache
    if _user32_cache is not None:
        return _user32_cache
    if sys.platform != "win32":
        raise IoError("WindowsPointer requires Windows")
    u = ctypes.windll.user32
    u.GetCursorPos.argtypes = [ctypes.POINTER(wintypes.POINT)]
    u.GetCursorPos.restype = wintypes.BOOL
    u.SetCursorPos.argtypes = [ctypes.c_int, ctypes.c_int]
    u.SetCursorPos.restype = wintypes.BOOL
    u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT), ctypes.c_int]
    u.SendInput.restype = wintypes.UINT
    try:
        u.SetProcessDpiAwarenessContext.argtypes = [ctypes.c_void_p]
        u.SetProcessDpiAwarenessContext.restype = wintypes.BOOL
    except (AttributeError, OSError):
        pass
    try:
        u.SetProcessDPIAware.restype = wintypes.BOOL
    except (AttributeError, OSError):
        pass
    u.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
    u.RegisterHotKey.restype = wintypes.BOOL
    u.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
    u.UnregisterHotKey.restype = wintypes.BOOL
    u.GetMessageW.argtypes = [
        ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT
    ]
    u.GetMessageW.restype = ctypes.c_int
    u.TranslateMessage.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.TranslateMessage.restype = wintypes.BOOL
    u.DispatchMessageW.argtypes = [ctypes.POINTER(wintypes.MSG)]
    u.DispatchMessageW.restype = ctypes.c_long
    u.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
    u.PostThreadMessageW.restype = wintypes.BOOL
    _user32_cache = u
    return u


def set_dpi_awareness(user32=None) -> bool:
    """Per-monitor-v2 awareness; falls back to legacy SetProcessDPIAware."""
    u = user32 or _load_user32()
    try:
        if u.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4)):
            return True
    except (AttributeError, OSError):
        pass
    try:
        return bool(u.SetProcessDPIAware())
    except (AttributeError, OSError):
        return False


class WindowsPointer:
    """PointerInput over GetCursorPos/SetCursorPos/SendInput."""

    def __init__(self, geometry: DisplayGeometry, user32=None) -> None:
        self._geometry = geometry
        self._user32 = user32 if user32 is not None else _load_user32()
        set_dpi_awareness(self._user32)

    def cursor_position(self, display_id: str) -> tuple[int, int]:
        point = wintypes.POINT()
        if not self._user32.GetCursorPos(ctypes.byref(point)):
            raise IoError("GetCursorPos failed")
        ox, oy = self._geometry.origin(display_id)
        return int(point.x) - ox, int(point.y) - oy

    def move_to(self, display_id: str, x: int, y: int) -> None:
        sx, sy = self._geometry.to_screen(display_id, x, y)
        if not self._user32.SetCursorPos(int(sx), int(sy)):
            raise IoError("SetCursorPos failed")

    def _inject(self, flags: int) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(
            dx=0, dy=0, mouseData=0, dwFlags=flags, time=0, dwExtraInfo=None
        )
        sent = self._user32.SendInput(1, ctypes.byref(inp), ctypes.sizeof(INPUT))
        if sent != 1:
            raise IoError(f"SendInput injected {sent}/1 events")

    def click(self, display_id: str, x: int, y: int, button: str = "left") -> None:
        try:
            down, up = _BUTTON_FLAGS[button]
        except KeyError:
            raise IoError(f"unsupported button {button!r}") from None
        self.move_to(display_id, x, y)
        self._inject(down)
        self._inject(up)


class HotkeyKillSwitch:
    """Ctrl+Alt+Esc anywhere on the desktop -> gate.stop().

    Local kill switch (AGENTS.md): works with the network down. After
    firing it unregisters and exits — the kill is irreversible.
    """

    def __init__(
        self,
        gate,
        *,
        mods: int = MOD_CONTROL | MOD_ALT | MOD_NOREPEAT,
        vk: int = VK_ESCAPE,
        user32=None,
    ) -> None:
        self._gate = gate
        self._mods = mods
        self._vk = vk
        self._user32 = user32 if user32 is not None else _load_user32()
        self._thread: threading.Thread | None = None
        self._thread_id: int | None = None
        self._running = False

    def start(self) -> None:
        if not self._user32.RegisterHotKey(None, HK_ID, self._mods, self._vk):
            raise IoError("RegisterHotKey failed (hotkey already taken?)")
        self._running = True
        self._thread = threading.Thread(target=self._pump, daemon=True, name="3mv-hotkey")
        self._thread.start()

    def _pump(self) -> None:
        self._thread_id = threading.get_ident()  # OS thread id on Windows
        msg = wintypes.MSG()
        while self._running:
            ret = self._user32.GetMessageW(ctypes.byref(msg), None, 0, 0)
            if ret in (0, -1):
                break
            if msg.message == WM_HOTKEY and msg.wParam == HK_ID:
                self._gate.stop("hotkey Ctrl+Alt+Esc")
                self._user32.UnregisterHotKey(None, HK_ID)
                break
            self._user32.TranslateMessage(ctypes.byref(msg))
            self._user32.DispatchMessageW(ctypes.byref(msg))

    def stop(self) -> None:
        """Stop the pump (also used after a kill fired)."""
        self._running = False
        if self._thread_id is not None:
            self._user32.PostThreadMessageW(self._thread_id, WM_QUIT, 0, 0)