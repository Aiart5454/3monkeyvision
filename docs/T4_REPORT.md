# T4 status report — 2026-12-15

## Scope (docs/TASKS.md)
Vision pipeline with OpenCV and lightweight OCR, benchmarking; optional
detectors after baseline. Stable scene IDs and delta events.

## Delivered
- `threemonkey/perception/` —
  - `changes.py`: Frame (sha256-identified BGR uint8), ChangeDetector —
    downscale(480) → gray → blur → absdiff → threshold(18) → dilate →
    contours → ROI bounds in real pixels; debounce, min-size and ROI-count
    bounds; validated config.
  - `tracker.py`: SceneTracker — stable `scene:<n>` IDs via greedy IoU
    matching (match≥0.3), miss TTL, ambiguity flagged (≥0.6 overlap with 2+
    tracks) instead of fabricated IDs. Pure stdlib, testable without cv2.
  - `ocr.py`: OCRBackend protocol + RapidOCRBackend (PP-OCRv5 mobile,
    `eslav` lang model — RU/UK/BE/EN per T0 audit). Lazy import; honest
    `OCRUnavailable` on missing package/model; injected backend in tests.
  - `pipeline.py`: VisionPipeline — frames → ROIs → stable IDs → optional
    OCR (budget: ≤8 changed ROIs/frame, largest first) → protocol-shaped
    events (element_added/removed/changed) pushed into EventBuffer with
    sequences. OCR failure is reported (`ocr_failed`), never fabricated text.
- `tests/test_perception.py` — 16 tests: frame identity, ROI coverage of
  changed regions, config validation, IoU, ID stability, TTL removal,
  ambiguity flagging, geometry events without OCR, fake-OCR labeling,
  honest OCR failure, buffer sequences. Real-OCR roundtrip behind the
  `T4_OCR_INTEGRATION=1` gate.
- `benchmarks/t4_bench.py` — change-detection FPS (synthetic, deterministic)
  + optional OCR latency on local screenshots (images never committed).
- `pyproject.toml`: optional extra `perception` (numpy, opencv-python-headless,
  rapidocr, onnxruntime). Core stays zero-dependency.

## Environment (this box: gmk-EVO-X2, Strix Halo)
Python 3.14.9 (.venv), numpy 2.5.5, opencv 5.1.0 (headless), rapidocr 3.10.1,
onnxruntime (pip). Models auto-downloaded on first use:
PP-OCRv6_det_small + ch cls + eslav_PP-OCRv5_rec_mobile (7.55 MB, ModelScope).

## Actual results
### Change detection (synthetic frames, 60 frames/run)
- 1280x720: 341.8 FPS (2.93 ms/frame), 982 ROIs total
- 1920x1080: 236.5 FPS (4.23 ms/frame), 1168 ROIs total
- Real phone screenshot 1060x2376 (simulated UI change): 1 ROI in 8.56 ms

### OCR (RapidOCR PP-OCRv5 eslav mobile, CPU, full frames)
- phone 1060x2376 (Russian WhatsApp list): 25 text blocks, ~1.35–1.5 s
- desktop 1920x1080 (XFCE): 12 blocks, ~0.81 s
- ROI crops: 0.24–1.4 s, depends on aspect ratio more than pixel count
- Cyrillic integration gate (T4_OCR_INTEGRATION=1): OK — synthetic
  "Подключение" recognized, score 1.0

### Reference hardware — gate CLOSED 2026-12-15
HP EliteBook G7: AMD Ryzen 3 PRO 4450U, 11 GB RAM, Windows 11 Pro (build 26300),
Python 3.12.10, identical dep versions (numpy 2.5.5, cv2 5.1.0, onnxruntime
1.32.0, rapidocr 3.10.1). Deployed offline-capable via SSH (repo tarball + PyPI).
- Change detection: 720p 113.0 FPS (8.85 ms), 1080p 75.3 FPS (13.28 ms);
  two runs, spread ≤15% (EVO-X2 is 3.0–3.5x faster)
- OCR phone frame 1060x2376, 25 blocks: 3.05 s (EVO-X2 ~1.4 s)
- Tests on Windows: 65 OK (skip=1); integration gate OK (Cyrillic roundtrip;
  font lookup made cross-platform in this commit)
- vs VISION goals (capture 15–30 fps, change analysis 10 fps): change
  detection beats the analysis goal 7.5–11x on the reference machine; 3 s
  full-frame OCR is acceptable only event-driven → ROI-bounded + async.

### Tests
```
.venv/bin/python -m unittest discover -s tests    → Ran 65 tests ... OK (skipped=1)
python3     -m unittest discover -s tests         → Ran 65 tests ... OK (skipped=10)
python3     -m unittest prototype.test_core       → Ran 7 tests ... OK
T4_OCR_INTEGRATION=1 .venv/bin/python -m unittest tests.test_perception.RapidOcrIntegrationTests → OK
```
System python skips the 10 cv2-gated tests: zero-dep core property preserved.

## Findings / limitations
- Geometry events are fast (≤10 ms on real screenshots) — well inside the
  ≤1 s event target. OCR labels cost 0.2–1.5 s per ROI on CPU, so in
  production OCR must run async: emit geometry events immediately, attach
  text via text_changed when OCR returns. Current pipeline is synchronous
  (fine for T4 scope, recorded as a T5 production concern).
- PP-OCRv6 rec_small (rapidocr default) has NO Cyrillic; PP-OCRv5 `eslav`
  mobile does. Locked in RapidOCRBackend params.
- det (PP-OCRv6 det_small) is flaky on synthetic PIL-rendered text (some
  strings missed); real UI screenshots (phone/desktop) OCR fine — synthetic
  frames are for change-detection tests only.
- One old phone screenshot (wa_screen.png) is unreadable/corrupt — used
  screen.png instead. No privacy impact: benchmark images stay local.
- Hardware gate CLOSED 2026-12-15: reference laptop (HP EliteBook G7,
  Ryzen 3 PRO 4450U, Win11 Pro) benched via SSH — see "Reference hardware"
  section above. Change analysis beats the 10 fps goal 7.5–11x there.
- Optional detectors (layout/UIE models) not started — baseline first, per T4.

## Next
T5 (agent loop on top of pipeline) or T2/T3 real capture adapters when
hardware appears; async OCR labeling before any latency guarantee.