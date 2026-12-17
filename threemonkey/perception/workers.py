"""Async perception workers (MASTER_SPEC_v2 §6): latest-frame queue and a
single coalesced OCR worker. CPU-first, bounded, never unbounded tasks.

Contract:
- frames are immutable/owned buffers; the queue holds at most one and a new
  frame overwrites the pending older one (latest-wins, no backlog);
- each OCR job carries frame_id, geometry_epoch, scene_revision and
  content_hash so results can be rejected when the region/epoch is stale —
  a stale result is dropped, never allowed to corrupt the scene, and an
  unrelated region changing must not invalidate it (caller's is_current);
- backend.recognize is blocking CV: it runs in a worker thread, the event
  loop stays responsive, and stop remains immediate;
- a failed recognition publishes (job, None): unknown, not absence;
- shutdown is bounded: sentinel None, then cancel on timeout.
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass
from typing import Any, Awaitable, Callable, Protocol


@dataclass(frozen=True)
class OcrJob:
    job_id: str
    frame_id: str
    geometry_epoch: int
    scene_revision: int
    content_hash: str
    region: tuple[int, int, int, int]  # x, y, w, h in physical pixels
    image: Any  # owned immutable crop; never mutated across threads
    scene_id: str = ""  # element the job targets (runtime scene association)


class CoalescingQueue:
    """Bounded job queue with drop-oldest overflow (MASTER_SPEC_v2 §6:
    OCR queue size 2). Same thread contract as LatestQueue: put() must run
    on the event-loop thread (native threads publish via
    loop.call_soon_threadsafe(queue.put, item))."""

    def __init__(self, capacity: int = 2) -> None:
        if capacity < 1:
            raise ValueError("queue capacity must be >= 1")
        self._q: asyncio.Queue = asyncio.Queue(maxsize=capacity)

    def put(self, item: Any) -> Any:
        """Enqueue with drop-oldest overflow. Returns the dropped item (or
        None) so the caller can clean up per-job bookkeeping (in-flight
        records) when a job is discarded — owner audit 17.12.2026 §4."""
        dropped = None
        if self._q.full():
            try:
                dropped = self._q.get_nowait()
                self._q.task_done()
            except asyncio.QueueEmpty:  # pragma: no cover - race guard
                pass
        self._q.put_nowait(item)
        return dropped

    async def get(self) -> Any:
        return await self._q.get()

    def done(self) -> None:
        self._q.task_done()

    def qsize(self) -> int:
        return self._q.qsize()


class RecognizeBackend(Protocol):
    name: str

    def recognize(self, image: Any) -> list: ...


class LatestQueue:
    """Size-1 latest-wins queue. put() must run on the event-loop thread
    (native threads publish via loop.call_soon_threadsafe(queue.put, item))."""

    def __init__(self, capacity: int = 1) -> None:
        if capacity != 1:
            raise ValueError("frame queue capacity is 1 by contract (§6)")
        self._q: asyncio.Queue = asyncio.Queue(maxsize=1)

    def put(self, item: Any) -> None:
        if self._q.full():
            try:
                self._q.get_nowait()
                self._q.task_done()
            except asyncio.QueueEmpty:  # pragma: no cover - race guard
                pass
        self._q.put_nowait(item)

    async def get(self) -> Any:
        return await self._q.get()

    def done(self) -> None:
        self._q.task_done()

    def qsize(self) -> int:
        return self._q.qsize()


async def ocr_worker(queue: "LatestQueue | CoalescingQueue",
                     backend: RecognizeBackend,
                     publish: Callable[[OcrJob, Any], Awaitable[None]],
                     is_current: Callable[[OcrJob], bool],
                     *, timing: dict | None = None) -> None:
    """Consume jobs until the None sentinel. ``publish(job, result)`` on
    success and ``publish(job, None)`` on backend failure; stale jobs
    (is_current False) are dropped without publishing."""
    while True:
        job = await queue.get()
        try:
            if job is None:
                return
            t0 = time.monotonic()
            try:
                result = await asyncio.to_thread(backend.recognize, job.image)
            except Exception:
                await publish(job, None)  # unknown, not absence
                continue
            finally:
                if timing is not None:
                    timing["last_ms"] = round((time.monotonic() - t0) * 1000, 2)
                    timing["count"] = timing.get("count", 0) + 1
            if is_current(job):
                await publish(job, result)
            # Stale: drop silently — the scene must not be touched by old data.
        finally:
            queue.done()


async def shutdown_worker(task, queue: "LatestQueue | CoalescingQueue",
                          timeout: float = 2.0) -> None:
    """Bounded shutdown: sentinel first, cancel only if the worker is stuck
    (e.g. a blocking backend that ignores cancellation)."""
    queue.put(None)
    try:
        await asyncio.wait_for(task, timeout)
    except asyncio.TimeoutError:
        task.cancel()
        try:
            await task
        except asyncio.CancelledError:
            pass


def make_is_current(frame_epoch: int, scene_revision: int) -> Callable[[OcrJob], bool]:
    """Reject results whose geometry epoch or scene revision moved on.
    Unrelated-region changes do not affect these two, so valid results
    survive them (§6)."""

    def _is_current(job: OcrJob) -> bool:
        return job.geometry_epoch == frame_epoch and job.scene_revision == scene_revision

    return _is_current