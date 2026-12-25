"""Regression tests for the 17.12.2026 owner audit of the Host Runtime.

One test class per audit item:
  §1 command cancellation & absolute deadlines
  §2 emergency stop (split phases, no self-join)
  §3 target-related verification (no revision-bump-as-success)
  §4 visual memory (re-recognition, internal cap, in-flight cleanup)
  §5 grounding-v4 lane (lazy, single-active, stale-drop, lightweight)
"""
import hashlib
import threading
import time
import unittest
from types import SimpleNamespace

import numpy as np

from threemonkey.host.commands import MotorExecutor
from threemonkey.host.config import HostConfig
from threemonkey.host.grounding import GroundingRequest, GroundingService
from threemonkey.host.mocks import FakeIndicator, MockCapture, MockMotor
from threemonkey.host.policy import ControlPolicy, SceneView, TargetResolver
from threemonkey.host.runtime import HostRuntime
from threemonkey.perception.tracker import Observation, SceneTracker, TrackConfig, TrackEvent
from threemonkey.perception.workers import CoalescingQueue, OcrJob
from threemonkey.protocol.commands import (Command, CommandStatus, CommandTarget,
                                           Operation, VerifySpec)
from threemonkey.protocol.events import Event, EventType
from threemonkey.protocol.state import Bounds, Display, Element


def frame(w=640, h=360, rect=(100, 100, 120, 40)):
    img = np.zeros((h, w, 3), dtype=np.uint8)
    x, y, rw, rh = rect
    img[y:y + rh, x:x + rw] = (200, 200, 200)
    return img


