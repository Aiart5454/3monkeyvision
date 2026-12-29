"""Visible control indicator (SECURITY.md): a small topmost overlay shown
while a control lease is active.

Tk runs in a dedicated daemon thread; every call from other threads goes
through a queue, so show()/hide()/close() are thread-safe. If Tk cannot
start, start() raises — ConsentGate then refuses control (no indicator,
no control).
"""
from __future__ import annotations

import queue
import threading

from .base import ConsentError, IoError

_WIDTH = 210
_HEIGHT = 38
_MARGIN = 12


class Indicator:
    def __init__(
        self,
        text: str = "3MV CONTROL ACTIVE",
        color: str = "#C5A059",
        fg: str = "#141414",
    ) -> None:
        self._text = text
        self._color = color
        self._fg = fg
        self._commands: queue.Queue[str] = queue.Queue()
        self._thread: threading.Thread | None = None
        self._ready = threading.Event()
        self._error: BaseException | None = None
        self._started = False

    # ------------------------------------------------------------------ api

    def start(self) -> None:
        if self._started:
            return
        self._thread = threading.Thread(
            target=self._run, daemon=True, name="3mv-indicator"
        )
        self._thread.start()
        if not self._ready.wait(timeout=10):
            raise IoError("indicator did not start within 10s")
        if self._error is not None:
            raise IoError(f"indicator failed to start: {self._error}") from self._error
        self._started = True

    def show(self) -> None:
        self._commands.put("show")

    def hide(self) -> None:
        self._commands.put("hide")

    def close(self) -> None:
        self._commands.put("close")

    # ---------------------------------------------------------------internals

    def _run(self) -> None:
        try:
            import tkinter as tk
        except BaseException as exc:  # noqa: BLE001 — report to caller
            self._error = exc
            self._ready.set()
            return
        try:
            root = tk.Tk()
        except BaseException as exc:  # noqa: BLE001
            self._error = exc
            self._ready.set()
            return

        root.overrideredirect(True)
        root.attributes("-topmost", True)
        sx, sy = root.winfo_screenwidth(), root.winfo_screenheight()
        root.geometry(f"{_WIDTH}x{_HEIGHT}+{sx - _WIDTH - _MARGIN}+{sy - _HEIGHT - _MARGIN}")
        root.configure(bg=self._color)
        tk.Label(
            root, text=self._text, bg=self._color, fg=self._fg,
            font=("TkDefaultFont", 11, "bold"),
        ).pack(fill="both", expand=True)
        root.withdraw()  # hidden until first show()

        def poll() -> None:
            try:
                while True:
                    cmd = self._commands.get_nowait()
                    if cmd == "show":
                        root.deiconify()
                        root.attributes("-topmost", True)
                        root.lift()
                    elif cmd == "hide":
                        root.withdraw()
                    elif cmd == "close":
                        root.quit()
                        return
            except queue.Empty:
                pass
            root.after(50, poll)

        root.after(50, poll)
        self._ready.set()
        try:
            root.mainloop()
        finally:
            # Destroy on the thread that created the interpreter: a Tcl
            # interpreter finalized (or its Variables GC'd) from another
            # thread aborts the process ("Tcl_AsyncDelete: async handler
            # deleted by the wrong thread"). Seen in CI on the mic tests.
            try:
                root.destroy()
            except Exception:  # noqa: BLE001
                pass


class NullIndicator:
    """Honest stand-in for hosts where Tk is unavailable (SECURITY.md).

    The overlay can never be shown, so control stays refused: show()
    raises ConsentError, which ConsentGate.authorize() propagates —
    the same outcome as passing no indicator at all. Observe-only
    hosts keep running instead of crashing at startup (the deb venv
    has no tkinter on systems whose python3-tk targets another
    interpreter).
    """

    degraded = True

    def start(self) -> None:  # protocol no-op
        pass

    def show(self) -> None:
        raise ConsentError("no visible indicator: control refused")

    def hide(self) -> None:
        pass

    def close(self) -> None:
        pass