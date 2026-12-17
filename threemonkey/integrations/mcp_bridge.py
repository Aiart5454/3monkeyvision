"""3monkey_vision MCP bridge (P0-6; spec §10).

Agent-side stdio MCP server. The bridge is a *client* of the host: every
action goes through an authenticated HostClient session (P0-5) — it is never
an input executor itself.

Rules encoded here (spec §10/§13):
- only supported tools, typed schemas, explicit machine error codes
- observe returns compact state, max 100 elements per call, paginated,
  filterable by role / label substring / display
- no stale control: revision travels with every target; expected_label is
  pre-checked locally AND sent to the host as expected_text verification
- nothing secret ever reaches stdout (stdio carries the protocol); all
  logging goes to stderr
- credentials come from env (THREEMONKEY_URL + THREEMONKEY_TOKEN or
  THREEMONKEY_PAIRING_CODE), never from CLI arguments

Run:  python -m threemonkey.integrations.mcp_bridge   (transport=stdio)
"""
from __future__ import annotations

import asyncio
import collections
import logging
import os
import sys
from typing import Optional
from websockets.exceptions import WebSocketException

from ..protocol.commands import (
    Command, CommandStatus, Operation, VerifySpec,
)
from ..protocol.state import Element, StateSnapshot
from ..transport.client import ClientError, HostClient

log = logging.getLogger("threemonkey.mcp")

MAX_ELEMENTS_PER_CALL = 100
EVENT_BUFFER = 256

# Machine-readable error codes returned in {"ok": false, "error": {...}}.
ERR_NOT_CONNECTED = "not_connected"
ERR_AUTH_DENIED = "auth_denied"
ERR_SCOPE_DENIED = "scope_denied"
ERR_LEASE = "lease_unavailable"
ERR_LABEL_MISMATCH = "label_mismatch"
ERR_INVALID_TARGET = "invalid_target"
ERR_HOST_STOPPED = "host_stopped"
ERR_CANCELLED = "cancelled"
ERR_TIMEOUT = "timeout"
ERR_COMMAND_FAILED = "command_failed"
ERR_TRANSPORT = "transport_error"


def _err(code: str, message: str) -> dict:
    return {"ok": False, "error": {"code": code, "message": message}}


def _ok(result: dict) -> dict:
    return {"ok": True, **result}


