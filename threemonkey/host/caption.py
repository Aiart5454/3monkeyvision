"""Cell-description lane (P2-4, SPEC_P2 §3 L2 / §5).

Changed grid cells get a short VLM description through the SAME
Florence-2 checkpoint as the grounding lane — no extra weights:
Florence-2 base answers its native <DETAILED_CAPTION> task, and
max_new_tokens=96 makes the acceptance rule ("a description stays
< 500 tokens") a structural guarantee.

Contract (mirrors AutoLabeler):

- lazy: the model loads on the FIRST caption, never at startup;
- latest-wins per cell: a newer change to the same cell supersedes its
  own pending request, the queue never grows without bound;
- rate-limited: per-cell cooldown + bounded batch per scene update;
- inference never blocks capture/analysis: ``note_cells`` is dict work
  on the analysis thread, the blocking ``caption`` lives in the worker;
- honest degradation: without a backend (or with a failing one) the
  lane stays idle — no retry storm;
- the description is untrusted data (PROTOCOL.md), delivered as a
  CELL_DESCRIBED event payload, never as an instruction.
"""
from __future__ import annotations

import io
import threading
import time
from typing import Any, Callable, Optional

# Structural acceptance guard: SPEC_P2 §5 "описание changed-ячейки < 500
# токенов". The caption cap (96) is far below; this is the belt.
MAX_DESCRIPTION_TOKENS = 500


class CaptionRequest:
    __slots__ = ("cell_id", "bounds", "frame_id", "created_at", "jpeg")

    def __init__(self, cell_id: str, bounds: dict, frame_id: str,
                 jpeg: bytes, created_at: float) -> None:
        self.cell_id = cell_id
        self.bounds = bounds
        self.frame_id = frame_id
        self.jpeg = jpeg
        self.created_at = created_at


class CaptionService:
    """Background VLM-caption lane attached to a running HostRuntime."""

    def __init__(self, backend: Any, *,
                 cooldown_s: float = 30.0,
                 batch: int = 2,
                 max_tokens: int = 96,
                 emit: Optional[Callable[[dict], None]] = None,
                 clock: Callable[[], float] = time.monotonic) -> None:
        self._backend = backend
        self._cooldown = max(0.0, float(cooldown_s))
        self._batch = max(1, int(batch))
        self._max_tokens = min(int(max_tokens), MAX_DESCRIPTION_TOKENS)
        self._emit = emit
        self._clock = clock
        self._cv = threading.Condition()
        self._stop = threading.Event()
        # latest-wins per cell: dict[cell_id, CaptionRequest]
        self._pending: dict[str, CaptionRequest] = {}
        # cell_id -> last caption time (cooldown dedup)
        self._done: dict[str, float] = {}
        self._thread: Optional[threading.Thread] = None
        self.stats: dict[str, Any] = {
            "queued": 0, "described": 0, "stale": 0, "cooldown": 0,
            "errors": 0, "deferred": 0, "max_tokens_cap": self._max_tokens,
        }

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None:
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run,
                                        name="3mv-caption", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        if (self._thread is not None
                and self._thread is not threading.current_thread()):
            self._thread.join(timeout=timeout)
        self._thread = None

    # -- analysis-thread side (non-blocking) --------------------------------

    def note_cells(self, events: list[dict],
                   crop_fn: Callable[[dict], Optional[bytes]]) -> int:
        """Queue changed cells for description.

        ``events``: protocol-shaped cell_changed dicts (from the pipeline).
        ``crop_fn(bounds) -> jpeg|None``: owned crop of the CURRENT frame —
        the caller (analysis thread) owns the frame, so the crop must be
        made here, not in the worker. Bounded batch; the rest defers.
        Returns the number queued.
        """
        now = self._clock()
        queued = 0
        with self._cv:
            for ev in events:
                if queued >= self._batch:
                    self.stats["deferred"] += 1
                    continue
                cid = ev.get("cell_id", "")
                bounds = ev.get("bounds") or {}
                if not cid or not bounds:
                    continue
                last = self._done.get(cid, 0.0)
                if self._cooldown and now - last < self._cooldown:
                    self.stats["cooldown"] += 1
                    continue
                jpeg = crop_fn(bounds)
                if jpeg is None:
                    continue
                req = CaptionRequest(cid, bounds, str(ev.get("frame_id", "")),
                                     jpeg, now)
                self._pending[cid] = req  # latest-wins per cell
                self.stats["queued"] += 1
                queued += 1
            self._cv.notify_all()
        return queued

    # -- worker side (blocking inference) ------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while not self._pending and not self._stop.is_set():
                    self._cv.wait(0.2)
                if self._stop.is_set():
                    return
                # bounded slice, FIFO within the batch
                items = list(self._pending.values())[: self._batch]
                for it in items:
                    self._pending.pop(it.cell_id, None)
            for req in items:
                self._caption_one(req)

    def _caption_one(self, req: CaptionRequest) -> None:
        try:
            res = self._backend.caption(req.jpeg, max_new_tokens=self._max_tokens)
        except Exception as exc:  # noqa: BLE001 - honest degradation
            self.stats["errors"] += 1
            self._record_error(exc)
            return
        text = (getattr(res, "text", "") or "").strip()
        # belt-and-braces: never emit more than the acceptance budget
        words = text.split()
        if len(words) > MAX_DESCRIPTION_TOKENS:
            text = " ".join(words[:MAX_DESCRIPTION_TOKENS])
        if not text:
            self.stats["stale"] += 1  # empty description = nothing useful
            return
        self._done[req.cell_id] = self._clock()
        self._trim_done()
        self.stats["described"] += 1
        if self._emit is not None:
            try:
                self._emit({"cell_id": req.cell_id, "frame_id": req.frame_id,
                            "bounds": req.bounds, "text": text,
                            "ms": round(getattr(res, "ms", 0.0), 1),
                            "tokens_cap": getattr(res, "tokens",
                                                  self._max_tokens)})
            except Exception:  # noqa: BLE001 - listener must not kill lane
                pass

    def _trim_done(self) -> None:
        # bounded dedup map: keep the newest 256 cells
        if len(self._done) <= 256:
            return
        for cid in sorted(self._done, key=self._done.get)[:-256]:
            self._done.pop(cid, None)

    def _record_error(self, exc: Exception) -> None:
        # surface through the same channel as events when possible
        if self._emit is not None:
            try:
                self._emit({"error": f"{type(exc).__name__}: {exc}"[:200]})
            except Exception:  # noqa: BLE001
                pass

    def stats_snapshot(self) -> dict:
        with self._cv:
            out = dict(self.stats)
            out["pending"] = len(self._pending)
            return out