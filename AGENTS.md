# Coding agent instructions

Build 3monkey_vision incrementally for Windows 11/10 and Ubuntu 24.04 LTS (X11 and Wayland). Treat exact OS support as tested only when evidence exists. Read docs/ARCHITECTURE.md, UPSTREAM.md, PROTOCOL.md, VISION.md, TRIGGERS.md, SECURITY.md, ROADMAP.md, TESTING.md and TASKS.md before coding.

Non-negotiable: client runs perception locally; external LLM receives structured state and events, not mandatory screenshots; human live viewer is separate; no SSH dependency; explicit authorization and visible control indicator, local kill switch, no privilege escalation or stealth. No arbitrary shell execution endpoint. No cloud vision requirement. Model weights and code require separate license review.

Use ready upstream components whenever suitable, pin revisions and record provenance. Do not copy AGPL code into a differently licensed product without resolving obligations. Prefer isolated adapters over fork until audit completes. Do not fabricate benchmarks, supported capabilities, test results or upstream APIs.

Implement in small vertical slices, tests alongside code, typed protocol contracts, bounded queues, cancellation, timeouts, redacted logs. Windows and Ubuntu builds must remain independent of GPU vendor. CPU-first; reference laptop 8 GB RAM. Do not train a model until baseline measurements justify it. Never silently substitute screenshot polling for local streaming capture.

Before each task: inspect repository and available upstream code, identify assumptions, run relevant tests. After each task: record changes, actual commands/results, known limitations and next task. Avoid large speculative rewrites. Do not spend paid API credits or download large models without explicit permission. Start with TASKS.md task 0.