class Bridge:
    """Authenticated session + local caches. One bridge = one host."""

    def __init__(self, client: HostClient) -> None:
        self.client = client
        self._snapshot: Optional[StateSnapshot] = None
        self._events: collections.deque = collections.deque(maxlen=EVENT_BUFFER)
        client.on_snapshot = self._on_snapshot
        client.on_event = self._events.append

    def _on_snapshot(self, snap: StateSnapshot) -> None:
        self._snapshot = snap

    @property
    def snapshot(self) -> Optional[StateSnapshot]:
        return self._snapshot

    # -- reads ------------------------------------------------------------------

    def observe(self, limit: int = 100, offset: int = 0,
                label_contains: str = "", role: str = "",
                display_id: str = "") -> dict:
        snap = self._snapshot
        if snap is None:
            return _err(ERR_NOT_CONNECTED, "no state snapshot yet; is the host observing?")
        limit = max(1, min(int(limit), MAX_ELEMENTS_PER_CALL))
        offset = max(0, int(offset))
        items = snap.elements
        if label_contains:
            needle = label_contains.lower()
            items = [e for e in items if needle in e.label.lower()]
        if role:
            items = [e for e in items if e.role == role]
        if display_id:
            items = [e for e in items if (e.display_id or "") == display_id]
        page = items[offset:offset + limit]
        return _ok({
            "revision": snap.revision,
            "active_window": snap.active_window,
            "total": len(items),
            "offset": offset,
            "next_offset": offset + limit if offset + limit < len(items) else None,
            "elements": [
                {"id": e.id, "role": e.role, "label": e.label,
                 "x": e.bounds.x, "y": e.bounds.y,
                 "width": e.bounds.width, "height": e.bounds.height,
                 "confidence": e.confidence, "source": e.source,
                 "uncertain": e.uncertain, "enabled": e.enabled,
                 "visible": e.visible}
                for e in page
            ],
        })

    def get_state(self) -> dict:
        snap = self._snapshot
        return _ok({
            "connected": self.client.session_id is not None,
            "session_id": self.client.session_id,
            "scopes": sorted(self.client.scopes),
            "host_url": self.client.url,
            "revision": snap.revision if snap else None,
            "elements_total": len(snap.elements) if snap else 0,
            "queued_events": len(self._events),
        })

    def poll_events(self, limit: int = 50) -> dict:
        limit = max(1, min(int(limit), EVENT_BUFFER))
        batch = [self._events.popleft() for _ in range(min(limit, len(self._events)))]
        return _ok({"events": batch, "remaining": len(self._events)})

    # -- commands -----------------------------------------------------------------

    def _find_element(self, element_id: str) -> Optional[Element]:
        snap = self._snapshot
        if snap is None or not element_id:
            return None
        return snap.elements_by_id().get(element_id)

    def _target(self, element_id: str, x: Optional[int], y: Optional[int],
                revision: Optional[int]) -> tuple[dict, Optional[dict]]:
        """Build a command target. Returns (target_dict, error_dict).

        No stale control (spec): revision is always carried; when omitted the
        freshest observed revision is used and the host still rejects anything
        stale at execution time.
        """
        if element_id:
            snap = self._snapshot
            el = self._find_element(element_id)
            if snap is None or el is None:
                return {}, _err(ERR_INVALID_TARGET,
                                f"element {element_id!r} not in the current snapshot; "
                                "call observe first")
            rev = revision if revision is not None else snap.revision
            return {"element_id": el.id, "revision": rev}, None
        if x is None or y is None:
            return {}, _err(ERR_INVALID_TARGET, "provide element_id or both x and y")
        snap = self._snapshot
        if snap is None or not snap.displays:
            return {}, _err(ERR_INVALID_TARGET,
                            "no display info yet; call observe first")
        rev = revision if revision is not None else snap.revision
        # coordinate targets require the authorized display (protocol rule)
        return {"x": int(x), "y": int(y), "revision": rev,
                "display_id": snap.displays[0].id}, None

    def _check_label(self, element_id: str, expected_label: str) -> Optional[dict]:
        if not expected_label or not element_id:
            return None
        el = self._find_element(element_id)
        if el is not None and expected_label.lower() not in el.label.lower():
            return _err(ERR_LABEL_MISMATCH,
                        f"element label is {el.label!r}, expected {expected_label!r}; "
                        "refusing to act on a different control")
        return None

    async def _run(self, command: Command) -> dict:
        try:
            result = await self.client.send_command(command)
        except ClientError as exc:
            reason = str(exc)
            if "scope_denied" in reason:
                return _err(ERR_SCOPE_DENIED, reason)
            if "lease_unavailable" in reason:
                return _err(ERR_LEASE, reason)
            if "authentication denied" in reason:
                return _err(ERR_AUTH_DENIED, reason)
            if "timeout" in reason:
                return _err(ERR_TIMEOUT, reason)
            if "not connected" in reason or "connection_closed" in reason:
                return _err(ERR_NOT_CONNECTED, reason)
            return _err(ERR_TRANSPORT, reason)
        except WebSocketException as exc:
            # socket died mid-flight (close frames race with sends)
            return _err(ERR_NOT_CONNECTED, f"connection closed: {exc}")
        payload = {
            "command_id": result.command_id,
            "status": result.status.value,
            "reason": result.reason,
            "revision": result.revision,
            "verification": result.verification,
        }
        if result.status is CommandStatus.SUCCEEDED:
            return _ok(payload)
        if result.status is CommandStatus.UNKNOWN:
            # Injection acknowledged; effect not observable by design.
            # Honest "done, unconfirmed": the payload carries verification.
            return _ok(payload)
        reason = result.reason or ""
        code = (ERR_HOST_STOPPED if "host_stopped" in reason
                else ERR_CANCELLED if result.status is CommandStatus.CANCELLED
                else ERR_COMMAND_FAILED)
        return {"ok": False, "error": {"code": code, "message": reason},
                "result": payload}

    async def click(self, element_id: str = "", x: Optional[int] = None,
                    y: Optional[int] = None, revision: Optional[int] = None,
                    expected_label: str = "", button: str = "left",
                    deadline_ms: int = 3000, verify: str = "") -> dict:
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        target, err = self._target(element_id, x, y, revision)
        if err:
            return err
        from ..protocol.commands import CommandTarget
        args: dict = {"button": button}
        if expected_label:
            args["expected_text"] = expected_label  # host-side verification
        command = Command(
            operation=Operation.CLICK,
            target=CommandTarget(**target),
            arguments=args,
            deadline_ms=int(deadline_ms),
            verify=VerifySpec(verify) if verify else None,
        )
        return await self._run(command)

    async def type_text(self, text: str, element_id: str = "",
                        x: Optional[int] = None, y: Optional[int] = None,
                        revision: Optional[int] = None,
                        expected_label: str = "",
                        deadline_ms: int = 5000, verify: str = "") -> dict:
        if not text:
            return _err(ERR_INVALID_TARGET, "text must be non-empty")
        mismatch = self._check_label(element_id, expected_label)
        if mismatch:
            return mismatch
        if element_id or x is not None:
            target_dict, err = self._target(element_id, x, y, revision)
            if err:
                return err
            from ..protocol.commands import CommandTarget
            target = CommandTarget(**target_dict)
        else:
            target = None  # types into whatever has focus
        command = Command(
            operation=Operation.TYPE,
            target=target,
            arguments={"text": text},
            deadline_ms=int(deadline_ms),
            verify=VerifySpec(verify) if verify else None,
        )
        return await self._run(command)

    async def hotkey(self, keys: list[str], deadline_ms: int = 3000,
                     verify: str = "") -> dict:
        if not keys:
            return _err(ERR_INVALID_TARGET, "keys must be a non-empty list")
        command = Command(operation=Operation.HOTKEY,
                          arguments={"keys": [str(k) for k in keys]},
                          deadline_ms=int(deadline_ms),
                          verify=VerifySpec(verify) if verify else None)
        return await self._run(command)

    async def _simple(self, operation: Operation, **args) -> dict:
        return await self._run(Command(operation=operation, arguments=args))

    async def stop(self, reason: str = "mcp_stop") -> dict:
        return await self._simple(Operation.STOP, reason=reason)

    async def pause(self) -> dict:
        return await self._simple(Operation.PAUSE)

    async def resume(self) -> dict:
        return await self._simple(Operation.RESUME)

    async def close(self) -> None:
        await self.client.close()


