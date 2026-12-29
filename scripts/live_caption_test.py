#!/usr/bin/env python3
"""P2-4 live acceptance: VLM cell-description lane on a real machine.

Feeds a real screen crop (or a synthetic cell image when no display is
available) through CaptionService -> Florence2Backend.caption and checks
the SPEC_P2 §5 acceptance criteria:

- a changed cell yields a non-empty description event (CELL_DESCRIBED);
- the description is < 500 tokens (structural: max_new_tokens cap);
- per-caption wall latency measured and reported (CPU, no GPU required).

Env:
  THREEMONKEY_TEST_VLM_DIR  (required: Florence-2 checkpoint dir, e.g.
                             ~/3monkeyvision/grounding-v4)
  DISPLAY                   (optional: take a real screen crop from it)
Exit code 0 = acceptance passed.
"""
from __future__ import annotations

import os
import sys
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from threemonkey.host.caption import (MAX_DESCRIPTION_TOKENS,  # noqa: E402
                                      CaptionService)
from threemonkey.protocol.events import Event, EventType  # noqa: E402

VLM_DIR = os.environ.get("THREEMONKEY_TEST_VLM_DIR", "")
LATENCY_REPORT_BUDGET_MS = 30_000.0  # CPU inference bound for acceptance


def make_synthetic_cell() -> bytes:
    """A 'cell' with obvious content: coloured panel + text."""
    from PIL import Image, ImageDraw
    import io
    img = Image.new("RGB", (320, 240), "white")
    d = ImageDraw.Draw(img)
    d.rectangle([30, 30, 150, 110], fill=(200, 40, 40))
    d.rectangle([180, 130, 300, 210], fill=(40, 90, 200))
    d.text((40, 160), "OK  CANCEL", fill="black")
    buf = io.BytesIO()
    img.save(buf, format="JPEG")
    return buf.getvalue()


def make_screen_crop() -> bytes | None:
    """Real crop from DISPLAY (X11) — best-effort, None on failure."""
    if not os.environ.get("DISPLAY"):
        return None
    try:
        import numpy as np
        import cv2
        # minimal X11 grab via mss if available, else skip
        import mss
        with mss.mss() as sct:
            mon = sct.monitors[1]
            shot = sct.grab(mon)
            img = np.array(shot)[:, :, :3]
        h, w = img.shape[:2]
        crop = img[h // 4:h // 2, w // 4:w // 2]
        ok, buf = cv2.imencode(".jpg", crop)
        return buf.tobytes() if ok else None
    except Exception:  # noqa: BLE001
        return None


def main() -> int:
    if not VLM_DIR or not Path(VLM_DIR).is_dir():
        print(f"FAIL: THREEMONKEY_TEST_VLM_DIR missing: {VLM_DIR!r}")
        return 2
    jpeg = make_screen_crop()
    src = "screen crop"
    if jpeg is None:
        jpeg = make_synthetic_cell()
        src = "synthetic cell"
    print(f"source: {src} ({len(jpeg)} bytes)")

    from threemonkey.pointer.backend import Florence2Backend
    backend = Florence2Backend(VLM_DIR)

    emitted: list[dict] = []
    svc = CaptionService(backend, cooldown_s=0, max_tokens=96,
                         emit=lambda p: emitted.append(p))
    svc.start()
    t0 = time.monotonic()
    try:
        n = svc.note_cells([{"event": "cell_changed", "cell_id": "r0c0",
                             "frame_id": "f" * 16,
                             "bounds": {"x": 0, "y": 0,
                                        "width": 100, "height": 100}}],
                           lambda b: jpeg)
        assert n == 1, f"queued {n}, expected 1"
        deadline = time.monotonic() + LATENCY_REPORT_BUDGET_MS
        while not emitted and time.monotonic() < deadline:
            time.sleep(0.1)
    finally:
        svc.stop()
    wall_ms = (time.monotonic() - t0) * 1000.0

    if not emitted:
        print("FAIL: no CELL_DESCRIBED emitted within budget")
        return 1
    payload = emitted[0]
    text = payload.get("text", "")
    words = text.split()
    print(f"event: CELL_DESCRIBED cell={payload.get('cell_id')}")
    print(f"desc ({len(words)} words, cap {payload.get('tokens_cap')}): {text[:200]}")
    print(f"wall: {wall_ms:.0f} ms (incl. lazy model load)")

    ok = True
    if not text:
        print("FAIL: empty description"); ok = False
    if len(words) >= MAX_DESCRIPTION_TOKENS:
        print(f"FAIL: {len(words)} words >= {MAX_DESCRIPTION_TOKENS}"); ok = False
    if wall_ms >= LATENCY_REPORT_BUDGET_MS:
        print("FAIL: latency over budget"); ok = False
    st = svc.stats_snapshot()
    print(f"stats: {st}")
    if st.get("described", 0) != 1:
        print("FAIL: described != 1"); ok = False
    print("P2-4_ACCEPTANCE_OK" if ok else "P2-4_ACCEPTANCE_FAILED")
    return 0 if ok else 1


if __name__ == "__main__":
    sys.exit(main())