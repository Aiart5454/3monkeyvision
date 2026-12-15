"""Stable scene IDs via IoU matching (no ML, deterministic).

Boxes observed across frames are matched greedily by intersection-over-union.
A matched box keeps its scene ID ("scene:<n>"); unmatched new boxes get fresh
IDs; boxes missing for `miss_ttl` frames are dropped. Ambiguity (a new box
overlapping several old ones) is reported, never silently fabricated.
"""
from __future__ import annotations

from dataclasses import dataclass, field

from threemonkey.protocol.state import Bounds


def iou(a: Bounds, b: Bounds) -> float:
    x1, y1 = max(a.x, b.x), max(a.y, b.y)
    x2 = min(a.x + a.width, b.x + b.width)
    y2 = min(a.y + a.height, b.y + b.height)
    inter = max(0, x2 - x1) * max(0, y2 - y1)
    if inter == 0:
        return 0.0
    union = a.width * a.height + b.width * b.height - inter
    return inter / union if union else 0.0


@dataclass
class TrackConfig:
    match_iou: float = 0.3     # min IoU to consider the same object
    miss_ttl: int = 2          # frames a box may be missing before removal
    ambiguous_iou: float = 0.6 # a candidate overlapping this much of 2+ tracks = ambiguous


@dataclass
class TrackedBox:
    scene_id: str
    bounds: Bounds
    hits: int = 1
    misses: int = 0


@dataclass
class TrackEvent:
    kind: str            # "added" | "kept" | "removed" | "ambiguous"
    scene_id: str
    bounds: Bounds
    ambiguous_with: list[str] = field(default_factory=list)


class SceneTracker:
    def __init__(self, config: TrackConfig | None = None):
        self.cfg = config or TrackConfig()
        self._boxes: dict[str, TrackedBox] = {}
        self._next_id = 1

    @property
    def boxes(self) -> dict[str, TrackedBox]:
        return dict(self._boxes)

    def update(self, rois: list[Bounds]) -> list[TrackEvent]:
        events: list[TrackEvent] = []
        candidates = sorted(self._boxes.values(), key=lambda t: -(t.bounds.width * t.bounds.height))
        used: set[str] = set()

        for roi in rois:
            best_id, best_iou = None, 0.0
            overlaps: list[str] = []
            for tb in candidates:
                if tb.scene_id in used:
                    continue
                v = iou(tb.bounds, roi)
                if v > best_iou:
                    best_id, best_iou = tb.scene_id, v
                if v >= self.cfg.ambiguous_iou:
                    overlaps.append(tb.scene_id)
            if best_id is not None and best_iou >= self.cfg.match_iou:
                tb = self._boxes[best_id]
                tb.bounds = roi
                tb.hits += 1
                tb.misses = 0
                used.add(best_id)
                if len(overlaps) >= 2:
                    events.append(TrackEvent("ambiguous", best_id, roi,
                                             ambiguous_with=overlaps))
                else:
                    events.append(TrackEvent("kept", best_id, roi))
            else:
                scene_id = f"scene:{self._next_id}"
                self._next_id += 1
                self._boxes[scene_id] = TrackedBox(scene_id, roi)
                used.add(scene_id)
                events.append(TrackEvent("added", scene_id, roi))

        for tb in list(self._boxes.values()):
            if tb.scene_id in used:
                continue
            tb.misses += 1
            if tb.misses > self.cfg.miss_ttl:
                del self._boxes[tb.scene_id]
                events.append(TrackEvent("removed", tb.scene_id, tb.bounds))
        return events