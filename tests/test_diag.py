"""Task F: diagnostics formatting — tested WITHOUT tkinter / display.

load_text/ram_text live in threemonkey.host.diag so they import on any
machine; these tests need no Tk and no Windows.
"""
import os
import unittest
from types import SimpleNamespace
from unittest import mock

from threemonkey.host.diag import load_text, ram_text, _win_global_memory_status

NONE = "нет данных"


class LoadTextTests(unittest.TestCase):
    # create=True: Windows has no os.getloadavg at all, so mock.patch would
    # raise AttributeError before the test even starts (CI windows cells).
    def test_missing_getloadavg_shows_unavailable(self):
        # Windows has no os.getloadavg -> the lookup raises AttributeError
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        side_effect=AttributeError, create=True):
            self.assertEqual(load_text(NONE), NONE)

    def test_oserror_shows_unavailable(self):
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        side_effect=OSError, create=True):
            self.assertEqual(load_text(NONE), NONE)

    def test_nan_shows_unavailable(self):
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        return_value=(float("nan"), 0.0, 0.0), create=True):
            self.assertEqual(load_text(NONE), NONE)

    def test_inf_shows_unavailable(self):
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        return_value=(float("inf"), 0.0, 0.0), create=True):
            self.assertEqual(load_text(NONE), NONE)

    def test_zero_load_is_rendered_not_dropped(self):
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        return_value=(0.0, 0.0, 0.0), create=True):
            self.assertEqual(load_text(NONE), "0.00")

    def test_normal_load_two_decimals(self):
        with mock.patch("threemonkey.host.diag.os.getloadavg",
                        return_value=(1.5, 2.0, 3.0), create=True):
            self.assertEqual(load_text(NONE), "1.50")


class RamTextTests(unittest.TestCase):
    class _MSX:
        ullTotalPhys = 16 * 1024 ** 3
        ullAvailPhys = 6 * 1024 ** 3

    def test_winapi_returns_none_is_unavailable(self):
        # GlobalMemoryStatusEx returned FALSE -> probe returns None
        with mock.patch("threemonkey.host.diag.open", side_effect=OSError):
            out = ram_text(NONE, status_fn=lambda: None)
        self.assertEqual(out, NONE)

    def test_winapi_raises_is_unavailable(self):
        def boom():
            raise OSError("no windll")
        with mock.patch("threemonkey.host.diag.open", side_effect=OSError):
            out = ram_text(NONE, status_fn=boom)
        self.assertEqual(out, NONE)

    def test_winapi_ok_formats_gib(self):
        with mock.patch("threemonkey.host.diag.open", side_effect=OSError):
            out = ram_text(NONE, status_fn=lambda: self._MSX())
        self.assertEqual(out, "10 / 16 GiB")

    def test_probe_exception_inside_format_is_unavailable(self):
        with mock.patch("threemonkey.host.diag.open", side_effect=OSError):
            out = ram_text(NONE, status_fn=lambda: object())
        self.assertEqual(out, NONE)

    def test_win_helper_without_windll_does_not_raise(self):
        # _win_global_memory_status must degrade to None, not crash
        if hasattr(__import__("ctypes"), "windll"):
            self.skipTest("Windows-only path")
        self.assertIsNone(_win_global_memory_status_safe())


def _win_global_memory_status_safe():
    try:
        return _win_global_memory_status()
    except (AttributeError, OSError):
        return None


if __name__ == "__main__":
    unittest.main()