# -- MCP wiring -------------------------------------------------------------------

def build_mcp_server(bridge: Bridge):
    """Register the supported tools on a FastMCP server (official SDK, pinned)."""
    from mcp.server.fastmcp import FastMCP

    mcp = FastMCP("3monkey_vision")

    @mcp.tool()
    async def observe(limit: int = 100, offset: int = 0,
                      label_contains: str = "", role: str = "",
                      display_id: str = "") -> dict:
        """Compact UI state: elements with ids, roles, labels, bounds.
        Max 100 per call; paginate with next_offset. Filters: role,
        label_contains (substring), display_id."""
        return bridge.observe(limit=limit, offset=offset,
                              label_contains=label_contains, role=role,
                              display_id=display_id)

    @mcp.tool()
    async def get_state() -> dict:
        """Connection status: session, scopes, current revision, event backlog."""
        return bridge.get_state()

    @mcp.tool()
    async def poll_events(limit: int = 50) -> dict:
        """Drain buffered host events (element added/removed/changed)."""
        return bridge.poll_events(limit=limit)

    @mcp.tool()
    async def click(element_id: str = "", x: int | None = None,
                    y: int | None = None, revision: int | None = None,
                    expected_label: str = "", button: str = "left",
                    deadline_ms: int = 3000, verify: str = "") -> dict:
        """Click an element (by observe id) or coordinates. revision guards
        against stale state; expected_label refuses to click a control whose
        label changed. verify: host confirmation condition (target_appeared,
        target_disappeared, text_changed, expected_text, cursor_reached,
        region_changed, scene_changed, state_changed; window_changed skips
        confirmation). Errors carry machine codes (lease_unavailable,
        scope_denied, label_mismatch, cancelled, ...)."""
        return await bridge.click(element_id=element_id, x=x, y=y,
                                  revision=revision, expected_label=expected_label,
                                  button=button, deadline_ms=deadline_ms,
                                  verify=verify)

    @mcp.tool()
    async def type_text(text: str, element_id: str = "", x: int | None = None,
                        y: int | None = None, revision: int | None = None,
                        expected_label: str = "", deadline_ms: int = 5000,
                        verify: str = "") -> dict:
        """Type text; with element_id/coordinates the target is focused first.
        verify: see click()."""
        return await bridge.type_text(text=text, element_id=element_id, x=x, y=y,
                                      revision=revision,
                                      expected_label=expected_label,
                                      deadline_ms=deadline_ms, verify=verify)

    @mcp.tool()
    async def hotkey(keys: list[str], deadline_ms: int = 3000,
                     verify: str = "") -> dict:
        """Press a key combination, e.g. ["ctrl", "s"]. verify: see click()."""
        return await bridge.hotkey(keys=keys, deadline_ms=deadline_ms,
                                   verify=verify)

    @mcp.tool()
    async def stop(reason: str = "mcp_stop") -> dict:
        """Emergency stop: revokes control, halts input. Works even without
        the control scope (kill switch)."""
        return await bridge.stop(reason=reason)

    @mcp.tool()
    async def pause() -> dict:
        """Pause input injection (host keeps observing)."""
        return await bridge.pause()

    @mcp.tool()
    async def resume() -> dict:
        """Resume input injection after pause."""
        return await bridge.resume()

    return mcp


