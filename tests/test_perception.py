"""T4 unit tests: change detection, stable scene IDs, pipeline events.

Synthetic frames only (deterministic numpy), no models, no display.
OCR is tested via an injected fake backend; the real RapidOCR path is an
optional integration gate (env T4_OCR_INTEGRATION=1), per AGENTS.md.
cv2/numpy-gated tests skip cleanly when deps are absent (zero-dep core).
"""
from __future__ import annotations

import os
import unittest

from threemonkey.protocol.state import Bounds
# tracker + iou are pure stdlib (no numpy/cv2) — always importable.
from threemonkey.perception.tracker import SceneTracker, TrackConfig, iou

try:
    import numpy as np
    from threemonkey.perception.changes import ChangeConfig, ChangeDetector, Frame
    from threemonkey.perception.pipeline import PipelineConfig, VisionPipeline
    from threemonkey.perception.ocr import TextBlock
    HAVE_CV = True
except ImportError:  # pragma: no cover
    HAVE_CV = False


def blob_frame(base=240, blobs=((50, 50, 80, 60),), size=(480, 640)):
    """Deterministic BGR frame: gray background + dark rectangles.

    blobs: (x, y, w, h) in real pixels.
    """
    h, w = size
    img = np.full((h, w, 3), base, np.uint8)
    for (x, y, bw, bh) in blobs:
        img[y:y + bh, x:x + bw] = 60
    return img


class IouTests(unittest.TestCase):
    def test_exact_and_disjoint(self):
        b = Bounds(0, 0, 10, 10)
        self.assertEqual(iou(b, b), 1.0)
        self.assertEqual(iou(b, Bounds(20, 0, 10, 10)), 0.0)

    def test_partial(self):
        self.assertAlmostEqual(iou(Bounds(0, 0, 10, 10), Bounds(5, 0, 10, 10)), 5 / 15)


@unittest.skipUnless(HAVE_CV, "numpy/cv2 not available (run in .venv)")
class FrameTests(unittest.TestCase):
    def test_hash_stable_and_id_derived(self):
        f1 = Frame(0, 1.0, blob_frame())
        f2 = Frame(0, 2.0, blob_frame())
        self.assertEqual(f1.hash, f2.hash)
        self.assertEqual(f1.frame_id, f1.hash[:16])

    def test_rejects_bad_dtype(self):
        with self.assertRaises(ValueError):
            Frame(0, 1.0, np.zeros((10, 10, 3), np.float32))


@unittest.skipUnless(HAVE_CV, "numpy/cv2 not available (run in .venv)")
class ChangeDetectorTests(unittest.TestCase):
    def test_no_change_no_roi(self):
        d = ChangeDetector()
        d.process(Frame(0, 1.0, blob_frame()))
        r = d.process(Frame(0, 2.0, blob_frame()))
        self.assertEqual(r.rois, [])
        self.assertEqual(r.change_ratio, 0.0)

    def test_added_blob_yields_covering_roi(self):
        d = ChangeDetector()
        d.process(Frame(0, 1.0, blob_frame(blobs=((50, 50, 80, 60),))))
        r = d.process(Frame(0, 2.0, blob_frame(
            blobs=((50, 50, 80, 60), (300, 300, 80, 60)))))
        self.assertTrue(r.rois, "expected at least one ROI")
        target = Bounds(300, 300, 80, 60)
        covering = [b for b in r.rois
                    if b.x <= target.x + target.width and b.x + b.width >= target.x
                    and b.y <= target.y + target.height and b.y + b.height >= target.y]
        self.assertTrue(covering, f"no ROI overlaps new blob: {r.rois}")

    def test_config_validation(self):
        with self.assertRaises(ValueError):
            ChangeConfig(diff_threshold=0).validate()
        with self.assertRaises(ValueError):
            ChangeConfig(dilate_kernel=4).validate()


class TrackerTests(unittest.TestCase):
    def test_same_box_keeps_id(self):
        t = SceneTracker()
        b = Bounds(10, 10, 50, 20)
        ev1 = t.update([b])
        self.assertEqual(ev1[0].kind, "added")
        sid = ev1[0].scene_id
        ev2 = t.update([Bounds(11, 10, 50, 20)])  # slightly moved
        self.assertEqual(ev2[0].kind, "kept")
        self.assertEqual(ev2[0].scene_id, sid)

    def test_new_box_new_id(self):
        t = SceneTracker()
        t.update([Bounds(10, 10, 50, 20)])
        ev = t.update([Bounds(10, 10, 50, 20), Bounds(300, 300, 40, 40)])
        kinds = {e.kind for e in ev}
        self.assertIn("added", kinds)
        added = [e for e in ev if e.kind == "added"]
        self.assertEqual(added[0].bounds, Bounds(300, 300, 40, 40))

    def test_lost_box_removed_after_ttl(self):
        t = SceneTracker(TrackConfig(miss_ttl=1))
        t.update([Bounds(10, 10, 50, 20)])
        t.update([])  # miss 1
        ev = t.update([])  # miss 2 > ttl -> removed
        self.assertEqual([e.kind for e in ev], ["removed"])

    def test_ambiguous_overlap_flagged_not_fabricated(self):
        t = SceneTracker(TrackConfig(match_iou=0.1, ambiguous_iou=0.6))
        t.update([Bounds(0, 0, 100, 100), Bounds(60, 0, 100, 100)])
        # One huge ROI overlapping both tracks strongly -> ambiguous, ids preserved.
        ev = t.update([Bounds(0, 0, 160, 100)])
        amb = [e for e in ev if e.kind == "ambiguous"]
        self.assertTrue(amb, f"expected ambiguous event, got {ev}")
        self.assertGreaterEqual(len(amb[0].ambiguous_with), 2)


