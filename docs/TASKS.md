# Codex task queue

Start only with T0. Do not implement all tasks in one run.

T0 — upstream audit: inspect listed projects, pin commits, verify licenses including weights, compare cross-platform host capture and input, actual hooks for in-memory frames, viewer and MCP/event facilities; recommend one route with evidence. Write docs/UPSTREAM_REPORT.md. No imported code until license gate.
T1 — repository skeleton and typed protocol contracts, mock desktop and state reducer, unit tests. No network exposure.
T2 — Windows local capture/motor adapter with explicit consent and local stop; test in benign desktop app.
T3 — Ubuntu X11 and Wayland adapters with appropriate portal permission; document differences and test real sessions.
T4 — vision pipeline with OpenCV and lightweight OCR, benchmark; optional detector after baseline. Stable scene IDs and delta events.
T5 — authenticated transport, pairing, replay protection, bounded queues and reconnect. Human viewer and control arbitration.
T6 — MCP plugin and Hermes event bridge; text-only end-to-end test.
T7 — packaging, language localization, docs, resource tuning and security review.
T8 — pointer lane (Dexter-protocol WS server over the Florence-2 grounding model): instruction -> box -> move+click chunk; vendored dexter-interfaces wire protocol; offline tests. See docs/POINTER_LANE.md. Implemented; live model e2e gate open.

For each task: small commits, tests, report actual status and blockers. Do not mark hardware tests passed without actual execution. If environment cannot provide GUI, use mock tests and mark manual gate open. Do not spend external paid credits.