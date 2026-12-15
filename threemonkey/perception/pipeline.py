"""Vision pipeline: frames -> ROIs -> stable scene IDs -> optional OCR -> events.

Emits protocol-shaped dicts (EventType values, element bounds, confidence)
so the engine/agent can fold them into StateDeltas. OCR runs only on changed
ROIs (cost control) and is optional: without a backend, elements are emitted
with label=None and confidence from geometry only — never fabricated text.
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from threemonkey.engine.buffer import EventBuffer
from threemonkey.perception.changes import ChangeConfig, ChangeDetector, ChangeResult, Frame
from threemonkey.perception.ocr import OCRBackend, TextBlock
from threemonkey.perception.tracker import SceneTracker, TrackConfig, TrackEvent
from threemonkey.protocol.events import Event, EventType


@dataclass
class PipelineConfig:
    ocr_enabled: bool = False
    ocr_min_score: float = 0.5
    max_ocr_rois: int = 8          # per-frame OCR budget (largest ROIs first)
    change: ChangeConfig = field(default_factory=ChangeConfig)
    track: TrackConfig = field(default_factory=TrackConfig)


@dataclass
class SceneElement:
    scene_id: str
    bounds_dict: dict[str, int]
    label: str | None = None       # None = text unknown, not ""
    confidence: float = 0.0
    source: str = "cv2"            # cv2 = geometry only, rapidocr = OCR-backed

    def to_dict(self) -> dict[str, Any]:
        d = {"id": self.scene_id, "bounds": self.bounds_dict,
             "confidence": round(self.confidence, 4), "source": self.source}
        if self.label is not None:
            d["label"] = self.label
        return d


@dataclass
class PipelineResult:
    frame_id: str
    change: ChangeResult
    track_events: list[TrackEvent]
    elements: list[SceneElement]
    ocr_used: bool
    ocr_failed: bool = False
    took_ms: float = 0.0
    events: list[dict[str, Any]] = field(default_factory=list)  # protocol-shaped


class VisionPipeline:
    def __init__(self, config: PipelineConfig | None = None,
                 ocr_backend: OCRBackend | None = None,
                 event_buffer: EventBuffer | None = None):
        self.cfg = config or PipelineConfig()
        self.detector = ChangeDetector(self.cfg.change)
        self.tracker = SceneTracker(self.cfg.track)
        self.ocr = ocr_backend
        self.buffer = event_buffer or EventBuffer(capacity=256)
        self._ocr_failed = False

    def _ocr_roi(self, image: np.ndarray, roi_dict: dict[str, int]) -> list[TextBlock]:
        if self.ocr is None:
            return []
        x, y = roi_dict["x"], roi_dict["y"]
        w, h = roi_dict["width"], roi_dict["height"]
        crop = image[max(0, y):y + h, max(0, x):x + w]
        if crop.size == 0:
            return []
        try:
            return self.ocr.recognize(crop)
        except Exception:
            self._ocr_failed = True
            return []  # OCR failure is reported via ocr_failed, not fabricated text

    def process(self, frame: Frame) -> PipelineResult:
        t0 = time.monotonic()
        change = self.detector.process(frame)
        track_events = self.tracker.update(change.rois)

        elements: list[SceneElement] = []
        for tb in self.tracker.boxes.values():
            bd = tb.bounds.to_dict()
            elements.append(SceneElement(tb.scene_id, bd, confidence=1.0))

        ocr_used = self._ocr_failed = False
        if self.cfg.ocr_enabled and self.ocr is not None:
            # OCR budget: only ROIs that were just added/kept (changed this frame),
            # largest first, up to max_ocr_rois.
            targets = [e for e in track_events if e.kind in ("added", "kept")]
            targets.sort(key=lambda e: -(e.bounds.width * e.bounds.height))
            for ev in targets[: self.cfg.max_ocr_rois]:
                ocr_used = True
                bd = ev.bounds.to_dict()
                blocks = self._ocr_roi(frame.image, bd)
                if not blocks:
                    continue
                best = max(blocks, key=lambda b: b.score)
                if best.score < self.cfg.ocr_min_score:
                    continue
                for el in elements:
                    if el.scene_id == ev.scene_id:
                        el.label = best.text
                        el.confidence = best.score
                        el.source = self.ocr.name

        # Protocol-shaped events for the engine (element_added/removed/changed).
        events: list[dict[str, Any]] = []
        kind_map = {"added": EventType.ELEMENT_ADDED, "removed": EventType.ELEMENT_REMOVED,
                    "kept": EventType.ELEMENT_CHANGED, "ambiguous": EventType.ELEMENT_CHANGED}
        for ev in track_events:
            el = next((e for e in elements if e.scene_id == ev.scene_id), None)
            payload = {"scene_id": ev.scene_id, "bounds": ev.bounds.to_dict()}
            if el is not None:
                payload.update({"label": el.label, "confidence": el.confidence,
                                "source": el.source})
            if ev.kind == "ambiguous":
                payload["ambiguous_with"] = ev.ambiguous_with
            events.append({"event": kind_map[ev.kind].value,
                           "frame_id": frame.frame_id, **payload})

        for e in events:
            data = {k: v for k, v in e.items() if k != "event"}
            self.buffer.push(Event.make(EventType(e["event"]),
                                        revision=self.buffer.sequence, **data))

        return PipelineResult(
            frame_id=frame.frame_id, change=change, track_events=track_events,
            elements=elements, ocr_used=ocr_used, ocr_failed=self._ocr_failed,
            took_ms=round((time.monotonic() - t0) * 1000, 2), events=events)