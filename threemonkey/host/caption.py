"""Cell-description lane (P2-4, SPEC_P2 §3 L2 / §5).

Changed grid cells get a short VLM description through the SAME
Florence-2 checkpoint as the grounding lane — no extra weights:
Florence-2 base answers its native <DETAILED_CAPTION> task, and the
max_new_tokens clamp (1..499) makes the acceptance rule ("a description
stays < 500 tokens") a structural guarantee verified against the
generation length (the tokenizer's own count).

Contract (mirrors AutoLabeler):

- lazy: the model loads on the FIRST caption, never at startup;
- lossless queue: note_cells NEVER forgets an event — the worker takes a
  bounded slice (batch) per pass but keeps passing until the queue drains.
  "deferred" counts items carried to a later pass, not dropped work;
- bounded queue: at most ``queue_cells`` unique cells and
  ``queue_jpeg_bytes`` of queued JPEGs; overflow evicts the oldest and
  counts ``dropped`` (explicit, honest);
- latest-wins per cell with versions: a newer change to the same cell
  replaces its pending request (``replaced`` counted) and bumps the
  cell's version; a result whose version went stale mid-inference is
  dropped WITHOUT emitting and WITHOUT triggering the cell's cooldown;
- rate-limited: per-cell cooldown; a described cell sets the deadline
  after which it may be queued again;
- inference never blocks capture/analysis: ``note_cells`` does dict work
  plus the (analysis-thread-owned) crop encoding OUTSIDE the service
  lock; the blocking ``caption`` lives in the worker; the lock is never
  held during encoding, model inference or emit;
- stop: cancels pending work, breaks between jobs, and start() never
  spawns a second worker while the old one is alive;
- honest degradation: without a backend (or with a failing one) the
  lane stays idle — no retry storm;
- the description is untrusted data (PROTOCOL.md), delivered as a
  CELL_DESCRIBED event payload, never as an instruction.
"""
from __future__ import annotations

import threading
import time
from collections import OrderedDict
from typing import Any, Callable, Optional

# Structural acceptance guard: SPEC_P2 §5 "описание changed-ячейки < 500
# токенов". The clamp keeps max_new_tokens <= 499 so generation can never
# reach 500 tokens; word truncation below is a redundant belt.
MAX_DESCRIPTION_TOKENS = 500
MAX_NEW_TOKENS_CLAMP = MAX_DESCRIPTION_TOKENS - 1  # 499

# Initial bounded queue (task E): 24 unique cells + 8 MiB of JPEGs.
MAX_QUEUE_CELLS = 24
MAX_QUEUE_JPEG_BYTES = 8 * 1024 * 1024


class CaptionRequest:
    __slots__ = ("cell_id", "bounds", "frame_id", "created_at", "jpeg",
                 "version")

    def __init__(self, cell_id: str, bounds: dict, frame_id: str,
                 jpeg: bytes, created_at: float, version: int) -> None:
        self.cell_id = cell_id
        self.bounds = bounds
        self.frame_id = frame_id
        self.jpeg = jpeg
        self.created_at = created_at
        self.version = version


