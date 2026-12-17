"""P0-2 host runtime tests: live state + events over mocked capture/motor
(MASTER_SPEC_v2 §0: no GUI -> test mocks, keep the hardware gate open)."""
import threading
import time
import unittest

import numpy as np

from threemonkey.host.config import HostConfig
from threemonkey.host.mocks import FakeIndicator, MockCapture, MockMotor, StubOcrBackend
from threemonkey.host.policy import HostStatus
from threemonkey.host.runtime import HostRuntime
from threemonkey.protocol.commands import Command, CommandStatus, CommandTarget, Operation
from threemonkey.protocol.events import EventType
from threemonkey.perception.ocr import TextBlock
from threemonkey.protocol.state import Bounds, Display


def frame(w=640, h=360, rect=(100, 100, 120, 40), rect2=None):
    """BGR frame: black background with bright rectangles (change ROIs)."""
    img = np.zeros((h, w, 3), dtype=np.uint8)
    x, y, rw, rh = rect
    img[y:y + rh, x:x + rw] = (200, 200, 200)
    if rect2:
        x2, y2, rw2, rh2 = rect2
        img[y2:y2 + rh2, x2:x2 + rw2] = (180, 180, 180)
    return img


def wait_for(predicate, timeout=6.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class RuntimeBasicsTests(unittest.TestCase):
    def _runtime(self, **kwargs):
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        runtime = HostRuntime(cfg, **kwargs)
        self.addCleanup(runtime.stop)
        return runtime

    def test_start_without_capture_is_refused(self):
        runtime = HostRuntime()
        with self.assertRaises(Exception):
            runtime.start()

    def test_state_and_events_build_from_frames(self):
        capture = MockCapture([frame(), frame()])
        runtime = self._runtime(capture=capture)
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements),
                        "no elements built from mocked frames")
        snap = runtime.snapshot()
        self.assertGreaterEqual(snap.revision, 1)
        self.assertEqual(snap.active_window, None)  # never fabricated
        for el in snap.elements:
            self.assertEqual(el.role, "ui_element")
            self.assertGreaterEqual(el.confidence, 0.0)
        events = runtime.events_since(0)
        kinds = {e.event for e in events["events"]}
        self.assertIn(EventType.ELEMENT_ADDED, kinds)
        self.assertEqual(runtime.status, HostStatus.OBSERVING)

    def test_stationary_scene_is_stable(self):
        # identical frames: elements persist, no event spam, revision stable
        capture = MockCapture([frame()])
        runtime = self._runtime(capture=capture)
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        snap1 = runtime.snapshot()
        time.sleep(1.0)
        snap2 = runtime.snapshot()
        self.assertEqual([e.id for e in snap1.elements], [e.id for e in snap2.elements])
        self.assertEqual(snap1.revision, snap2.revision)
        removed = [e for e in runtime.events_since(0)["events"]
                   if e.event is EventType.ELEMENT_REMOVED]
        self.assertEqual(removed, [], "stationary elements must not be removed")

    def test_geometry_change_invalidates_scene(self):
        capture = MockCapture([frame()])
        runtime = self._runtime(capture=capture)
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        epoch1 = runtime.stats()["geometry_epoch"]
        capture.set_displays((Display("screen2", 800, 600, 1.0, 0, 0),))
        self.assertTrue(wait_for(lambda: runtime.stats()["geometry_epoch"] > epoch1))
        events = runtime.events_since(0)["events"]
        self.assertTrue(any(e.event is EventType.RESYNC_REQUIRED for e in events),
                        "display change must emit RESYNC_REQUIRED")

    def test_pause_blocks_control_and_resume_restores(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        runtime = self._runtime(capture=capture, motor=motor, indicator=FakeIndicator())
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        runtime.policy.acquire("agent1")
        runtime.pause()
        self.assertEqual(runtime.status, HostStatus.PAUSED)
        snap = runtime.snapshot()
        el = snap.elements[0]
        result = runtime.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=snap.revision, element_id=el.id)))
        self.assertEqual(result.status, CommandStatus.FAILED)
        self.assertIn("paused", result.reason)
        self.assertEqual(motor.calls, [])
        runtime.resume()
        self.assertNotEqual(runtime.status, HostStatus.PAUSED)


