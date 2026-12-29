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
import uuid
from typing import Any, Optional

import numpy as np

from ..engine.buffer import EventBuffer
from ..io.base import IoError
from ..protocol.commands import Command, CommandResult, CommandStatus, Operation
from ..protocol.events import Event, EventType
from ..protocol.state import Bounds, Display, Element, StateSnapshot
from .commands import MotorBackend, MotorExecutor
from .auto_label import AutoLabeler
from .config import HostConfig
from .grounding import GroundingOutcome, GroundingRequest, GroundingService
from .policy import ControlPolicy, HostStatus, SceneView, TargetResolver
from ..perception.cells import CellConfig
from ..perception.changes import Frame
from ..perception.pipeline import PipelineConfig, VisionPipeline
from ..perception.tracker import Observation, TrackConfig, TrackEvent, iou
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
        gate=None,                    # shared ConsentGate (policy+pointer+motor)
        event_buffer: EventBuffer | None = None,
        grounding: GroundingService | None = None,  # None = lightweight mode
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
            gate=gate,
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
                scene_provider=self._scene_view_provider,
                events_since=self._events_since_seq,
            )
        self.grounding = grounding
        # S2 auto-refine lane (host/auto_label.py); None = off.
        self.auto_labeler: AutoLabeler | None = None
        # P2-3 audio lane (host/audio.py); None = off (lightweight mode).
        self.audio = None
        # P2-4 VLM cell-description lane (host/caption.py); None = off.
        self.captioner = None
        # Grounding refinements as a HOST-SIDE overlay: scene_id ->
        # (refined Bounds, source key tuple). The tracker keeps raw
        # geometry so the next observation cannot clobber a refinement,
        # and the lane never oscillates on its own output.
        self._refinements: dict[str, tuple] = {}

        self._pipeline: VisionPipeline | None = None
        self._pipeline_cfg = PipelineConfig(
            ocr_enabled=False,  # OCR runs asynchronously on its own worker
            ocr_min_score=self.cfg.ocr.min_confidence,
            max_ocr_rois=self.cfg.ocr.max_rois,
            full_refresh_ms=self.cfg.perception.full_refresh_ms,
            cells=CellConfig() if self.cfg.perception.cells else None,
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
        # scene_id -> (content_hash, last_dispatch_mono): re-recognize changed
        # text even when the element already has a label (owner audit §4).
        self._ocr_meta: dict[str, tuple[str, float]] = {}
        self._last_full_scan: float = 0.0
        self._latest_img: Optional[np.ndarray] = None  # analysis-thread owned
        self._ocr_stats = {"count": 0, "failed": 0, "stale_dropped": 0,
                           "last_ms": None, "queue_dropped": 0, "full_scans": 0}

        self._capture_thread: threading.Thread | None = None
        self._analysis_thread: threading.Thread | None = None
        self._stats = {
            "capture": {"grabs": 0, "errors": 0, "dropped_stale": 0, "fps_ema": 0.0},
            "analysis": {"cycles": 0, "fps_ema": 0.0, "took_ms_ema": 0.0},
            "elements_dropped_over_cap": 0,
            "stop_latency_ms": None,
            "input_stop_latency_ms": None,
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
        self._ocr_inflight.clear()
        self._ocr_meta.clear()
        self._last_full_scan = time.monotonic()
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
        if self.grounding is not None:
            self.grounding.start()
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

    def stop_input(self, reason: str = "emergency_stop") -> float:
        """Phase 1 — stop the input NOW (owner audit 17.12.2026 §2): revoke
        the permission, forbid new input events, release held keys/buttons.
        No thread joins, no waiting on workers. Returns latency in ms;
        target safety.emergency_stop_target_ms (200 ms), verified separately
        on real hardware."""
        t0 = time.monotonic()
        if self.executor is not None:
            latency = self.executor.emergency_stop(reason)
        else:
            self.policy.stop(reason)
            latency = round((time.monotonic() - t0) * 1000, 2)
        self._stats["input_stop_latency_ms"] = latency
        return latency

    def shutdown(self, reason: str = "host_shutdown") -> None:
        """Phase 2 — full teardown of every background process: loops,
        capture, OCR event loop, grounding lane. Never joins the current
        thread (stop may legally be called from a worker)."""
        self._stopping.set()
        cur = threading.current_thread()
        for th in (self._capture_thread, self._analysis_thread):
            if th is not None and th is not cur and th.is_alive():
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
                if self._loop_thread is not None and self._loop_thread is not cur:
                    self._loop_thread.join(timeout=1.0)
                self._loop.close()
                self._loop = None
        if self.grounding is not None:
            try:
                self.grounding.stop()
            except Exception:
                pass
        if self.auto_labeler is not None:
            try:
                self.auto_labeler.stop()
            except Exception:
                pass
        try:
            if self._capture is not None:
                self._capture.close()
        except Exception:
            pass
        self._status = HostStatus.STOPPED

    def stop(self, reason: str = "emergency_stop") -> float:
        """Emergency stop = stop_input() (bounded input halt) followed by
        shutdown() (full teardown). Returns total latency in ms; the
        input-halt latency is reported separately in stats()."""
        t0 = time.monotonic()
        self.stop_input(reason)
        self.shutdown(reason)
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

    def submit(self, command: Command, command_id: str = "",
               cancel_token: Optional[threading.Event] = None) -> CommandResult:
        """Submit a command to the motor executor (transport layer, P0-5).

        cancel_token is an optional caller-supplied cancellation event;
        every command also carries its own absolute deadline and token.
        """
        if command.operation is Operation.GROUND:
            # Grounding is inference, not injection: served without the
            # motor (Linux/macOS have no motor; the lane is read-only).
            return self._ground_command(command, command_id or uuid.uuid4().hex)
        if self.executor is None:
            return CommandResult(command_id, CommandStatus.FAILED, "no_motor_backend")
        return self.executor.submit(command, command_id, cancel_token)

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

    @property
    def event_sequence(self) -> int:
        """Last event sequence in the buffer (transport resume anchor)."""
        return self._buffer.sequence

    def _events_since_seq(self, sequence: int) -> list:
        """Event list for the motor executor's verification (owner audit §3)."""
        try:
            return list(self._buffer.since(sequence).get("events", []))
        except Exception:
            return []

    # -- grounding-v4 (Florence-2, owner audit §5) ------------------------------

    def ground(self, scene_id: str, instruction: str,
               timeout: float | None = None) -> Optional[GroundingOutcome]:
        """Refine one element's position with grounding-v4.

        Returns None in lightweight mode (no model / disabled / degraded) —
        honest absence, never a fabricated box. The request runs on the
        independent grounding lane; capture and control never wait on it.
        """
        if self.grounding is None or self.grounding.lightweight:
            return None
        with self._scene_lock:
            view = self._scene_view
        el = next((e for e in view.elements if e.id == scene_id), None)
        if el is None:
            return None
        img = self._latest_img
        if img is None:
            return None
        b = el.bounds
        crop = img[max(0, b.y):b.y + b.height, max(0, b.x):b.x + b.width]
        if crop.size == 0:
            return None
        try:
            import cv2
            ok, buf = cv2.imencode(".jpg", crop)
            if not ok:
                return None
            jpeg = buf.tobytes()
        except Exception as exc:
            self._record_error(f"grounding encode: {exc}")
            return None
        request = GroundingRequest(
            request_id=uuid.uuid4().hex, scene_id=scene_id,
            instruction=instruction, jpeg=jpeg,
            geometry_epoch=self._geometry_epoch, created_at=time.time(),
        )
        wait_s = ((timeout if timeout is not None
                   else self.cfg.grounding.timeout_ms / 1000.0))
        outcome = self.grounding.submit(request, timeout=wait_s)
        if outcome.stale or outcome.result is None:
            return outcome if outcome.error else None
        self._apply_grounding(outcome)
        return outcome

    def _ground_command(self, command: Command, command_id: str) -> CommandResult:
        """Serve a GROUND operation (read-only, motor-free).

        With an element_id (target or arguments): refine that observe
        element's bounds in place via the crop->model->tracker path.
        Without: ground over the full latest frame and return the box in
        screen pixels. The first call pays the lazy model load, so the
        wait is generous; later calls are warm.
        """
        t0 = time.monotonic()
        instruction = str(command.arguments.get("instruction", "")).strip()
        if not instruction:
            return CommandResult(command_id, CommandStatus.FAILED,
                                 "instruction_required")
        if self.grounding is None or self.grounding.lightweight:
            return CommandResult(command_id, CommandStatus.FAILED,
                                 "lightweight_mode")
        img = self._latest_img
        if img is None:
            return CommandResult(command_id, CommandStatus.FAILED, "no_frame")
        element_id = ""
        if command.target is not None:
            element_id = command.target.element_id or ""
        element_id = element_id or str(command.arguments.get("element_id", "") or "")
        wait_s = max(self.cfg.grounding.timeout_ms, 120_000) / 1000.0
        h, w = img.shape[:2]
        try:
            import cv2
            if element_id:
                with self._scene_lock:
                    el = next((e for e in self._scene_view.elements
                               if e.id == element_id), None)
                if el is None:
                    return CommandResult(command_id, CommandStatus.FAILED,
                                         f"unknown_element: {element_id}")
                b = el.bounds
                crop = img[max(0, b.y):b.y + b.height,
                           max(0, b.x):b.x + b.width]
                if crop.size == 0:
                    return CommandResult(command_id, CommandStatus.FAILED,
                                         "empty_crop")
                ok, buf = cv2.imencode(".jpg", crop)
                scene_id = element_id
            else:
                ok, buf = cv2.imencode(".jpg", img)
                scene_id = "frame"
            if not ok:
                return CommandResult(command_id, CommandStatus.FAILED,
                                     "jpeg_encode_failed")
            jpeg = buf.tobytes()
        except Exception as exc:  # noqa: BLE001
            return CommandResult(command_id, CommandStatus.FAILED,
                                 f"grounding encode: {exc}")
        request = GroundingRequest(
            request_id=uuid.uuid4().hex, scene_id=scene_id,
            instruction=instruction, jpeg=jpeg,
            geometry_epoch=self._geometry_epoch, created_at=time.time(),
        )
        outcome = self.grounding.submit(request, timeout=wait_s)
        ms = int((time.monotonic() - t0) * 1000)
        if outcome.stale:
            return CommandResult(command_id, CommandStatus.FAILED, "stale")
        if outcome.error:
            return CommandResult(command_id, CommandStatus.FAILED,
                                 outcome.error)
        if outcome.result is None:
            return CommandResult(command_id, CommandStatus.SUCCEEDED,
                                 "not_found", duration_ms=ms,
                                 data={"found": False, "scene_id": scene_id})
        x1, y1, x2, y2 = outcome.result.box
        data: dict = {"found": True, "scene_id": scene_id,
                      "raw_box": [round(float(x1), 4), round(float(y1), 4),
                                  round(float(x2), 4), round(float(y2), 4)],
                      "ms": round(outcome.ms, 1)}
        with self._scene_lock:
            rev = self._scene_view.revision
        if element_id:
            # Bounded refinement rule: a result outside the element's own
            # bounds does not move the element (same as the ground() lane).
            self._apply_grounding(outcome)
            with self._scene_lock:
                el2 = next((e for e in self._scene_view.elements
                            if e.id == element_id), None)
            if el2 is not None:
                data["bounds"] = {"x": el2.bounds.x, "y": el2.bounds.y,
                                  "width": el2.bounds.width,
                                  "height": el2.bounds.height}
            return CommandResult(command_id, CommandStatus.SUCCEEDED, "ok",
                                 revision=rev, duration_ms=ms, data=data)
        # Full-frame: normalized box -> screen pixels.
        cx1, cy1 = min(max(float(x1), 0.0), 1.0), min(max(float(y1), 0.0), 1.0)
        cx2, cy2 = min(max(float(x2), 0.0), 1.0), min(max(float(y2), 0.0), 1.0)
        data["x"] = int(round(cx1 * w))
        data["y"] = int(round(cy1 * h))
        data["width"] = max(1, int(round((cx2 - cx1) * w)))
        data["height"] = max(1, int(round((cy2 - cy1) * h)))
        return CommandResult(command_id, CommandStatus.SUCCEEDED, "ok",
                             revision=rev, duration_ms=ms, data=data)

    def _apply_grounding(self, outcome: GroundingOutcome) -> None:
        """Apply a grounded box as a refinement of the SAME element — the
        element keeps its id; only its bounds are refined (owner §4:
        grounding-v4 уточняет положение конкретного объекта)."""
        res = outcome.result
        if res is None or self._pipeline is None:
            return
        if outcome.request.geometry_epoch != self._geometry_epoch:
            return  # geometry moved: the refinement is stale
        tracker = self._pipeline.tracker
        tb = tracker.boxes.get(outcome.request.scene_id)
        if tb is None:
            return
        try:
            x1, y1, x2, y2 = res.box
        except Exception:
            return
        b = tb.bounds
        nx = int(round(min(max(x1, 0.0), 1.0) * b.width))
        ny = int(round(min(max(y1, 0.0), 1.0) * b.height))
        wx = min(max(x2, 0.0), 1.0) - min(max(x1, 0.0), 1.0)
        wy = min(max(y2, 0.0), 1.0) - min(max(y1, 0.0), 1.0)
        nw = max(1, min(int(round(wx * b.width)), b.width - nx))
        nh = max(1, min(int(round(wy * b.height)), b.height - ny))
        if (nx, ny, nw, nh) == (0, 0, b.width, b.height):
            return  # refinement changes nothing
        refined = Bounds(b.x + nx, b.y + ny, nw, nh)
        source_key = (b.x, b.y, b.width, b.height)
        prev = self._refinements.get(tb.scene_id)
        if prev is not None and prev[0] == refined and prev[1] == source_key:
            return  # already refined to this exact state
        # Overlay, NOT a tracker mutation: the tracker keeps raw geometry so
        # the next observation cannot clobber the refinement (and the auto
        # lane never oscillates on its own output). The scene view projects
        # it; clicks resolve against the refined bounds like before.
        self._refinements[tb.scene_id] = (refined, source_key)
        tb.revision += 1
        tracker.revision += 1
        self._emit_track_events(
            [TrackEvent("updated", tb.scene_id, refined)],
            tracker.revision, boxes=tracker.boxes)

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
        self._latest_img = img  # analysis-thread owned; OCR apply re-hashes crops
        if self._pipeline is None:
            self._pipeline = VisionPipeline(self._pipeline_cfg)
            # Initial inventory (owner §4): diff the first frame against a
            # blank baseline so the whole visible content becomes ROIs even
            # without a semantic backend. Degraded by design — geometry only.
            self._pipeline.detector.process(Frame(0, 0.0, np.zeros_like(img)))
            self._last_full_scan = time.monotonic()

        result = self._pipeline.process(Frame(0, cf.timestamp, img))
        # Bound the INTERNAL tracker storage (owner audit §4), not just the
        # projected SceneView: no unbounded accumulation of stale objects.
        tracker = self._pipeline.tracker
        pruned = tracker.enforce_cap(self.cfg.perception.max_elements)
        if pruned:
            self._stats["elements_dropped_over_cap"] += pruned
            self._ocr_meta = {sid: v for sid, v in self._ocr_meta.items()
                              if sid in tracker.boxes}
        # Periodic full re-recognition (owner audit §4): sweep every element,
        # re-dispatch changed content even when it already has a label, and
        # retry unlabeled elements.
        full_refresh = ((time.monotonic() - self._last_full_scan) * 1000
                        >= self.cfg.perception.full_refresh_ms)
        if full_refresh:
            self._last_full_scan = time.monotonic()
            self._ocr_stats["full_scans"] += 1
        self._dispatch_ocr(result, img, full_refresh=full_refresh)
        self._apply_ocr_results()

        with self._scene_lock:
            self._scene_view = self._build_scene_view(displays)
        self._emit_track_events(result.track_events, result.revision)
        if self.auto_labeler is not None and self._pipeline is not None:
            # S2: queue auto-refine for changed labeled elements (non-blocking).
            self.auto_labeler.note_scene(self._pipeline.tracker.boxes, img)
        if self.captioner is not None:
            # P2-4: queue VLM descriptions for changed cells. The crop is
            # encoded HERE (analysis thread owns the frame); the worker only
            # sees owned jpeg bytes (non-blocking contract, like auto_label).
            cell_events = [e for e in result.events
                           if e.get("event") == "cell_changed"]
            if cell_events:
                self.captioner.note_cells(cell_events,
                                          self._make_cell_crop_fn(img))
        if self._refinements and self._pipeline is not None:
            # Drop overlays for elements the tracker no longer knows.
            alive = self._pipeline.tracker.boxes
            for sid in [k for k in self._refinements if k not in alive]:
                del self._refinements[sid]

    def _make_cell_crop_fn(self, img):
        """Build the crop callback for the caption lane (P2-4).

        Bounds come from cell events as dicts {x, y, width, height} in
        physical pixels. The crop is encoded to JPEG on the analysis
        thread (it owns the frame) so the caption worker only handles
        owned bytes. Bad bounds or encode failure -> None (skip, honest).
        """
        h_img, w_img = img.shape[:2]

        def crop(bounds: dict):
            try:
                x = max(0, int(bounds.get("x", 0)))
                y = max(0, int(bounds.get("y", 0)))
                w = min(int(bounds.get("width", 0)), w_img - x)
                h = min(int(bounds.get("height", 0)), h_img - y)
            except (TypeError, ValueError):
                return None
            if w < 8 or h < 8:  # too small to describe meaningfully
                return None
            crop_img = img[y:y + h, x:x + w]
            if crop_img.size == 0:
                return None
            try:
                import cv2
                ok, buf = cv2.imencode(".jpg", crop_img)
                return buf.tobytes() if ok else None
            except Exception:  # noqa: BLE001 - cv2 missing -> skip lane
                return None

        return crop

    def _build_scene_view(self, displays) -> SceneView:
        tracker = self._pipeline.tracker if self._pipeline else None
        if tracker is None:
            return SceneView(revision=0, geometry_epoch=self._geometry_epoch,
                             elements=(), displays=displays)
        # The cap is enforced on the INTERNAL tracker storage in
        # _process_frame (enforce_cap); the view is a faithful projection.
        boxes = tracker.boxes
        display_id = displays[0].id if len(displays) == 1 else None
        elements = tuple(
            Element(
                id=tb.scene_id,
                role="ui_element",
                label=tb.label or "",
                bounds=self._overlay_bounds(tb),
                display_id=display_id,
                confidence=tb.confidence,
                source="ocr" if tb.source in ("ocr", "accessibility") else "vision",
                uncertain=tb.uncertain,
            )
            for tb in boxes.values()
        )
        return SceneView(revision=tracker.revision, geometry_epoch=self._geometry_epoch,
                         elements=elements, displays=tuple(displays))

    def _overlay_bounds(self, tb):
        """Project the grounding refinement overlay for one element.

        The overlay stays valid only while the element is still where it
        was refined (IoU with the refinement source >= 0.3). A moved or
        resized element drops the overlay and the auto lane re-refines it.
        """
        ref = self._refinements.get(tb.scene_id)
        if ref is None:
            return tb.bounds
        refined, source_key = ref
        sx, sy, sw, sh = source_key
        if iou(tb.bounds, Bounds(sx, sy, sw, sh)) < 0.3:
            return tb.bounds  # element moved: refinement is stale
        return refined

    def _scene_view_provider(self) -> SceneView:
        with self._scene_lock:
            return self._scene_view

    def _scene_revision(self) -> int:
        with self._scene_lock:
            return self._scene_view.revision

    # -- async OCR (workers.py) -------------------------------------------------

    def _dispatch_ocr(self, result, img: np.ndarray,
                      *, full_refresh: bool = False) -> None:
        if self._ocr_queue is None or self._loop is None or self._pipeline is None:
            return
        tracker = self._pipeline.tracker
        els = {e.scene_id: e for e in result.elements}
        if full_refresh:
            # Sweep EVERY element, oldest recognition first (owner audit §4):
            # stationary elements with no events still get re-checked.
            cands = [(tb.scene_id, tb.bounds, tb.label) for tb in sorted(
                tracker.boxes.values(),
                key=lambda tb: self._ocr_meta.get(tb.scene_id, ("", 0.0))[1])]
        else:
            cands = [(te.scene_id, te.bounds, els[te.scene_id].label)
                     for te in result.track_events
                     if te.kind in ("added", "kept", "updated")
                     and te.scene_id in els]
        if not full_refresh:
            cands.sort(key=lambda c: -(c[1].width * c[1].height))
        dispatched = 0
        for scene_id, b, label in cands:
            if dispatched >= self.cfg.ocr.max_rois:
                break
            crop = img[max(0, b.y):b.y + b.height, max(0, b.x):b.x + b.width]
            if crop.size == 0:
                continue
            content_hash = hashlib.sha256(np.ascontiguousarray(crop).tobytes()).hexdigest()[:16]
            meta = self._ocr_meta.get(scene_id)
            # Unchanged content is already recognized — skip, EXCEPT on a
            # full refresh where an unlabeled element gets one retry (a
            # failed recognition is "unknown", never permanent silence).
            if meta is not None and meta[0] == content_hash and (
                    label is not None or not full_refresh):
                continue
            inflight_key = f"{scene_id}:{content_hash}"
            if inflight_key in self._ocr_inflight:
                continue  # already in flight with the same content
            self._ocr_inflight.add(inflight_key)
            self._ocr_meta[scene_id] = (content_hash, time.monotonic())
            job = OcrJob(
                job_id=f"ocr-{result.frame_id}-{scene_id}-{self._geometry_epoch}",
                frame_id=result.frame_id,
                geometry_epoch=self._geometry_epoch,
                scene_revision=tracker.revision,
                content_hash=content_hash,
                region=(b.x, b.y, b.width, b.height),
                image=np.ascontiguousarray(crop).copy(),  # owned buffer, never shared
                scene_id=scene_id,
            )
            try:
                self._loop.call_soon_threadsafe(self._ocr_put, job)
                dispatched += 1
            except RuntimeError:
                self._ocr_inflight.discard(inflight_key)
                break  # loop shutting down

    def _ocr_put(self, job: OcrJob) -> None:
        """Enqueue on the loop thread; when the bounded queue overflows and
        drops a job, its in-flight record is cleaned immediately (owner
        audit §4) — no phantom bookkeeping for discarded work."""
        dropped = self._ocr_queue.put(job)
        if isinstance(dropped, OcrJob):
            self._ocr_inflight.discard(f"{dropped.scene_id}:{dropped.content_hash}")
            self._ocr_stats["queue_dropped"] += 1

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
            # Region content freshness (owner audit §4): the pixels inside
            # the region may have changed while the job was in flight even
            # though its geometry did not — re-hash and compare.
            if self._latest_img is not None:
                x, y, w, h = job.region
                cur = self._latest_img[max(0, y):y + h, max(0, x):x + w]
                cur_hash = (hashlib.sha256(np.ascontiguousarray(cur).tobytes())
                            .hexdigest()[:16]) if cur.size else ""
                if cur_hash != job.content_hash:
                    self._ocr_stats["stale_dropped"] += 1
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
        # Bounded bookkeeping: drop records for elements that are gone.
        alive = set(tracker.boxes)
        if self._ocr_inflight:
            self._ocr_inflight = {k for k in self._ocr_inflight
                                  if k.rsplit(":", 1)[0] in alive}
        if self._ocr_meta:
            self._ocr_meta = {sid: v for sid, v in self._ocr_meta.items()
                              if sid in alive}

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
                scene_id=te.scene_id,
                bounds=te.bounds.to_dict(),
                element=el_dict,
            ))

    def _emit(self, event_type: EventType, revision: int, data: dict) -> None:
        # Flat payload: Event.make() nests any non-reserved kwarg, so a
        # `data=` kwarg would bury the payload one level deeper.
        self._buffer.push(Event.make(event_type, revision,
                                     source=self.device_id, **data))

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
            "input_stop_latency_ms": self._stats["input_stop_latency_ms"],
            "grounding": (self.grounding.stats_snapshot()
                          if self.grounding is not None else None),
            "auto_label": (self.auto_labeler.stats_snapshot()
                           if self.auto_labeler is not None else None),
            "audio": (self.audio.stats_snapshot()
                      if getattr(self, "audio", None) is not None else None),
            "caption": (self.captioner.stats_snapshot()
                        if getattr(self, "captioner", None) is not None else None),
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