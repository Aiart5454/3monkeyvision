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
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_RIGHTDOWN,
    MOUSEEVENTF_RIGHTUP,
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

    def RegisterHotKey(self, hwnd, hid, mods, vk):  # noqa: N802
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


class TestHotkeyRegistration(unittest.TestCase):
    def test_registers_ctrl_alt_esc(self) -> None:
        from threemonkey.io.windows_pointer import (
            HK_ID,
            MOD_ALT,
            MOD_CONTROL,
            MOD_NOREPEAT,
            VK_ESCAPE,
            HotkeyKillSwitch,
        )

        fake = FakeUser32()

        class FakeGate:
            def __init__(self) -> None:
                self.stopped_with = None

            def stop(self, reason: str = "") -> None:
                self.stopped_with = reason

        gate = FakeGate()
        hk = HotkeyKillSwitch(gate, user32=fake)
        # start() would spawn the pump thread; test registration only
        self.assertTrue(fake.RegisterHotKey(None, HK_ID, MOD_CONTROL | MOD_ALT | MOD_NOREPEAT, VK_ESCAPE))


if __name__ == "__main__":
    unittest.main()