@unittest.skipUnless(HAVE_CV, "numpy/cv2 not available (run in .venv)")
class FakeOCR:
    name = "fake"

    def __init__(self, blocks=None, explode=False):
        self.blocks = blocks or []
        self.explode = explode

    def recognize(self, image):
        if self.explode:
            raise RuntimeError("model crashed")
        return self.blocks


@unittest.skipUnless(HAVE_CV, "numpy/cv2 not available (run in .venv)")
class PipelineTests(unittest.TestCase):
    def _two_frames(self):
        f1 = Frame(0, 1.0, blob_frame(blobs=((50, 50, 80, 60),)))
        f2 = Frame(0, 2.0, blob_frame(
            blobs=((50, 50, 80, 60), (300, 300, 80, 60))))
        return f1, f2

    def test_geometry_events_without_ocr(self):
        p = VisionPipeline(PipelineConfig(ocr_enabled=True))  # no backend
        f1, f2 = self._two_frames()
        p.process(f1)
        p.process(f2)
        res = p.process(Frame(0, 3.0, blob_frame(
            blobs=((50, 50, 80, 60), (300, 300, 80, 60), (150, 10, 40, 30)))))
        kinds = [e["event"] for e in res.events]
        self.assertIn("element_added", kinds)
        for el in res.elements:
            self.assertIsNone(el.label)  # no fabricated text
            self.assertEqual(el.source, "cv2")

    def test_fake_ocr_labels_elements(self):
        blk = TextBlock(Bounds(0, 0, 40, 20), "Подключиться", 0.97)
        p = VisionPipeline(PipelineConfig(ocr_enabled=True), ocr_backend=FakeOCR([blk]))
        f1, f2 = self._two_frames()
        p.process(f1)
        p.process(f2)
        res = p.process(Frame(0, 3.0, blob_frame(
            blobs=((50, 50, 80, 60), (300, 300, 80, 60), (150, 10, 60, 30)))))
        self.assertTrue(res.ocr_used)
        labeled = [el for el in res.elements if el.label == "Подключиться"]
        self.assertTrue(labeled, f"expected OCR label, got {res.elements}")

    def test_ocr_failure_honest(self):
        p = VisionPipeline(PipelineConfig(ocr_enabled=True),
                           ocr_backend=FakeOCR(explode=True))
        f1, f2 = self._two_frames()
        p.process(f1)
        res = p.process(f2)
        self.assertTrue(res.ocr_failed)
        for el in res.elements:
            self.assertIsNone(el.label)

    def test_events_land_in_buffer_with_sequences(self):
        p = VisionPipeline()
        f1, f2 = self._two_frames()
        p.process(f1)
        p.process(f2)
        self.assertGreater(p.buffer.sequence, 0)
        snap = p.buffer.since(0)
        self.assertFalse(snap["resync_required"])
        self.assertTrue(snap["events"])


@unittest.skipUnless(
    HAVE_CV and os.environ.get("T4_OCR_INTEGRATION") == "1",
    "real-OCR integration gate (T4_OCR_INTEGRATION=1, needs rapidocr+model)")
class RapidOcrIntegrationTests(unittest.TestCase):  # pragma: no cover
    _FONT_CANDIDATES = (
        "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/TTF/DejaVuSans.ttf",
        "C:/Windows/Fonts/arial.ttf",
        "C:/Windows/Fonts/segoeui.ttf",
    )

    def _find_font(self):
        for path in self._FONT_CANDIDATES:
            if os.path.exists(path):
                return path
        return None

    def test_cyrillic_roundtrip(self):
        from threemonkey.perception.ocr import RapidOCRBackend
        from PIL import Image, ImageDraw, ImageFont
        font_path = self._find_font()
        if font_path is None:
            self.skipTest("no system font with Cyrillic support found")
        backend = RapidOCRBackend()
        img = Image.new("RGB", (400, 80), (245, 245, 245))
        d = ImageDraw.Draw(img)
        font = ImageFont.truetype(font_path, 28)
        d.rectangle([10, 10, 390, 70], fill=(210, 210, 210))
        d.text((25, 22), "Подключение", font=font, fill=(30, 30, 30))
        arr = np.array(img)[:, :, ::-1].copy()
        blocks = backend.recognize(arr)
        self.assertTrue(blocks)
        self.assertIn("Подключени", blocks[0].text)


if __name__ == "__main__":
    unittest.main()