class ControlTests(unittest.TestCase):
    def _runtime(self, cfg=None, **kwargs):
        cfg = cfg or HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        runtime = HostRuntime(cfg, **kwargs)
        self.addCleanup(runtime.stop)
        return runtime

    def test_control_without_lease_is_refused(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        runtime = self._runtime(capture=capture, motor=motor)  # no indicator
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        snap = runtime.snapshot()
        el = snap.elements[0]
        result = runtime.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=snap.revision, element_id=el.id)))
        self.assertEqual(result.status, CommandStatus.FAILED)
        self.assertIn("not_authorized", result.reason)
        self.assertEqual(motor.calls, [])

    def test_click_with_lease_reaches_motor(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        cfg.motor.verification_timeout_ms = 300  # static scene: no effect observable
        runtime = self._runtime(cfg=cfg, capture=capture, motor=motor,
                                indicator=FakeIndicator())
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        runtime.policy.acquire("agent1")
        snap = runtime.snapshot()
        el = snap.elements[0]
        result = runtime.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=snap.revision, element_id=el.id)))
        self.assertIn(result.status, (CommandStatus.SUCCEEDED, CommandStatus.UNKNOWN))
        clicks = [c for c in motor.calls if c[0] == "click"]
        self.assertEqual(len(clicks), 1)
        # Owner audit 17.12.2026 §3: a static scene produces no target-related
        # confirmation, so a bare revision bump can never yield SUCCEEDED.
        self.assertIs(result.status, CommandStatus.UNKNOWN)
        self.assertEqual(result.verification["injected"], True)
        self.assertEqual(result.verification["observed"], False)
        self.assertEqual(result.verification["condition"], "target_related")
        self.assertIn("no_observed_effect", result.verification["detail"])

    def test_stale_target_never_executes(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        runtime = self._runtime(capture=capture, motor=motor, indicator=FakeIndicator())
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        runtime.policy.acquire("agent1")
        snap = runtime.snapshot()
        el = snap.elements[0]
        result = runtime.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=snap.revision + 50, element_id=el.id)))
        self.assertEqual(result.status, CommandStatus.FAILED)
        self.assertIn("stale_target", result.reason)
        self.assertEqual(motor.calls, [])

    def test_idempotency_key_deduplicates(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        cfg.motor.verification_timeout_ms = 200
        runtime = self._runtime(cfg=cfg, capture=capture, motor=motor,
                                indicator=FakeIndicator())
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        runtime.policy.acquire("agent1")
        snap = runtime.snapshot()
        el = snap.elements[0]
        cmd = Command(operation=Operation.CLICK,
                      target=CommandTarget(revision=snap.revision, element_id=el.id),
                      idempotency_key="k1")
        first = runtime.submit(cmd)
        self.assertIn(first.status, (CommandStatus.SUCCEEDED, CommandStatus.UNKNOWN))
        second = runtime.submit(cmd)
        self.assertEqual(second.status, CommandStatus.FAILED)
        self.assertEqual(second.reason, "duplicate_command")
        self.assertEqual(len([c for c in motor.calls if c[0] == "click"]), 1)

    def test_stop_releases_input_blocks_control_and_is_fast(self):
        capture = MockCapture([frame()])
        motor = MockMotor()
        runtime = self._runtime(capture=capture, motor=motor, indicator=FakeIndicator())
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        runtime.policy.acquire("agent1")
        latency = runtime.stop()
        self.assertTrue(motor.released, "stop must release held input")
        self.assertLess(latency, runtime.cfg.safety.emergency_stop_target_ms,
                        f"stop latency {latency} ms exceeds target")
        self.assertEqual(runtime.status, HostStatus.STOPPED)
        result = runtime.submit(Command(operation=Operation.CLICK,
                                        target=CommandTarget(revision=0, x=1, y=1,
                                                             display_id="screen1")))
        self.assertEqual(result.status, CommandStatus.FAILED)
        self.assertIn("host_stopped", result.reason)
        # lease is dead for the session
        with self.assertRaises(Exception):
            runtime.policy.acquire("agent2")

    def test_full_lifecycle_start_pause_stop_and_no_inprocess_resurrection(self):
        """Audit P0-5: Start → Pause → Resume → Stop as one gate. After an
        emergency stop a new control session must require re-authorization:
        the policy stays dead AND the runtime cannot be restarted in the
        same process (fresh host session = fresh consent)."""
        capture = MockCapture([frame()])
        motor = MockMotor()
        runtime = self._runtime(capture=capture, motor=motor,
                                indicator=FakeIndicator())
        # Start
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements))
        self.assertEqual(runtime.status, HostStatus.OBSERVING)
        # Authorize -> CONTROLLED
        runtime.policy.acquire("agent1")
        self.assertEqual(runtime.status, HostStatus.CONTROLLED)
        # Pause blocks control, Resume restores the live lease
        runtime.pause()
        self.assertEqual(runtime.status, HostStatus.PAUSED)
        snap = runtime.snapshot()
        el = snap.elements[0]
        paused_res = runtime.submit(Command(
            operation=Operation.CLICK,
            target=CommandTarget(revision=snap.revision, element_id=el.id)))
        self.assertEqual(paused_res.status, CommandStatus.FAILED)
        self.assertIn("paused", paused_res.reason)
        runtime.resume()
        self.assertEqual(runtime.status, HostStatus.CONTROLLED)
        # Emergency stop
        latency = runtime.stop("emergency_stop")
        self.assertLess(latency, runtime.cfg.safety.emergency_stop_target_ms,
                        f"stop latency {latency} ms exceeds target")
        self.assertEqual(runtime.status, HostStatus.STOPPED)
        self.assertTrue(motor.released, "stop must release held input")
        # Re-authorization required: old policy dead, no in-process restart
        with self.assertRaises(Exception):
            runtime.policy.acquire("agent2")
        with self.assertRaises(Exception):
            runtime.start()