def wait_for(predicate, timeout=5.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


def _display():
    return Display(id="d0", width=320, height=240, scale=1.0, origin_x=0, origin_y=0)


def _element(eid="el1", label="Save", x=10, y=10, w=40, h=20):
    return Element(id=eid, role="ui_element", label=label,
                   bounds=Bounds(x, y, w, h), display_id="d0", confidence=0.9)


class _Scene:
    """Mutable scene source shared by the resolver and verification."""

    def __init__(self, elements=(), revision=0):
        self.revision = revision
        self.elements = list(elements)

    def view(self):
        return SceneView(revision=self.revision, geometry_epoch=1,
                         elements=tuple(self.elements), displays=(_display(),))


class _Events:
    def __init__(self):
        self.events = []

    def push(self, event):
        self.events.append(event)

    def since(self, seq):
        return self.events[seq:]


def _executor(scene, backend=None, events=None, verify_ms=150, **kw):
    policy = ControlPolicy(lease_seconds=60.0, indicator=FakeIndicator())
    policy.acquire("test")
    ex = MotorExecutor(
        backend if backend is not None else MockMotor(),
        policy, TargetResolver(scene.view), lambda: scene.revision,
        verification_timeout_ms=verify_ms,
        scene_provider=scene.view,
        events_since=events.since if events is not None else None,
        **kw,
    )
    return ex


def _click_cmd(scene, eid="el1", **kw):
    return Command(operation=Operation.CLICK,
                   target=CommandTarget(revision=scene.revision, element_id=eid), **kw)


# --------------------------------------------------------------------------- §1

class CommandCancellationTests(unittest.TestCase):
    """Owner audit §1: absolute deadline + cancellation token; a command
    whose caller gave up must never execute later from the queue."""

    def test_queued_command_with_passed_deadline_never_executes(self):
        scene = _Scene([_element()])
        motor = MockMotor()
        gate = threading.Event()
        original_click = motor.click

        def slow_click(*a, **k):
            gate.wait(3.0)
            original_click(*a, **k)

        motor.click = slow_click
        ex = _executor(scene, backend=motor)
        ex.start()
        self.addCleanup(ex.shutdown)
        t1 = threading.Thread(target=ex.submit, args=(_click_cmd(scene),), daemon=True)
        t1.start()
        self.assertTrue(wait_for(lambda: len(ex._inflight) >= 1, 2.0),
                        "first command should be in flight")
        # Second command queues behind the blocked worker; its deadline
        # passes while the caller waits.
        r2 = ex.submit(Command(operation=Operation.CLICK,
                               target=CommandTarget(revision=scene.revision, element_id="el1"),
                               deadline_ms=80))
        self.assertIs(r2.status, CommandStatus.CANCELLED)
        self.assertIn("deadline_exceeded", r2.reason)
        gate.set()
        t1.join(3.0)
        time.sleep(0.2)  # let the worker drain the cancelled command
        clicks = [c for c in motor.calls if c[0] == "click"]
        self.assertEqual(len(clicks), 1,
                         "a deadline-exceeded command must not run from the queue")

    def test_external_cancel_token_stops_queued_command(self):
        scene = _Scene([_element()])
        motor = MockMotor()
        gate = threading.Event()
        original_click = motor.click

        def slow_click(*a, **k):
            gate.wait(3.0)
            original_click(*a, **k)

        motor.click = slow_click
        ex = _executor(scene, backend=motor)
        ex.start()
        self.addCleanup(ex.shutdown)
        t1 = threading.Thread(target=ex.submit, args=(_click_cmd(scene),), daemon=True)
        t1.start()
        self.assertTrue(wait_for(lambda: len(ex._inflight) >= 1, 2.0))
        token = threading.Event()
        result = []
        t2 = threading.Thread(
            target=lambda: result.append(ex.submit(
                Command(operation=Operation.CLICK,
                        target=CommandTarget(revision=scene.revision, element_id="el1"),
                        deadline_ms=5000),
                cancel_token=token)),
            daemon=True)
        t2.start()
        time.sleep(0.1)
        token.set()
        gate.set()
        t1.join(3.0)
        t2.join(3.0)
        self.assertTrue(result)
        self.assertIs(result[0].status, CommandStatus.CANCELLED)
        clicks = [c for c in motor.calls if c[0] == "click"]
        self.assertEqual(len(clicks), 1)

    def test_emergency_stop_releases_and_cancels_queued(self):
        scene = _Scene([_element()])
        motor = MockMotor()
        gate = threading.Event()
        original_click = motor.click

        def slow_click(*a, **k):
            gate.wait(3.0)
            original_click(*a, **k)

        motor.click = slow_click
        ex = _executor(scene, backend=motor)
        ex.start()
        self.addCleanup(ex.shutdown)
        t1 = threading.Thread(target=ex.submit, args=(_click_cmd(scene),), daemon=True)
        t1.start()
        self.assertTrue(wait_for(lambda: len(ex._inflight) >= 1, 2.0))
        result = []
        t2 = threading.Thread(
            target=lambda: result.append(ex.submit(Command(
                operation=Operation.CLICK,
                target=CommandTarget(revision=scene.revision, element_id="el1"),
                deadline_ms=5000))),
            daemon=True)
        t2.start()
        time.sleep(0.1)
        latency = ex.emergency_stop("test")
        self.assertLess(latency, 200.0, "input halt must stay under 200 ms")
        gate.set()
        t1.join(3.0)
        t2.join(3.0)
        self.assertTrue(result)
        self.assertIs(result[0].status, CommandStatus.CANCELLED)
        self.assertGreaterEqual(motor.release_all_count, 1,
                                "held input must be released on emergency stop")
        # After the stop, new commands are refused outright.
        r3 = ex.submit(_click_cmd(scene))
        self.assertIs(r3.status, CommandStatus.FAILED)
        self.assertIn("host_stopped", r3.reason)


# --------------------------------------------------------------------------- §2

class EmergencyStopTests(unittest.TestCase):
    """Owner audit §2: stop() must never join the current thread; the STOP
    operation executed on the worker thread must succeed, not deadlock."""

    def test_stop_command_on_worker_thread_succeeds(self):
        scene = _Scene([_element()])
        ex = _executor(scene)
        ex.start()
        self.addCleanup(ex.shutdown)
        r = ex.submit(Command(operation=Operation.STOP, arguments={"reason": "test"}))
        self.assertIs(r.status, CommandStatus.SUCCEEDED,
                      "STOP from the worker thread used to self-join and fail")
        self.assertTrue(ex.stopped)

    def test_emergency_stop_from_worker_context_does_not_deadlock(self):
        scene = _Scene([_element()])
        ex = _executor(scene)
        done = threading.Event()

        class SelfStoppingMotor(MockMotor):
            def __init__(self, executor):
                super().__init__()
                self._ex = executor

            def click(self, *a, **k):
                super().click(*a, **k)
                # Called on the worker thread: emergency_stop() must not
                # join the current thread from here.
                self._ex.emergency_stop("from_worker")
                done.set()

        ex._backend = SelfStoppingMotor(ex)
        ex.start()
        self.addCleanup(ex.shutdown)
        t = threading.Thread(target=ex.submit, args=(_click_cmd(scene),), daemon=True)
        t.start()
        self.assertTrue(done.wait(3.0), "worker must not deadlock in emergency_stop")
        t.join(3.0)
        self.assertTrue(ex.stopped)

    def test_runtime_stop_input_is_bounded_and_recorded(self):
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        runtime = HostRuntime(cfg, capture=MockCapture([frame()]), motor=MockMotor())
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        latency = runtime.stop_input("test")
        self.assertLess(latency, 200.0)
        self.assertEqual(runtime.stats()["input_stop_latency_ms"], latency)
        # Input stopped but the runtime is not torn down yet (two phases).
        self.assertTrue(wait_for(lambda: runtime.status is not None, 0.1))


# --------------------------------------------------------------------------- §3

class VerificationTests(unittest.TestCase):
    """Owner audit §3: a revision bump alone is never success; confirmation
    must be target-related."""

    def test_unrelated_revision_change_is_not_success(self):
        scene = _Scene([_element()])
        ex = _executor(scene, events=_Events())
        ex.start()
        self.addCleanup(ex.shutdown)
        scene.revision += 5  # something changed somewhere — irrelevant
        r = ex.submit(_click_cmd(scene))
        self.assertIs(r.status, CommandStatus.UNKNOWN)
        self.assertTrue(r.verification["injected"])
        self.assertFalse(r.verification["observed"])
        self.assertIn("no_observed_effect", r.verification["detail"])

    def test_target_related_event_succeeds(self):
        scene = _Scene([_element()])
        events = _Events()

        class AnnouncingMotor(MockMotor):
            def click(self, *a, **k):
                super().click(*a, **k)
                scene.revision += 1
                events.push(Event.make(
                    EventType.ELEMENT_CHANGED, scene.revision, source="t",
                    scene_id="el1",
                    bounds={"x": 10, "y": 10, "width": 40, "height": 20}))

        ex = _executor(scene, backend=AnnouncingMotor(), events=events)
        ex.start()
        self.addCleanup(ex.shutdown)
        r = ex.submit(_click_cmd(scene))
        self.assertIs(r.status, CommandStatus.SUCCEEDED)
        self.assertEqual(r.verification["condition"], "target_related")

    def test_expected_text_condition(self):
        scene = _Scene([_element(label="Save")])
        ex = _executor(scene)
        ex.start()
        self.addCleanup(ex.shutdown)
        r = ex.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=scene.revision, element_id="el1"),
            arguments={"expected_text": "sav"},
            verify=VerifySpec(condition="expected_text")))
        self.assertIs(r.status, CommandStatus.SUCCEEDED)
        self.assertEqual(r.verification["condition"], "expected_text")

    def test_target_disappeared_condition(self):
        scene = _Scene([_element()])

        class ClosingMotor(MockMotor):
            def click(self, *a, **k):
                super().click(*a, **k)
                scene.elements = []       # the click closed the window
                scene.revision += 1

        ex = _executor(scene, backend=ClosingMotor(),
                       verify_ms=600)
        ex.start()
        self.addCleanup(ex.shutdown)
        r = ex.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=scene.revision, element_id="el1"),
            verify=VerifySpec(condition="target_disappeared")))
        self.assertIs(r.status, CommandStatus.SUCCEEDED)
        self.assertEqual(r.verification["condition"], "target_disappeared")

    def test_unverifiable_conditions_return_unknown(self):
        for cond in ("window_changed", "focus_changed"):
            with self.subTest(cond=cond):
                scene = _Scene([_element()])
                ex = _executor(scene, verify_ms=80)
                ex.start()
                r = ex.submit(Command(
                    operation=Operation.CLICK,
                    target=CommandTarget(revision=scene.revision, element_id="el1"),
                    verify=VerifySpec(condition=cond)))
                ex.shutdown()
                self.assertIs(r.status, CommandStatus.UNKNOWN)
                self.assertTrue(r.verification["detail"].startswith("unverifiable:"))

    def test_cursor_reached_condition(self):
        scene = _Scene([_element(x=100, y=50, w=40, h=20)])

        class CursorMotor(MockMotor):
            def cursor_position(self, display_id):
                return (120, 60)  # the element centre

        ex = _executor(scene, backend=CursorMotor())
        ex.start()
        self.addCleanup(ex.shutdown)
        r = ex.submit(Command(
            operation=Operation.MOVE,
            target=CommandTarget(revision=scene.revision, element_id="el1"),
            verify=VerifySpec(condition="cursor_reached")))
        self.assertIs(r.status, CommandStatus.SUCCEEDED)

        # No cursor telemetry -> UNKNOWN, never a fabricated success.
        ex2 = _executor(scene, verify_ms=80)
        ex2.start()
        r2 = ex2.submit(Command(
            operation=Operation.MOVE,
            target=CommandTarget(revision=scene.revision, element_id="el1"),
            verify=VerifySpec(condition="cursor_reached")))
        ex2.shutdown()
        self.assertIs(r2.status, CommandStatus.UNKNOWN)


