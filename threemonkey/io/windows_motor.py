"""Real Windows MotorBackend over SendInput (P0-2).

Completes the MotorBackend protocol (host/commands.py) on Windows.
Pointer ops delegate to the pointer from io.factory (the GuardedPointer
returned by make_stack — lease policy stays in ONE place); keyboard,
wheel and drag-button injection goes through this module's own
SendInput binding.

Struct layout mirrors scripts/e2e_io_windows.py (verified on target
hardware, e2e 10/10): the INPUT union MUST include MOUSEINPUT next to
KEYBDINPUT — a keyboard-only union is 8 bytes short of native
sizeof(INPUT) on x64 and SendInput rejects every event with a cbSize
mismatch (error 87).

This module opens its OWN user32 handle instead of reusing
ctypes.windll: windll caches one function-pointer object per name and
windows_pointer already sets SendInput.argtypes for its mouse-only
INPUT struct — sharing it would make the two modules' byref() calls
fail each other's type checks. Separate CDLL instances cache functions
independently, so argtypes never collide.

Lease policy is NOT duplicated here: every injection calls gate.check()
first (ConsentGate = lease + visible indicator + local stop file) and
LeaseRevokedError propagates to the executor untouched. release_all()
is the one deliberate exception: releasing stuck keys/buttons must work
even after the kill switch fired, so it is best-effort and gate-free.

Keyboard events go to the focused window — display_id is part of the
protocol signature but has no meaning for keyboard/wheel injection.
"""
from __future__ import annotations

import ctypes
import os
import string
import sys
import time
from ctypes import wintypes

from .base import IoError
from .windows_pointer import set_dpi_awareness

INPUT_MOUSE = 0
INPUT_KEYBOARD = 1

KEYEVENTF_KEYUP = 0x0002
KEYEVENTF_UNICODE = 0x0004

MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP = 0x0002, 0x0004
MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP = 0x0008, 0x0010
MOUSEEVENTF_MIDDLEDOWN, MOUSEEVENTF_MIDDLEUP = 0x0020, 0x0040
MOUSEEVENTF_WHEEL = 0x0800
WHEEL_DELTA = 120

VK_CONTROL, VK_MENU, VK_SHIFT = 0x11, 0x12, 0x10
VK_LWIN = 0x5B

# Keys that must be released by release_all(): modifiers plus all three
# mouse buttons. type_text/hotkey already release what they press, so a
# stuck-key situation can only come from an interrupted injection.
_RELEASE_MODIFIERS = (VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN)
_RELEASE_BUTTONS = (MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP,
                    MOUSEEVENTF_MIDDLEUP)


class KEYBDINPUT(ctypes.Structure):
    _fields_ = [
        ("wVk", wintypes.WORD),
        ("wScan", wintypes.WORD),
        ("dwFlags", wintypes.DWORD),
        ("time", wintypes.DWORD),
        ("dwExtraInfo", ctypes.c_void_p),
    ]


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
    # MUST include MOUSEINPUT: see module docstring (cbSize/err 87).
    _fields_ = [("mi", MOUSEINPUT), ("ki", KEYBDINPUT)]


class INPUT(ctypes.Structure):
    _fields_ = [("type", wintypes.DWORD), ("u", _INPUTUNION)]


_VK: dict[str, int] = {
    "ctrl": VK_CONTROL, "control": VK_CONTROL,
    "alt": VK_MENU,
    "shift": VK_SHIFT,
    "win": VK_LWIN, "windows": VK_LWIN, "super": VK_LWIN,
    "enter": 0x0D, "return": 0x0D,
    "esc": 0x1B, "escape": 0x1B,
    "tab": 0x09,
    "space": 0x20,
    "backspace": 0x08,
    "delete": 0x2E, "del": 0x2E,
    "insert": 0x2D,
    "home": 0x24, "end": 0x23,
    "pageup": 0x21, "pagedown": 0x22,
    "up": 0x26, "down": 0x28, "left": 0x25, "right": 0x27,
    "printscreen": 0x2C,
    "pause": 0x13,
    "capslock": 0x14,
    "semicolon": 0xBA, "equal": 0xBB, "comma": 0xBC, "minus": 0xBD,
    "period": 0xBE, "slash": 0xBF, "grave": 0xC0,
    "leftbracket": 0xDB, "backslash": 0xDC, "rightbracket": 0xDD,
    "quote": 0xDE,
}
for _i, _c in enumerate(string.ascii_lowercase):
    _VK[_c] = 0x41 + _i          # 'a' -> 0x41 ('A' virtual key)
