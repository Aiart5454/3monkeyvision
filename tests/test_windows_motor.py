"""WindowsMotorBackend call contracts against a fake user32 (P0-2).

Verifies the exact SendInput sequences (hotkey chord order, unicode
surrogate pairs, wheel delta, release_all, drag button order) and the
lease policy integration — no Windows needed: the backend accepts an
injected user32 object (same pattern as test_io_windows.py), and the
gate is the real ConsentGate from io.base.
"""
from __future__ import annotations

import ctypes
import unittest

from threemonkey.host.commands import MotorBackend
from threemonkey.io.base import ConsentGate, IoError, LeaseRevokedError
from threemonkey.io.windows_motor import (
    INPUT,
    INPUT_KEYBOARD,
    INPUT_MOUSE,
    KEYEVENTF_KEYUP,
    KEYEVENTF_UNICODE,
    MOUSEEVENTF_LEFTDOWN,
    MOUSEEVENTF_LEFTUP,
    MOUSEEVENTF_MIDDLEUP,
    MOUSEEVENTF_RIGHTUP,
    MOUSEEVENTF_WHEEL,
    VK_CONTROL,
    VK_LWIN,
    VK_MENU,
    VK_SHIFT,
    WindowsMotorBackend,
)


class FakeUser32:
    """Records SendInput calls, decoding the INPUT struct like the real one."""

    def __init__(self, send_result=1) -> None:
        self.events: list[tuple] = []  # ("key", vk, scan, flags) | ("mouse", flags, data)
        self.send_result = send_result

    def SendInput(self, n, ref, size):  # noqa: N802 — Win32 naming
        assert n == 1 and size == ctypes.sizeof(INPUT)
        inp = ctypes.cast(ref, ctypes.POINTER(INPUT)).contents
        if inp.type == INPUT_KEYBOARD:
            ki = inp.u.ki
            self.events.append(("key", int(ki.wVk), int(ki.wScan),
                                int(ki.dwFlags)))
        elif inp.type == INPUT_MOUSE:
            mi = inp.u.mi
            self.events.append(("mouse", int(mi.dwFlags), int(mi.mouseData)))
        else:
            raise AssertionError(f"unexpected INPUT type {inp.type}")
        return self.send_result

    def SetProcessDpiAwarenessContext(self, ctx):  # noqa: N802
        return 1


class FakePointer:
    def __init__(self) -> None:
        self.moves: list[tuple] = []
        self.clicks: list[tuple] = []

    def move_to(self, display_id, x, y):
        self.moves.append((display_id, x, y))

    def click(self, display_id, x, y, button="left"):
        self.clicks.append((display_id, x, y, button))


class StubIndicator:
    def show(self):
        pass

    def hide(self):
        pass

    def close(self):
        pass


def make_backend(gate=None, user32=None, pointer=None):
    ptr = pointer if pointer is not None else FakePointer()
    u32 = user32 if user32 is not None else FakeUser32()
    g = gate if gate is not None else ConsentGate(indicator=StubIndicator())
    backend = WindowsMotorBackend(ptr, g, user32=u32)
    return backend, ptr, u32, g


def authorized_gate():
    g = ConsentGate(indicator=StubIndicator())
    g.authorize()
    return g


class TestMotorBackendProtocol(unittest.TestCase):
    def test_satisfies_motor_backend_protocol(self) -> None:
        backend, _ptr, _u32, _g = make_backend(gate=authorized_gate())
        self.assertIsInstance(backend, MotorBackend)


class TestPointerDelegation(unittest.TestCase):
    def test_move_to_delegates_to_pointer(self) -> None:
        backend, ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.move_to("screen1", 5, 6)
        self.assertEqual(ptr.moves, [("screen1", 5, 6)])
        self.assertEqual(u32.events, [])  # no direct injection

    def test_click_delegates_with_button(self) -> None:
        backend, ptr, _u32, _g = make_backend(gate=authorized_gate())
        backend.click("screen1", 10, 20, "right")
        self.assertEqual(ptr.clicks, [("screen1", 10, 20, "right")])

    def test_drag_sequence_move_down_move_up(self) -> None:
        backend, ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.drag("screen1", 1, 2, 30, 40)
        self.assertEqual(ptr.moves, [("screen1", 1, 2), ("screen1", 30, 40)])
        self.assertEqual(u32.events, [
            ("mouse", MOUSEEVENTF_LEFTDOWN, 0),
            ("mouse", MOUSEEVENTF_LEFTUP, 0),
        ])


