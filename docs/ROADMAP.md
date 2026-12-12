# Roadmap

0. Audit upstream and licenses; select host/capture strategy based on actual code and platform smoke tests.
1. Local capture + viewer + authorized mouse/keyboard vertical slice, Windows and Ubuntu adapters; mock adapter for CI.
2. Local vision: change detection, OCR, UI detector, scene snapshots and deltas.
3. Event engine, stable IDs, verified commands, cancellation and bounded reflexes.
4. Authenticated network protocol, enrollment, reconnect, human live viewer. Integrate with earlier local viewer; no insecure remote interim.
5. MCP tools and Hermes asynchronous event bridge; demonstrate text-only agent completing benign GUI workflow.
6. Performance tuning and resource constraints; optional model quantization.
7. Native installers, Russian/English UI, docs, reproducible releases.

Release gates: documented license audit, authorization and local stop tests, cross-platform smoke evidence, no mandatory remote screenshots or cloud vision, resource benchmarks on actual reference hardware. No claim of production readiness until security review and real device tests.
