"""P1 main-window gate: the window must build, cycle Start/Stop against a
mock runtime, switch RU/EN, and issue a real one-time pairing code."""
from __future__ import annotations

import os
import sys
import time
import unittest
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
os.environ.setdefault("DISPLAY", ":99")
sys.path.insert(0, str(REPO / "desktop"))


def _display_ready() -> bool:
    if not os.environ.get("DISPLAY"):
        return False
    try:
        import tkinter
        probe = tkinter.Tk()
        probe.destroy()
        return True
    except Exception:
        return False


@unittest.skipUnless(_display_ready(), "no usable DISPLAY for Tk")
class MainWindowGateTests(unittest.TestCase):

    def _window(self):
        from threemonkey.app import build_runtime
        import main_window
        runtime, _cleanup, _note = build_runtime(mock=True, stop_file=None)
        win = main_window.MainWindow(runtime)
        self.addCleanup(win.close)
        return win

    def test_five_tabs_and_status_cycle(self):
        win = self._window()
        win.update()
        self.assertEqual(len(win.nb.tabs()), 5)
        self.assertEqual(win.runtime.status.value.upper(), "STOPPED")
        win.on_start()
        win.update()
        self.assertEqual(win.runtime.status.value.upper(), "OBSERVING")
        win.on_start()  # Start button acts as Stop while running
        win.update()
        self.assertEqual(win.runtime.status.value.upper(), "STOPPED")

    def test_language_switch_retexts(self):
        win = self._window()
        win.update()
        self.assertEqual(win.start_btn.cget("text"), "Старт")
        win.on_lang()
        win.update()
        self.assertEqual(win.start_btn.cget("text"), "Start")
        self.assertIn("Live", [win.nb.tab(t, "text") for t in win.nb.tabs()])

    def test_render_passes_do_not_raise(self):
        win = self._window()
        win.update()
        win._render_state()
        win._render_events()
        win._render_models()
        win._render_diag()
        win.update()

    def test_pair_button_issues_one_time_code(self):
        win = self._window()
        win.on_pair()
        deadline = time.time() + 6
        while not getattr(win._transport, "code", "") and time.time() < deadline:
            win.update()
            time.sleep(0.05)
        code = getattr(win._transport, "code", "")
        self.assertTrue(code, "pairing server did not issue a code")
        self.assertTrue(win._transport.url.startswith("ws://127.0.0.1:"))
        self.assertRegex(code, r"^[0-9a-f]{16,}$")


if __name__ == "__main__":
    unittest.main()