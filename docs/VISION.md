# Local vision

The client continuously receives in-memory desktop frames. Digital video is discrete frames; real-time here means stateful, asynchronous processing with measurable latency, not continuous LLM inference. No screenshot file loop or per-frame LLM call.

Pipeline: capture -> downscaled frame diff and ROI -> tracker -> OCR on changed regions -> lightweight GUI detector when needed -> optional icon semantics -> merge accessibility -> scene graph -> delta.
CPU-first baseline: capture target 15–30 fps, change analysis target 10 fps, OCR/detection event-driven. These are goals, not measured performance. Adapt to frame age, CPU, RSS and temperature; drop old frames; full rescan on window/display change or uncertainty.
Evaluate OCR mobile Russian/English models, OmniParser detector separate from caption model, ONNX export/quantization only after accuracy tests. Heavy caption model optional, unloaded by default if RAM is tight. No assumption of ROCm on integrated graphics.
Stable target matching by role/text/source, geometry and window; invalidate ambiguous IDs. Capture timestamps and confidence travel with state. Avoid false success from cursor movement alone. Verify semantic change or expected target condition.
Benchmark on Ryzen 3 PRO 4450U, 8 GB RAM, 128 GB SSD, both target OSes when available. Start with 720p/1080p and compare; do not lower resolution if small text becomes unreadable; use native ROI. Measure median/p95 event latency, CPU, peak RSS, OCR accuracy, target localization, frame drops. Keep model downloads explicit, checksummed, license documented.
Visual regression fixtures: buttons, menus, modal dialogs, scrolling, moving windows, text changes, Russian and English, dark/light themes, high DPI and multiple displays. Synthetic fixtures contain no private user data.