def _client_from_env() -> HostClient:
    url = os.environ.get("THREEMONKEY_URL", "")
    token = os.environ.get("THREEMONKEY_TOKEN", "")
    code = os.environ.get("THREEMONKEY_PAIRING_CODE", "")
    if not url:
        raise SystemExit(
            "THREEMONKEY_URL is required (ws://127.0.0.1:PORT or wss://host:PORT)")
    if bool(token) == bool(code):
        raise SystemExit(
            "provide exactly one credential: THREEMONKEY_TOKEN or "
            "THREEMONKEY_PAIRING_CODE (never in CLI arguments)")
    kwargs: dict = {}
    if token:
        kwargs["token"] = token
    else:
        kwargs["pairing_code"] = code
    cafile = os.environ.get("THREEMONKEY_CAFILE", "")
    pin = os.environ.get("THREEMONKEY_PIN_SHA256", "")
    if cafile:
        kwargs["cafile"] = cafile
    if pin:
        kwargs["pin_sha256"] = pin
    return HostClient(url, **kwargs)  # raises ClientError on bad URL/trust


def main(argv: Optional[list[str]] = None) -> int:
    # stdio carries the MCP protocol: every log line goes to stderr.
    logging.basicConfig(stream=sys.stderr, level=logging.WARNING,
                        format="%(levelname)s %(name)s: %(message)s")
    client = _client_from_env()
    bridge = Bridge(client)

    async def _run() -> None:
        await client.connect()
        try:
            mcp = build_mcp_server(bridge)
            await mcp.run_stdio_async()
        finally:
            await bridge.close()

    try:
        asyncio.run(_run())
    except ClientError as exc:
        log.error("host connection failed: %s", exc)
        return 1
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":
    raise SystemExit(main())