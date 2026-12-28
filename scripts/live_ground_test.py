#!/usr/bin/env python3
"""Live grounding-lane test for 3monkeyvision on a real screen.

Captures the display, loads the Florence-2 grounding checkpoint, runs
one ground() per instruction, prints normalized + pixel boxes and
timings, saves the screenshot for visual verification.

Model dir: THREEMONKEY_GROUNDING_DIR env (default /home/gmk/3monkeyvision/grounding-v4).
Display:   DISPLAY env (default :99).

Usage: PYTHONPATH= <venv>/bin/python scripts/live_ground_test.py ["instruction" ...]
"""
import os
import sys
import time

os.environ.setdefault("DISPLAY", ":99")
REPO = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, REPO)

MODEL_DIR = os.environ.get("THREEMONKEY_GROUNDING_DIR",
                           "/home/gmk/3monkeyvision/grounding-v4")
SHOT = os.path.join(os.environ.get("TMPDIR", "/tmp"), "live_ground_test.png")


def main() -> int:
    import mss
    import numpy as np

    with mss.mss() as sct:
        raw = sct.grab(sct.monitors[1])
    import cv2
    frame = np.array(raw)[:, :, :3][:, :, ::-1]  # BGRA -> BGR
    cv2.imwrite(SHOT, frame)
    h, w = frame.shape[:2]
    print(f"frame: {w}x{h}, saved {SHOT}")

    ok, buf = cv2.imencode(".jpg", frame, [cv2.IMWRITE_JPEG_QUALITY, 90])
    if not ok:
        print("jpeg encode failed")
        return 1
    jpeg = buf.tobytes()

    from threemonkey.pointer.backend import Florence2Backend
    t0 = time.time()
    backend = Florence2Backend(model_dir=MODEL_DIR, device="cpu")
    backend.warm()
    print(f"model load+warm: {time.time() - t0:.1f}s")

    instructions = sys.argv[1:] or ["a button", "text", "an icon"]
    for instr in instructions:
        t1 = time.time()
        r = backend.ground(jpeg, instr)
        wall = (time.time() - t1) * 1000
        if r is None:
            print(f"  {instr!r}: no loc tokens ({wall:.0f}ms)")
        else:
            x1, y1, x2, y2 = r.box
            print(f"  {instr!r}: box=({x1:.2f},{y1:.2f})-({x2:.2f},{y2:.2f}) "
                  f"px=({x1*w:.0f},{y1*h:.0f})-({x2*w:.0f},{y2*h:.0f}) "
                  f"infer={r.ms:.0f}ms wall={wall:.0f}ms")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())