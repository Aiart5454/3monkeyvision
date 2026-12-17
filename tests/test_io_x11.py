"""X11Pointer call contracts against fake libX11/libXtst.

Verifies the XTEST sequence (motion, button down/up order, flush) and
cursor parsing — no X server needed.
"""
from __future__ import annotations

import ctypes
import unittest

from threemonkey.io.base import DisplayGeometry, IoError
from threemonkey.io.x11_pointer import X11Pointer
from threemonkey.protocol.state import Display


def make_geometry() -> DisplayGeometry:
    return DisplayGeometry(displays=(Display("screen1", 1920, 1080, 1.0, 0, 0),))


class FakeX11:
    def __init__(self, cursor=(10, 20)) -> None:
        self.cursor = cursor
        self.flushes = 0
        self.closed = False
        self.open_fails = False
        self.display = 0x1234  # plain int; code only passes it through

    def XOpenDisplay(self, name):
        return None if self.open_fails else self.display

    def XDefaultScreen(self, d):
        return 0

    def XDefaultRootWindow(self, d):
        return 0xA1

    def XQueryPointer(self, d, root, root_ret, child_ret, rx, ry, wx, wy, mask):
        ctypes.cast(rx, ctypes.POINTER(ctypes.c_int)).contents.value = self.cursor[0]
        ctypes.cast(ry, ctypes.POINTER(ctypes.c_int)).contents.value = self.cursor[1]
        return 1

    def XFlush(self, d):
        self.flushes += 1
        return 1

    def XCloseDisplay(self, d):
        self.closed = True
        return 1


class FakeXtst:
    def __init__(self) -> None:
        self.motions: list[tuple[int, int, int, int, int]] = []
        self.buttons: list[tuple[int, int, int, int]] = []

    def XTestFakeMotionEvent(self, d, screen, x, y, t):
        self.motions.append((d, screen, x, y, t))
        return 1

    def XTestFakeButtonEvent(self, d, button, press, t):
        self.buttons.append((d, button, press, t))
        return 1


def make_fakes(cursor=(10, 20)):
    x11 = FakeX11(cursor)
    xtst = FakeXtst()
    return x11, xtst, (x11, xtst)


class TestX11Pointer(unittest.TestCase):
    def test_open_failure_raises(self) -> None:
        x11, xtst, libs = make_fakes()
        x11.open_fails = True
        with self.assertRaises(IoError):
            X11Pointer(make_geometry(), libs=libs)

    def test_cursor_position_is_display_relative(self) -> None:
        geo = DisplayGeometry(
            displays=(Display("screen2", 1920, 1080, 1.0, 1920, 0),)
        )
        _, _, libs = make_fakes(cursor=(2000, 300))
        ptr = X11Pointer(geo, libs=libs)
        self.assertEqual(ptr.cursor_position("screen2"), (80, 300))

    def test_move_to_flushes(self) -> None:
        x11, xtst, libs = make_fakes()
        ptr = X11Pointer(make_geometry(), libs=libs)
        ptr.move_to("screen1", 300, 400)
        self.assertEqual(xtst.motions[-1][2:], (300, 400, 0))
        self.assertGreaterEqual(x11.flushes, 1)

    def test_move_to_converts_origin(self) -> None:
        geo = DisplayGeometry(
            displays=(Display("screen2", 1920, 1080, 1.0, 1920, 0),)
        )
        _, xtst, libs = make_fakes()
        ptr = X11Pointer(geo, libs=libs)
        ptr.move_to("screen2", 10, 20)
        self.assertEqual(xtst.motions[-1][2:4], (1930, 20))

    def test_click_sequence_left_down_then_up(self) -> None:
        x11, xtst, libs = make_fakes()
        ptr = X11Pointer(make_geometry(), libs=libs)
        ptr.click("screen1", 50, 60, "left")
        # move first, then button down (press=1), then up (press=0)
        self.assertEqual(len(xtst.motions), 1)
        self.assertEqual(xtst.buttons, [(0x1234, 1, 1, 0), (0x1234, 1, 0, 0)])

    def test_click_right_uses_button_3(self) -> None:
        _, xtst, libs = make_fakes()
        ptr = X11Pointer(make_geometry(), libs=libs)
        ptr.click("screen1", 1, 2, "right")
        self.assertEqual(xtst.buttons[0][1], 3)

    def test_click_unknown_button_raises(self) -> None:
        _, _, libs = make_fakes()
        ptr = X11Pointer(make_geometry(), libs=libs)
        with self.assertRaises(IoError):
            ptr.click("screen1", 1, 2, "back")

    def test_close(self) -> None:
        x11, _, libs = make_fakes()
        ptr = X11Pointer(make_geometry(), libs=libs)
        ptr.close()
        self.assertTrue(x11.closed)


if __name__ == "__main__":
    unittest.main()