for _i in range(10):
    _VK[str(_i)] = 0x30 + _i     # '0' -> 0x30
for _i in range(1, 25):
    _VK[f"f{_i}"] = 0x70 + _i - 1  # f1 -> VK_F1

_USER32_SUPPORTED_HINT = (
    "supported names include: ctrl, alt, shift, win, a-z, 0-9, f1-f24, "
    "enter, esc, tab, space, up, down, left, right, home, end, pageup, "
    "pagedown, delete, backspace"
)


def _resolve_key(name: str) -> int:
    """Map a hotkey name to its virtual-key code; unknown -> IoError."""
    key = str(name).strip().lower()
    try:
        return _VK[key]
    except KeyError:
        raise IoError(
            f"unknown hotkey key {name!r}; {_USER32_SUPPORTED_HINT}"
        ) from None


_user32_cache = None


def _load_user32():
    """Own user32 handle with explicit argtypes (64-bit safe).

    Deliberately NOT ctypes.windll: windll's function objects are
    process-global and windows_pointer.py already binds
    SendInput.argtypes to its own INPUT struct.
    """
    global _user32_cache
    if _user32_cache is not None:
        return _user32_cache
    if sys.platform != "win32":
        raise IoError("WindowsMotorBackend requires Windows")
    loader = getattr(ctypes, "WinDLL", ctypes.CDLL)
    u = loader("user32", use_last_error=True)
    u.SendInput.argtypes = [wintypes.UINT, ctypes.POINTER(INPUT),
                            ctypes.c_int]
    u.SendInput.restype = wintypes.UINT
    _user32_cache = u
    return u