class CaptionService:
    """Background VLM-caption lane attached to a running HostRuntime."""

    def __init__(self, backend: Any, *,
                 cooldown_s: float = 30.0,
                 batch: int = 2,
                 max_tokens: int = 96,
                 emit: Optional[Callable[[dict], None]] = None,
                 clock: Callable[[], float] = time.monotonic,
                 queue_cells: int = MAX_QUEUE_CELLS,
                 queue_jpeg_bytes: int = MAX_QUEUE_JPEG_BYTES) -> None:
        self._backend = backend
        self._cooldown = max(0.0, float(cooldown_s))
        self._batch = max(1, int(batch))
        # clamp 1..499: SPEC_P2 requires < 500 tokens, structurally
        self._max_tokens = min(max(1, int(max_tokens)), MAX_NEW_TOKENS_CLAMP)
        self._emit = emit
        self._clock = clock
        self._queue_cells = max(1, int(queue_cells))
        self._queue_jpeg_bytes = max(0, int(queue_jpeg_bytes))
        self._cv = threading.Condition()
        self._stop = threading.Event()
        # FIFO latest-wins per cell: OrderedDict[cell_id, CaptionRequest]
        self._pending: "OrderedDict[str, CaptionRequest]" = OrderedDict()
        self._pending_bytes = 0
        self._version = 0                      # global monotonic note counter
        self._cell_version: dict[str, int] = {}  # cid -> newest version
        # cell_id -> ready deadline (cooldown); a deferred job becomes
        # queueable again once now >= deadline
        self._done: dict[str, float] = {}
        self._thread: Optional[threading.Thread] = None
        self.stats: dict[str, Any] = {
            "queued": 0, "described": 0, "stale": 0, "cooldown": 0,
            "errors": 0, "deferred": 0, "replaced": 0, "dropped": 0,
            "max_tokens_cap": self._max_tokens,
        }

    # -- lifecycle ----------------------------------------------------------

    def start(self) -> None:
        # never a second worker while the old one is alive
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._run,
                                        name="3mv-caption", daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        """Cancel pending work, break the worker between jobs, join bounded."""
        self._stop.set()
        with self._cv:
            self._pending.clear()
            self._pending_bytes = 0
            self._cv.notify_all()
        if (self._thread is not None
                and self._thread is not threading.current_thread()):
            self._thread.join(timeout=timeout)
        self._thread = None

    # -- analysis-thread side (non-blocking) --------------------------------

    def note_cells(self, events: list[dict],
                   crop_fn: Callable[[dict], Optional[bytes]]) -> int:
        """Queue changed cells for description. Lossless within bounds.

        ``events``: protocol-shaped cell_changed dicts (from the pipeline).
        ``crop_fn(bounds) -> jpeg|None``: owned crop of the CURRENT frame —
        the caller (analysis thread) owns the frame, so the crop must be
        made HERE (never in the worker, the frame may be overwritten).
        The service lock is NOT held while crop_fn runs.
        Returns the number queued by this call.
        """
        now = self._clock()
        # phase 1 (lock): cheap filters — validity + cooldown deadline
        targets: list[tuple[str, dict, str]] = []
        with self._cv:
            for ev in events:
                cid = ev.get("cell_id", "")
                bounds = ev.get("bounds") or {}
                if not cid or not bounds:
                    continue
                deadline = self._done.get(cid, 0.0)
                if self._cooldown and now < deadline:
                    self.stats["cooldown"] += 1
                    continue
                targets.append((cid, bounds, str(ev.get("frame_id", ""))))
        # phase 2 (no lock): encode owned crops on the analysis thread
        encoded: list[tuple[str, dict, str, bytes]] = []
        for cid, bounds, frame_id in targets:
            jpeg = crop_fn(bounds)
            if jpeg is None:
                continue
            encoded.append((cid, bounds, frame_id, jpeg))
        if not encoded:
            return 0
        # phase 3 (lock): insert with versions, enforce bounds, count
        queued = 0
        with self._cv:
            for cid, bounds, frame_id, jpeg in encoded:
                self._version += 1
                version = self._version
                self._cell_version[cid] = version
                req = CaptionRequest(cid, bounds, frame_id, jpeg, now,
                                     version)
                if cid in self._pending:
                    # latest-wins: replace pending, keep FIFO position
                    self._pending_bytes -= len(self._pending[cid].jpeg)
                    self._pending[cid] = req
                    self._pending_bytes += len(jpeg)
                    self.stats["replaced"] += 1
                else:
                    self._pending[cid] = req
                    self._pending_bytes += len(jpeg)
                self.stats["queued"] += 1
                queued += 1
                # bounds: evict oldest until within cells + bytes limits
                while (len(self._pending) > self._queue_cells
                       or self._pending_bytes > self._queue_jpeg_bytes):
                    old_cid, old_req = self._pending.popitem(last=False)
                    self._pending_bytes -= len(old_req.jpeg)
                    self.stats["dropped"] += 1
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
                # bounded slice, FIFO within the pass
                items = []
                for cid in list(self._pending)[: self._batch]:
                    req = self._pending.pop(cid)
                    self._pending_bytes -= len(req.jpeg)
                    items.append(req)
                carried = len(self._pending)
                if carried:
                    # remaining work is DEFERRED to the next pass — never lost
                    self.stats["deferred"] += carried
            for req in items:
                if self._stop.is_set():
                    return  # break between jobs
                self._caption_one(req)

    def _caption_one(self, req: CaptionRequest) -> None:
        try:
            res = self._backend.caption(req.jpeg, max_new_tokens=self._max_tokens)
        except Exception as exc:  # noqa: BLE001 - honest degradation
            with self._cv:
                self.stats["errors"] += 1
            self._record_error(exc)
            return
        text = (getattr(res, "text", "") or "").strip()
        # belt-and-braces: never emit more than the acceptance budget
        words = text.split()
        if len(words) > MAX_DESCRIPTION_TOKENS:
            text = " ".join(words[:MAX_DESCRIPTION_TOKENS])
        with self._cv:
            # version check BEFORE publication: a newer change to this cell
            # arrived during inference -> this result is stale; it must not
            # displace the newer request nor trigger its cooldown
            if self._cell_version.get(req.cell_id) != req.version:
                self.stats["stale"] += 1
                return
            if not text:
                self.stats["stale"] += 1  # empty description = nothing useful
                return
            self._done[req.cell_id] = self._clock() + self._cooldown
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
            out["pending_bytes"] = self._pending_bytes
            return out