class TestHotkey(unittest.TestCase):
    def test_chord_down_forward_up_reverse(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.hotkey("screen1", ["ctrl", "alt", "delete"])
        downs = [e for e in u32.events if e[3] & KEYEVENTF_KEYUP == 0]
        ups = [e for e in u32.events if e[3] & KEYEVENTF_KEYUP]
        self.assertEqual([d[1] for d in downs], [VK_CONTROL, VK_MENU, 0x2E])
        self.assertEqual([u_[1] for u_ in ups], [0x2E, VK_MENU, VK_CONTROL])
        self.assertEqual(len(u32.events), 6)

    def test_single_key_pressed_and_released(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.hotkey("screen1", ["enter"])
        self.assertEqual(u32.events, [
            ("key", 0x0D, 0, 0),
            ("key", 0x0D, 0, KEYEVENTF_KEYUP),
        ])

    def test_unknown_key_raises_and_injects_nothing(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        with self.assertRaises(IoError) as ctx:
            backend.hotkey("screen1", ["ctrl", "f13x", "alt"])
        self.assertIn("f13x", str(ctx.exception))  # names the offender
        self.assertEqual(u32.events, [])  # nothing pressed, nothing stuck

    def test_letters_digits_and_fkeys_resolve(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.hotkey("screen1", ["a", "0", "f1"])
        vks = [e[1] for e in u32.events if not (e[3] & KEYEVENTF_KEYUP)]
        self.assertEqual(vks, [0x41, 0x30, 0x70])


class TestTypeText(unittest.TestCase):
    def test_bmp_chars_unicode_down_up_pairs(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.type_text("screen1", "ab")
        self.assertEqual(u32.events, [
            ("key", 0, ord("a"), KEYEVENTF_UNICODE),
            ("key", 0, ord("a"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
            ("key", 0, ord("b"), KEYEVENTF_UNICODE),
            ("key", 0, ord("b"), KEYEVENTF_UNICODE | KEYEVENTF_KEYUP),
        ])

    def test_astral_char_sends_two_surrogate_pairs(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.type_text("screen1", "\U0001F600")  # 😀
        scans = [e[2] for e in u32.events]
        self.assertEqual(scans, [0xD83D, 0xD83D, 0xDE00, 0xDE00])
        self.assertTrue(all(e[3] & KEYEVENTF_UNICODE for e in u32.events))
        self.assertEqual(len(u32.events), 4)  # two sends, each down+up

    def test_empty_text_injects_nothing(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.type_text("screen1", "")
        self.assertEqual(u32.events, [])


class TestScroll(unittest.TestCase):
    def test_positive_steps_wheel_delta(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.scroll("screen1", 3)
        self.assertEqual(u32.events, [("mouse", MOUSEEVENTF_WHEEL, 360)])

    def test_negative_steps_wraps_to_dword(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.scroll("screen1", -2)
        self.assertEqual(u32.events,
                         [("mouse", MOUSEEVENTF_WHEEL, (-240) & 0xFFFFFFFF)])


class TestReleaseAll(unittest.TestCase):
    def test_releases_modifiers_and_buttons(self) -> None:
        backend, _ptr, u32, _g = make_backend(gate=authorized_gate())
        backend.release_all()
        keyups = [e for e in u32.events if e[0] == "key"]
        mouseups = [e for e in u32.events if e[0] == "mouse"]
        self.assertEqual([k[1] for k in keyups],
                         [VK_CONTROL, VK_MENU, VK_SHIFT, VK_LWIN])
        self.assertTrue(all(k[3] & KEYEVENTF_KEYUP for k in keyups))
        self.assertEqual([m[1] for m in mouseups],
                         [MOUSEEVENTF_LEFTUP, MOUSEEVENTF_RIGHTUP,
                          MOUSEEVENTF_MIDDLEUP])

    def test_works_after_gate_stopped(self) -> None:
        # Kill switch fired: lease gone, but stuck input must still release.
        g = ConsentGate(indicator=StubIndicator())
        g.authorize()
        g.stop("kill")
        backend, _ptr, u32, _g = make_backend(gate=g)
        backend.release_all()  # must not raise
        self.assertEqual(len(u32.events), 7)  # 4 keyups + 3 mouseups

    def test_swallows_injection_failures(self) -> None:
        backend, _ptr, _u32, _g = make_backend(
            gate=authorized_gate(), user32=FakeUser32(send_result=0))
        backend.release_all()  # SendInput fails for every event; no raise


class TestLeaseEnforcement(unittest.TestCase):
    def test_all_gated_ops_raise_lease_revoked_without_lease(self) -> None:
        g = ConsentGate(indicator=StubIndicator())  # never authorized
        backend, ptr, u32, _g = make_backend(gate=g)
        ops = [
            lambda: backend.move_to("screen1", 1, 2),
            lambda: backend.click("screen1", 1, 2),
            lambda: backend.drag("screen1", 1, 2, 3, 4),
            lambda: backend.type_text("screen1", "x"),
            lambda: backend.hotkey("screen1", ["ctrl", "c"]),
            lambda: backend.scroll("screen1", 1),
        ]
        for op in ops:
            with self.assertRaises(LeaseRevokedError):
                op()
        self.assertEqual(ptr.moves, [])
        self.assertEqual(ptr.clicks, [])
        self.assertEqual(u32.events, [])  # nothing reached SendInput

    def test_lease_revoked_after_stop_propagates(self) -> None:
        g = authorized_gate()
        backend, _ptr, u32, _g = make_backend(gate=g)
        g.stop("kill")
        with self.assertRaises(LeaseRevokedError):
            backend.type_text("screen1", "x")
        self.assertEqual(u32.events, [])


class TestSendInputFailure(unittest.TestCase):
    def test_injection_failure_raises_ioerror(self) -> None:
        backend, _ptr, _u32, _g = make_backend(
            gate=authorized_gate(), user32=FakeUser32(send_result=0))
        with self.assertRaises(IoError):
            backend.type_text("screen1", "a")

    def test_unknown_platform_without_injected_user32(self) -> None:
        # On Linux the default loader must refuse clearly (never windll).
        import sys
        if sys.platform == "win32":
            self.skipTest("Windows host: loader works")
        with self.assertRaises(IoError):
            WindowsMotorBackend(FakePointer(), authorized_gate())


if __name__ == "__main__":
    unittest.main()
