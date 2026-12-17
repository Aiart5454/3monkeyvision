# Vendored OCR models

## eslav_PP-OCRv5_rec_mobile.onnx
- Source: RapidOCR / PaddleOCR PP-OCRv5 recognition model, eslav language
  (RU/UK/BE/EN + Latin), mobile variant.
- License: Apache License 2.0 (PP-OCRv5 family; same as the rapidocr package
  that bundles it — confirmed in the T0 license audit, 15.12.2026).
- SHA256: 08705d6721849b1347d26187f15a5e362c431963a2a62bfff4feac578c489aab
- Purpose: the rapidocr wheel ships only default models; this one is copied
  into the packaged venv / PyInstaller bundle so OCR works offline with zero
  configuration (audit P0-7). Do not remove without updating both
  packaging/ubuntu/build-deb.sh and packaging/windows/host.spec.

Florence-2 weights are NOT vendored here: their license is unconfirmed, and
the audit forbids publishing unlicensed models.