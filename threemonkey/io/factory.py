"""Platform dispatch (T2/T3): build capture + guarded pointer + gate.

Windows      -> MSSCapture + WindowsPointer + HotkeyKillSwitch (Ctrl+Alt+Esc)
Linux X11    -> MSSCapture + X11Pointer + stop-file kill switch
Linux Wayland-only / headless -> refused with guidance (never silent).
"""
from __future__ import annotations

import os
import sys
from pathlib import Path

from .base import ConsentGate, DisplayGeometry, GuardedPointer, IoError
from .indicator import Indicator
from .mss_capture import MSSCapture


def make_stack(
    *,
    stop_file: Path | None = None,
    with_hotkey: bool = True,
    indicator: Indicator | None = None,
):
    """Return (capture, guarded_pointer, gate, hotkey_or_None) for this host.

    The caller owns cleanup: hotkey.stop(), gate.stop(), capture.close(),
    pointer.close() (X11), indicator.close().
    """
    capture = MSSCapture()
    geometry = DisplayGeometry(capture.displays())

    if sys.platform == "win32":
        from .windows_pointer import WindowsPointer

        pointer = WindowsPointer(geometry)
    elif sys.platform.startswith("linux"):
        if not os.environ.get("DISPLAY") and os.environ.get("WAYLAND_DISPLAY"):
            raise IoError(
                "Wayland session: X11 adapter refused. The portal/libei adapter "
                "is a gated TODO (docs/ROADMAP.md); run under XWayland or X11."
            )
        if not os.environ.get("DISPLAY"):
            raise IoError("no DISPLAY and no WAYLAND_DISPLAY: headless host")
        from .x11_pointer import X11Pointer

        pointer = X11Pointer(geometry)
    else:
        capture.close()
        raise IoError(f"unsupported platform: {sys.platform}")

    own_indicator = indicator is None
    ind = indicator if indicator is not None else Indicator()
    if own_indicator:
        ind.start()
    gate = ConsentGate(indicator=ind, stop_file=stop_file)
    guarded = GuardedPointer(pointer, gate)

    hotkey = None
    if sys.platform == "win32" and with_hotkey:
        from .windows_pointer import HotkeyKillSwitch

        hotkey = HotkeyKillSwitch(gate)
        hotkey.start()

    return capture, guarded, gate, hotkey