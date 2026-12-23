"""Vision pipeline: frames -> ROIs -> persistent scene -> optional OCR -> events.

Emits protocol-shaped dicts (EventType values, element bounds, confidence)
so the engine/agent can fold them into StateDeltas. Semantics per
MASTER_SPEC_v2 §5–6 (P0-1):

- initial full inventory on the first frame with an OCR backend (degraded,
  reported, when no backend exists — never fabricated);
- diff ROIs are dirty regions: stationary elements keep IDs/labels;
- periodic full refresh (full_refresh_ms) reconciles via matching, and only
  ages elements when a confirming detector exists (OCR absence != absence);
- all OCR text blocks are stored with transformed absolute boxes;
- geometry-only confidence is 0.0 (unknown); OCR-backed uses the block score;
- OCR failure is reported via ocr_failed and never deletes or relabels.

OCR is synchronous here; the async worker contour (LatestQueue/ocr_worker)
lives in perception/workers.py and is wired into the host runtime (P0-2).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

import numpy as np

from threemonkey.engine.buffer import EventBuffer
from threemonkey.perception.cells import CellConfig, CellGrid, CellUpdate
from threemonkey.perception.changes import ChangeConfig, ChangeDetector, ChangeResult, Frame
from threemonkey.perception.ocr import OCRBackend, TextBlock
from threemonkey.perception.tracker import (Observation, SceneTracker,
                                            TrackConfig, TrackEvent, contains)
from threemonkey.protocol.events import Event, EventType


@dataclass
class PipelineConfig:
    ocr_enabled: bool = False
    ocr_min_score: float = 0.65     # MASTER_SPEC_v2 §4 initial default
    max_ocr_rois: int = 8           # per-frame OCR budget (largest ROIs first)
    full_refresh_ms: float = 5000.0  # periodic reconcile cadence (§4)
    change: ChangeConfig = field(default_factory=ChangeConfig)
    track: TrackConfig = field(default_factory=TrackConfig)
    cells: CellConfig | None = None  # L1 cell grid: OCR only on changed cells


@dataclass
class SceneElement:
    scene_id: str
    bounds_dict: dict[str, int]
    label: str | None = None        # None = text unknown, not ""
    confidence: float = 0.0         # 0.0 = unknown (geometry only)
    source: str = "cv2"             # cv2 = geometry only, ocr-backed otherwise
    observed_at: float = 0.0
    last_confirmed: float = 0.0
    revision: int = 1
    uncertain: bool = False
    blocks: list[dict[str, Any]] = field(default_factory=list)  # all OCR blocks, absolute

    def to_dict(self) -> dict[str, Any]:
        d = {"id": self.scene_id, "bounds": self.bounds_dict,
             "confidence": round(self.confidence, 4), "source": self.source,
             "observed_at": self.observed_at, "revision": self.revision}
        if self.label is not None:
            d["label"] = self.label
        if self.uncertain:
            d["uncertain"] = True
        if self.blocks:
            d["blocks"] = self.blocks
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
    revision: int = 0
    events: list[dict[str, Any]] = field(default_factory=list)  # protocol-shaped


class VisionPipeline:
    def __init__(self, config: PipelineConfig | None = None,
                 ocr_backend: OCRBackend | None = None,
                 event_buffer: EventBuffer | None = None):
        self.cfg = config or PipelineConfig()
        self.detector = ChangeDetector(self.cfg.change)
        self.tracker = SceneTracker(self.cfg.track)
        self.grid = CellGrid(self.cfg.cells) if self.cfg.cells else None
        self.ocr = ocr_backend
        self.buffer = event_buffer or EventBuffer(capacity=256)
        self._ocr_failed = False
        self._ocr_used = False
        self._inventory_done = False
        self._last_scan = 0.0

    # -- OCR helpers ---------------------------------------------------------

    def _recognize(self, image: np.ndarray) -> list[TextBlock] | None:
        """Recognize or return None on failure (unknown, not absence)."""
        if self.ocr is None:
            return None
        try:
            return self.ocr.recognize(image)
        except Exception:
            self._ocr_failed = True
            return None

    @staticmethod
    def _absolutize(blocks: list[TextBlock], ox: int, oy: int) -> list[TextBlock]:
        out = []
        for b in blocks:
            out.append(TextBlock(
                bounds=b.bounds.__class__(x=max(0, ox + b.bounds.x),
                                          y=max(0, oy + b.bounds.y),
                                          width=b.bounds.width,
                                          height=b.bounds.height),
                text=b.text, score=b.score, source=b.source))
        return out

    def _attach_blocks(self, elements: list[SceneElement],
                       blocks: list[TextBlock]) -> None:
        """Store every OCR block (absolute box) on its element: exact match
        first, then the smallest containing element."""
        from threemonkey.protocol.state import Bounds
        for b in blocks:
            bd = b.bounds
            exact = next((el for el in elements
                          if el.bounds_dict == {"x": bd.x, "y": bd.y,
                                                "width": bd.width,
                                                "height": bd.height}), None)
            if exact is not None:
                target = exact
            else:
                bb = Bounds(bd.x, bd.y, bd.width, bd.height)
                containers = [el for el in elements
                              if contains(Bounds(el.bounds_dict["x"], el.bounds_dict["y"],
                                                 el.bounds_dict["width"],
                                                 el.bounds_dict["height"]), bb)]
                target = min(containers, key=lambda el: el.bounds_dict["width"]
                             * el.bounds_dict["height"], default=None) if containers else None
            if target is None:
                continue
            target.blocks.append({"text": b.text, "score": b.score,
                                  "source": b.source,
                                  "bounds": {"x": bd.x, "y": bd.y,
                                             "width": bd.width, "height": bd.height}})

    # -- main ----------------------------------------------------------------

    def process(self, frame: Frame, *, full_scan: bool | None = None) -> PipelineResult:
        t0 = time.monotonic()
        now = time.monotonic()
        self._ocr_failed = False
        ocr_active = self.cfg.ocr_enabled and self.ocr is not None

        change = self.detector.process(frame)

        # L1 cell grid: map diff ROIs onto cells; OCR targets become changed
        # cells only (static cells cost nothing), plus rate-limited events.
        cell_update: CellUpdate | None = None
        if self.grid is not None:
            h, w = frame.shape
            cell_update = self.grid.update(change, h, w, now)

        # Full-scan decision: explicit > initial inventory > periodic refresh.
        if full_scan is None:
            if not self._inventory_done and ocr_active:
                full_scan = True
            elif (ocr_active and self.cfg.full_refresh_ms > 0
                  and (now - self._last_scan) * 1000 >= self.cfg.full_refresh_ms):
                full_scan = True
            else:
                full_scan = False
        if full_scan:
            self._inventory_done = True
            self._last_scan = now

        if full_scan:
            track_events, scan_blocks = self._full_scan(frame, ocr_active, now)
        else:
            track_events, scan_blocks = self._diff_update(frame, change, ocr_active, now,
                                                          cell_update)

        elements: list[SceneElement] = []
        for tb in self.tracker.boxes.values():
            elements.append(SceneElement(
                tb.scene_id, tb.bounds.to_dict(), label=tb.label,
                confidence=tb.confidence, source=tb.source,
                observed_at=tb.observed_at, last_confirmed=tb.last_confirmed,
                revision=tb.revision, uncertain=tb.uncertain))
        self._attach_blocks(elements, scan_blocks)

        # Protocol-shaped events for the engine (element_added/removed/changed).
        events: list[dict[str, Any]] = []
        kind_map = {"added": EventType.ELEMENT_ADDED,
                    "removed": EventType.ELEMENT_REMOVED,
                    "kept": EventType.ELEMENT_CHANGED,
                    "updated": EventType.ELEMENT_CHANGED,
                    "ambiguous": EventType.ELEMENT_CHANGED}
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

        if cell_update is not None:
            events.extend(cell_update.events)

        for e in events:
            data = {k: v for k, v in e.items() if k != "event"}
            self.buffer.push(Event.make(EventType(e["event"]),
                                        revision=self.buffer.sequence, **data))

        return PipelineResult(
            frame_id=frame.frame_id, change=change, track_events=track_events,
            elements=elements, ocr_used=self._ocr_used, ocr_failed=self._ocr_failed,
            took_ms=round((time.monotonic() - t0) * 1000, 2),
            revision=self.tracker.revision, events=events)

    # -- scan modes ----------------------------------------------------------

    def _full_scan(self, frame: Frame, ocr_active: bool,
                   now: float) -> tuple[list[TrackEvent], list[TextBlock]]:
        """Whole-display reconcile. Without a semantic backend this cannot
        confirm absence, so it never removes — only adds/updates (degraded)."""
        if not ocr_active:
            return [], []
        blocks = self._recognize(frame.image)
        if blocks is None:
            return [], []  # OCR failure: unknown, not absence — scene untouched
        good = [b for b in blocks if b.score >= self.cfg.ocr_min_score]
        obs = [Observation(b.bounds, label=b.text, confidence=b.score,
                           source=getattr(self.ocr, "name", "ocr")) for b in good]
        events = self.tracker.update(obs, full_scan=True, contain=True,
                                     confirm_absence=False, now=now)
        self._ocr_used = True
        return events, good

    def _diff_update(self, frame: Frame, change: ChangeResult, ocr_active: bool,
                     now: float, cell_update: CellUpdate | None = None,
                     ) -> tuple[list[TrackEvent], list[TextBlock]]:
        obs: list[Observation | Any] = list(change.rois)  # geometry, unlabeled
        ocr_blocks: list[TextBlock] = []
        self._ocr_used = False
        if ocr_active:
            # Attention rule (SPEC_P2 L1): with a grid, OCR runs only on
            # changed cells; without one, on the largest diff ROIs.
            targets = (cell_update.targets if cell_update is not None
                       else sorted(change.rois,
                                   key=lambda r: -(r.width * r.height))[: self.cfg.max_ocr_rois])
            targets = targets[: self.cfg.max_ocr_rois]
            failed_any = False
            for roi in targets:
                crop = frame.image[max(0, roi.y):roi.y + roi.height,
                                   max(0, roi.x):roi.x + roi.width]
                if crop.size == 0:
                    continue
                self._ocr_used = True
                blocks = self._recognize(crop)
                if blocks is None:
                    failed_any = True
                    continue
                ocr_blocks.extend(self._absolutize(blocks, roi.x, roi.y))
            if failed_any:
                # OCR unknown this frame: do not age anything (absence != unknown).
                events = self.tracker.update(obs, covered_regions=[], contain=True, now=now)
                return events, []
        good = [b for b in ocr_blocks if b.score >= self.cfg.ocr_min_score]
        obs.extend(Observation(b.bounds, label=b.text, confidence=b.score,
                               source=getattr(self.ocr, "name", "ocr")) for b in good)
        covered = change.rois if not (ocr_active and self._ocr_failed) else []
        events = self.tracker.update(obs, covered_regions=covered, contain=True, now=now)
        return events, good