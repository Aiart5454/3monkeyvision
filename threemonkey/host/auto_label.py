"""Continuous auto-refine lane (S2 streaming branch, 28.12.2026).

A background worker that applies the SAME grounding-v4 refinement as the
manual GROUND command to changed labeled elements — the agent receives
tight geometry without asking ("маленькая модель гонит видеокадры и
отдаёт агенту готовую структуру", owner 25.12.2026).

Reuses the existing lanes instead of adding new ones:

- ``GroundingService`` (single slot, latest-wins, epoch staleness,
  lightweight degradation). The worker submits serially, so the slot
  never thrashes;
- ``HostRuntime._apply_grounding`` — epoch check, tracker refinement,
  "updated" track event. No protocol change: refinements reach the agent
  through the existing observe/watch/events surface.

Rules:

- text-anchored only (v1): elements without an OCR label are skipped —
  a grounding box without a text anchor is a hallucination risk, and
  such elements stay geometry-only exactly as in lightweight mode;
- static elements are not re-refined every cycle: dedup key is
  (bounds, label) of the RAW tracker geometry; refinements live in the
  host-side overlay (runtime._refinements) and never touch the tracker,
  so the lane cannot oscillate on its own output;
- bounded batch per scene update (largest first); the rest defers to
  the next update instead of stacking up;
- lightweight/degraded service -> the lane stays idle, no retry storm;
- inference never blocks capture/analysis: ``note_scene`` is dict work
  on the analysis thread, the blocking ``submit`` lives in the worker.
"""
from __future__ import annotations

import threading
import time
import uuid
from typing import Any, Callable, Optional

from .grounding import GroundingRequest, GroundingService


class AutoLabeler:
    """Background auto-refine lane attached to a running HostRuntime."""

    def __init__(self, runtime: Any, service: GroundingService, *,
                 batch: int = 3,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._rt = runtime
        self._svc = service
        self._batch = max(1, int(batch))
        self._clock = clock
        self._cv = threading.Condition()
        self._stop = threading.Event()
        # latest-wins per element: a changed element supersedes its own
        # pending request, the queue never grows without bound.
        self._pending: dict[str, GroundingRequest] = {}
        # scene_id -> dedup key (bounds, label) of the last attempt.
        self._done: dict[str, tuple] = {}
        self._thread: Optional[threading.Thread] = None
        self.stats: dict[str, Any] = {
            "queued": 0, "submitted": 0, "applied": 0,
            "stale": 0, "empty": 0, "unavailable": 0, "deferred": 0,
        }

    # -- lifecycle ---------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._thread = threading.Thread(target=self._run,
                                        name="3mv-auto-label", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if (self._thread is not None
                and self._thread is not threading.current_thread()):
            self._thread.join(timeout=timeout)

    # -- analysis-thread hook ------------------------------------------------

    def note_scene(self, boxes: dict, img: Any) -> None:
        """Queue refinement work for changed labeled elements.

        Called from the analysis thread after every scene update.
        ``boxes`` is the tracker storage (scene_id -> TrackedBox),
        ``img`` the latest BGR frame. Cheap and non-blocking by design.
        """
        if self._svc.lightweight or self._stop.is_set() or not boxes:
            return
        candidates: list[tuple[int, Any, tuple]] = []
        for tb in boxes.values():
            b = tb.bounds
            key = (b.x, b.y, b.width, b.height, tb.label or "")
            if self._done.get(tb.scene_id) == key:
                continue  # already attempted at this exact state
            if not tb.label:
                # text-anchored only (v1): remember the state so we do
                # not re-walk unlabeled elements on every cycle.
                self._done[tb.scene_id] = key
                continue
            candidates.append((b.width * b.height, tb, key))
        if not candidates:
            return
        candidates.sort(key=lambda c: -c[0])
        try:
            import cv2
        except Exception:  # pragma: no cover - cv2 is a runtime dep
            return
        queued = 0
        with self._cv:
            for _area, tb, key in candidates:
                if queued >= self._batch:
                    self.stats["deferred"] += 1
                    continue
                b = tb.bounds
                crop = img[max(0, b.y):b.y + b.height,
                           max(0, b.x):b.x + b.width]
                if crop.size == 0:
                    continue
                try:
                    ok, buf = cv2.imencode(".jpg", crop)
                except Exception:
                    continue
                if not ok:
                    continue
                self._pending[tb.scene_id] = GroundingRequest(
                    request_id=uuid.uuid4().hex, scene_id=tb.scene_id,
                    instruction=tb.label, jpeg=buf.tobytes(),
                    geometry_epoch=self._rt._geometry_epoch,
                    created_at=self._clock(),
                )
                self._done[tb.scene_id] = key
                queued += 1
            self.stats["queued"] += queued
            if queued:
                self._cv.notify_all()

    # -- worker ----------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while not self._pending and not self._stop.is_set():
                    self._cv.wait(0.1)
                if self._stop.is_set():
                    return
                scene_id, request = next(iter(self._pending.items()))
                del self._pending[scene_id]
            if self._svc.lightweight:
                self.stats["unavailable"] += 1
                continue
            timeout = self._rt.cfg.grounding.timeout_ms / 1000.0
            outcome = self._svc.submit(request, timeout=timeout)
            self.stats["submitted"] += 1
            if outcome.error == "lightweight_mode":
                self.stats["unavailable"] += 1
            elif outcome.stale:
                self.stats["stale"] += 1
            elif outcome.result is None:
                self.stats["empty"] += 1
            else:
                self._rt._apply_grounding(outcome)
                self.stats["applied"] += 1

    def stats_snapshot(self) -> dict:
        with self._cv:
            return dict(self.stats) | {"pending": len(self._pending)}