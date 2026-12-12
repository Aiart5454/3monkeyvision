# Preliminary upstream source audit — 2026-12-12

Status: source/documentation inspection only; no builds, pinned revisions, hardware benchmarks or full dependency license audit performed. T0 remains open.

## QuickDesk
https://github.com/barry-ran/QuickDesk/blob/master/docs/mcp-integration.md
The MCP interface documents connect_device, screenshot and host-side skill execution. Existing screen tools do not constitute the required stateful host vision. Evaluate host-side skill host as extension seam; verify whether it can access the local frame buffer without screenshot requests and whether Linux host support is available. Do not fork before these gates.

## RustDesk
https://github.com/rustdesk/rustdesk/blob/master/AGENTS.md
https://github.com/rustdesk/rustdesk/blob/master/src/server/input_service.rs
Capture code under libs/scrap; input implementation under libs/enigo and src/server/input_service.rs, including Linux Wayland references. Useful architectural reference. AGPL implications must be resolved before copying or linking. Prefer independent platform adapters or an explicitly approved compatible integration.

## OmniParser
https://github.com/microsoft/OmniParser/blob/master/util/utils.py
https://huggingface.co/microsoft/OmniParser-v2.0/blob/main/README.md
get_som_labeled_img accepts PIL Image as well as file input; candidate in-memory integration seam, not a streaming implementation. Inspect get_yolo_model, check_ocr_box, util/yolov9.py. icon_detect_v3 uses YOLOv9 and is advertised MIT; icon_caption advertised MIT. Older detectors have AGPL terms. Audit actual pinned code and all transitive dependencies separately. Start detector-only; caption model optional after CPU measurement. No model downloads yet.

## PaddleOCR
https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/inference_deployment/local_inference/cpp/OCR.en.md
https://github.com/PaddlePaddle/PaddleOCR/blob/main/docs/version3.x/pipeline_usage/OCR.en.md
Candidate PP-OCRv5_mobile_det and eslav_PP-OCRv5_mobile_rec (Russian, Belarusian, Ukrainian, English). Evaluate ONNX Runtime CPU and ndarray input on pinned release. Avoid duplicate OCR inside OmniParser. Benchmark native ROI and full frame.

## Hermes
https://github.com/NousResearch/hermes-agent/blob/main/gateway/platforms/webhook_mcp_events.py
https://github.com/NousResearch/hermes-agent/blob/main/website/docs/user-guide/messaging/webhooks.md
Existing MCP event/webhook routing and cron-job triggering are promising for asynchronous wakeups. Verify deployed version, subscription contract, signing, replay cursor, rate limits and session routing. Do not assume events resume an existing conversation.

## Proposed MVP decision (pending validation)
Independent host-side semantic engine with pluggable capture/input/viewer adapters, lightweight OCR and OpenCV change detection before optional GUI detector. Prefer reuse via documented extension interfaces rather than fork two remote desktop stacks. Transport structured events over authenticated connection; optional live viewer remains separate. No hidden control, no privileged input bypass.

## Remaining T0 gates
Pin source SHAs and model revisions; record licenses and dependency inventory; inspect actual native capture/portal APIs and frame buffer hook; run build smoke tests on Windows and Ubuntu X11/Wayland; validate Hermes event delivery; measure CPU/RSS on reference device. OpenCV and ONNX Runtime exact version/API audit still pending. Do not mark T0 complete.
