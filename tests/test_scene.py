"""P0-1 regression tests: persistent scene semantics (MASTER_SPEC_v2 §5).

Rules under test:
- diff ROI = dirty region, NOT the list of visible elements: stationary
  objects keep IDs and labels across unchanged frames;
- removal only after two valid observations covering the old element and
  confirming absence (or full scan with a confirming detector);
- OCR failure is unknown, not absence — labels survive;
- all OCR text blocks are stored with absolute boxes, not only top-score;
- geometry-only confidence is 0.0 (unknown), never an arbitrary 1.0;
- duplicate/noisy observations emit no events and do not bump revision.

Synthetic frames only; no models, no display.
"""
from __future__ import annotations

import unittest

from threemonkey.protocol.state import Bounds
from threemonkey.perception.tracker import Observation, SceneTracker, TrackConfig

try:
    import numpy as np
    from threemonkey.perception.changes import Frame
    from threemonkey.perception.ocr import TextBlock
    from threemonkey.perception.pipeline import PipelineConfig, VisionPipeline
    HAVE_CV = True
except ImportError:  # pragma: no cover
    HAVE_CV = False


def box(x, y, w, h):
    return Bounds(x, y, w, h)


def blob_frame(blobs=((50, 50, 80, 60),), base=240, size=(480, 640)):
    h, w = size
    img = np.full((h, w, 3), base, np.uint8)
    for (x, y, bw, bh) in blobs:
        img[y:y + bh, x:x + bw] = 60
    return img


class FakeOCR:
    name = "fake"

    def __init__(self, blocks=None, explode=False):
        self.blocks = blocks or []
        self.explode = explode

    def recognize(self, image):
        if self.explode:
            raise RuntimeError("model crashed")
        return self.blocks


class TrackerCoverageTests(unittest.TestCase):
    def test_stationary_survives_uncovered_updates(self):
        t = SceneTracker()
        t.update([box(10, 10, 50, 20)])
        for _ in range(100):
            t.update([], covered_regions=[box(500, 500, 50, 50)])
        self.assertIn("scene:1", t.boxes)
        self.assertEqual(t.boxes["scene:1"].misses, 0)

    def test_two_covering_scans_remove(self):
        t = SceneTracker(TrackConfig(confirmed_absence_count=2))
        t.update([box(10, 10, 50, 20)])
        t.update([], covered_regions=[box(0, 0, 100, 100)])  # miss 1
        self.assertIn("scene:1", t.boxes)
        ev2 = t.update([], covered_regions=[box(0, 0, 100, 100)])  # miss 2 -> out
        self.assertIn("scene:1", [e.scene_id for e in ev2 if e.kind == "removed"])
        self.assertNotIn("scene:1", t.boxes)

    def test_partial_cover_is_uncertain_not_removed(self):
        t = SceneTracker(TrackConfig(confirmed_absence_count=1))
        t.update([box(10, 10, 50, 20)])
        # Region overlaps the element partially (x 40..60, y 20..30) —
        # never fully contains it.
        t.update([], covered_regions=[box(40, 20, 100, 100)])
        self.assertIn("scene:1", t.boxes)
        self.assertTrue(t.boxes["scene:1"].uncertain)

    def test_legacy_ttl_path_unchanged(self):
        # Back-compat: no covered_regions/full_scan -> old miss_ttl semantics.
        t = SceneTracker(TrackConfig(miss_ttl=1))
        t.update([box(10, 10, 50, 20)])
        t.update([])
        ev = t.update([])
        self.assertEqual([e.kind for e in ev], ["removed"])

    def test_label_observation_revision_and_dedup(self):
        t = SceneTracker()
        t.update([Observation(box(10, 10, 50, 20), label="OK",
                              confidence=0.9, source="ocr")])
        tb = t.boxes["scene:1"]
        self.assertEqual(tb.label, "OK")
        self.assertEqual(tb.source, "ocr")
        self.assertAlmostEqual(tb.confidence, 0.9)
        rev1 = t.revision
        ev = t.update([Observation(box(10, 10, 50, 20), label="OK",
                                   confidence=0.9, source="ocr")])
        self.assertEqual(ev, [], "identical observation must not emit events")
        self.assertEqual(t.revision, rev1, "identical observation must not bump revision")
        ev2 = t.update([Observation(box(10, 10, 50, 20), label="Save",
                                    confidence=0.9, source="ocr")])
        self.assertEqual([e.kind for e in ev2], ["updated"])
        self.assertEqual(t.boxes["scene:1"].label, "Save")
        self.assertEqual(t.boxes["scene:1"].revision, 2)

    def test_geometry_confidence_defaults_to_unknown(self):
        t = SceneTracker()
        t.update([box(0, 0, 10, 10)])
        self.assertEqual(t.boxes["scene:1"].confidence, 0.0)

    def test_containment_association_for_labeled_obs(self):
        # A text block inside an existing element updates the label, keeps ID,
        # and does not create a duplicate element.
        t = SceneTracker()
        t.update([box(0, 0, 100, 40)])
        ev = t.update([Observation(box(10, 5, 60, 20), label="Привет",
                                   confidence=0.9, source="ocr")],
                      contain=True)
        self.assertEqual(len(t.boxes), 1)
        self.assertEqual(t.boxes["scene:1"].label, "Привет")
        self.assertEqual([e.kind for e in ev], ["updated"])