class WindowsMotorBackend:
    """MotorBackend over SendInput; lease enforced by the ConsentGate.

    pointer: the guarded pointer from io.factory.make_stack (move_to /
    click keep their geometry conversion and lease check there).
    gate:    ConsentGate (or anything with check()) — consulted before
             every injection so LeaseRevokedError surfaces to the
             executor even if the pointer wrapper changes.
    """

    def __init__(self, pointer, gate, *, user32=None) -> None:
        self._pointer = pointer
        self._gate = gate
        self._user32 = user32 if user32 is not None else _load_user32()
        # Process-wide DPI awareness; idempotent, already set by
        # WindowsPointer in the normal factory flow.
        set_dpi_awareness(self._user32)

    # -- protocol: pointer ops delegate to the factory pointer ----------

    def move_to(self, display_id: str, x: int, y: int) -> None:
        self._gate.check()
        self._pointer.move_to(display_id, x, y)

    def click(self, display_id: str, x: int, y: int,
              button: str = "left") -> None:
        self._gate.check()
        self._pointer.click(display_id, x, y, button)

    def drag(self, display_id: str, x1: int, y1: int,
             x2: int, y2: int) -> None:
        self._gate.check()
        self._pointer.move_to(display_id, x1, y1)
        self._mouse(MOUSEEVENTF_LEFTDOWN)
        try:
            self._pointer.move_to(display_id, x2, y2)
        finally:
            # Never leave the button stuck, even if the move failed.
            self._mouse(MOUSEEVENTF_LEFTUP)

    # -- protocol: keyboard / wheel --------------------------------------

    def type_text(self, display_id: str, text: str) -> None:
        self._gate.check()
        # Pace the Unicode injection: a tight SendInput loop gets events
        # dropped or garbled by the Windows input pipeline (keyboard hooks,
        # Filter Keys, queue timing) -- lost keyups turn into auto-repeat
        # floods. Measured on the test laptop: 0 ms -> corrupted, 50 ms ->
        # byte-exact. Override with THREEMONKEY_TYPE_DELAY_MS.
        delay = float(os.environ.get("THREEMONKEY_TYPE_DELAY_MS", "50")) / 1000.0
        for ch in text:
            # UTF-16 code units: BMP chars -> one send, astral chars ->
            # a surrogate pair -> two sends (Windows reassembles them).
            raw = ch.encode("utf-16-le", errors="surrogatepass")
            for i in range(0, len(raw), 2):
                scan = raw[i] | (raw[i + 1] << 8)
                self._key(0, scan, KEYEVENTF_UNICODE)
                time.sleep(delay)
                self._key(0, scan, KEYEVENTF_UNICODE | KEYEVENTF_KEYUP)
                time.sleep(delay)

    def hotkey(self, display_id: str, keys: list[str]) -> None:
        self._gate.check()
        # Resolve ALL names before pressing anything: an unknown key in
        # a partially-pressed chord would otherwise leave modifiers down.
        vks = [_resolve_key(k) for k in keys]
        for vk in vks:
            self._key(vk, 0, 0)
        for vk in reversed(vks):
            self._key(vk, 0, KEYEVENTF_KEYUP)

    def scroll(self, display_id: str, steps: int) -> None:
        self._gate.check()
        self._mouse(MOUSEEVENTF_WHEEL,
                    data=(int(steps) * WHEEL_DELTA) & 0xFFFFFFFF)

    # -- safety -----------------------------------------------------------

    def release_all(self) -> None:
        """Best-effort release of modifiers and mouse buttons.

        No gate check by design: the executor calls this on stop/kill,
        where stuck input must be released even though the lease (and
        possibly the whole gate) is gone. Failures are swallowed — a
        broken SendInput must not mask the shutdown path.
        """
        for vk in _RELEASE_MODIFIERS:
            try:
                self._key(vk, 0, KEYEVENTF_KEYUP)
            except Exception:  # noqa: BLE001 — best effort
                pass
        for flags in _RELEASE_BUTTONS:
            try:
                self._mouse(flags)
            except Exception:  # noqa: BLE001 — best effort
                pass

    # -- SendInput plumbing -------------------------------------------------

    def _send(self, inp: INPUT) -> None:
        sent = self._user32.SendInput(1, ctypes.byref(inp),
                                      ctypes.sizeof(INPUT))
        if sent != 1:
            raise IoError(f"SendInput injected {sent}/1 events")

    def _key(self, vk: int, scan: int, flags: int) -> None:
        inp = INPUT(type=INPUT_KEYBOARD)
        inp.u.ki = KEYBDINPUT(wVk=vk, wScan=scan, dwFlags=flags,
                              time=0, dwExtraInfo=None)
        self._send(inp)

    def _mouse(self, flags: int, data: int = 0) -> None:
        inp = INPUT(type=INPUT_MOUSE)
        inp.u.mi = MOUSEINPUT(dx=0, dy=0, mouseData=data, dwFlags=flags,
                              time=0, dwExtraInfo=None)
        self._send(inp)


__all__ = [
    "INPUT", "KEYBDINPUT", "MOUSEINPUT", "WindowsMotorBackend",
    "INPUT_MOUSE", "INPUT_KEYBOARD",
    "KEYEVENTF_KEYUP", "KEYEVENTF_UNICODE",
    "MOUSEEVENTF_LEFTDOWN", "MOUSEEVENTF_LEFTUP",
    "MOUSEEVENTF_RIGHTDOWN", "MOUSEEVENTF_RIGHTUP",
    "MOUSEEVENTF_MIDDLEDOWN", "MOUSEEVENTF_MIDDLEUP",
    "MOUSEEVENTF_WHEEL", "WHEEL_DELTA",
    "VK_CONTROL", "VK_MENU", "VK_SHIFT", "VK_LWIN",
]
