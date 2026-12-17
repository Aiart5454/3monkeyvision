"""WindowsPointer + HotkeyKillSwitch call contracts, against a fake user32.

Verifies the exact Win32 call sequence (SetCursorPos, SendInput down/up
order, button flags, hotkey registration) without Windows.
"""
from __future__ import annotations

import ctypes
import unittest
from ctypes import wintypes

from threemonkey.io.base import DisplayGeometry, IoError
from threemonkey.io.windows_pointer import (
    HK_ID,
    MOD_ALT,
    MOD_CONTROL,
    MOD_NOREPEAT,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
    VK_ESCAPE,
    WM_HOTKEY,
    INPUT,
    WindowsPointer,
    _BUTTON_FLAGS,
)
from threemonkey.protocol.state import Display


def make_geometry() -> DisplayGeometry:
    return DisplayGeometry(displays=(Display("screen1", 1920, 1080, 1.0, 0, 0),))


class FakeUser32:
    def __init__(self, cursor=(100, 200)) -> None:
        self.cursor = cursor
        self.set_calls: list[tuple[int, int]] = []
        self.injected: list[int] = []
        self.registered: list[tuple] = []

    def GetCursorPos(self, ref):  # noqa: N802 — Win32 naming
        pt = ctypes.cast(ref, ctypes.POINTER(wintypes.POINT)).contents
        pt.x, pt.y = self.cursor
        return 1

    def SetCursorPos(self, x, y):  # noqa: N802
        self.set_calls.append((x, y))
        self.cursor = (x, y)
        return 1

    def SendInput(self, n, ref, size):  # noqa: N802
        assert n == 1 and size == ctypes.sizeof(INPUT)
        inp = ctypes.cast(ref, ctypes.POINTER(INPUT)).contents
        self.injected.append(int(inp.u.mi.dwFlags))
        return 1

    def RegisterHotKey(self, hwnd, hid, mods, vk) -> int:  # noqa: N802
        self.registered.append((hwnd, hid, mods, vk))
        return 1

    def UnregisterHotKey(self, hwnd, hid):  # noqa: N802
        return 1

    def SetProcessDpiAwarenessContext(self, ctx):  # noqa: N802
        return 1


class TestWindowsPointer(unittest.TestCase):
    def test_cursor_position_is_display_relative(self) -> None:
        geo = DisplayGeometry(
            displays=(Display("screen2", 1920, 1080, 1.0, 1920, 0),)
        )
        fake = FakeUser32(cursor=(2000, 300))
        ptr = WindowsPointer(geo, user32=fake)
        self.assertEqual(ptr.cursor_position("screen2"), (80, 300))

    def test_move_to_converts_to_screen_coords(self) -> None:
        geo = DisplayGeometry(
            displays=(Display("screen2", 1920, 1080, 1.0, 1920, 0),)
        )
        fake = FakeUser32()
        ptr = WindowsPointer(geo, user32=fake)
        ptr.move_to("screen2", 10, 20)
        self.assertEqual(fake.set_calls, [(1930, 20)])

    def test_click_sequence_left(self) -> None:
        fake = FakeUser32()
        ptr = WindowsPointer(make_geometry(), user32=fake)
        ptr.click("screen1", 50, 60, "left")
        self.assertEqual(fake.set_calls, [(50, 60)])
        self.assertEqual(fake.injected, [MOUSEEVENTF_LEFTDOWN, MOUSEEVENTF_LEFTUP])

    def test_click_sequence_right(self) -> None:
        fake = FakeUser32()
        ptr = WindowsPointer(make_geometry(), user32=fake)
        ptr.click("screen1", 1, 2, "right")
        self.assertEqual(fake.injected, [MOUSEEVENTF_RIGHTDOWN, MOUSEEVENTF_RIGHTUP])

    def test_click_unknown_button_raises(self) -> None:
        ptr = WindowsPointer(make_geometry(), user32=FakeUser32())
        with self.assertRaises(IoError):
            ptr.click("screen1", 1, 2, "back")

    def test_button_flags_cover_protocol_buttons(self) -> None:
        self.assertEqual(set(_BUTTON_FLAGS), {"left", "right", "middle"})


class TestHotkeyKillSwitch(unittest.TestCase):
    """Pump-thread registration + WM_HOTKEY -> gate.stop(), against fakes."""

    class FakeGate:
        def __init__(self) -> None:
            self.stopped_with = None

        def stop(self, reason: str = "") -> None:
            self.stopped_with = reason

    class PumpUser32(FakeUser32):
        """user32 fake with a scripted message queue."""

        def __init__(self, messages=(), register_ok=True) -> None:
            super().__init__()
            self._messages = list(messages)
            self._register_ok = register_ok
            self.call_order: list[str] = []

        def PeekMessageW(self, ref, hwnd, min_, max_, flags):  # noqa: N802
            self.call_order.append("peek")
            return 0

        def RegisterHotKey(self, hwnd, hid, mods, vk):  # noqa: N802
            self.call_order.append("register")
            self.registered.append((hwnd, hid, mods, vk))
            return 1 if self._register_ok else 0

        def GetMessageW(self, ref, hwnd, min_, max_):  # noqa: N802
            if not self._messages:
                return 0  # quit the pump
            message = self._messages.pop(0)
            msg = ctypes.cast(ref, ctypes.POINTER(wintypes.MSG)).contents
            msg.message = message[0]
            msg.wParam = message[1]
            return 1

        def UnregisterHotKey(self, hwnd, hid):  # noqa: N802
            self.call_order.append("unregister")
            return 1

        def TranslateMessage(self, ref):  # noqa: N802
            return 1

        def DispatchMessageW(self, ref):  # noqa: N802
            return 0

    def _make(self, **kw):
        from threemonkey.io.windows_pointer import HotkeyKillSwitch

        gate = self.FakeGate()
        fake = self.PumpUser32(**kw)
        hk = HotkeyKillSwitch(gate, user32=fake)
        return hk, gate, fake

    def test_pump_creates_queue_then_registers(self) -> None:
        hk, gate, fake = self._make()
        hk._running = True
        hk._pump()  # synchronous: GetMessageW returns 0 -> exits
        self.assertEqual(fake.call_order[:2], ["peek", "register"])
        hwnd, hid, mods, vk = fake.registered[0]
        self.assertEqual((hwnd, hid), (None, HK_ID))
        self.assertEqual(mods, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT)
        self.assertEqual(vk, VK_ESCAPE)

    def test_hotkey_message_stops_gate(self) -> None:
        hk, gate, fake = self._make(messages=[(WM_HOTKEY, HK_ID)])
        hk._running = True
        hk._pump()
        self.assertEqual(gate.stopped_with, "hotkey Ctrl+Alt+Esc")
        self.assertIn("unregister", fake.call_order)

    def test_foreign_hotkey_ignored(self) -> None:
        hk, gate, fake = self._make(messages=[(WM_HOTKEY, 0x9999)])
        hk._running = True
        hk._pump()
        self.assertIsNone(gate.stopped_with)

    def test_registration_failure_reported(self) -> None:
        hk, gate, fake = self._make(register_ok=False)
        hk._running = True
        hk._pump()
        self.assertFalse(hk._ok)
        self.assertIsNone(gate.stopped_with)

    def test_start_raises_on_registration_failure(self) -> None:
        hk, gate, fake = self._make(register_ok=False)
        with self.assertRaises(IoError):
            hk.start()


if __name__ == "__main__":
    unittest.main()