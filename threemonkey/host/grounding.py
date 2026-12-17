"""Grounding-v4 inference lane (owner audit 17.12.2026 §5).

An independent, bounded lane for the Florence-2 grounding backend, kept
strictly separate from capture and control:

- lazy model loading: the backend warms up on the FIRST request, never at
  startup — the host boots and works instantly;
- one active inference at a time, latest-wins single slot: a newer request
  supersedes the pending one, the queue never grows;
- stale results are dropped: the geometry epoch must still match, and a
  result superseded by a newer request is discarded, never applied;
- lightweight mode: with no backend, disabled config, or a failed model
  load the service degrades permanently to "unavailable" — geometry-only
  scenes keep working, nothing crashes, no retries storm the disk;
- weights are swappable without rebuilding the app: the backend object is
  constructed from config.model_dir outside the service;
- inference time (ms) and process RSS are measured per request.

No training happens here — inference only (MASTER_SPEC_v2 rule).
"""
from __future__ import annotations

import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Optional, Protocol, runtime_checkable


@dataclass
class GroundingRequest:
    request_id: str
    scene_id: str
    instruction: str
    jpeg: bytes
    geometry_epoch: int
    created_at: float = 0.0


@dataclass
class GroundingOutcome:
    request: GroundingRequest
    result: Any = None            # pointer.backend.GroundingResult or None
    stale: bool = False           # superseded or epoch moved: dropped
    error: str = ""               # e.g. "lightweight_mode", load failure text
    ms: float = 0.0
    ram_mb: float = 0.0


@runtime_checkable
class GroundingBackend(Protocol):
    """Matches threemonkey.pointer.backend.Florence2Backend.ground."""

    def ground(self, jpeg: bytes, instruction: str) -> Any: ...


def default_rss_mb() -> float:
    """Process RSS in MiB from /proc (0.0 where unavailable, e.g. Windows)."""
    try:
        with open("/proc/self/status", "rb") as fh:
            for line in fh:
                if line.startswith(b"VmRSS:"):
                    return round(int(line.split()[1]) / 1024.0, 1)
    except Exception:
        pass
    return 0.0


class GroundingService:
    """Single-active-task grounding lane with lightweight degradation."""

    def __init__(
        self,
        backend: Optional[GroundingBackend] = None,
        *,
        enabled: bool = True,
        current_epoch: Optional[Callable[[], int]] = None,
        on_result: Optional[Callable[[GroundingOutcome], None]] = None,
        clock: Callable[[], float] = time.monotonic,
        rss_reader: Callable[[], float] = default_rss_mb,
    ) -> None:
        self._backend = backend
        self._enabled = bool(enabled) and backend is not None
        self._current_epoch = current_epoch
        self._on_result = on_result
        self._clock = clock
        self._rss = rss_reader
        self._slot: Optional[GroundingRequest] = None
        self._cv = threading.Condition()
        self._stop = threading.Event()
        self._result_events: dict[str, threading.Event] = {}
        self._outcomes: dict[str, GroundingOutcome] = {}
        self._thread: Optional[threading.Thread] = None
        self._degraded = False  # model load failure -> lightweight mode
        self.stats: dict[str, Any] = {
            "enabled": self._enabled, "requests": 0, "completed": 0,
            "stale_dropped": 0, "failed": 0, "unavailable": 0,
            "last_ms": 0.0, "ram_mb": 0.0,
        }

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._thread is not None or not self._enabled:
            return
        self._thread = threading.Thread(target=self._run, name="3mv-grounding",
                                        daemon=True)
        self._thread.start()

    def stop(self, timeout: float = 2.0) -> None:
        self._stop.set()
        with self._cv:
            self._cv.notify_all()
        for ev in list(self._result_events.values()):
            ev.set()  # wake any blocking submit()
        if self._thread is not None and self._thread is not threading.current_thread():
            self._thread.join(timeout=timeout)

    @property
    def lightweight(self) -> bool:
        """True when no model is available — geometry-only operation."""
        return not self._enabled or self._degraded

    # -- submission ------------------------------------------------------------

    def submit(self, request: GroundingRequest,
               timeout: float = 5.0) -> GroundingOutcome:
        """Queue one grounding request and await its outcome (bounded).

        In lightweight mode the outcome comes back immediately with
        error="lightweight_mode" — callers must treat that as 'no grounding
        available', never as a failure of the scene itself.
        """
        if self.lightweight:
            self.stats["unavailable"] += 1
            return GroundingOutcome(request, None, error="lightweight_mode")
        ev = threading.Event()
        self._result_events[request.request_id] = ev
        with self._cv:
            self._slot = request  # latest-wins: supersedes any pending one
            self._cv.notify_all()
        try:
            finished = ev.wait(timeout)
            if not finished:
                with self._cv:
                    self._slot = None if self._slot is request else self._slot
                self.stats["stale_dropped"] += 1
                return GroundingOutcome(request, None, stale=True,
                                        error="timeout")
            return self._outcomes.pop(request.request_id,
                                      GroundingOutcome(request, None, stale=True,
                                                       error="dropped"))
        finally:
            self._result_events.pop(request.request_id, None)

    # -- worker ----------------------------------------------------------------

    def _run(self) -> None:
        while not self._stop.is_set():
            with self._cv:
                while self._slot is None and not self._stop.is_set():
                    self._cv.wait(0.1)
                request = self._slot
                self._slot = None
            if request is None:
                continue
            self._execute(request)

    def _execute(self, request: GroundingRequest) -> None:
        t0 = self._clock()
        error = ""
        result = None
        stale = False
        if self._backend is None:  # pragma: no cover - lane guards above
            error = "backend_failed: no backend"
            self._degraded = True
            self.stats["enabled"] = False
            self.stats["failed"] += 1
        else:
            try:
                result = self._backend.ground(request.jpeg, request.instruction)
            except Exception as exc:
                # Load/inference failure: degrade to lightweight mode permanently,
                # never retry-storm, never crash the host (owner audit §5).
                error = f"backend_failed: {exc}"
                self._degraded = True
                self.stats["enabled"] = False
                self.stats["failed"] += 1
        ms = round((self._clock() - t0) * 1000, 2)
        # Staleness: geometry moved on, or a newer request already replaced us.
        if self._current_epoch is not None and request.geometry_epoch != self._current_epoch():
            stale = True
        if self._slot is not None:
            stale = True  # superseded by a newer pending request
        outcome = GroundingOutcome(request, None if stale else result,
                                   stale=stale, error=error, ms=ms,
                                   ram_mb=self._rss())
        if stale:
            self.stats["stale_dropped"] += 1
        elif not error:
            self.stats["completed"] += 1
            self.stats["last_ms"] = ms
            self.stats["ram_mb"] = outcome.ram_mb
        self._outcomes[request.request_id] = outcome
        ev = self._result_events.get(request.request_id)
        if ev is not None:
            ev.set()
        if self._on_result is not None and not stale:
            try:
                self._on_result(outcome)
            except Exception:
                pass  # diagnostics callback must never break the lane

    def stats_snapshot(self) -> dict:
        with self._cv:
            pending = self._slot is not None
        return dict(self.stats) | {"lightweight": self.lightweight,
                                   "pending": pending}