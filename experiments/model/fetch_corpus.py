#!/usr/bin/env python3
"""Fetch GroundUI-18k corpus samples (instruction -> grounding box) from HF.

Stdlib only. Downloads samples.json + a subset of images, writes a training
manifest JSONL. Smoke-friendly: --limit N for small verified runs.

Usage:
    python3 fetch_corpus.py --out corpus/groundui --limit 20        # smoke
    python3 fetch_corpus.py --out corpus/groundui --limit 0         # all 18k

Dataset: https://huggingface.co/datasets/Voxel51/GroundUI-18k
License: NOT stated on the HF card -> research-grade; verify before any
commercial deployment (see docs/MODEL_PLAN.md).
"""
from __future__ import annotations

import argparse
import json
import sys
import urllib.request
from pathlib import Path

BASE = "https://huggingface.co/datasets/Voxel51/GroundUI-18k/resolve/main/"
UA = {"User-Agent": "3monkeyvision-corpus-fetch/1.0"}


def fetch(url: str, dest: Path, retries: int = 3) -> bool:
    for attempt in range(retries):
        try:
            req = urllib.request.Request(url, headers=UA)
            with urllib.request.urlopen(req, timeout=60) as r, open(dest, "wb") as f:
                f.write(r.read())
            return dest.stat().st_size > 0
        except Exception as e:  # noqa: BLE001
            if attempt == retries - 1:
                print(f"FAIL {url}: {e}", file=sys.stderr)
                return False
    return False


def is_image(path: Path) -> bool:
    head = path.read_bytes()[:8]
    return head[:3] == b"\x89PN" or head[:2] == b"\xff\xd8"  # png / jpeg


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--out", required=True, type=Path)
    ap.add_argument("--limit", type=int, default=20, help="0 = all samples")
    args = ap.parse_args()

    args.out.mkdir(parents=True, exist_ok=True)
    samples_path = args.out / "samples.json"
    if not samples_path.exists():
        print("fetching samples.json (16 MB)...")
        if not fetch(BASE + "samples.json", samples_path):
            return 1
    samples = json.loads(samples_path.read_text())["samples"]
    print(f"samples.json: {len(samples)} samples")

    todo = samples if args.limit <= 0 else samples[: args.limit]
    manifest = args.out / "manifest.jsonl"
    ok = skipped = failed = 0
    with open(manifest, "w") as mf:
        for i, s in enumerate(todo):
            rel = s.get("filepath")
            if not rel:
                skipped += 1
                continue
            dest = args.out / rel
            if dest.exists() and is_image(dest):
                ok += 1
            else:
                dest.parent.mkdir(parents=True, exist_ok=True)
                if not fetch(BASE + rel, dest) or not is_image(dest):
                    failed += 1
                    continue
                ok += 1
            det = s.get("detections") or {}
            bbox = det.get("bounding_box")  # [x, y, w, h] normalized 0..1
            mf.write(json.dumps({
                "image": rel,
                "instruction": s.get("instruction"),
                "bbox": bbox,
                "platform": s.get("platform"),
                "source": s.get("source"),
            }, ensure_ascii=False) + "\n")
            if (i + 1) % 50 == 0:
                print(f"  {i + 1}/{len(todo)} (ok={ok} failed={failed})")

    print(f"done: ok={ok} skipped={skipped} failed={failed} -> {manifest}")
    return 0 if failed == 0 else 2


if __name__ == "__main__":
    sys.exit(main())