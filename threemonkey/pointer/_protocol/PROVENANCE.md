# Protocol provenance

Vendored from **Steelman-Labs/dexter** (package `dexter-interfaces` 0.1.2):

- Upstream: https://github.com/Steelman-Labs/dexter
- Commit: `4ae13201211fb2ac680aef82701916a2ed51f4e5`
- Files copied: `vla_protocol/messages.py`, `vla_protocol/config.py`, `vla_protocol/__init__.py`
- License: Apache-2.0 (see `LICENSE` next to this file)
- Local changes: **import paths only** (`vla_protocol.*` → `threemonkey.pointer._protocol.*`).
  No logic, field, or wire-format changes.

## Why vendored instead of pip-installed

The upstream `dexter-server` package requires Python `>=3.13,<3.14` and
`lerobot==0.5.1` (a heavy chain: torch 2.10, transformers 5.3, datasets).
That conflicts with this project's CPU-first, Python `>=3.11`, 8 GB laptop
constraint (see AGENTS.md). The wire-protocol module itself only needs
`msgpack`, so it is vendored here and the session layer is reimplemented
natively in `threemonkey/pointer/server.py`, following the upstream
`dexter_server/session.py` flow message-for-message.

## Wire contract summary (for maintainers)

- msgpack map per message: `{"type": <MessageType value>, ...fields}`.
- Row layout (width 5): `x, y` = absolute normalized cursor position
  (0..1 of the capture rect), `left`, `right` = button state while the row
  plays (`1.0` = down), `scroll` = vertical scroll amount.
- `ActionsMessage.first_frame_id` must be strictly greater than
  `read_frame_id` (validated in `messages.py`).
- Protocol version is negotiated at `config` (`PROTOCOL_VERSION` = 106,
  enforced by `require_version` inside the vendored decoders).