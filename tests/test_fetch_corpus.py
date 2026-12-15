"""Offline tests for experiments/model/fetch_corpus.py (no network).

Covers: image magic-byte validation, manifest row format, main() flow with
a stubbed fetch, and the idempotent re-run branch (exists -> no download).
"""
from __future__ import annotations

import importlib.util
import json
import sys
import tempfile
import unittest
from unittest import mock
from pathlib import Path

REPO = Path(__file__).resolve().parents[1]
_spec = importlib.util.spec_from_file_location(
    "fetch_corpus", REPO / "experiments" / "model" / "fetch_corpus.py")
assert _spec is not None and _spec.loader is not None
fc = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(fc)

JPEG = b"\xff\xd8\xff\xe0" + b"\x00" * 2048
SAMPLES = {"samples": [
    {"filepath": f"data/data_0/image_{i}.png",
     "instruction": f"Click on item {i}.",
     "platform": "web", "source": "test",
     "detections": {"bounding_box": [0.1 * i, 0.2, 0.3, 0.4]}}
    for i in range(3)]}


class IsImageTests(unittest.TestCase):
    def _check(self, data: bytes) -> bool:
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "x.bin"
            p.write_bytes(data)
            return fc.is_image(p)

    def test_png_magic(self):
        self.assertTrue(self._check(b"\x89PNG\r\n\x1a\n" + b"\x00" * 32))

    def test_jpeg_magic(self):
        self.assertTrue(self._check(JPEG))

    def test_rejects_garbage(self):
        self.assertFalse(self._check(b"hello world, not an image"))


class MainFlowTests(unittest.TestCase):
    def _run(self, out: Path, calls: list) -> int:
        def fake_fetch(url, dest, retries=3):
            calls.append(url)
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(json.dumps(SAMPLES).encode()
                             if url.endswith("samples.json") else JPEG)
            return True

        old_argv = sys.argv
        sys.argv = ["fetch_corpus.py", "--out", str(out), "--limit", "3"]
        try:
            with mock.patch.object(fc, "fetch", fake_fetch):
                return fc.main()
        finally:
            sys.argv = old_argv

    def test_manifest_and_idempotent_rerun(self):
        with tempfile.TemporaryDirectory() as td:
            out = Path(td)
            calls1: list = []
            self.assertEqual(self._run(out, calls1), 0)
            # samples.json + 3 images fetched on first run
            self.assertEqual(len(calls1), 4, calls1)

            rows = [json.loads(l) for l in
                    (out / "manifest.jsonl").read_text().splitlines() if l.strip()]
            self.assertEqual(len(rows), 3)
            for r, s in zip(rows, SAMPLES["samples"]):
                self.assertEqual(r["image"], s["filepath"])
                self.assertEqual(r["instruction"], s["instruction"])
                self.assertEqual(r["bbox"], s["detections"]["bounding_box"])
                self.assertTrue((out / r["image"]).exists())

            # second run: everything exists -> no downloads at all
            calls2: list = []
            self.assertEqual(self._run(out, calls2), 0)
            self.assertEqual(calls2, [], f"re-downloaded: {calls2}")


if __name__ == "__main__":
    unittest.main()