"""P2-4 caption lane tests (host/caption.py + runtime hook).

Covers the SPEC_P2 §5 acceptance contract: changed cells get a SHORT
VLM description (< 500 tokens, structurally capped), latest-wins per
cell, cooldown dedup, honest degradation, non-blocking analysis thread.
The live Florence-2 test is skipped unless THREEMONKEY_TEST_VLM_DIR is
set (the grounding-v4 checkpoint answers <DETAILED_CAPTION> natively).
"""
import os
import threading
import time
import unittest

from threemonkey.host.caption import (MAX_DESCRIPTION_TOKENS, CaptionService,
                                      CaptionRequest)
from threemonkey.protocol.events import Event, EventType


def fake_caption_result(text, ms=5.0, tokens=96):
    class R:
        pass
    r = R()
    r.text = text
    r.ms = ms
    r.tokens = tokens
    return r


class FakeBackend:
    def __init__(self, text="a red button", fail=None):
        self.text = text
        self.fail = fail
        self.calls = []
        self.lock = threading.Lock()

    def caption(self, jpeg, max_new_tokens=96):
        with self.lock:
            self.calls.append((len(jpeg), max_new_tokens))
        if self.fail:
            raise self.fail
        time.sleep(0.005)
        return fake_caption_result(self.text, tokens=max_new_tokens)


def cell_event(cid="r0c0", x=0, y=0, w=100, h=100):
    return {"event": "cell_changed", "cell_id": cid, "row": 0, "col": 0,
            "bounds": {"x": x, "y": y, "width": w, "height": h},
            "frame_id": "f" * 16}


