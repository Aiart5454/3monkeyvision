"""Screen capture via mss — shared by T2 (Windows) and T3 (X11).

mss gives physical pixels on Windows (with a DPI-aware process) and on
X11. Frames are plain RGB bytes: no numpy/Pillow needed in the core.
"""
from __future__ import annotations

import time

from ..protocol.state import Display
from .base import CapturedFrame, IoError


class MSSCapture:
    """mss-backed capture. monitors[0] is the virtual union; 1..n physical."""

    def __init__(self) -> None:
        try:
            import mss
        except ImportError as exc:
            raise IoError(
                "mss is required for capture: pip install 'threemonkey-vision[io]'"
            ) from exc
        self._sct = mss.mss()
        self._monitors: dict[str, dict] = {
            f"screen{i}": m for i, m in enumerate(self._sct.monitors[1:], start=1)
        }
        if not self._monitors:
            raise IoError("no displays reported by mss")
        self._displays = tuple(
            Display(
                id=did,
                width=m["width"],
                height=m["height"],
                scale=1.0,  # DPI-aware process: physical pixels, no virtualization
                origin_x=m["left"],
                origin_y=m["top"],
            )
            for did, m in self._monitors.items()
        )

    def displays(self) -> tuple[Display, ...]:
        return self._displays

    def grab(self, display_id: str) -> CapturedFrame:
        mon = self._monitors.get(display_id)
        if mon is None:
            raise IoError(f"unknown display {display_id!r}")
        shot = self._sct.grab(mon)
        return CapturedFrame(
            display_id=display_id,
            width=int(shot.width),
            height=int(shot.height),
            data=bytes(shot.rgb),
            timestamp=time.time(),
        )

    def close(self) -> None:
        try:
            self._sct.close()
        except Exception:  # noqa: BLE001 — best-effort cleanup
            pass