@unittest.skipUnless(HAVE_CV, "numpy/cv2 not available (run in .venv)")
class PipelinePersistenceTests(unittest.TestCase):
    def test_stationary_objects_survive_100_frames(self):
        blk = TextBlock(box(60, 60, 40, 20), "Сохранить", 0.95)
        p = VisionPipeline(PipelineConfig(ocr_enabled=True, full_refresh_ms=10 ** 9),
                           ocr_backend=FakeOCR([blk]))
        r = p.process(Frame(0, 1.0, blob_frame()))
        self.assertEqual(len(r.elements), 1)
        rev = r.revision
        for i in range(2, 102):
            res = p.process(Frame(0, float(i), blob_frame()))
            self.assertEqual(len(res.elements), 1, f"element lost at frame {i}")
            self.assertEqual(res.elements[0].label, "Сохранить")
            self.assertEqual(res.events, [], "unchanged frame must be event-quiet")
        self.assertEqual(res.revision, rev)

    def test_absence_removed_after_two_covering_changes(self):
        p = VisionPipeline(PipelineConfig(ocr_enabled=False, full_refresh_ms=10 ** 9))
        p.process(Frame(0, 1.0, blob_frame(blobs=())))            # baseline
        r2 = p.process(Frame(0, 2.0, blob_frame(blobs=((50, 50, 80, 60),))))
        self.assertTrue(any(e["event"] == "element_added" for e in r2.events))
        sid = next(e["scene_id"] for e in r2.events if e["event"] == "element_added")
        # Two consecutive changes covering the same region, nothing re-matched.
        p.process(Frame(0, 3.0, blob_frame(blobs=((50, 50, 80, 60),), base=200)))
        r4 = p.process(Frame(0, 4.0, blob_frame(blobs=((50, 50, 80, 60),), base=100)))
        removed = [e for e in r4.events if e["event"] == "element_removed"]
        self.assertIn(sid, [e["scene_id"] for e in removed],
                      f"expected confirmed absence removal, got {r4.events}")

    def test_ocr_failure_preserves_labels(self):
        blk = TextBlock(box(60, 60, 40, 20), "Подключиться", 0.97)
        p = VisionPipeline(PipelineConfig(ocr_enabled=True, full_refresh_ms=10 ** 9),
                           ocr_backend=FakeOCR([blk]))
        p.process(Frame(0, 1.0, blob_frame()))
        p.ocr = FakeOCR(explode=True)
        # A new change region forces an OCR attempt, which fails.
        res = p.process(Frame(0, 2.0, blob_frame(blobs=((50, 50, 80, 60),
                                                        (300, 300, 80, 60)))))
        self.assertTrue(res.ocr_failed)
        labeled = [el for el in res.elements if el.label == "Подключиться"]
        self.assertTrue(labeled, f"OCR failure must not erase labels: {res.elements}")

    def test_all_ocr_blocks_stored_not_only_best(self):
        blocks = [TextBlock(box(60, 60, 40, 20), "Файл", 0.9),
                  TextBlock(box(120, 60, 60, 20), "Справка", 0.8)]
        p = VisionPipeline(PipelineConfig(ocr_enabled=True, full_refresh_ms=10 ** 9),
                           ocr_backend=FakeOCR(blocks))
        res = p.process(Frame(0, 1.0, blob_frame()))
        all_blocks = [b for el in res.elements for b in el.blocks]
        self.assertEqual({b["text"] for b in all_blocks}, {"Файл", "Справка"})

    def test_geometry_confidence_not_one(self):
        p = VisionPipeline(PipelineConfig(ocr_enabled=False, full_refresh_ms=10 ** 9))
        p.process(Frame(0, 1.0, blob_frame(blobs=())))
        res = p.process(Frame(0, 2.0, blob_frame(blobs=((50, 50, 80, 60),))))
        for el in res.elements:
            self.assertNotEqual(el.confidence, 1.0,
                                "geometry confidence must not claim 1.0 certainty")

    def test_full_scan_reconciles_without_duplicates(self):
        blk = TextBlock(box(60, 60, 40, 20), "Отмена", 0.95)
        p = VisionPipeline(PipelineConfig(ocr_enabled=True),
                           ocr_backend=FakeOCR([blk]))
        r1 = p.process(Frame(0, 1.0, blob_frame()))
        self.assertEqual(len(r1.elements), 1)
        r2 = p.process(Frame(0, 2.0, blob_frame()), full_scan=True)
        self.assertEqual(len(r2.elements), 1, "full scan must match, not duplicate")
        self.assertEqual(r2.elements[0].label, "Отмена")


if __name__ == "__main__":
    unittest.main()