def wait_for(pred, timeout=5.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if pred():
            return True
        time.sleep(0.02)
    return pred()


def make_crop_fn(value=b"\xff\xd8jpegbytes"):
    return lambda bounds: value


class CaptionServiceTests(unittest.TestCase):
    def test_note_and_describe(self):
        backend = FakeBackend()
        emitted = []
        svc = CaptionService(backend, cooldown_s=0,
                             emit=lambda p: emitted.append(p))
        svc.start()
        try:
            n = svc.note_cells([cell_event()], make_crop_fn())
            self.assertEqual(n, 1)
            self.assertTrue(wait_for(lambda: len(emitted) == 1))
            self.assertEqual(emitted[0]["text"], "a red button")
            self.assertEqual(emitted[0]["cell_id"], "r0c0")
            self.assertLess(emitted[0]["tokens_cap"], MAX_DESCRIPTION_TOKENS)
        finally:
            svc.stop()

    def test_backend_receives_token_cap(self):
        backend = FakeBackend()
        svc = CaptionService(backend, cooldown_s=0, max_tokens=64)
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            self.assertTrue(wait_for(lambda: backend.calls))
            self.assertEqual(backend.calls[0][1], 64)
        finally:
            svc.stop()

    def test_token_cap_never_above_500(self):
        svc = CaptionService(FakeBackend(), cooldown_s=0, max_tokens=9999)
        self.assertLessEqual(svc._max_tokens, MAX_DESCRIPTION_TOKENS)

    def test_long_description_truncated(self):
        long_text = "word " * 800
        backend = FakeBackend(long_text.strip())
        emitted = []
        svc = CaptionService(backend, cooldown_s=0,
                             emit=lambda p: emitted.append(p))
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            self.assertTrue(wait_for(lambda: len(emitted) == 1))
            self.assertLessEqual(len(emitted[0]["text"].split()),
                                 MAX_DESCRIPTION_TOKENS)
        finally:
            svc.stop()

    def test_cooldown_dedup(self):
        backend = FakeBackend()
        emitted = []
        svc = CaptionService(backend, cooldown_s=30.0,
                             emit=lambda p: emitted.append(p))
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            self.assertTrue(wait_for(lambda: len(emitted) == 1))
            # same cell again immediately: cooldown blocks
            n = svc.note_cells([cell_event()], make_crop_fn())
            self.assertEqual(n, 0)
            self.assertEqual(svc.stats_snapshot()["cooldown"], 1)
            self.assertEqual(len(emitted), 1)
        finally:
            svc.stop()

    def test_latest_wins_per_cell(self):
        backend = FakeBackend()
        svc = CaptionService(backend, cooldown_s=0)
        # queue 3 updates for the SAME cell before the worker drains:
        # only the latest should be described
        n = 0
        for _ in range(3):
            n += svc.note_cells([cell_event()], make_crop_fn())
        self.assertLessEqual(n, 3)
        st = svc.stats_snapshot()
        # pending collapses to one entry per cell
        self.assertLessEqual(st["pending"], 1)

    def test_batch_bound(self):
        backend = FakeBackend()
        svc = CaptionService(backend, cooldown_s=0, batch=2)
        events = [cell_event(f"c{i}", i * 10, 0, 10, 10) for i in range(5)]
        n = svc.note_cells(events, make_crop_fn())
        self.assertEqual(n, 2)
        self.assertEqual(svc.stats_snapshot()["deferred"], 3)

    def test_backend_error_is_honest(self):
        backend = FakeBackend(fail=RuntimeError("model down"))
        emitted = []
        svc = CaptionService(backend, cooldown_s=0,
                             emit=lambda p: emitted.append(p))
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            self.assertTrue(wait_for(lambda: any("error" in e for e in emitted)))
            self.assertEqual(svc.stats_snapshot()["errors"], 1)
        finally:
            svc.stop()

    def test_empty_text_not_emitted(self):
        backend = FakeBackend(text="   ")
        emitted = []
        svc = CaptionService(backend, cooldown_s=0,
                             emit=lambda p: emitted.append(p))
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            time.sleep(0.3)
            self.assertEqual(emitted, [])
        finally:
            svc.stop()

    def test_listener_exception_does_not_kill(self):
        def bad(p):
            raise ValueError("listener bug")
        svc = CaptionService(FakeBackend(), cooldown_s=0, emit=bad)
        svc.start()
        try:
            svc.note_cells([cell_event()], make_crop_fn())
            self.assertTrue(wait_for(lambda: svc.stats_snapshot()["described"] == 1))
        finally:
            svc.stop()

    def test_crop_none_skips(self):
        backend = FakeBackend()
        svc = CaptionService(backend, cooldown_s=0)
        n = svc.note_cells([cell_event()], lambda b: None)
        self.assertEqual(n, 0)
        self.assertEqual(svc.stats_snapshot()["queued"], 0)

    def test_stop_is_bounded(self):
        svc = CaptionService(FakeBackend(), cooldown_s=0)
        svc.start()
        t0 = time.monotonic()
        svc.stop(timeout=2.0)
        self.assertLess(time.monotonic() - t0, 2.5)


class RuntimeHookTests(unittest.TestCase):
    def test_crop_fn_clips_and_rejects_tiny(self):
        import numpy as np
        from threemonkey.host.runtime import HostRuntime
        from threemonkey.host.config import HostConfig
        try:
            import cv2  # noqa: F401
        except ImportError:
            self.skipTest("cv2 missing")
        rt = HostRuntime.__new__(HostRuntime)  # only the helper is needed
        img = np.zeros((50, 50, 3), dtype=np.uint8)
        crop = rt._make_cell_crop_fn(img)
        self.assertIsNotNone(crop({"x": 0, "y": 0, "width": 20, "height": 20}))
        self.assertIsNone(crop({"x": 0, "y": 0, "width": 4, "height": 4}))
        # out-of-range bounds clip to the frame (tiny remainder -> None)
        self.assertIsNone(crop({"x": 45, "y": 45, "width": 100, "height": 100}))
        self.assertIsNone(crop({"x": "bad", "y": 0, "width": 10, "height": 10}))


class LiveFlorenceTests(unittest.TestCase):
    @unittest.skipUnless(os.environ.get("THREEMONKEY_TEST_VLM_DIR"),
                         "set THREEMONKEY_TEST_VLM_DIR for the live caption test")
    def test_live_detailed_caption(self):
        from threemonkey.pointer.backend import (CAPTION_MAX_NEW_TOKENS,
                                                 Florence2Backend)
        backend = Florence2Backend(os.environ["THREEMONKEY_TEST_VLM_DIR"])
        # synthetic cell: white bg + red square + text
        from PIL import Image, ImageDraw
        import io
        img = Image.new("RGB", (320, 240), "white")
        d = ImageDraw.Draw(img)
        d.rectangle([40, 40, 140, 120], fill="red")
        d.text((50, 160), "OK BUTTON", fill="black")
        buf = io.BytesIO()
        img.save(buf, format="JPEG")
        res = backend.caption(buf.getvalue())
        self.assertTrue(res.text, "caption must not be empty")
        self.assertLess(res.tokens, 500)
        self.assertLess(res.ms, 30_000)  # CPU inference bound
        emitted = []
        svc = CaptionService(backend, cooldown_s=0,
                             emit=lambda p: emitted.append(p),
                             max_tokens=CAPTION_MAX_NEW_TOKENS)
        svc.start()
        try:
            svc.note_cells([cell_event()], lambda b: buf.getvalue())
            self.assertTrue(wait_for(lambda: len(emitted) == 1, timeout=60))
            self.assertTrue(emitted[0]["text"])
        finally:
            svc.stop()


if __name__ == "__main__":
    unittest.main()