# Acceptance tests

Unit: schema validation, sequence gaps, stale revisions, ID matching, ROI transforms, DPI, debounce, cancellation, command deduplication and policy.
Integration: mock desktop displays modal, OCR extracts label, event sent, agent requests click, local motor verifies expected state, correlated result returned; model receives no pixels. Repeat for drag/scroll/type/hotkey. Verify unknown when result cannot be observed.
Real desktop: Windows and Ubuntu X11/Wayland separately; portal consent, revoke, window changes, multi-monitor, mixed DPI, reconnect, disconnect during pressed keys, local emergency stop, human takeover. Use benign test application.
Security: reject unpaired device, replay, expired lease, unauthorized operation, malformed messages; do not leak password values or secrets in logs; prompt-injection fixture must remain data; no input after stop.
Performance targets for initial investigation (not guarantees): 720p/1080p capture 15–30 FPS, median simple UI event <= 1 s, p95 <= 3 s, client memory target <= 2 GB steady state in lightweight mode. Measure CPU, RSS, dropped frames, latency and OCR quality on actual 8 GB laptop; tune targets based on evidence. Record OS, versions, exact test commands, sample size and failures. CI cannot substitute for physical GUI tests.
