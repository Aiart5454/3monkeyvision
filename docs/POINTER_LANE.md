# Pointer lane (T8): instruction → coordinates → mouse chunk

Status: implemented, offline-verified. Live model end-to-end: pending (needs
torch + transformers on the target machine; see Verification).

## What this is

The pointer lane is the project's "vision hand": an agent sends a frame plus a
natural-language instruction ("click the search field"), and the service
returns a mouse-action chunk that moves the cursor to the grounded element and
clicks. It is the missing link between the perception pipeline (T4: frames,
state, events) and an external agent that needs coordinates, not opinions.

The wire protocol is the Dexter-1 VLA protocol (msgpack over WebSocket), so
anything that already speaks it — `dexter-client`, the Freefall pointer lane —
can drive this server without changes.

## Architecture

```
threemonkey/pointer/
  _protocol/     vendored dexter-interfaces (vla_protocol) — the wire contract
  backend.py     Florence2Backend: grounding-v4 (Florence-2 fine-tune) -> box
  runner.py      synthesize_click_chunk: box -> move+press+release rows
  server.py      PointerServer: native session state machine, /ws route
  __main__.py    CLI: python -m threemonkey.pointer --model-dir ...
```

- **Backend** loads the project's fine-tuned checkpoint (`grounding-v4`,
  Florence-2 base + GroundUI-18K fine-tune). Prompt = raw instruction (the
  `<REF_EXPRESSION_GROUNDING>` task token is not in the Florence-2 vocab);
  output = four `<loc_N>` tokens quantized 0..1000, divided by 1000. This is
  the exact parsing path verified by the reload test (mIoU 0.562 on the held
 -out GroundUI split, independent process, saved checkpoint).
- **Runner** converts the box center into an absolute normalized cursor path:
  ease-out move rows, a press block held for `click_hold_ms` (default 60 ms),
  then release. Row layout (width 5): `x, y, left, right, scroll` — identical
  to upstream Dexter ActionDim semantics (x/y absolute normalized in the
  capture rect; 1.0 = button down while the row plays).
- **Server** reimplements the upstream `dexter_server/session.py` flow
  natively (config → server_config, view → view_set, warmup → warmup_done,
  session_begin/ready, instruction, obs/obs_ack + request → actions,
  session_end/ended). No served grids: the wanted rect is accepted as-is
  (upstream `fit_target` does the same for a runner without grids). Optional
  Bearer key on the upgrade request, close 4401 on mismatch, 16 MiB message
  cap, protocol version enforced by the vendored decoders.
- **Scope note:** like upstream, the VLA server covers the pointer (mouse)
  lane only. Type/Key steps are executed client-side by the agent harness
  (`send_keys` in dexter-client), not by the server.

## Wire compatibility

Vendored package: `dexter-interfaces` 0.1.2 from Steelman-Labs/dexter,
commit `4ae13201211fb2ac680aef82701916a2ed51f4e5`, Apache-2.0. Only import
paths were adjusted; see `_protocol/PROVENANCE.md`. The upstream
`dexter-server` package itself was NOT used: it requires Python >=3.13 and
`lerobot==0.5.1` (torch 2.10 / transformers 5.3 chain), which conflicts with
this project's CPU-first, Python >=3.11, 8 GB laptop constraint (AGENTS.md).
The protocol module needs only `msgpack`, so vendoring keeps the install
light and offline-friendly.

## License

- Protocol module: Apache-2.0 (upstream LICENSE in `_protocol/`).
- Server/runner/backend code: project license (matches repo terms).
- Model weights: grounding-v4 is a fine-tune of Florence-2 (MIT) on
  GroundUI-18K, which is research-grade licensed. Same caveat as
  docs/MODEL_PLAN.md: weights need a separate license review before any
  commercial deployment. Code and weights stay separate here.

## Running

```bash
pip install 'threemonkey-vision[pointer]'          # server only (msgpack, websockets, numpy, Pillow)
pip install 'threemonkey-vision[pointer-model]'    # + torch, transformers (large)

export THREEMONKEY_POINTER_KEY=*** secret>   # optional
python -m threemonkey.pointer \
  --model-dir /path/to/grounding-v4 \
  --host 127.0.0.1 --port 8765 --device cpu
```

`--device cuda` switches to bfloat16 + autocast (the path verified during
training). CPU is the supported default per AGENTS.md; expect ~0.3–1.5 s per
grounding call depending on the machine — size `--chunk-size`/`--control-hz`
so one chunk of playback outlasts one inference.

## Verification (actual)

- `python3 -m unittest tests.test_pointer_runner tests.test_pointer_server`
  → 13 tests OK (synthesis layout/edges; full handshake, actions frame-id
  rule, press/release placement, instruction passthrough, no-grounding →
  `impossible`, key refused/accepted, bad protocol version refused).
- `python3 -m unittest discover -s tests` → 82 tests OK (10 pre-existing
  skips). No existing behavior touched.
- Model path: grounding-v4 reload test on a separate machine (vast.ai RTX
  4090): mIoU 0.562 over 128 held-out samples, greedy decode, saved
  checkpoint reloaded from disk.
- NOT yet verified: live end-to-end with the real model on this machine or
  the target laptop (torch/transformers not installed here; download needs
  owner approval per AGENTS.md). Manual gate: open until then.

## Limitations / next

1. No live model e2e yet — first manual test: start server, connect with
   `dexter-client` (or Freefall), give one instruction, confirm the click.
2. No-grounding responses are a single `impossible` row; a retry/timeout
   policy belongs on the agent side for now.
3. `--chunk-size` default 30 @ 30 Hz = 1 s playback; tune for CPU latency.
4. Freefall integration: point `FREEFALL_DEXTER_URL` at `ws://host:8765/ws`
   with the shared key; untested against Freefall itself.
5. Windows capture side is T2/T3 scope; this module is transport-agnostic.