# --------------------------------------------------------------------------- §4

class VisualMemoryTests(unittest.TestCase):
    """Owner audit §4: re-recognition of changed text, internal tracker cap,
    in-flight cleanup on queue drops, content-hash freshness."""

    def test_tracker_enforce_cap_prunes_internal_storage(self):
        tracker = SceneTracker(TrackConfig())
        obs = []
        for i in range(10):
            obs.append(Observation(bounds=Bounds(i * 50, 0, 40, 20),
                                   label=f"b{i}", confidence=0.9, source="test"))
            tracker.update(list(obs), now=time.time() + i * 0.01)
        self.assertEqual(len(tracker.boxes), 10)
        dropped = tracker.enforce_cap(6)
        self.assertEqual(dropped, 4)
        self.assertEqual(len(tracker.boxes), 6)
        self.assertEqual(tracker.enforce_cap(0), 0)   # no-op guard
        self.assertEqual(tracker.enforce_cap(100), 0)  # under cap

    def test_queue_drop_clears_inflight_record(self):
        runtime = HostRuntime(HostConfig())
        runtime._ocr_queue = CoalescingQueue(capacity=1)
        runtime._ocr_inflight = {"s1:h1", "s2:h2"}
        runtime._ocr_stats = {"count": 0, "failed": 0, "stale_dropped": 0,
                              "last_ms": None, "queue_dropped": 0, "full_scans": 0}
        job1 = OcrJob(job_id="j1", frame_id="f1", geometry_epoch=1, scene_revision=0,
                      content_hash="h1", region=(0, 0, 10, 10), image=None, scene_id="s1")
        job2 = OcrJob(job_id="j2", frame_id="f1", geometry_epoch=1, scene_revision=0,
                      content_hash="h2", region=(0, 0, 10, 10), image=None, scene_id="s2")
        runtime._ocr_put(job1)
        runtime._ocr_put(job2)  # overflows: drops job1
        self.assertEqual(runtime._ocr_stats["queue_dropped"], 1)
        self.assertNotIn("s1:h1", runtime._ocr_inflight)
        self.assertIn("s2:h2", runtime._ocr_inflight)

    def _runtime_with_tracker(self, label=None):
        runtime = HostRuntime(HostConfig())
        tracker = SceneTracker(TrackConfig())
        tracker.update([Observation(bounds=Bounds(5, 5, 20, 20), label=label,
                                    confidence=0.9, source="test")], now=time.time())
        runtime._pipeline = SimpleNamespace(tracker=tracker)
        runtime._ocr_stats = {"count": 0, "failed": 0, "stale_dropped": 0,
                              "last_ms": None, "queue_dropped": 0, "full_scans": 0}
        runtime._ocr_inflight = set()
        runtime._ocr_meta = {}
        import queue as _q
        runtime._ocr_results = _q.Queue()
        return runtime, tracker

    def test_apply_drops_result_when_region_content_changed(self):
        runtime, tracker = self._runtime_with_tracker(label=None)
        tb = next(iter(tracker.boxes.values()))
        runtime._latest_img = np.full((100, 100, 3), 9, np.uint8)  # changed pixels
        job = OcrJob(job_id="j", frame_id="f", geometry_epoch=1, scene_revision=0,
                     content_hash="stalehash", region=(5, 5, 20, 20),
                     image=None, scene_id=tb.scene_id)
        runtime._ocr_results.put((job, [SimpleNamespace(text="hi", score=0.9)]))
        runtime._apply_ocr_results()
        self.assertEqual(runtime._ocr_stats["stale_dropped"], 1)
        self.assertIsNone(tracker.boxes[tb.scene_id].label,
                          "stale OCR result must not label the element")

    def test_apply_labels_when_content_still_matches(self):
        runtime, tracker = self._runtime_with_tracker(label=None)
        tb = next(iter(tracker.boxes.values()))
        img = np.zeros((100, 100, 3), dtype=np.uint8)
        runtime._latest_img = img
        crop = np.ascontiguousarray(img[5:25, 5:25])
        content_hash = hashlib.sha256(crop.tobytes()).hexdigest()[:16]
        job = OcrJob(job_id="j", frame_id="f", geometry_epoch=1, scene_revision=0,
                     content_hash=content_hash, region=(5, 5, 20, 20),
                     image=None, scene_id=tb.scene_id)
        runtime._ocr_inflight.add(f"{tb.scene_id}:{content_hash}")
        runtime._ocr_results.put((job, [SimpleNamespace(text="hi", score=0.9)]))
        runtime._apply_ocr_results()
        self.assertEqual(runtime._ocr_stats["stale_dropped"], 0)
        self.assertEqual(tracker.boxes[tb.scene_id].label, "hi")
        self.assertEqual(runtime._ocr_inflight, set(),
                         "in-flight record cleared after apply")

    def test_changed_text_is_re_dispatched_even_when_labeled(self):
        runtime, tracker = self._runtime_with_tracker(label="old")
        tb = next(iter(tracker.boxes.values()))
        runtime._ocr_queue = CoalescingQueue(capacity=2)
        dispatched = []
        runtime._loop = SimpleNamespace(
            call_soon_threadsafe=lambda fn, arg: dispatched.append(arg))
        runtime._pipeline = SimpleNamespace(tracker=tracker)
        img1 = np.zeros((100, 100, 3), dtype=np.uint8)
        img2 = np.full((100, 100, 3), 7, dtype=np.uint8)  # same region, new content
        result = SimpleNamespace(
            frame_id="f1",
            elements=[SimpleNamespace(scene_id=tb.scene_id, label="old")],
            track_events=[TrackEvent("updated", tb.scene_id, tb.bounds)])
        runtime._dispatch_ocr(result, img1)
        self.assertEqual(len(dispatched), 1)
        runtime._dispatch_ocr(result, img1)   # unchanged content -> skip
        self.assertEqual(len(dispatched), 1)
        runtime._dispatch_ocr(result, img2)   # changed content -> re-dispatch
        self.assertEqual(len(dispatched), 2,
                         "changed text must be re-recognized even when labeled")

    def test_full_refresh_sweeps_labeled_and_unlabeled(self):
        runtime, tracker = self._runtime_with_tracker(label=None)
        tb = next(iter(tracker.boxes.values()))
        runtime._ocr_queue = CoalescingQueue(capacity=2)
        dispatched = []
        runtime._loop = SimpleNamespace(
            call_soon_threadsafe=lambda fn, arg: dispatched.append(arg))
        runtime._pipeline = SimpleNamespace(tracker=tracker)
        img = np.zeros((100, 100, 3), dtype=np.uint8)
        result = SimpleNamespace(frame_id="f1", elements=[], track_events=[])
        # full refresh with NO track events: the unlabeled element is still
        # swept (initial + periodic full recognition).
        runtime._dispatch_ocr(result, img, full_refresh=True)
        self.assertEqual(len(dispatched), 1)
        # same content + now labeled (simulating a completed recognition):
        # the full refresh must not re-dispatch unchanged labeled content.
        runtime._ocr_inflight.clear()
        tracker.boxes[tb.scene_id].label = "done"
        runtime._dispatch_ocr(result, img, full_refresh=True)
        self.assertEqual(len(dispatched), 1)

    def test_stale_records_do_not_accumulate(self):
        runtime, tracker = self._runtime_with_tracker(label=None)
        tb = next(iter(tracker.boxes.values()))
        runtime._ocr_inflight = {f"ghost:{'0' * 16}", f"{tb.scene_id}:x"}
        runtime._ocr_meta = {"ghost": ("0" * 16, 0.0), tb.scene_id: ("x", 0.0)}
        # No results queued: the apply pass still prunes bookkeeping for
        # elements that no longer exist (no unbounded accumulation).
        runtime._apply_ocr_results()
        self.assertNotIn(f"ghost:{'0' * 16}", runtime._ocr_inflight)
        self.assertNotIn("ghost", runtime._ocr_meta)
        self.assertIn(f"{tb.scene_id}:x", runtime._ocr_inflight)  # live element kept


