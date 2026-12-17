"""Test doubles for the host runtime (MASTER_SPEC_v2 §0: with no GUI,
test mocks and keep the hardware gate open).

MockCapture replays scripted BGR frames; MockMotor records every injection;
FakeIndicator satisfies the visible-indicator requirement in headless runs.
None of these touch real hardware — platform gates stay open until the
real adapters pass their own hardware checks.
"""
from __future__ import annotations

import threading
import time
from typing import Optional

import numpy as np

from ..io.base import CapturedFrame
from ..protocol.state import Display


class MockCapture:
    """ScreenCapture stand-in replaying scripted frames (cyclically)."""

    def __init__(self, frames: list[np.ndarray], display_id: str = "screen1",
                 width: int = 640, height: int = 360, scale: float = 1.0):
        if not frames:
            raise ValueError("MockCapture needs at least one frame")
        for f in frames:
            if f.dtype != np.uint8 or f.ndim != 3 or f.shape[2] != 3:
                raise ValueError("frames must be BGR uint8 HxWx3")
        self._frames = frames
        self._display = Display(display_id, width, height, scale, 0, 0)
        self._lock = threading.Lock()
        self._index = 0
        self._displays = (self._display,)
        self.grab_count = 0
        self.closed = False

    def displays(self):
        with self._lock:
            return self._displays

    def set_displays(self, displays: tuple) -> None:
        """Simulate a resolution/display change (geometry epoch bump)."""
        with self._lock:
            self._displays = tuple(displays)
            self._display = self._displays[0]

    def grab(self, display_id: str) -> CapturedFrame:
        with self._lock:
            frame = self._frames[self._index % len(self._frames)]
            self._index += 1
            self.grab_count += 1
            disp = self._display
        rgb = np.ascontiguousarray(frame[:, :, ::-1])
        return CapturedFrame(disp.id, int(frame.shape[1]), int(frame.shape[0]),
                             rgb.tobytes(), time.time())

    def close(self) -> None:
        self.closed = True


class MockMotor:
    """MotorBackend stand-in recording every injection."""

    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self.released = False
        self.release_all_count = 0
        self._lock = threading.Lock()

    def _record(self, *entry) -> None:
        with self._lock:
            self.calls.append(entry)

    def move_to(self, display_id, x, y) -> None:
        self._record("move", display_id, x, y)

    def click(self, display_id, x, y, button="left") -> None:
        self._record("click", display_id, x, y, button)

    def drag(self, display_id, x1, y1, x2, y2) -> None:
        self._record("drag", display_id, x1, y1, x2, y2)

    def type_text(self, display_id, text) -> None:
        self._record("type", display_id, text)

    def hotkey(self, display_id, keys) -> None:
        self._record("hotkey", display_id, tuple(keys))

    def scroll(self, display_id, steps) -> None:
        self._record("scroll", display_id, steps)

    def release_all(self) -> None:
        with self._lock:
            self.release_all_count += 1
            self.released = True
        self._record("release_all")


class FakeIndicator:
    """Indicator stand-in: control is allowed only while shown."""

    def __init__(self) -> None:
        self.visible = False
        self.show_count = 0
        self.hide_count = 0
        self.closed = False

    def show(self) -> None:
        self.visible = True
        self.show_count += 1

    def hide(self) -> None:
        self.visible = False
        self.hide_count += 1

    def close(self) -> None:
        self.closed = True
        self.visible = False


class StubOcrBackend:
    """RecognizeBackend stand-in returning scripted text blocks."""

    def __init__(self, blocks: list, fail_times: int = 0):
        self._blocks = blocks
        self._fail_times = fail_times
        self.calls = 0

    def recognize(self, image):
        self.calls += 1
        if self.calls <= self._fail_times:
            raise RuntimeError("stub ocr failure")
        return list(self._blocks)