class AsyncOcrTests(unittest.TestCase):
    def test_ocr_labels_arrive_asynchronously(self):
        blocks = [TextBlock(bounds=Bounds(0, 0, 60, 16), text="Привет", score=0.91)]
        ocr = StubOcrBackend(blocks)
        capture = MockCapture([frame()])
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        runtime = HostRuntime(cfg, capture=capture, ocr_backend=ocr)
        self.addCleanup(runtime.stop)
        runtime.start()
        self.assertTrue(wait_for(
            lambda: any(el.label for el in runtime.snapshot().elements), timeout=8.0),
            "async OCR label never arrived")
        el = next(el for el in runtime.snapshot().elements if el.label)
        self.assertEqual(el.label, "Привет")
        self.assertEqual(el.source, "ocr")
        self.assertGreaterEqual(el.confidence, cfg.ocr.min_confidence)

    def test_ocr_failure_is_unknown_not_absence(self):
        ocr = StubOcrBackend([], fail_times=99)
        capture = MockCapture([frame()])
        cfg = HostConfig()
        cfg.capture.fps = 30.0
        cfg.perception.change_detection_fps = 20.0
        runtime = HostRuntime(cfg, capture=capture, ocr_backend=ocr)
        self.addCleanup(runtime.stop)
        runtime.start()
        self.assertTrue(wait_for(lambda: runtime.stats()["ocr"]["failed"] >= 1, timeout=8.0))
        snap = runtime.snapshot()
        self.assertTrue(snap.elements, "OCR failure must not erase geometry elements")
        self.assertTrue(all(el.label == "" for el in snap.elements))


if __name__ == "__main__":
    unittest.main()