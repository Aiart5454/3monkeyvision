"""Factory dispatch + MSSCapture contract (fake mss).

Wayland-only and headless hosts must be refused with guidance, never
silently downgraded (AGENTS.md: no stealth, explicit errors).
"""
from __future__ import annotations

import os
import sys
import unittest
from unittest import mock

from threemonkey.io import factory
from threemonkey.io.base import IoError
from threemonkey.io.mss_capture import MSSCapture


class TestMSSCapture(unittest.TestCase):
    def _fake_mss_module(self, monitors):
        import types

        class FakeSct:
            def __init__(self):
                self.monitors = monitors

            def grab(self, mon):
                class Shot:
                    width = mon["width"]
                    height = mon["height"]
                    rgb = b"\x00\x01\x02" * (mon["width"] * mon["height"])

                return Shot()

            def close(self):
                pass

        return types.SimpleNamespace(mss=lambda: FakeSct())

    def test_displays_skip_virtual_monitor(self) -> None:
        monitors = [
            {"left": 0, "top": 0, "width": 3840, "height": 1080},  # union
            {"left": 0, "top": 0, "width": 1920, "height": 1080},
            {"left": 1920, "top": 0, "width": 1920, "height": 1080},
        ]
        with mock.patch.dict(sys.modules, {"mss": self._fake_mss_module(monitors)}):
            cap = MSSCapture()
        ids = [d.id for d in cap.displays()]
        self.assertEqual(ids, ["screen1", "screen2"])
        self.assertEqual(cap.displays()[1].origin_x, 1920)

    def test_grab_returns_rgb_frame(self) -> None:
        monitors = [
            {"left": 0, "top": 0, "width": 4, "height": 2},  # union (index 0)
            {"left": 0, "top": 0, "width": 4, "height": 2},
        ]
        with mock.patch.dict(sys.modules, {"mss": self._fake_mss_module(monitors)}):
            cap = MSSCapture()
        frame = cap.grab("screen1")
        self.assertEqual((frame.width, frame.height), (4, 2))
        self.assertEqual(len(frame.data), frame.expected_size)

    def test_grab_unknown_display_raises(self) -> None:
        monitors = [
            {"left": 0, "top": 0, "width": 4, "height": 2},  # union (index 0)
            {"left": 0, "top": 0, "width": 4, "height": 2},
        ]
        with mock.patch.dict(sys.modules, {"mss": self._fake_mss_module(monitors)}):
            cap = MSSCapture()
        with self.assertRaises(IoError):
            cap.grab("screen9")


class TestFactoryDispatch(unittest.TestCase):
    def test_wayland_only_is_refused(self) -> None:
        env = {"WAYLAND_DISPLAY": "wayland-0"}
        with mock.patch.dict(os.environ, env, clear=True), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(factory, "MSSCapture") as cap:
            cap.return_value.displays.return_value = ()
            with self.assertRaises(IoError) as ctx:
                factory.make_stack()
        self.assertIn("Wayland", str(ctx.exception))

    def test_headless_linux_is_refused(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True), \
                mock.patch.object(sys, "platform", "linux"), \
                mock.patch.object(factory, "MSSCapture") as cap:
            cap.return_value.displays.return_value = ()
            with self.assertRaises(IoError) as ctx:
                factory.make_stack()
        self.assertIn("DISPLAY", str(ctx.exception))

    def test_unsupported_platform_is_refused(self) -> None:
        with mock.patch.object(sys, "platform", "darwin"), \
                mock.patch.object(factory, "MSSCapture") as cap:
            cap.return_value.displays.return_value = ()
            with self.assertRaises(IoError):
                factory.make_stack()


if __name__ == "__main__":
    unittest.main()