"""Unified host runtime (MASTER_SPEC_v2 §3, owner §5).

One process owning the independent loops: capture worker -> change
detection / persistent scene -> semantic events, with asynchronous OCR on
a separate asyncio worker (perception/workers.py) and a serialized motor
executor. Bounded queues everywhere: stale frames are dropped, not
accumulated; capture and control never wait on inference.

No network here — transport is P0-5. No GUI required: mocks satisfy the
hardware gate until the real adapters pass their platform checks.
"""
from __future__ import annotations

import asyncio
import hashlib
import queue
import threading
import time
from typing import Any, Optional

import numpy as np

from ..engine.buffer import EventBuffer
from ..io.base import IoError
from ..protocol.commands import Command, CommandResult, CommandStatus
from ..protocol.events import Event, EventType
from ..protocol.state import Bounds, Display, Element, StateSnapshot
from .commands import MotorBackend, MotorExecutor
from .config import HostConfig
from .policy import ControlPolicy, HostStatus, SceneView, TargetResolver
from ..perception.changes import Frame
from ..perception.pipeline import PipelineConfig, VisionPipeline
from ..perception.tracker import Observation, TrackConfig
from ..perception.workers import CoalescingQueue, OcrJob, ocr_worker, shutdown_worker

_EVENT_BY_TRACK_KIND = {
    "added": EventType.ELEMENT_ADDED,
    "removed": EventType.ELEMENT_REMOVED,
    "updated": EventType.ELEMENT_CHANGED,
}


