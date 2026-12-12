# Architecture v0.1

## Boundary
Client installed on the controlled computer contains capture, perception, state, trigger engine, motor, authorization, diagnostics. Agent-side plugin connects to one or more enrolled clients. External LLM may be remote or local; is not required on client. Human viewer receives an opt-in live stream, independent of semantic events.

## Data flow
OS capture -> latest-frame buffer -> change detector -> OCR / UI detector / optional accessibility -> fusion / tracker -> versioned scene graph -> event bus -> authenticated plugin -> agent.
Agent -> typed command -> policy gate -> target resolution -> motor -> local verification -> result event.
Human viewer -> explicit control lease -> same motor and policy gate.

## Components and implementation choices
Candidate core: Python 3.11 for prototype, typed Pydantic contracts, asyncio, OpenCV, ONNX Runtime CPU, mobile OCR. Native capture and input adapters may be Rust/C++ if required by upstream integration. Choose final stack after task 0. No forced GPU dependency.
Windows: evaluate Windows Graphics Capture / DXGI desktop duplication, SendInput and UI Automation. Respect UAC/secure desktop and integrity boundaries.
Ubuntu: evaluate PipeWire + xdg-desktop-portal ScreenCast/RemoteDesktop on Wayland (interactive permission and compositor support required); X11 capture/XTest on X11. No root input injection or permission bypass.
Capture in memory; bounded latest-frame queue; frame timestamps, display ID, dimensions, DPI and coordinate transform. Capture thread independent of inference. Only latest relevant frames processed, not unbounded backlog.
Accessibility optional, exposed alongside vision; cannot assume all apps provide valid trees.
State engine maintains stable IDs within session, revision, bounding boxes, sources, confidence, focus, active window; explicit invalidation on ambiguity.
Transport: authenticated TLS WebSocket for state/events/commands, optional Tailscale network; WebRTC candidate for viewer. MCP server on agent side; separate event consumer/wake adapter for Hermes.
No remote video necessary for primary agent. Optional bounded crop for ambiguity only if explicitly enabled; no mandatory image calls.
Process supervision, resource budgets, structured logs with secrets excluded, local UI status and stop button. Installation per OS, no silent background persistence.

## Packaging
One visible client application, bundled or managed model runtime, user-approved model downloads with checksums and licensing. Windows installer and Ubuntu package after functional MVP. English/Russian UI. Do not claim cross-platform parity until tests pass.
