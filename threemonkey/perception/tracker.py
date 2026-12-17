"""Stable scene IDs via IoU matching + persistent scene semantics (P0-1).

Boxes observed across frames are matched greedily by intersection-over-union.
A matched box keeps its scene ID ("scene:<n>"); unmatched new boxes get fresh
IDs. Semantics per MASTER_SPEC_v2 §5:

- a diff ROI is a *dirty region*, not the list of visible elements: with
  ``covered_regions`` given, an element is only aged when a covered region
  fully contains it (the region changed and nothing re-matched inside);
  elements in untouched areas are stationary and keep IDs and labels;
- partial overlap marks the element ``uncertain`` and never removes it;
- removal happens after ``confirmed_absence_count`` confirming observations
  (full scan with a detector, or repeated covering changes);
- labeled observations (OCR/detector) associate by containment as well as
  IoU, so a text block inside an element updates its label without forking
  a duplicate element;
- identical observations emit no events and do not bump ``revision``.

Legacy callers (no ``covered_regions``/``full_scan``/``confirm_absence``)
keep the old ``miss_ttl`` behaviour.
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


def contains(outer: Bounds, inner: Bounds) -> bool:
    return (outer.x <= inner.x and outer.y <= inner.y
            and inner.x + inner.width <= outer.x + outer.width
            and inner.y + inner.height <= outer.y + outer.height)


def intersects(a: Bounds, b: Bounds) -> bool:
    return not (a.x + a.width <= b.x or b.x + b.width <= a.x
                or a.y + a.height <= b.y or b.y + b.height <= a.y)


@dataclass(frozen=True)
class Observation:
    """One semantic/geometry observation of the current frame."""
    bounds: Bounds
    label: str | None = None
    confidence: float = 0.0   # 0.0 = unknown (geometry only), never a fake 1.0
    source: str = "cv2"


@dataclass
class TrackConfig:
    match_iou: float = 0.3     # min IoU to consider the same object
    miss_ttl: int = 2          # legacy: frames a box may be missing before removal
    ambiguous_iou: float = 0.6  # a candidate overlapping this much of 2+ tracks = ambiguous
    confirmed_absence_count: int = 2  # covering/scan observations confirming absence


@dataclass
class TrackedBox:
    scene_id: str
    bounds: Bounds
    hits: int = 1
    misses: int = 0
    label: str | None = None
    confidence: float = 0.0
    source: str = "cv2"
    observed_at: float = 0.0
    last_confirmed: float = 0.0
    revision: int = 1
    uncertain: bool = False


@dataclass
class TrackEvent:
    kind: str  # "added" | "kept" | "updated" | "removed" | "ambiguous"
    scene_id: str
    bounds: Bounds
    ambiguous_with: list[str] = field(default_factory=list)


class SceneTracker:
    def __init__(self, config: TrackConfig | None = None):
        self.cfg = config or TrackConfig()
        self._boxes: dict[str, TrackedBox] = {}
        self._next_id = 1
        self.revision = 0

    @property
    def boxes(self) -> dict[str, TrackedBox]:
        return dict(self._boxes)

    def enforce_cap(self, max_elements: int) -> int:
        """Bound the INTERNAL storage (owner audit 17.12.2026 §4): prune the
        oldest-confirmed tracks until len <= max_elements. Returns the number
        pruned. This is memory GC, not an observation — it does not bump
        revision or emit events; consumers resync via the next observation."""
        if max_elements <= 0 or len(self._boxes) <= max_elements:
            return 0
        keep = sorted(self._boxes.values(),
                      key=lambda t: -t.last_confirmed)[:max_elements]
        keep_ids = {t.scene_id for t in keep}
        dropped = [sid for sid in self._boxes if sid not in keep_ids]
        for sid in dropped:
            del self._boxes[sid]
        return len(dropped)

    @staticmethod
    def _norm(obs) -> Observation:
        return obs if isinstance(obs, Observation) else Observation(obs)

    def update(self, obs, *, covered_regions: list[Bounds] | None = None,
               full_scan: bool = False, contain: bool = False,
               confirm_absence: bool | None = None,
               now: float = 0.0) -> list[TrackEvent]:
        """Fold observations into the persistent scene.

        covered_regions: regions examined/changed this frame. With them, only
        fully covered unmatched elements age; partial overlap -> uncertain.
        full_scan: whole-display reconciliation pass.
        confirm_absence: whether unmatched elements may age in a full scan
        (needs a detector that observes every element; OCR alone cannot).
        contain: also associate labeled observations contained in an existing
        element (OCR blocks inside a UI region).
        """
        events: list[TrackEvent] = []
        observations = [self._norm(o) for o in obs]
        candidates = sorted(self._boxes.values(),
                            key=lambda t: -(t.bounds.width * t.bounds.height))
        used: set[str] = set()

        for o in observations:
            best_id, best_iou = None, 0.0
            overlaps: list[str] = []
            for tb in candidates:
                if tb.scene_id in used:
                    continue
                v = iou(tb.bounds, o.bounds)
                if v > best_iou:
                    best_id, best_iou = tb.scene_id, v
                if v >= self.cfg.ambiguous_iou:
                    overlaps.append(tb.scene_id)
            matched: TrackedBox | None = None
            via_containment = False
            if contain and o.label is not None:
                # Labeled observation (OCR/detector): associate by containment
                # FIRST — text inside a region must not redefine the region's
                # bounds nor fork a duplicate element.
                best_c, best_key = None, None
                for tb in self._boxes.values():
                    if tb.scene_id in used:
                        continue
                    if not (contains(tb.bounds, o.bounds) or contains(o.bounds, tb.bounds)):
                        continue
                    ix = (min(tb.bounds.x + tb.bounds.width, o.bounds.x + o.bounds.width)
                          - max(tb.bounds.x, o.bounds.x)) * \
                         (min(tb.bounds.y + tb.bounds.height, o.bounds.y + o.bounds.height)
                          - max(tb.bounds.y, o.bounds.y))
                    tb_area = tb.bounds.width * tb.bounds.height
                    key = (-max(ix, 1), tb_area)
                    if best_key is None or key < best_key:
                        best_c, best_key = tb, key
                matched = best_c
                via_containment = matched is not None
            if matched is None:
                if best_id is not None and best_iou >= self.cfg.match_iou:
                    matched = self._boxes[best_id]

            if matched is not None:
                used.add(matched.scene_id)
                # Containment association updates semantics only — a text block
                # must not redefine the UI region's bounds.
                bounds_changed = (not via_containment) and matched.bounds != o.bounds
                label_changed = (o.label is not None and (
                    o.label != matched.label or o.source != matched.source
                    or abs(o.confidence - matched.confidence) > 1e-9))
                if bounds_changed:
                    matched.bounds = o.bounds
                if o.label is not None:
                    matched.label = o.label
                    matched.source = o.source
                    matched.confidence = o.confidence
                matched.hits += 1
                matched.misses = 0
                matched.uncertain = False
                matched.observed_at = now
                matched.last_confirmed = now
                if bounds_changed or label_changed:
                    matched.revision += 1
                    self.revision += 1
                    if len(overlaps) >= 2 and best_id == matched.scene_id:
                        events.append(TrackEvent("ambiguous", matched.scene_id,
                                                 matched.bounds,
                                                 ambiguous_with=overlaps))
                    elif bounds_changed:
                        events.append(TrackEvent("kept", matched.scene_id,
                                                 matched.bounds))
                    else:
                        events.append(TrackEvent("updated", matched.scene_id,
                                                 matched.bounds))
            else:
                scene_id = f"scene:{self._next_id}"
                self._next_id += 1
                self._boxes[scene_id] = TrackedBox(
                    scene_id, o.bounds, label=o.label, confidence=o.confidence,
                    source=o.source, observed_at=now, last_confirmed=now)
                used.add(scene_id)
                events.append(TrackEvent("added", scene_id, o.bounds))
                self.revision += 1

        confirm = full_scan if confirm_absence is None else confirm_absence
        for tb in list(self._boxes.values()):
            if tb.scene_id in used:
                continue
            if covered_regions is not None:
                fully = any(contains(r, tb.bounds) for r in covered_regions)
                if fully:
                    tb.misses += 1
                    if tb.misses >= self.cfg.confirmed_absence_count:
                        del self._boxes[tb.scene_id]
                        events.append(TrackEvent("removed", tb.scene_id, tb.bounds))
                        self.revision += 1
                elif any(intersects(r, tb.bounds) for r in covered_regions):
                    tb.uncertain = True
                # else: stationary in an untouched region — keep as is.
            elif confirm:
                tb.misses += 1
                if tb.misses >= self.cfg.confirmed_absence_count:
                    del self._boxes[tb.scene_id]
                    events.append(TrackEvent("removed", tb.scene_id, tb.bounds))
                    self.revision += 1
            elif covered_regions is None and not full_scan and confirm_absence is None:
                # Legacy behaviour (pre-P0-1 callers).
                tb.misses += 1
                if tb.misses > self.cfg.miss_ttl:
                    del self._boxes[tb.scene_id]
                    events.append(TrackEvent("removed", tb.scene_id, tb.bounds))
                    self.revision += 1
            # else: reconcile-only pass (no detector) — never remove on OCR absence.
        return events