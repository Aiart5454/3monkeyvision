# 3monkey_vision

Local AI desktop perception and authorized remote control for Windows and Ubuntu (X11).
It gives a local AI agent "eyes and hands" over MCP: the agent receives structured
scene state and events instead of screenshots, and acts only with explicit consent.

**Status: pre-1.0** (public preview `v0.1.0`; see `docs/IMPLEMENTATION_STATUS.md`).

## What it does

- **Host (the controlled computer)** — screen capture in memory, change detection and a grid
  of stable cells, OCR (RapidOCR, ru+en), structured scene graph and event stream
  (`cell_changed`, `dialog_opened`, `speech_*`, …); input: click/move/drag/scroll/type_text/hotkey;
  audio lane: local whisper.cpp + VAD (`SPEECH_DETECTED` / `SPEECH_TRANSCRIPT`); optional
  local VLM captions of changed cells (Florence-2); pointer lane: instruction → bbox
  (grounding model).
- **Agent side** — stdio MCP server: `observe`, `find`, `get_state`, `click`, `type_text`,
  `hotkey`, `scroll`, `wait_until`, `stop` (more tools exist in code: `drag`, `right_click`,
  `double_click`, `verify`, `subscribe`, `execute_sequence`, …), plus event-push wakeups
  (rate-limited, self-trigger-guarded) so the agent does not poll.
- **Consent** — `ConsentGate`: time-limited control lease, visible indicator on the host,
  local stop (Ctrl+Alt+Esc / stop-file), confirmation of the first connection, token revocation.
- **Human viewer** — a separate live view with explicit takeover.

## Privacy

Perception runs on the controlled computer: OCR, audio and vision models are local; the outside
world receives only structured state, events and results — never mandatory screenshots or audio.
No cloud service is required. Optional remote transport is an authenticated TLS WebSocket
(Tailscale-friendly).

## Install

**Windows 10/11 x64** — run `3monkey_vision-win-x64-setup.exe` from the Releases page, open the
app (it shows a pairing code and the MCP JSON snippet), then connect the MCP bridge.

**Ubuntu 24.04+ (X11)** — `sudo apt install ./3monkey_vision-linux-amd64.deb`
(entry points: `3monkey-vision`, `3monkey-vision-host`, `3monkey-mcp-bridge`).

**From source**

```bash
python3 -m venv .venv
.venv/bin/pip install -e ".[app,perception,mcp,pointer]"
DISPLAY=:99 .venv/bin/python -m unittest discover -s tests    # 339 tests
```

**MCP connection** (any MCP client):

```json
{ "command": "3monkey-mcp-bridge",
  "env": { "THREEMONKEY_URL": "ws://127.0.0.1:8765",
           "THREEMONKEY_PAIRING_CODE": "XXXX-XXXX" } }
```

The pairing code is single-use (TTL 5 min); the issued session token lives one hour — a known
limitation described in the docs.

## Docs

- `docs/SCOPE_1.0.md` — what is in 1.0 (and what is deliberately out)
- `docs/ARCHITECTURE.md` — boundaries and data flow
- `docs/PROTOCOL.md` — wire protocol and events
- `docs/SPEC_P2_PERCEPTION_RU.md` — perception phase (attention instead of screenshots)
- `docs/IMPLEMENTATION_STATUS.md` — what is actually done, with numbers
- `docs/TRIGGERS.md` — wakeup/trigger policy
- `AGENTS.md` — rules for coding agents

## License

MIT — see `LICENSE`. Vendored `dexter-interfaces` protocol files under
`threemonkey/pointer/_protocol/` are Apache-2.0 (see `PROVENANCE.md` there).
