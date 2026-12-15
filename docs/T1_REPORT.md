# T1 status report — 2026-12-15

## Scope (docs/TASKS.md)
Repository skeleton and typed protocol contracts, mock desktop and state
reducer, unit tests. No network exposure.

## Delivered
- `threemonkey/protocol/` — typed contracts for PROTOCOL.md draft 0.1:
  - `base.py`: Envelope (version, type, message_id, device_id, session_id,
    timestamp, sequence, payload), strict from_dict/to_dict, 7 message types.
  - `state.py`: Bounds, Display, Element (rejects any `value` key — secrets
    never enter state), StateSnapshot (duplicate-id check), StateDelta
    (monotonic revision, added/updated/removed disjointness).
  - `commands.py`: all 18 operations (no shell — by design, enum-guarded),
    CommandTarget (element XOR coordinates; coordinates require display_id),
    execute_sequence bounded to 16 steps, per-operation argument validation,
    CommandResult with verification separate from injection acknowledgement.
  - `events.py`: all 16 event types, Event with confidence/source/
    command correlation; payload data is untrusted.
- `threemonkey/engine/` —
  - `reducer.py`: diff_snapshots, StateReducer.apply_snapshot/apply_delta,
    RevisionGap on base mismatch or backwards revision (caller must resync).
    Unknown state stays unknown (no snapshot = None, never fabricated).
  - `buffer.py`: EventBuffer — bounded (128), dedup by event_id, sequence
    tracking, explicit resync_required when sequences fall out of the buffer.
  - `mock_desktop.py`: typed in-memory host. Policy gate order: lease/stop →
    idempotency dedup → session limit (1024) → revision freshness → target
    availability. Disconnect releases pressed keys/buttons; stop is a kill
    switch that survives re-authorize. Unimplemented operations return an
    honest `unsupported_in_mock`, never fabricated success.
- `tests/` — 49 unit tests covering the TESTING.md unit checklist: schema
  validation, sequence gaps, stale revisions, ID matching, command
  deduplication, policy, resync semantics.
- `pyproject.toml` — core package has zero dependencies (stdlib dataclasses;
  Pydantic migration deferred until stack decision, per ARCHITECTURE.md).

## Actual commands and results
```
python3 -m unittest discover -s tests   → Ran 49 tests ... OK
python3 -m unittest prototype.test_core → Ran 7 tests ... OK  (no regression)
python3 --version → 3.14.9
```

## Known limitations
- Mock only: no OS capture, no OS input, no network. Real adapters are T2/T3.
- Pydantic not used yet (stdlib dataclasses instead) — deliberate, zero-dep.
- wait_until/watch/execute_sequence/takeover etc. are schema-validated but
  return `unsupported_in_mock` — they need the real engine (T4+).
- Prototype in `prototype/` left untouched; new package supersedes it from T2.

## Manual gates (open, cannot pass here)
- Hardware smoke tests and CPU/RSS measurement — see T0 report status block.

## Next
T2 (Windows capture/motor adapter) or T3 (Ubuntu adapters) once hardware
access is available; T4 vision pipeline can start against MockDesktop.