class HostRuntime:
    """Managed host process. Lifecycle: start() -> (pause/resume) -> stop()."""

    def __init__(
        self,
        config: HostConfig | None = None,
        *,
        capture=None,                 # ScreenCapture protocol or MockCapture
        motor: MotorBackend | None = None,  # None = observing only
        ocr_backend=None,             # OCRBackend protocol or StubOcrBackend
        indicator=None,               # visible-indicator requirement
        stop_file=None,
        event_buffer: EventBuffer | None = None,
    ) -> None:
        self.cfg = config or HostConfig()
        self.device_id = self.cfg.device_id
        self._capture = capture
        self._motor_backend = motor
        self._ocr_backend = ocr_backend
        self._buffer = event_buffer or EventBuffer(capacity=self.cfg.events.buffer_size)
        self._stopping = threading.Event()
        self._paused = threading.Event()
        self._status = HostStatus.STOPPED

        self.policy = ControlPolicy(
            lease_seconds=self.cfg.lease_seconds,
            indicator=indicator,
            stop_file=stop_file,
        )
        self._scene_lock = threading.Lock()
        self._geometry_epoch = 1
        self._scene_view = SceneView(revision=0, geometry_epoch=1,
                                     elements=(), displays=capture.displays() if capture else ())
        self._resolver = TargetResolver(self._scene_view_provider)

        self.executor: MotorExecutor | None = None
        if motor is not None:
            self.executor = MotorExecutor(
                motor, self.policy, self._resolver, self._scene_revision,
                verification_timeout_ms=self.cfg.motor.verification_timeout_ms,
                command_timeout_ms=self.cfg.motor.command_timeout_ms,
                max_queued=self.cfg.motor.max_queued,
                max_commands_per_session=self.cfg.motor.max_commands_per_session,
                max_scroll_steps=self.cfg.motor.max_scroll_steps,
                event_buffer=self._buffer,
                device_id=self.device_id,
            )

        self._pipeline: VisionPipeline | None = None
        self._pipeline_cfg = PipelineConfig(
            ocr_enabled=False,  # OCR runs asynchronously on its own worker
            ocr_min_score=self.cfg.ocr.min_confidence,
            max_ocr_rois=self.cfg.ocr.max_rois,
            full_refresh_ms=self.cfg.perception.full_refresh_ms,
            track=TrackConfig(
                match_iou=self.cfg.tracking.match_iou,
                ambiguous_iou=self.cfg.tracking.ambiguous_iou,
                confirmed_absence_count=self.cfg.tracking.confirmed_absence_count,
            ),
        )

        # frame handoff: single latest-wins slot (capture.queue_size == 1)
        self._frame_lock = threading.Lock()
        self._latest_frame: tuple[Any, float] | None = None  # (CapturedFrame, mono)

        # async OCR plumbing
        self._loop: asyncio.AbstractEventLoop | None = None
        self._loop_thread: threading.Thread | None = None
        self._ocr_queue: CoalescingQueue | None = None
        self._ocr_task = None
        self._ocr_results: queue.Queue = queue.Queue()
        self._ocr_inflight: set[str] = set()
        self._ocr_timing: dict = {}
        self._ocr_stats = {"count": 0, "failed": 0, "stale_dropped": 0, "last_ms": None}

        self._capture_thread: threading.Thread | None = None
        self._analysis_thread: threading.Thread | None = None
        self._stats = {
            "capture": {"grabs": 0, "errors": 0, "dropped_stale": 0, "fps_ema": 0.0},
            "analysis": {"cycles": 0, "fps_ema": 0.0, "took_ms_ema": 0.0},
            "elements_dropped_over_cap": 0,
            "stop_latency_ms": None,
            "errors": [],
        }

    # -- lifecycle -----------------------------------------------------------

    def start(self) -> None:
        if self._capture is None:
            raise IoError("capture backend required (platform gate is open until then)")
        if self._status is not HostStatus.STOPPED or self._capture_thread is not None:
            raise IoError(f"runtime cannot start from state {self._status.value}")
        self._stopping.clear()
        self._paused.clear()
        self._pipeline = None  # first frame performs the full inventory
        self._geometry_epoch = 1
        self._status = HostStatus.OBSERVING

        if self._ocr_backend is not None and self.cfg.ocr.asynchronous:
            self._loop = asyncio.new_event_loop()
            self._ocr_queue = CoalescingQueue(capacity=self.cfg.ocr.queue_size)
            self._loop_thread = threading.Thread(target=self._run_loop, name="3mv-ocr-loop", daemon=True)
            self._loop_thread.start()

            ocr_queue = self._ocr_queue
            ocr_backend = self._ocr_backend

            async def _start_worker():
                self._ocr_task = asyncio.create_task(
                    ocr_worker(ocr_queue, ocr_backend, self._publish_ocr,
                               self._ocr_is_current, timing=self._ocr_timing))

            asyncio.run_coroutine_threadsafe(_start_worker(), self._loop).result(timeout=2.0)

        if self.executor is not None:
            self.executor.start()
        self._capture_thread = threading.Thread(target=self._capture_loop, name="3mv-capture", daemon=True)
        self._analysis_thread = threading.Thread(target=self._analysis_loop, name="3mv-analysis", daemon=True)
        self._capture_thread.start()
        self._analysis_thread.start()

    def _run_loop(self) -> None:
        assert self._loop is not None
        asyncio.set_event_loop(self._loop)
        self._loop.run_forever()

    def pause(self) -> None:
        if self._status in (HostStatus.OBSERVING, HostStatus.CONTROLLED):
            self._paused.set()
            if self.executor is not None:
                self.executor.set_paused(True)
            self._status = HostStatus.PAUSED

    def resume(self) -> None:
        if self._status is HostStatus.PAUSED and not self._stopping.is_set():
            self._paused.clear()
            if self.executor is not None:
                self.executor.set_paused(False)
            self._status = (HostStatus.CONTROLLED if self.policy.lease_active()
                            else HostStatus.OBSERVING)

    def stop(self, reason: str = "emergency_stop") -> float:
        """Emergency stop: cancels queued commands, releases held input,
        kills the lease, shuts the OCR loop down. Returns latency in ms
        (target: safety.emergency_stop_target_ms). Irreversible."""
        t0 = time.monotonic()
        self._stopping.set()
        if self.executor is not None:
            self.executor.stop(reason)
        else:
            self.policy.stop(reason)
        for th in (self._capture_thread, self._analysis_thread):
            if th is not None and th.is_alive():
                th.join(timeout=2.0)
        if self._loop is not None and self._ocr_task is not None and self._ocr_queue is not None:
            try:
                fut = asyncio.run_coroutine_threadsafe(
                    shutdown_worker(self._ocr_task, self._ocr_queue, timeout=2.0),
                    self._loop,
                )
                fut.result(timeout=3.0)
            except Exception as exc:
                self._record_error(f"ocr shutdown: {exc}")
            finally:
                self._loop.call_soon_threadsafe(self._loop.stop)
                if self._loop_thread is not None:
                    self._loop_thread.join(timeout=1.0)
                self._loop.close()
                self._loop = None
        try:
            if self._capture is not None:
                self._capture.close()
        except Exception:
            pass
        self._status = HostStatus.STOPPED
        latency = round((time.monotonic() - t0) * 1000, 2)
        self._stats["stop_latency_ms"] = latency
        return latency

    @property
    def status(self) -> HostStatus:
        if self._stopping.is_set():
            return HostStatus.STOPPED
        if self._paused.is_set():
            return HostStatus.PAUSED
        if self.policy.lease_active():
            return HostStatus.CONTROLLED
        return self._status if self._status is not HostStatus.STOPPED else HostStatus.STOPPED

    # -- control -------------------------------------------------------------

    def submit(self, command: Command, command_id: str = "") -> CommandResult:
        """Submit a command to the motor executor (transport layer, P0-5)."""
        if self.executor is None:
            return CommandResult(command_id, CommandStatus.FAILED, "no_motor_backend")
        return self.executor.submit(command, command_id)

    def find(self, label: str) -> list[Element]:
        """Case-insensitive label search over the current scene."""
        needle = label.strip().lower()
        with self._scene_lock:
            return [el for el in self._scene_view.elements if needle in el.label.lower()]

    def snapshot(self) -> StateSnapshot:
        with self._scene_lock:
            view = self._scene_view
        return StateSnapshot(
            revision=view.revision,
            displays=view.displays,
            active_window=None,  # unknown without a11y — never fabricated
            elements=view.elements,
            capture_timestamp=time.time(),
        )

    def events_since(self, sequence: int) -> dict:
        return self._buffer.since(sequence)

    # -- loops -----------------------------------------------------------------

    def _capture_loop(self) -> None:
        assert self._capture is not None  # start() enforces this
        interval = 1.0 / max(1.0, self.cfg.capture.fps)
        displays = self._capture.displays()
        display_id = displays[0].id if displays else "primary"
        while not self._stopping.is_set():
            t0 = time.monotonic()
            try:
                cf = self._capture.grab(display_id)
                if len(cf.data) != cf.expected_size:
                    raise IoError("capture frame size mismatch")
                with self._frame_lock:
                    self._latest_frame = (cf, time.monotonic())
                self._stats["capture"]["grabs"] += 1
                grab_s = max(time.monotonic() - t0, 1e-6)
                self._stats["capture"]["fps_ema"] = self._ema(
                    self._stats["capture"]["fps_ema"], 1.0 / grab_s)
            except Exception as exc:
                self._stats["capture"]["errors"] += 1
                self._record_error(f"capture: {exc}")
                time.sleep(0.1)
                continue
            elapsed = time.monotonic() - t0
            if elapsed < interval:
                time.sleep(interval - elapsed)

    def _analysis_loop(self) -> None:
        interval = 1.0 / max(1.0, self.cfg.perception.change_detection_fps)
        stale_ms = self.cfg.capture.stale_frame_ms
        while not self._stopping.is_set():
            t0 = time.monotonic()
            if self._paused.is_set():
                time.sleep(0.05)
                continue
            with self._frame_lock:
                item = self._latest_frame
                self._latest_frame = None  # latest-wins: consumed frames are dropped
            if item is None:
                time.sleep(0.01)
                continue
            cf, taken_mono = item
            if (time.monotonic() - taken_mono) * 1000 > stale_ms:
                self._stats["capture"]["dropped_stale"] += 1
                continue
            try:
                self._process_frame(cf)
            except Exception as exc:
                self._record_error(f"analysis: {exc}")
            self._stats["analysis"]["cycles"] += 1
            took = time.monotonic() - t0
            self._stats["analysis"]["fps_ema"] = self._ema(self._stats["analysis"]["fps_ema"], 1.0 / max(took, 1e-6))
            self._stats["analysis"]["took_ms_ema"] = self._ema(self._stats["analysis"]["took_ms_ema"], took * 1000)
            elapsed = time.monotonic() - t0
            if elapsed < interval:
                time.sleep(interval - elapsed)

    def _process_frame(self, cf) -> None:
        # geometry change invalidates the coordinate system (owner §4)
        displays = self._capture.displays()
        with self._scene_lock:
            old_ids = {d.id for d in self._scene_view.displays}
        new_ids = {d.id for d in displays}
        if new_ids != old_ids or any(
                (d.width, d.height, d.scale) != next(
                    (o.width, o.height, o.scale) for o in self._scene_view.displays if o.id == d.id)
                for d in displays if d.id in old_ids):
            self._geometry_epoch += 1
            self._pipeline = None  # rebuild: full inventory on the next frame
            self._ocr_inflight.clear()
            self._emit(EventType.RESYNC_REQUIRED, 0,
                       {"reason": "display_geometry_changed", "geometry_epoch": self._geometry_epoch})

        img = np.ascontiguousarray(
            np.frombuffer(cf.data, np.uint8).reshape(cf.height, cf.width, 3)[:, :, ::-1])
        if self._pipeline is None:
            self._pipeline = VisionPipeline(self._pipeline_cfg)
            # Initial inventory (owner §4): diff the first frame against a
            # blank baseline so the whole visible content becomes ROIs even
            # without a semantic backend. Degraded by design — geometry only.
            self._pipeline.detector.process(Frame(0, 0.0, np.zeros_like(img)))

        result = self._pipeline.process(Frame(0, cf.timestamp, img))
        self._dispatch_ocr(result, img)
        self._apply_ocr_results()

        with self._scene_lock:
            self._scene_view = self._build_scene_view(displays)
        self._emit_track_events(result.track_events, result.revision)

    def _build_scene_view(self, displays) -> SceneView:
        tracker = self._pipeline.tracker if self._pipeline else None
        if tracker is None:
            return SceneView(revision=0, geometry_epoch=self._geometry_epoch,
                             elements=(), displays=displays)
        boxes = tracker.boxes
        cap = self.cfg.perception.max_elements
        if len(boxes) > cap:
            # never accumulate unbounded: keep the most recently confirmed
            keep = sorted(boxes.values(), key=lambda b: -b.last_confirmed)[:cap]
            self._stats["elements_dropped_over_cap"] += len(boxes) - cap
            boxes = {b.scene_id: b for b in keep}
        display_id = displays[0].id if len(displays) == 1 else None
        elements = tuple(
            Element(
                id=tb.scene_id,
                role="ui_element",
                label=tb.label or "",
                bounds=tb.bounds,
                display_id=display_id,
                confidence=tb.confidence,
                source="ocr" if tb.source in ("ocr", "accessibility") else "vision",
                uncertain=tb.uncertain,
            )
            for tb in boxes.values()
        )
        return SceneView(revision=tracker.revision, geometry_epoch=self._geometry_epoch,
                         elements=elements, displays=tuple(displays))

    def _scene_view_provider(self) -> SceneView:
        with self._scene_lock:
            return self._scene_view

    def _scene_revision(self) -> int:
        with self._scene_lock:
            return self._scene_view.revision

    # -- async OCR (workers.py) -------------------------------------------------

    def _dispatch_ocr(self, result, img: np.ndarray) -> None:
        if self._ocr_queue is None or self._loop is None or self._pipeline is None:
            return
        tracker = self._pipeline.tracker
        els = {e.scene_id: e for e in result.elements}
        cands = [te for te in result.track_events
                 if te.kind in ("added", "kept", "updated")
                 and els.get(te.scene_id) is not None
                 and els[te.scene_id].label is None]
        cands.sort(key=lambda te: -(te.bounds.width * te.bounds.height))
        dispatched = 0
        for te in cands:
            if dispatched >= self.cfg.ocr.max_rois:
                break
            b = te.bounds
            crop = img[max(0, b.y):b.y + b.height, max(0, b.x):b.x + b.width]
            if crop.size == 0:
                continue
            content_hash = hashlib.sha256(np.ascontiguousarray(crop).tobytes()).hexdigest()[:16]
            inflight_key = f"{te.scene_id}:{content_hash}"
            if inflight_key in self._ocr_inflight:
                continue  # already in flight with the same content
            self._ocr_inflight.add(inflight_key)
            job = OcrJob(
                job_id=f"ocr-{result.frame_id}-{te.scene_id}-{self._geometry_epoch}",
                frame_id=result.frame_id,
                geometry_epoch=self._geometry_epoch,
                scene_revision=tracker.revision,
                content_hash=content_hash,
                region=(b.x, b.y, b.width, b.height),
                image=np.ascontiguousarray(crop).copy(),  # owned buffer, never shared
                scene_id=te.scene_id,
            )
            try:
                self._loop.call_soon_threadsafe(self._ocr_queue.put, job)
                dispatched += 1
            except RuntimeError:
                self._ocr_inflight.discard(inflight_key)
                break  # loop shutting down

    async def _publish_ocr(self, job: OcrJob, result) -> None:
        # runs on the loop thread; hands off to the analysis thread
        self._ocr_results.put((job, result))

    def _ocr_is_current(self, job: OcrJob) -> bool:
        # epoch-level freshness only: unrelated-region changes must not
        # invalidate results (§6). Region freshness is checked on apply.
        return job.geometry_epoch == self._geometry_epoch and not self._stopping.is_set()

    def _apply_ocr_results(self) -> None:
        if self._pipeline is None:
            return
        tracker = self._pipeline.tracker
        while True:
            try:
                job, result = self._ocr_results.get_nowait()
            except queue.Empty:
                break
            self._ocr_inflight.discard(f"{job.scene_id}:{job.content_hash}")
            self._ocr_stats["count"] += 1
            self._ocr_stats["last_ms"] = self._ocr_timing.get("last_ms")
            if result is None:
                self._ocr_stats["failed"] += 1  # unknown, not absence
                continue
            if job.geometry_epoch != self._geometry_epoch:
                self._ocr_stats["stale_dropped"] += 1
                continue
            tb = tracker.boxes.get(job.scene_id)
            if tb is None:
                self._ocr_stats["stale_dropped"] += 1
                continue
            if (tb.bounds.x, tb.bounds.y, tb.bounds.width, tb.bounds.height) != job.region:
                self._ocr_stats["stale_dropped"] += 1  # the region itself changed
                continue
            best = max(result, key=lambda b: b.score, default=None)
            if best is None or best.score < self.cfg.ocr.min_confidence:
                continue
            events = tracker.update(
                [Observation(bounds=tb.bounds, label=best.text,
                             confidence=best.score, source="ocr")],
                contain=True, now=time.time(),
            )
            self._emit_track_events(events, tracker.revision, boxes=tracker.boxes)

    # -- events / diagnostics -----------------------------------------------------

    def _emit_track_events(self, track_events, revision: int, boxes=None) -> None:
        with self._scene_lock:
            by_id = {el.id: el for el in self._scene_view.elements}
        for te in track_events:
            et = _EVENT_BY_TRACK_KIND.get(te.kind)
            if et is None:
                continue  # "kept" is noise; "ambiguous" is tracked in-scene
            el_dict = None
            if boxes is not None and te.scene_id in boxes:
                tb = boxes[te.scene_id]  # fresh tracker state (OCR apply path)
                el_dict = {"id": tb.scene_id, "label": tb.label or "",
                           "bounds": tb.bounds.to_dict(),
                           "confidence": round(tb.confidence, 4),
                           "source": tb.source, "uncertain": tb.uncertain}
            elif te.scene_id in by_id:
                el_dict = by_id[te.scene_id].to_dict()
            self._buffer.push(Event.make(
                et, revision, source=self.device_id,
                data={
                    "scene_id": te.scene_id,
                    "bounds": te.bounds.to_dict(),
                    "element": el_dict,
                },
            ))

    def _emit(self, event_type: EventType, revision: int, data: dict) -> None:
        self._buffer.push(Event.make(event_type, revision, source=self.device_id, data=data))

    def _ema(self, old: float, new: float, alpha: float = 0.2) -> float:
        return round(new if old == 0.0 else old * (1 - alpha) + new * alpha, 2)

    def _record_error(self, message: str) -> None:
        errors = self._stats["errors"]
        errors.append({"at": time.time(), "message": message[:200]})
        del errors[:-20]  # bounded diagnostics

    def stats(self) -> dict:
        with self._scene_lock:
            view = self._scene_view
        out = {
            "status": self.status.value,
            "device_id": self.device_id,
            "revision": view.revision,
            "geometry_epoch": view.geometry_epoch,
            "elements": len(view.elements),
            "capture": dict(self._stats["capture"]),
            "analysis": dict(self._stats["analysis"]),
            "ocr": dict(self._ocr_stats),
            "ocr_enabled": self._ocr_backend is not None and self.cfg.ocr.asynchronous,
            "elements_dropped_over_cap": self._stats["elements_dropped_over_cap"],
            "stop_latency_ms": self._stats["stop_latency_ms"],
            "errors": list(self._stats["errors"][-5:]),
            "motor": dict(self.executor.stats) if self.executor else None,
        }
        rss = self._rss_mb()
        if rss is not None:
            out["ram_mb"] = rss
        return out

    @staticmethod
    def _rss_mb() -> float | None:
        try:
            with open("/proc/self/status") as fh:
                for line in fh:
                    if line.startswith("VmRSS:"):
                        return round(int(line.split()[1]) / 1024, 1)
        except OSError:
            pass
        return None