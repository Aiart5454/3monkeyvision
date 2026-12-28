"""S2 auto-refine lane tests (host/auto_label.py + runtime overlay).

Covers the owner's streaming-structure goal: changed labeled elements get
grounding-v4 refinement applied continuously, without the agent asking —
and the lane must never oscillate, storm, or refine hallucinated boxes.
"""
import threading
import time
import unittest
from types import SimpleNamespace

import numpy as np

from threemonkey.host.auto_label import AutoLabeler
from threemonkey.host.config import HostConfig
from threemonkey.host.grounding import GroundingService
from threemonkey.host.mocks import MockCapture, StubOcrBackend
from threemonkey.host.runtime import HostRuntime
from threemonkey.perception.ocr import TextBlock
from threemonkey.protocol.state import Bounds


def frame(w=640, h=360, rect=(100, 100, 120, 40)):
    """BGR frame: black background with one bright rectangle."""
    img = np.zeros((h, w, 3), dtype=np.uint8)
    x, y, rw, rh = rect
    img[y:y + rh, x:x + rw] = (200, 200, 200)
    return img


def wait_for(predicate, timeout=6.0, interval=0.02):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return predicate()


class RefineBackend:
    """Grounds any crop to its top half; counts calls."""

    def __init__(self, box=(0.0, 0.0, 1.0, 0.5)):
        self.box = box
        self.calls = 0
        self.lock = threading.Lock()

    def ground(self, jpeg, instruction):
        with self.lock:
            self.calls += 1
        return SimpleNamespace(box=self.box, text="", ms=0.5)


def labeled_ocr():
    return StubOcrBackend([TextBlock(bounds=Bounds(0, 0, 60, 16),
                                     text="Привет", score=0.9)])


def make_runtime(backend, *, ocr=True, auto_batch=3):
    cfg = HostConfig()
    cfg.capture.fps = 30.0
    cfg.perception.change_detection_fps = 20.0
    kwargs = {"capture": MockCapture([frame()])}
    if ocr:
        kwargs["ocr_backend"] = labeled_ocr()
    runtime = HostRuntime(cfg, **kwargs)
    runtime.grounding = GroundingService(backend, enabled=True)
    runtime.grounding._current_epoch = lambda: runtime.stats()["geometry_epoch"]
    labeler = AutoLabeler(runtime, runtime.grounding, batch=auto_batch)
    runtime.auto_labeler = labeler
    return runtime, labeler


class AutoRefineE2ETests(unittest.TestCase):

    def test_auto_refines_labeled_element(self):
        backend = RefineBackend()
        runtime, labeler = make_runtime(backend)
        labeler.start()
        self.addCleanup(labeler.stop)
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements),
                        "no elements built from mocked frames")
        el = runtime.snapshot().elements[0]
        self.assertTrue(wait_for(
            lambda: any(e.id == el.id and e.bounds.height < el.bounds.height
                        for e in runtime.snapshot().elements), 4.0),
            "auto lane must refine the labeled element without a ground() call")
        refined = next(e for e in runtime.snapshot().elements if e.id == el.id)
        self.assertEqual(refined.id, el.id, "refinement keeps the element id")
        self.assertLess(refined.bounds.height, el.bounds.height)
        self.assertGreaterEqual(backend.calls, 1)
        stats = runtime.stats()["auto_label"]
        self.assertIsNotNone(stats)
        self.assertGreaterEqual(stats["applied"], 1)

    def test_refinement_survives_cycles_without_oscillation(self):
        """Regression: the tracker keeps RAW geometry, so cyclic frames
        must not clobber the overlay nor re-queue the same element."""
        backend = RefineBackend()
        runtime, labeler = make_runtime(backend)
        labeler.start()
        self.addCleanup(labeler.stop)
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(
            lambda: any(e.bounds.height < 40 for e in runtime.snapshot().elements),
            4.0), "auto lane must refine the element")
        time.sleep(0.8)  # ~16 more analysis cycles at 20 fps
        el = next(e for e in runtime.snapshot().elements if e.bounds.height < 40)
        self.assertLess(el.bounds.height, 40,
                        "overlay must survive cyclic frames (no clobber)")
        self.assertEqual(backend.calls, 1,
                         "a static refined element must not re-queue")

    def test_skips_unlabeled_elements(self):
        """v1 is text-anchored only: no OCR label -> no inference."""
        backend = RefineBackend()
        runtime, labeler = make_runtime(backend, ocr=False)
        labeler.start()
        self.addCleanup(labeler.stop)
        runtime.start()
        self.addCleanup(runtime.stop)
        self.assertTrue(wait_for(lambda: runtime.snapshot().elements, 4.0))
        time.sleep(0.5)
        self.assertEqual(backend.calls, 0,
                         "unlabeled elements must not be grounded (hallucination risk)")
        self.assertEqual(labeler.stats_snapshot()["queued"], 0)