# --------------------------------------------------------------------------- §5

class GroundingLaneTests(unittest.TestCase):
    """Owner audit §5: lazy single-active grounding lane with lightweight
    degradation and stale-result dropping."""

    def test_lightweight_mode_without_backend(self):
        svc = GroundingService(None, enabled=True)
        self.assertTrue(svc.lightweight)
        out = svc.submit(GroundingRequest("r1", "s1", "button", b"", 1), timeout=0.5)
        self.assertEqual(out.error, "lightweight_mode")
        self.assertIsNone(out.result)
        self.assertEqual(svc.stats["unavailable"], 1)

    def test_single_active_task_and_supersede_marks_stale(self):
        gate = threading.Event()

        class SlowBackend:
            def __init__(self):
                self.calls = 0

            def ground(self, jpeg, instruction):
                self.calls += 1
                gate.wait(3.0)
                return SimpleNamespace(box=(0.1, 0.1, 0.5, 0.5), text="ok", ms=1.0)

        backend = SlowBackend()
        svc = GroundingService(backend, enabled=True, current_epoch=lambda: 1,
                               rss_reader=lambda: 100.0)
        svc.start()
        self.addCleanup(svc.stop)
        out1 = []
        t1 = threading.Thread(
            target=lambda: out1.append(svc.submit(
                GroundingRequest("r1", "s1", "i", b"", 1), timeout=5.0)), daemon=True)
        t1.start()
        self.assertTrue(wait_for(lambda: backend.calls == 1, 2.0))
        out2 = []
        t2 = threading.Thread(
            target=lambda: out2.append(svc.submit(
                GroundingRequest("r2", "s1", "i", b"", 1), timeout=5.0)), daemon=True)
        t2.start()
        gate.set()
        t1.join(4.0)
        t2.join(4.0)
        self.assertTrue(out1 and out2)
        self.assertTrue(out1[0].stale, "superseded request must be dropped as stale")
        self.assertFalse(out2[0].stale)
        self.assertIsNotNone(out2[0].result)
        self.assertGreaterEqual(out2[0].ms, 0.0)
        self.assertEqual(out2[0].ram_mb, 100.0)

    def test_backend_failure_degrades_permanently(self):
        class BoomBackend:
            def ground(self, jpeg, instruction):
                raise RuntimeError("model missing")

        svc = GroundingService(BoomBackend(), enabled=True)
        svc.start()
        self.addCleanup(svc.stop)
        out = svc.submit(GroundingRequest("r1", "s1", "i", b"", 1), timeout=2.0)
        self.assertTrue(out.error.startswith("backend_failed"))
        self.assertTrue(svc.lightweight, "failure must degrade to lightweight mode")
        out2 = svc.submit(GroundingRequest("r2", "s1", "i", b"", 1), timeout=0.5)
        self.assertEqual(out2.error, "lightweight_mode",
                         "no retry storm after degradation")

    def test_epoch_mismatch_drops_result(self):
        epoch = [2]

        class FastBackend:
            def ground(self, jpeg, instruction):
                return SimpleNamespace(box=(0.0, 0.0, 1.0, 1.0), text="", ms=0.5)

        svc = GroundingService(FastBackend(), enabled=True,
                               current_epoch=lambda: epoch[0])
        svc.start()
        self.addCleanup(svc.stop)
        out = svc.submit(GroundingRequest("r1", "s1", "i", b"", 1), timeout=2.0)
        # request was created for epoch 1 but the scene is at epoch 2
        self.assertTrue(out.stale or out.error,
                        "results for a moved geometry epoch must not be applied")

    def test_runtime_ground_returns_none_in_lightweight_mode(self):
        runtime = HostRuntime(HostConfig(), capture=MockCapture([frame()]))
        self.addCleanup(runtime.stop)
        self.assertIsNone(runtime.ground("el1", "button"))

    def test_runtime_ground_refines_element_bounds(self):
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0

        class FastBackend:
            def ground(self, jpeg, instruction):
                return SimpleNamespace(box=(0.0, 0.0, 1.0, 0.5), text="", ms=0.5)

        runtime = HostRuntime(
            cfg, capture=MockCapture([frame()]),
            grounding=GroundingService(FastBackend(), enabled=True))
        # current_epoch must track the runtime's geometry epoch
        runtime.grounding._current_epoch = lambda: runtime.stats()["geometry_epoch"]
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        el = runtime.snapshot().elements[0]
        out = runtime.ground(el.id, "top half")
        self.assertIsNotNone(out, "grounding must work when a backend is present")
        self.assertFalse(out.stale)
        # The scene view is rebuilt by the analysis loop — wait for it.
        self.assertTrue(wait_for(
            lambda: any(e.id == el.id and e.bounds.height < el.bounds.height
                        for e in runtime.snapshot().elements), 2.0),
            "grounded refinement must reach the scene view")
        refined = next(e for e in runtime.snapshot().elements if e.id == el.id)
        self.assertEqual(refined.id, el.id, "refinement keeps the element id")
        self.assertLess(refined.bounds.height, el.bounds.height,
                        "grounded box (0,0,1,0.5) must shrink the element")
        self.assertEqual(refined.bounds.y, el.bounds.y)
        stats = runtime.stats()
        self.assertIsNotNone(stats["grounding"])
        self.assertIn("completed", stats["grounding"])

    def test_ground_command_full_frame_box(self):
        """GROUND without element_id: full-frame grounding, box in pixels."""
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0

        class FastBackend:
            def ground(self, jpeg, instruction):
                return SimpleNamespace(box=(0.25, 0.5, 0.75, 1.0), text="", ms=0.5)

        runtime = HostRuntime(
            cfg, capture=MockCapture([frame()]),
            grounding=GroundingService(FastBackend(), enabled=True))
        runtime.grounding._current_epoch = lambda: runtime.stats()["geometry_epoch"]
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        res = runtime.submit(
            Command(operation=Operation.GROUND,
                    arguments={"instruction": "bottom half"}), "cmd-g1")
        self.assertIs(res.status, CommandStatus.SUCCEEDED)
        self.assertTrue(res.data["found"])
        # 640x360 frame: (0.25,0.5)-(0.75,1.0) -> (160,180) 320x180
        self.assertEqual((res.data["x"], res.data["y"]), (160, 180))
        self.assertEqual((res.data["width"], res.data["height"]), (320, 180))

    def test_ground_command_lightweight_honest_failure(self):
        """No grounding lane: GROUND fails honestly, never fabricates a box."""
        runtime = HostRuntime(HostConfig(), capture=MockCapture([frame()]))
        self.addCleanup(runtime.stop)
        res = runtime.submit(
            Command(operation=Operation.GROUND,
                    arguments={"instruction": "button"}), "cmd-g2")
        self.assertIs(res.status, CommandStatus.FAILED)
        self.assertEqual(res.reason, "lightweight_mode")

    def test_ground_command_requires_instruction(self):
        runtime = HostRuntime(HostConfig(), capture=MockCapture([frame()]))
        self.addCleanup(runtime.stop)
        res = runtime.submit(
            Command(operation=Operation.GROUND, arguments={}), "cmd-g3")
        self.assertIs(res.status, CommandStatus.FAILED)
        self.assertEqual(res.reason, "instruction_required")


if __name__ == "__main__":
    unittest.main()