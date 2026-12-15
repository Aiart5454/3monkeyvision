"""Frame identity and change detection (OpenCV, no ML).

A frame is a BGR uint8 numpy array. ChangeDetector produces ROI bounds for
regions that changed since the previous frame — the trigger for OCR and the
state engine's element updates. Deterministic and testable without a display.
"""
from __future__ import annotations

import hashlib
import time
from dataclasses import dataclass, field
from typing import Any

import cv2
import numpy as np

from threemonkey.protocol.state import Bounds


@dataclass(frozen=True)
class Frame:
    display_id: int
    timestamp: float
    image: np.ndarray  # BGR uint8
    frame_id: str = field(default="", compare=False)

    def __post_init__(self) -> None:
        if self.image.ndim != 3 or self.image.dtype != np.uint8:
            raise ValueError("frame image must be BGR uint8 HxWx3")
        object.__setattr__(self, "frame_id", self.hash[:16])

    @property
    def hash(self) -> str:
        return hashlib.sha256(self.image.tobytes()).hexdigest()

    @property
    def shape(self) -> tuple[int, int]:
        h, w = self.image.shape[:2]
        return h, w


@dataclass
class ChangeConfig:
    downscale_width: int = 480      # diff is computed on a small grayscale copy
    diff_threshold: int = 18        # per-pixel L1 threshold after blur
    dilate_kernel: int = 5          # merge nearby changes into one ROI
    min_size_px: int = 16           # drop ROIs smaller than this (real px)
    max_rois: int = 64              # bound work per frame
    debounce_ms: int = 0            # min interval between accepted change sets

    def validate(self) -> None:
        if self.downscale_width < 64:
            raise ValueError("downscale_width too small")
        if not 1 <= self.diff_threshold <= 255:
            raise ValueError("diff_threshold out of range")
        if self.dilate_kernel < 1 or self.dilate_kernel % 2 == 0:
            raise ValueError("dilate_kernel must be odd >= 1")
        if self.min_size_px < 1:
            raise ValueError("min_size_px too small")
        if self.max_rois < 1:
            raise ValueError("max_rois too small")


@dataclass
class ChangeResult:
    rois: list[Bounds]
    change_ratio: float   # fraction of downscaled pixels that changed
    frame_hash: str
    took_ms: float


class ChangeDetector:
    """Detects changed regions between consecutive frames."""

    def __init__(self, config: ChangeConfig | None = None):
        self.cfg = config or ChangeConfig()
        self.cfg.validate()
        self._prev_gray: np.ndarray | None = None
        self._last_ts: float = 0.0

    def reset(self) -> None:
        self._prev_gray = None

    def _gray_small(self, image: np.ndarray) -> tuple[np.ndarray, float]:
        h, w = image.shape[:2]
        scale = self.cfg.downscale_width / float(w) if w else 1.0
        small = cv2.resize(image, (self.cfg.downscale_width, max(1, int(h * scale))),
                           interpolation=cv2.INTER_AREA)
        gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
        gray = cv2.GaussianBlur(gray, (5, 5), 0)
        return gray, 1.0 / scale  # small->real scale factor

    def process(self, frame: Frame, now: float | None = None) -> ChangeResult:
        t0 = time.monotonic()
        now = time.monotonic() if now is None else now
        gray, scale = self._gray_small(frame.image)

        rois: list[Bounds] = []
        change_ratio = 0.0
        if self._prev_gray is not None and self._prev_gray.shape == gray.shape:
            diff = cv2.absdiff(self._prev_gray, gray)
            _, mask = cv2.threshold(diff, self.cfg.diff_threshold, 255, cv2.THRESH_BINARY)
            k = self.cfg.dilate_kernel
            mask = cv2.dilate(mask, np.ones((k, k), np.uint8))
            changed = float(np.count_nonzero(mask)) / mask.size
            change_ratio = changed
            if self.cfg.debounce_ms and (now - self._last_ts) * 1000 < self.cfg.debounce_ms:
                rois = []
            else:
                contours, _ = cv2.findContours(mask, cv2.RETR_EXTERNAL, cv2.CHAIN_APPROX_SIMPLE)
                boxes = []
                for c in contours:
                    x, y, w, h = cv2.boundingRect(c)
                    if w * scale < self.cfg.min_size_px or h * scale < self.cfg.min_size_px:
                        continue
                    boxes.append(Bounds(x=int(x * scale), y=int(y * scale),
                                        width=int(w * scale), height=int(h * scale)))
                boxes.sort(key=lambda b: -(b.width * b.height))
                rois = boxes[: self.cfg.max_rois]
        self._prev_gray = gray
        self._last_ts = now
        return ChangeResult(rois=rois, change_ratio=round(change_ratio, 5),
                            frame_hash=frame.hash,
                            took_ms=round((time.monotonic() - t0) * 1000, 2))