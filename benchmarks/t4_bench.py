"""T4 benchmark: change-detection FPS + OCR latency.

Run inside the repo venv:
    .venv/bin/python benchmarks/t4_bench.py [--ocr-images a.png b.png ...]

Change detection uses deterministic synthetic frames (no display, no data).
--ocr-images accepts local screenshots for the real-OCR path; images are
never uploaded or committed (privacy: local only).
"""
from __future__ import annotations

import argparse
import sys
import time
from pathlib import Path

import cv2
import numpy as np

REPO = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(REPO))

from threemonkey.perception.changes import ChangeDetector, Frame  # noqa: E402
from threemonkey.perception.pipeline import PipelineConfig, VisionPipeline  # noqa: E402


def synthetic_frame(w: int, h: int, seed: int, n_blobs: int = 12) -> np.ndarray:
    rng = np.random.default_rng(seed)
    img = np.full((h, w, 3), 235, np.uint8)
    # fake UI chrome: header bar + blobs
    img[: int(h * 0.08), :] = 90
    for _ in range(n_blobs):
        x = int(rng.integers(0, w - 120))
        y = int(rng.integers(int(h * 0.1), h - 60))
        img[y:y + int(rng.integers(20, 60)), x:x + int(rng.integers(40, 120))] = \
            int(rng.integers(40, 120))
    return img


def bench_change(w: int, h: int, n: int = 60) -> dict:
    det = ChangeDetector()
    frames = [Frame(0, i * 0.033, synthetic_frame(w, h, seed=i)) for i in range(n)]
    # half the frames get a moving element to force real diff work
    for i in range(n // 2, n):
        frames[i].image[200:260, 300:420] = 250 if i % 2 else 20
    t0 = time.monotonic()
    roi_counts = 0
    for f in frames:
        roi_counts += len(det.process(f).rois)
    dt = time.monotonic() - t0
    return {"resolution": f"{w}x{h}", "frames": n, "seconds": round(dt, 3),
            "fps": round(n / dt, 1), "ms_per_frame": round(dt / n * 1000, 2),
            "rois_total": roi_counts}


def bench_ocr(paths: list[str]) -> list[dict]:
    from threemonkey.perception.ocr import RapidOCRBackend
    backend = RapidOCRBackend()
    out = []
    for p in paths:
        img = cv2.imread(p)
        if img is None:
            out.append({"image": p, "error": "unreadable"})
            continue
        t0 = time.monotonic()
        blocks = backend.recognize(img)
        dt = time.monotonic() - t0
        out.append({"image": Path(p).name, "size": f"{img.shape[1]}x{img.shape[0]}",
                    "blocks": len(blocks), "seconds": round(dt, 2),
                    "ms_per_frame": round(dt * 1000, 0)})
    return out


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--ocr-images", nargs="*", default=[])
    args = ap.parse_args()

    print("== change detection (synthetic, no OCR) ==")
    for w, h in ((1280, 720), (1920, 1080)):
        print(f"  {w}x{h}: {bench_change(w, h)}")

    if args.ocr_images:
        print("== OCR (RapidOCR PP-OCRv5 eslav mobile, full frames) ==")
        for row in bench_ocr(args.ocr_images):
            print(" ", row)


if __name__ == "__main__":
    main()