class AutoLabelerUnitTests(unittest.TestCase):

    def test_lightweight_service_keeps_lane_idle(self):
        svc = GroundingService(None, enabled=True)  # no backend -> lightweight
        rt = SimpleNamespace(_geometry_epoch=0, cfg=HostConfig())
        labeler = AutoLabeler(rt, svc)
        boxes = {"s1": SimpleNamespace(scene_id="s1",
                                       bounds=Bounds(0, 0, 10, 10),
                                       label="text")}
        labeler.note_scene(boxes, np.zeros((20, 20, 3), np.uint8))
        self.assertEqual(labeler.stats_snapshot()["queued"], 0)
        self.assertEqual(labeler.stats_snapshot()["pending"], 0)
        labeler.start()   # must not raise or spin
        labeler.stop()

    def test_batch_cap_and_dedup(self):
        backend = RefineBackend()
        svc = GroundingService(backend, enabled=True)
        rt = SimpleNamespace(_geometry_epoch=0, cfg=HostConfig())
        labeler = AutoLabeler(rt, svc, batch=2)
        img = np.zeros((200, 200, 3), np.uint8)
        boxes = {f"s{i}": SimpleNamespace(scene_id=f"s{i}",
                                          bounds=Bounds(i * 10, 0, 30 + i, 20),
                                          label=f"text{i}")
                 for i in range(5)}
        labeler.note_scene(boxes, img)
        snap = labeler.stats_snapshot()
        self.assertEqual(snap["pending"], 2, "batch cap must hold")
        self.assertEqual(snap["queued"], 2)
        self.assertGreaterEqual(snap["deferred"], 3)
        # Deferred elements were NOT attempted: the next cycle gives them
        # their batch (already-queued ones are deduped by the done key).
        labeler.note_scene(boxes, img)
        snap2 = labeler.stats_snapshot()
        self.assertEqual(snap2["queued"], 4)
        self.assertEqual(snap2["pending"], 4)
        labeler.note_scene(boxes, img)
        self.assertEqual(labeler.stats_snapshot()["queued"], 5,
                         "last deferred element gets the final batch")
        # Fully-attempted state: identical repeats queue nothing new.
        labeler.note_scene(boxes, img)
        self.assertEqual(labeler.stats_snapshot()["queued"], 5)
        # Unlabeled elements are remembered as attempted, never queued.
        boxes["s9"] = SimpleNamespace(scene_id="s9",
                                      bounds=Bounds(0, 100, 10, 10), label=None)
        labeler.note_scene(boxes, img)
        self.assertEqual(labeler.stats_snapshot()["queued"], 5)

    def test_overlay_drops_when_element_moves(self):
        runtime = HostRuntime(HostConfig())
        self.addCleanup(runtime.stop)
        tb = SimpleNamespace(scene_id="s1", bounds=Bounds(100, 100, 120, 40))
        runtime._refinements["s1"] = (Bounds(100, 100, 120, 20),
                                      (100, 100, 120, 40))
        self.assertEqual(runtime._overlay_bounds(tb), Bounds(100, 100, 120, 20),
                         "overlay must project while the element is in place")
        moved = SimpleNamespace(scene_id="s1", bounds=Bounds(400, 300, 120, 40))
        self.assertEqual(runtime._overlay_bounds(moved), Bounds(400, 300, 120, 40),
                         "a moved element must fall back to raw geometry")


if __name__ == "__main__":
    unittest.main()